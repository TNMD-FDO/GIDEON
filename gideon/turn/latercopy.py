"""Read later copies of retrieved chunks and substitute them before fusion."""

import asyncio
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Final

import anyio
from psycopg import AsyncConnection, DataError, Error

from gideon.api.settings import RecordCoordinates
from gideon.turn.fusion import LegHit
from gideon.turn.generation import Connect
from gideon.turn.provenance import RequestSpan
from gideon.turn.states import State, TurnFailure
from gideon.turn.tier import PRECEDENTIAL_VALUES

# exempt: a starting bound, corrected by the M1 retrieval reading.
LATER_COPIES_TIMEOUT_SECONDS: Final = 2.0
# exempt: bound the size of the substitution details in a provenance row.
SUBSTITUTION_CAP: Final = 32
_CHUNK_ID: Final = re.compile(r"[0-9a-f]{64}")
_LATER_COPIES_SQL: Final = (
    "SELECT chunk_id, later_chunk_id, later_precedential "
    "FROM public.dupe_later_copies WHERE gen_id = %s AND chunk_id = ANY(%s)"
)


@dataclass(frozen=True, slots=True)
class LaterCopy:
    """The latest later chunk and its opinion's precedential status."""

    later_chunk_id: str = field(repr=False)
    later_precedential: str


@dataclass(frozen=True, slots=True)
class LaterCopies:
    """The rows keyed by each requested chunk with a later copy and the read's span."""

    rows: Mapping[str, LaterCopy] = field(repr=False)
    span: RequestSpan


@dataclass(frozen=True, slots=True)
class Substitution:
    """One leg hit's original rank and the chunk ids involved in its substitution."""

    leg: str
    rank: int
    chunk_id: str = field(repr=False)
    later_chunk_id: str = field(repr=False)


def _parse_rows(reply: object, requested: set[str]) -> dict[str, LaterCopy]:
    if not isinstance(reply, (list, tuple)):
        raise TurnFailure(State.RECORD_REPLY_INVALID, "later_copies")
    rows: dict[str, LaterCopy] = {}
    for row in reply:
        if not isinstance(row, tuple) or len(row) != 3:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "later_copies")
        chunk_id, later_chunk_id, later_precedential = row
        if not (
            isinstance(chunk_id, str) and _CHUNK_ID.fullmatch(chunk_id)
            and chunk_id in requested and chunk_id not in rows
            and isinstance(later_chunk_id, str) and _CHUNK_ID.fullmatch(later_chunk_id)
            and later_chunk_id != chunk_id
            and isinstance(later_precedential, str) and later_precedential in PRECEDENTIAL_VALUES
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "later_copies")
        rows[chunk_id] = LaterCopy(later_chunk_id, later_precedential)
    return rows


async def read_later_copies(
    record: RecordCoordinates, gen_id: str, chunk_ids: Iterable[str],
    *, connect: Connect = AsyncConnection.connect, clock: Callable[[], float] = time.monotonic,
    timeout: float = LATER_COPIES_TIMEOUT_SECONDS,
) -> LaterCopies:
    """Read one generation's rows for the distinct chunk ids under one deadline."""

    ids = list(dict.fromkeys(chunk_ids))
    connection: AsyncConnection[tuple[object, ...]] | None = None

    async def read_rows() -> LaterCopies:
        nonlocal connection
        password = record.password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise TurnFailure(State.RECORD_UNAVAILABLE, "later_copies")
        started = clock()
        connection = await connect(
            host=record.host, port=record.port, dbname=record.database_name,
            user=record.role, password=password, autocommit=True,
        )
        async with connection.cursor() as cursor:
            await cursor.execute(_LATER_COPIES_SQL, (gen_id, ids))
            try:
                reply = await cursor.fetchall()
            except DataError:
                raise TurnFailure(State.RECORD_REPLY_INVALID, "later_copies") from None
        return LaterCopies(MappingProxyType(_parse_rows(reply, set(ids))), RequestSpan(started, clock()))

    task = asyncio.create_task(read_rows())
    try:
        done, _ = await asyncio.wait((task,), timeout=timeout)
        if not done:
            raise TurnFailure(State.RETRIEVAL_TIMEOUT, "later_copies")
        return task.result()
    except (Error, OSError, ValueError):
        raise TurnFailure(State.RECORD_UNAVAILABLE, "later_copies") from None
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


def substitute(
    leg: str, hits: Sequence[LegHit], rows: Mapping[str, LaterCopy],
) -> tuple[tuple[LegHit, ...], tuple[Substitution, ...]]:
    """Substitute each hit once and keep the best-ranked hit for each resulting chunk."""

    by_chunk: dict[str, LegHit] = {}
    substitutions: list[Substitution] = []
    for hit in sorted(hits, key=lambda hit: hit.rank):
        later = rows.get(hit.chunk_id)
        if later is not None:
            substitutions.append(Substitution(leg, hit.rank, hit.chunk_id, later.later_chunk_id))
            hit = replace(hit, chunk_id=later.later_chunk_id, precedential=later.later_precedential)
        by_chunk.setdefault(hit.chunk_id, hit)
    return tuple(by_chunk.values()), tuple(substitutions)
