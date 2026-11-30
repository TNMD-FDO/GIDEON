"""Read opinion headers and footnote labels for a turn from the corpus record."""

import asyncio
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from types import MappingProxyType
from typing import Final

import anyio
from psycopg import AsyncConnection, AsyncCursor, DataError, Error

from gideon.api.settings import RecordCoordinates
from gideon.turn.generation import Connect
from gideon.turn.states import State, TurnFailure
from gideon.turn.tier import PRECEDENTIAL_VALUES

# exempt: a starting bound, corrected by the opinions timing.
OPINIONS_TIMEOUT_SECONDS: Final = 2.0
_OPINIONS_SQL: Final = (
    "SELECT doc_id, case_name, court, decided_date, decided_date_is_approximate, docket, precedential, reporter_cites, cluster_id "
    "FROM public.opinions WHERE doc_id = ANY(%s)"
)
_FOOTNOTES_SQL: Final = "SELECT section_id, label FROM public.sections WHERE section_id = ANY(%s)"


@dataclass(frozen=True, slots=True)
class OpinionHeader:
    """One opinion's recorded attribution and citation facts."""

    case_name: str | None = field(repr=False)
    court_id: str
    year: int | None
    docket: str | None = field(repr=False)
    precedential: str
    reporter_cites: tuple[str, ...] = field(repr=False)
    decided_date: date | None = field(repr=False)
    cluster_id: int


@dataclass(frozen=True, slots=True)
class EvidenceRecord:
    """The turn's headers by document id and footnote labels by section id."""

    headers: Mapping[str, OpinionHeader]
    footnote_labels: Mapping[str, str | None] = field(repr=False)


def _headers(rows: Sequence[tuple[object, ...]], requested: set[str]) -> dict[str, OpinionHeader]:
    headers: dict[str, OpinionHeader] = {}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 9:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
        doc_id, case_name, court_id, decided_date, approximate, docket, precedential, reporter_cites, cluster_id = row
        if not (
            isinstance(doc_id, str) and doc_id in requested and doc_id not in headers
            and (case_name is None or isinstance(case_name, str))
            and isinstance(court_id, str) and court_id.strip()
            and type(decided_date) is date
            and isinstance(approximate, bool)
            and (docket is None or isinstance(docket, str))
            and isinstance(precedential, str) and precedential in PRECEDENTIAL_VALUES
            and isinstance(reporter_cites, list)
            and all(isinstance(cite, str) and cite.strip() for cite in reporter_cites)
            and type(cluster_id) is int
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
        headers[doc_id] = OpinionHeader(
            case_name=case_name or None, court_id=court_id, year=None if approximate else decided_date.year,
            docket=docket, precedential=precedential, reporter_cites=tuple(reporter_cites),
            decided_date=None if approximate else decided_date, cluster_id=cluster_id,
        )
    if headers.keys() != requested:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
    return headers


def _footnote_labels(rows: Sequence[tuple[object, ...]], requested: set[str]) -> dict[str, str | None]:
    labels: dict[str, str | None] = {}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 2:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
        section_id, label = row
        if not (
            isinstance(section_id, str) and section_id in requested and section_id not in labels
            and (label is None or isinstance(label, str))
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
        labels[section_id] = label
    if labels.keys() != requested:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
    return labels


async def _fetch_rows(cursor: AsyncCursor[tuple[object, ...]]) -> list[tuple[object, ...]]:
    try:
        return await cursor.fetchall()
    except DataError:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions") from None


async def read_opinions(
    record: RecordCoordinates, doc_ids: Iterable[str], footnote_section_ids: Iterable[str],
    *, connect: Connect = AsyncConnection.connect, timeout: float = OPINIONS_TIMEOUT_SECONDS,
) -> EvidenceRecord:
    """Read the distinct documents and footnotes under one deadline for connect and read."""

    ids = list(dict.fromkeys(doc_ids))
    section_ids = list(dict.fromkeys(footnote_section_ids))
    connection: AsyncConnection[tuple[object, ...]] | None = None

    async def read_rows() -> EvidenceRecord:
        nonlocal connection
        password = record.password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise TurnFailure(State.RECORD_UNAVAILABLE, "opinions")
        connection = await connect(
            host=record.host, port=record.port, dbname=record.database_name,
            user=record.role, password=password, autocommit=True,
        )
        labels: dict[str, str | None] = {}
        async with connection.cursor() as cursor:
            await cursor.execute(_OPINIONS_SQL, (ids,))
            headers = _headers(await _fetch_rows(cursor), set(ids))
            if section_ids:
                await cursor.execute(_FOOTNOTES_SQL, (section_ids,))
                labels = _footnote_labels(await _fetch_rows(cursor), set(section_ids))
        return EvidenceRecord(MappingProxyType(headers), MappingProxyType(labels))

    task = asyncio.create_task(read_rows())
    try:
        done, _ = await asyncio.wait((task,), timeout=timeout)
        if not done:
            raise TurnFailure(State.RETRIEVAL_TIMEOUT, "opinions")
        return task.result()
    except (Error, OSError, ValueError):
        raise TurnFailure(State.RECORD_UNAVAILABLE, "opinions") from None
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
