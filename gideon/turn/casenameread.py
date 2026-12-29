"""Read the recorded party names of candidate opinions in one keyed request."""

import asyncio
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final

import anyio
from psycopg import AsyncConnection, DataError, Error

from gideon.api.settings import RecordCoordinates
from gideon.turn.generation import Connect
from gideon.turn.provenance import RequestSpan
from gideon.turn.states import State, TurnFailure

# exempt: a starting bound, corrected by the M1 retrieval reading.
CASE_NAME_READ_TIMEOUT_SECONDS: Final = 2.0
_CASE_NAMES_SQL: Final = "SELECT doc_id, case_name FROM public.opinions WHERE doc_id = ANY(%s)"


@dataclass(frozen=True, slots=True)
class RecordedCaseNames:
    """The recorded names keyed by document id and the read's span."""

    rows: Mapping[str, str | None] = field(repr=False)
    span: RequestSpan


def _parse_rows(reply: object, requested: set[str]) -> dict[str, str | None]:
    if not isinstance(reply, (list, tuple)):
        raise TurnFailure(State.RECORD_REPLY_INVALID, "objects")
    rows: dict[str, str | None] = {}
    for row in reply:
        if not isinstance(row, tuple) or len(row) != 2:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "objects")
        doc_id, case_name = row
        if not (
            isinstance(doc_id, str) and doc_id.strip() and doc_id in requested and doc_id not in rows
            and (case_name is None or isinstance(case_name, str))
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "objects")
        rows[doc_id] = case_name if case_name and case_name.strip() else None
    if rows.keys() != requested:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "objects")
    return rows


async def read_case_names(
    record: RecordCoordinates, doc_ids: Iterable[str],
    *, connect: Connect = AsyncConnection.connect, clock: Callable[[], float] = time.monotonic,
    timeout: float = CASE_NAME_READ_TIMEOUT_SECONDS,
) -> RecordedCaseNames:
    """Read every distinct requested document's name under one deadline."""

    ids = list(dict.fromkeys(doc_ids))
    connection: AsyncConnection[tuple[object, ...]] | None = None

    async def read_rows() -> RecordedCaseNames:
        nonlocal connection
        password = record.password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise TurnFailure(State.RECORD_UNAVAILABLE, "objects")
        started = clock()
        connection = await connect(
            host=record.host, port=record.port, dbname=record.database_name,
            user=record.role, password=password, autocommit=True,
        )
        async with connection.cursor() as cursor:
            await cursor.execute(_CASE_NAMES_SQL, (ids,))
            try:
                reply = await cursor.fetchall()
            except DataError:
                raise TurnFailure(State.RECORD_REPLY_INVALID, "objects") from None
        return RecordedCaseNames(MappingProxyType(_parse_rows(reply, set(ids))), RequestSpan(started, clock()))

    task = asyncio.create_task(read_rows())
    try:
        done, _ = await asyncio.wait((task,), timeout=timeout)
        if not done:
            raise TurnFailure(State.RETRIEVAL_TIMEOUT, "objects")
        return task.result()
    except (Error, OSError, ValueError):
        raise TurnFailure(State.RECORD_UNAVAILABLE, "objects") from None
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
