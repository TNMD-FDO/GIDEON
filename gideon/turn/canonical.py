"""Read and verify the final set's chunk spans from the canonical document store."""

import asyncio
from collections.abc import Iterable, Mapping, Sequence
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from typing import Final, Protocol

import anyio
from psycopg import AsyncConnection, AsyncCursor, DataError, Error

from gideon.api.settings import RecordCoordinates
from gideon.host.cas import get
from gideon.host.report import Problem
from gideon.host.sysio import PathLike, ReadBytesHost, RealHost
from gideon.turn.citation import CanonicalSpan
from gideon.turn.generation import Connect
from gideon.turn.states import State, TurnFailure

# exempt: a starting bound, corrected by the canonical timing.
CANONICAL_TIMEOUT_SECONDS: Final = 2.0
_CHUNKS_SQL: Final = (
    "SELECT c.chunk_id, c.doc_id, c.char_start, c.char_end, c.content_hash, d.canonical_text_sha256 "
    "FROM public.chunks AS c JOIN public.documents AS d ON d.doc_id = c.doc_id "
    "WHERE c.chunk_id = ANY(%s)"
)


class _ReadObject(Protocol):
    def __call__(self, host: ReadBytesHost, name: str, *, root: PathLike) -> bytes | Problem: ...


type _Chunk = tuple[str, int, int, str, str]


def _chunks(rows: Sequence[tuple[object, ...]], requested: Mapping[str, str]) -> dict[str, _Chunk]:
    chunks: dict[str, _Chunk] = {}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 6:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        chunk_id, doc_id, start, end, content_hash, canonical_hash = row
        if not (
            isinstance(chunk_id, str) and chunk_id not in chunks
            and isinstance(doc_id, str) and requested.get(chunk_id) == doc_id
            and type(start) is int and type(end) is int and 0 <= start < end
            and isinstance(content_hash, str) and isinstance(canonical_hash, str)
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        chunks[chunk_id] = (doc_id, start, end, content_hash, canonical_hash)
    if chunks.keys() != requested.keys():
        raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
    return chunks


async def _fetch_rows(cursor: AsyncCursor[tuple[object, ...]]) -> list[tuple[object, ...]]:
    try:
        return await cursor.fetchall()
    except DataError:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical") from None


async def _read_spans(
    chunks: Mapping[str, _Chunk], cas_root: Path, read_object: _ReadObject,
) -> Mapping[str, CanonicalSpan]:
    host = RealHost()
    documents: dict[str, tuple[str, str]] = {}
    spans: dict[str, CanonicalSpan] = {}
    for chunk_id, (doc_id, start, end, content_hash, canonical_hash) in chunks.items():
        if doc_id not in documents:
            data = await asyncio.to_thread(read_object, host, canonical_hash, root=cas_root)
            if isinstance(data, Problem):
                raise TurnFailure(State.RECORD_UNAVAILABLE, "canonical")
            try:
                document = data.decode("utf-8")
            except UnicodeDecodeError:
                raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical") from None
            documents[doc_id] = (canonical_hash, document)
        stored_hash, document = documents[doc_id]
        if canonical_hash != stored_hash or end > len(document):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        text = document[start:end]
        if sha256(text.encode("utf-8")).hexdigest() != content_hash:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        spans[chunk_id] = CanonicalSpan(chunk_id, doc_id, start, end, text)
    return MappingProxyType(spans)


async def read_canonical(
    record: RecordCoordinates, hits: Iterable[tuple[str, str]], cas_root: Path,
    *, connect: Connect = AsyncConnection.connect, read_object: _ReadObject = get,
    timeout: float = CANONICAL_TIMEOUT_SECONDS,
) -> Mapping[str, CanonicalSpan]:
    """Read verified spans by chunk id under one deadline for the record and store."""

    requested = dict(hits)
    connection: AsyncConnection[tuple[object, ...]] | None = None

    async def read_record_and_store() -> Mapping[str, CanonicalSpan]:
        nonlocal connection
        password = record.password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise TurnFailure(State.RECORD_UNAVAILABLE, "canonical")
        connection = await connect(
            host=record.host, port=record.port, dbname=record.database_name,
            user=record.role, password=password, autocommit=True,
        )
        async with connection.cursor() as cursor:
            await cursor.execute(_CHUNKS_SQL, (list(requested),))
            chunks = _chunks(await _fetch_rows(cursor), requested)
        return await _read_spans(chunks, cas_root, read_object)

    task = asyncio.create_task(read_record_and_store())
    try:
        done, _ = await asyncio.wait((task,), timeout=timeout)
        if not done:
            raise TurnFailure(State.RETRIEVAL_TIMEOUT, "canonical")
        return task.result()
    except (Error, OSError, ValueError):
        raise TurnFailure(State.RECORD_UNAVAILABLE, "canonical") from None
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
