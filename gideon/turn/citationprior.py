"""Read opinion citation counts and compute ordering factors for corpus passages."""

import asyncio
import math
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final

import anyio
from psycopg import AsyncConnection, DataError, Error

from gideon.api.settings import RecordCoordinates
from gideon.turn.generation import Connect
from gideon.turn.passagevalue import Passage
from gideon.turn.provenance import RequestSpan
from gideon.turn.states import State, TurnFailure

CITATION_PRIOR_WEIGHT: Final = 0.08  # E58 bounds the lift beside the tier weight.
CITATION_PRIOR_SATURATION: Final = 10_000  # E58 caps the count's effect on order.
# exempt: a starting bound, corrected by the M1 retrieval reading.
CITATION_PRIOR_TIMEOUT_SECONDS: Final = 2.0
_DOC_ID: Final = re.compile(r"[0-9a-f]{64}")

# An empty array overlaps nothing. Keep the retrieved opinion's own count even
# then, and credit a sharing cluster only when its count beats the seed.
_COUNTS_SQL: Final = (
    "SELECT o.doc_id, greatest(coalesce(o.citation_count, 0), sharing.best), "
    "sharing.best > coalesce(o.citation_count, 0) "
    "FROM public.opinions o CROSS JOIN LATERAL ("
    "SELECT coalesce(max(s.citation_count), 0) AS best "
    "FROM public.opinions s JOIN public.documents d ON d.doc_id = s.doc_id "
    "WHERE s.reporter_cites && o.reporter_cites AND s.cluster_id <> o.cluster_id "
    "AND s.court = ANY(%s) AND d.source_snapshot = ANY(%s::date[])"
    ") sharing WHERE o.doc_id = ANY(%s)"
)


@dataclass(frozen=True, slots=True)
class CitationCount:
    """The largest count and whether another cluster supplied it."""

    count: int
    shared: bool


@dataclass(frozen=True, slots=True)
class CitationPrior:
    """Opinion rows keyed by document id and the read's span."""

    rows: Mapping[str, CitationCount] = field(repr=False)
    span: RequestSpan


def factor(count: int) -> float:
    """Damp the citation count logarithmically up to the maximum lift."""

    if count < 0:
        raise ValueError("negative citation count")
    damped = math.log1p(min(count, CITATION_PRIOR_SATURATION)) / math.log1p(CITATION_PRIOR_SATURATION)
    return 1.0 + CITATION_PRIOR_WEIGHT * damped


def chunk_factors(
    passages: Iterable[Passage], rows: Mapping[str, CitationCount],
) -> tuple[dict[str, float], dict[str, int]]:
    """Apply each document's factor to all its chunks and count distinct documents."""

    factors: dict[str, float] = {}
    documents: dict[str, float] = {}
    counted = shared = 0
    for passage in passages:
        if passage.doc_id not in documents:
            row = rows.get(passage.doc_id, CitationCount(0, False))
            documents[passage.doc_id] = factor(row.count)
            counted += int(row.count > 0)
            shared += int(row.shared)
        factors[passage.chunk_id] = documents[passage.doc_id]
    return factors, {"read": len(documents), "counted": counted, "shared": shared}


def _parse_rows(reply: object, requested: set[str]) -> dict[str, CitationCount]:
    if not isinstance(reply, (list, tuple)):
        raise TurnFailure(State.RECORD_REPLY_INVALID, "citation_prior")
    rows: dict[str, CitationCount] = {}
    for row in reply:
        if not isinstance(row, tuple) or len(row) != 3:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "citation_prior")
        doc_id, count, shared = row
        if not (
            isinstance(doc_id, str) and _DOC_ID.fullmatch(doc_id)
            and doc_id in requested and doc_id not in rows
            and type(count) is int and count >= 0 and type(shared) is bool
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "citation_prior")
        rows[doc_id] = CitationCount(count, shared)
    return rows


async def read_citation_prior(
    record: RecordCoordinates, doc_ids: Iterable[str], court_ids: Iterable[str], snapshot_dates: Iterable[str],
    *, connect: Connect = AsyncConnection.connect, clock: Callable[[], float] = time.monotonic,
    timeout: float = CITATION_PRIOR_TIMEOUT_SECONDS,
) -> CitationPrior:
    """Read the pinned corpus's citation counts under one deadline."""

    ids = list(dict.fromkeys(doc_ids))
    connection: AsyncConnection[tuple[object, ...]] | None = None

    async def read_rows() -> CitationPrior:
        nonlocal connection
        password = record.password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise TurnFailure(State.RECORD_UNAVAILABLE, "citation_prior")
        started = clock()
        connection = await connect(
            host=record.host, port=record.port, dbname=record.database_name,
            user=record.role, password=password, autocommit=True,
        )
        async with connection.cursor() as cursor:
            await cursor.execute(_COUNTS_SQL, (sorted(court_ids), sorted(snapshot_dates), ids))
            try:
                reply = await cursor.fetchall()
            except DataError:
                raise TurnFailure(State.RECORD_REPLY_INVALID, "citation_prior") from None
        return CitationPrior(MappingProxyType(_parse_rows(reply, set(ids))), RequestSpan(started, clock()))

    task = asyncio.create_task(read_rows())
    try:
        done, _ = await asyncio.wait((task,), timeout=timeout)
        if not done:
            raise TurnFailure(State.RETRIEVAL_TIMEOUT, "citation_prior")
        return task.result()
    except (Error, OSError, ValueError):
        raise TurnFailure(State.RECORD_UNAVAILABLE, "citation_prior") from None
    finally:
        if not task.done():
            task.cancel()
        # Close the socket before waiting for the driver, even on a caller disconnect.
        with anyio.CancelScope(shield=True):
            try:
                if connection is not None:
                    await connection.close()
            finally:
                await asyncio.gather(task, return_exceptions=True)
