"""Read the opinion headers for a turn's evidence from the corpus record."""

import asyncio
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Final

import anyio
from psycopg import AsyncConnection, DataError, Error

from gideon.api.settings import RecordCoordinates
from gideon.turn.generation import Connect
from gideon.turn.states import State, TurnFailure

# exempt: a starting bound, corrected by the opinions timing.
OPINIONS_TIMEOUT_SECONDS: Final = 2.0
_OPINIONS_SQL: Final = (
    "SELECT doc_id, case_name, court, decided_date, decided_date_is_approximate "
    "FROM public.opinions WHERE doc_id = ANY(%s)"
)


@dataclass(frozen=True, slots=True)
class OpinionHeader:
    """The record's name, court id, and exact decision year for one document."""

    case_name: str | None = field(repr=False)
    court_id: str
    year: int | None


def _headers(rows: Sequence[tuple[object, ...]], requested: set[str]) -> dict[str, OpinionHeader]:
    headers: dict[str, OpinionHeader] = {}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 5:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
        doc_id, case_name, court_id, decided_date, approximate = row
        if not (
            isinstance(doc_id, str) and doc_id in requested and doc_id not in headers
            and (case_name is None or isinstance(case_name, str))
            and isinstance(court_id, str) and court_id.strip()
            and type(decided_date) is date
            and isinstance(approximate, bool)
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
        headers[doc_id] = OpinionHeader(case_name or None, court_id, None if approximate else decided_date.year)
    if headers.keys() != requested:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
    return headers


async def read_opinions(
    record: RecordCoordinates, doc_ids: Iterable[str], *, connect: Connect = AsyncConnection.connect,
    timeout: float = OPINIONS_TIMEOUT_SECONDS,
) -> dict[str, OpinionHeader]:
    """Read one header per distinct document under one deadline for connect and read."""

    ids = list(dict.fromkeys(doc_ids))
    connection: AsyncConnection[tuple[object, ...]] | None = None

    async def read_rows() -> dict[str, OpinionHeader]:
        nonlocal connection
        password = record.password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise TurnFailure(State.RECORD_UNAVAILABLE, "opinions")
        connection = await connect(
            host=record.host, port=record.port, dbname=record.database_name,
            user=record.role, password=password, autocommit=True,
        )
        async with connection.cursor() as cursor:
            await cursor.execute(_OPINIONS_SQL, (ids,))
            try:
                rows = await cursor.fetchall()
            except DataError:
                raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions") from None
        return _headers(rows, set(ids))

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
