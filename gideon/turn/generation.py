"""Read the turn's live or named generation and pin both store addresses."""

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final

from psycopg import AsyncConnection, Error

from gideon.api.settings import RecordCoordinates
from gideon.host.index.serving import (
    AmbiguousGeneration,
    ServingGeneration,
    StoreNames,
    select_serving,
    store_names,
)
from gideon.turn.states import State, TurnFailure

TURN_COLLECTION: Final = "caselaw"
# The API mounts serving.py alone. Tests hold this identity to the host layout.
MATTERS_COLLECTION: Final = "matters"
MATTERS_LAYOUT: Final = 1
# exempt: a starting bound, corrected by the M1 reading.
RECORD_TIMEOUT_SECONDS: Final = 2.0
_PIPELINE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_GENERATION_SQL: Final = (
    "SELECT gen_id, collection, embedding_space, lockfiles, pipeline "
    "FROM public.index_generations"
)
_LIVE_SQL: Final = _GENERATION_SQL + " WHERE collection = %s AND state = 'live'"
_NAMED_SQL: Final = _GENERATION_SQL + " WHERE collection = %s AND gen_id = %s AND state IN ('built', 'live')"

type Connect = Callable[..., Awaitable[AsyncConnection[tuple[object, ...]]]]


@dataclass(frozen=True, slots=True)
class _GenerationRow:
    gen_id: str
    collection: str
    embedding_space: str
    lockfiles: tuple[str, ...]
    pipeline: str


@dataclass(frozen=True, slots=True)
class PinnedGeneration(_GenerationRow):
    """The generation and its store addresses for this turn."""

    stores: StoreNames
    named: bool = False


def _generation_row(row: tuple[object, ...]) -> _GenerationRow:
    gen_id, collection, embedding_space, lockfiles, pipeline = row
    if not (
        isinstance(gen_id, str) and gen_id
        and isinstance(collection, str) and collection
        and isinstance(embedding_space, str) and embedding_space
        and isinstance(lockfiles, (list, tuple)) and lockfiles
        and all(isinstance(label, str) and label for label in lockfiles)
        and isinstance(pipeline, str) and _PIPELINE.fullmatch(pipeline)
    ):
        raise ValueError("Invalid generation row.")
    return _GenerationRow(gen_id, collection, embedding_space, tuple(lockfiles), pipeline)


async def _read_rows[T](
    record: RecordCoordinates, collection: str, name: str | None, connect: Connect,
    timeout: float, parse: Callable[[tuple[object, ...]], T],
) -> tuple[T, ...]:
    """Read and validate a collection's rows under one record deadline."""

    connection: AsyncConnection[tuple[object, ...]] | None = None

    async def read_rows() -> tuple[T, ...]:
        nonlocal connection
        password = record.password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise ValueError("Empty record password.")
        connection = await connect(
            host=record.host, port=record.port, dbname=record.database_name,
            user=record.role, password=password, autocommit=True,
        )
        async with connection.cursor() as cursor:
            if name is None:
                await cursor.execute(_LIVE_SQL, (collection,))
            else:
                await cursor.execute(_NAMED_SQL, (collection, name))
            return tuple(parse(row) for row in await cursor.fetchall())

    task = asyncio.create_task(read_rows())
    try:
        done, _ = await asyncio.wait((task,), timeout=timeout)
        if not done:
            raise TurnFailure(State.RETRIEVAL_TIMEOUT, "record")
        return task.result()
    except (Error, OSError, ValueError):
        raise TurnFailure(State.RECORD_UNAVAILABLE) from None
    finally:
        if not task.done():
            task.cancel()
        # Close the socket before waiting for the driver's cancellation handling.
        try:
            if connection is not None:
                await connection.close()
        finally:
            await asyncio.gather(task, return_exceptions=True)


async def read_generation(
    record: RecordCoordinates, *, name: str | None = None, connect: Connect = AsyncConnection.connect,
    timeout: float = RECORD_TIMEOUT_SECONDS,
) -> PinnedGeneration:
    """Select the turn's collection from live rows or a readable named row under one deadline."""

    rows = await _read_rows(record, TURN_COLLECTION, name, connect, timeout, _generation_row)
    selected = select_serving(rows, TURN_COLLECTION)
    if selected is None:
        raise TurnFailure(State.NO_LIVE_GENERATION if name is None else State.GENERATION_NOT_READABLE)
    if isinstance(selected, AmbiguousGeneration):
        raise TurnFailure(State.AMBIGUOUS_GENERATION)
    row = next(row for row in rows if (row.gen_id, row.collection) == (selected.gen_id, selected.collection))
    return PinnedGeneration(
        row.gen_id, row.collection, row.embedding_space, row.lockfiles, row.pipeline,
        store_names(selected), named=name is not None,
    )


@dataclass(frozen=True, slots=True)
class MattersGeneration:
    """The live upload generation and its two store addresses."""

    gen_id: str
    embedding_space: str
    stores: StoreNames


def matters_generation_name(space_id: str) -> str:
    """Name the matters generation for this release's layout and embedding space."""
    return f"{MATTERS_COLLECTION}__m{MATTERS_LAYOUT}__{space_id}"


def _matters_row(row: tuple[object, ...]) -> MattersGeneration:
    gen_id, collection, space, lockfiles, pipeline = row
    if not (
        isinstance(gen_id, str) and gen_id
        and collection == MATTERS_COLLECTION
        and isinstance(space, str) and space
        and isinstance(lockfiles, (list, tuple)) and not lockfiles
        and pipeline is None
    ):
        raise ValueError("Invalid matters generation row.")
    return MattersGeneration(gen_id, space, store_names(ServingGeneration(gen_id, collection)))


async def read_matters_generation(
    record: RecordCoordinates, *, connect: Connect = AsyncConnection.connect,
    timeout: float = RECORD_TIMEOUT_SECONDS,
) -> MattersGeneration:
    """Pin the sole live matters generation readable by this release."""
    rows = await _read_rows(record, MATTERS_COLLECTION, None, connect, timeout, _matters_row)
    if len(rows) > 1:
        raise TurnFailure(State.AMBIGUOUS_GENERATION)
    if not rows or rows[0].gen_id != matters_generation_name(rows[0].embedding_space):
        raise TurnFailure(State.NO_LIVE_GENERATION)
    return rows[0]
