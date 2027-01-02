"""Read canonical spans with reporter pages or agreed matter names and source facts."""

import asyncio
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence, Set
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from typing import Final, Protocol, cast, get_args

import anyio
from psycopg import AsyncConnection, AsyncCursor, DataError, Error

from gideon.api.settings import RecordCoordinates
from gideon.host.cas import get
from gideon.host.report import Problem
from gideon.host.sysio import PathLike, ReadBytesHost, RealHost
from gideon.turn import asserted
from gideon.turn.citation import CanonicalSpan, PageFacts, PageRow
from gideon.turn.generation import Connect
from gideon.turn.matterfacts import (
    FILE_TYPES,
    Anchor,
    MatterFacts,
    file_metadata,
    passage_facts,
)
from gideon.turn.states import StageWord, State, TurnFailure

# exempt: a starting bound, corrected by the canonical timing.
CANONICAL_TIMEOUT_SECONDS: Final = 2.0
_CHUNKS_SQL: Final = (
    "SELECT c.chunk_id, c.doc_id, c.char_start, c.char_end, c.content_hash, d.canonical_text_sha256, c.pipeline "
    "FROM public.chunks AS c JOIN public.documents AS d ON d.doc_id = c.doc_id "
    "WHERE c.chunk_id = ANY(%s)"
)
_NAMES_SQL: Final = "SELECT doc_id, name FROM public.matter_document_names(%s, %s)"
_FILE_TYPES_SQL: Final = "SELECT doc_id, file_type FROM public.documents WHERE profile = 'matter' AND doc_id = ANY(%s)"
_PROPERTIES_SQL: Final = "SELECT doc_id, created, author FROM public.matter_document_properties(%s, %s)"
# Anchors of one kind never overlap. Only the last start before the chunk can
# still cover its opening. A sheet name can precede the first row entirely.
_MATTER_ANCHORS_SQL: Final = """
SELECT c.chunk_id, a.kind, a.char_start, a.char_end,
    CASE a.kind
        WHEN 'sheet_row' THEN jsonb_build_object(
            'hidden', COALESCE(a.attrs -> 'hidden', 'false'::jsonb),
            'state', COALESCE(a.attrs -> 'state', '"visible"'::jsonb),
            'cells', CASE WHEN jsonb_typeof(a.attrs -> 'cells') = 'array' THEN (
                SELECT jsonb_agg(jsonb_build_object(
                    'start', cell -> 'start', 'end', cell -> 'end',
                    'hidden', COALESCE(cell -> 'hidden', 'false'::jsonb)
                ))
                FROM jsonb_array_elements(a.attrs -> 'cells') AS cells(cell)
            ) END
        )
        WHEN 'paragraph' THEN jsonb_build_object('hidden', COALESCE(a.attrs -> 'hidden', '[]'::jsonb))
        WHEN 'pdf_page' THEN jsonb_build_object('class', a.attrs -> 'class')
    END
FROM public.chunks AS c
CROSS JOIN (VALUES ('sheet_row'), ('paragraph'), ('pdf_page')) AS k(kind)
JOIN public.anchors AS a ON a.doc_id = c.doc_id AND a.pipeline = c.pipeline AND a.kind = k.kind
    AND a.char_start >= COALESCE((
        SELECT prior.char_start FROM public.anchors AS prior
        WHERE prior.doc_id = c.doc_id AND prior.pipeline = c.pipeline AND prior.kind = k.kind
            AND prior.char_start <= c.char_start
        ORDER BY prior.char_start DESC LIMIT 1
    ), c.char_start)
    AND a.char_start < c.char_end AND a.char_end > c.char_start
WHERE c.chunk_id = ANY(%s)
"""
# Recheck the grants before reading any pins from the stored documents.
_ASSERTED_SQL: Final = (
    "SELECT chunk_id, state, ordinal, char_start, char_end, cite_form, reporter_cite "
    "FROM public.matter_asserted_citations(%s, %s) ORDER BY chunk_id, ordinal"
)
_REPORTER_PAGES_JOIN: Final = (
    "JOIN public.anchors AS a ON a.doc_id = c.doc_id AND a.pipeline = c.pipeline AND a.kind = 'reporter_page' "
)
_PAGE_ROWS_SQL: Final = (
    "SELECT c.chunk_id, a.label, a.char_start, a.char_end, a.attrs ->> 'scheme' "
    "FROM public.chunks AS c " + _REPORTER_PAGES_JOIN
    + "AND a.char_start < c.char_end AND c.char_start < a.char_end "
    "WHERE c.chunk_id = ANY(%s) ORDER BY c.chunk_id, a.char_start"
)
_DOCUMENT_PAGES_SQL: Final = (
    "SELECT c.doc_id, c.pipeline, count(DISTINCT a.attrs ->> 'scheme'), "
    "min(CASE WHEN a.label ~ '^[0-9]{1,6}$' THEN a.label::integer END) "
    "FROM (SELECT DISTINCT doc_id, pipeline FROM public.chunks WHERE chunk_id = ANY(%s)) AS c "
    + _REPORTER_PAGES_JOIN + "GROUP BY c.doc_id, c.pipeline"
)


class _ReadObject(Protocol):
    def __call__(self, host: ReadBytesHost, name: str, *, root: PathLike) -> bytes | Problem: ...


@dataclass(frozen=True, slots=True)
class CanonicalEvidence:
    """Verified spans and source facts by chunk id, and agreed names by document id."""

    spans: Mapping[str, CanonicalSpan]
    page_facts: Mapping[str, PageFacts]
    names: Mapping[str, str] = field(repr=False)
    matter_facts: Mapping[str, MatterFacts] = field(repr=False)
    asserted: Mapping[str, asserted.AssertedPassage] = field(default_factory=lambda: MappingProxyType({}), repr=False)


@dataclass(frozen=True, slots=True, repr=False)
class _Assertion:
    ordinal: int
    start: int
    end: int
    form: asserted.CiteForm
    coordinate: str | None


@dataclass(frozen=True, slots=True, repr=False)
class _Chunk:
    doc_id: str
    char_start: int
    char_end: int
    content_hash: str
    canonical_hash: str
    pipeline: str


def _chunks(rows: Sequence[tuple[object, ...]], requested: Mapping[str, str]) -> dict[str, _Chunk]:
    chunks: dict[str, _Chunk] = {}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 7:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        chunk_id, doc_id, start, end, content_hash, canonical_hash, pipeline = row
        if not (
            isinstance(chunk_id, str) and chunk_id not in chunks
            and isinstance(doc_id, str) and requested.get(chunk_id) == doc_id
            and type(start) is int and type(end) is int and 0 <= start < end
            and isinstance(content_hash, str) and isinstance(canonical_hash, str)
            and isinstance(pipeline, str) and pipeline
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        chunks[chunk_id] = _Chunk(doc_id, start, end, content_hash, canonical_hash, pipeline)
    if chunks.keys() != requested.keys():
        raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
    return chunks


def _bound_names(
    rows: Sequence[tuple[object, ...]], requested: Set[str], word: StageWord,
) -> tuple[frozenset[str], dict[str, str]]:
    bound: set[str] = set()
    names: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 2:
            raise TurnFailure(State.RECORD_REPLY_INVALID, word)
        doc_id, name = row
        # The record's check holds the name's form; the reply is held to its shape alone.
        if not (
            isinstance(doc_id, str) and doc_id in requested and doc_id not in bound
            and (name is None or (isinstance(name, str) and name))
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, word)
        bound.add(doc_id)
        if name is not None:
            names[doc_id] = name
    return frozenset(bound), names


def _names(rows: Sequence[tuple[object, ...]], requested: set[str]) -> dict[str, str]:
    bound, names = _bound_names(rows, requested, "canonical")
    # A document no granted base still binds is mid-removal, so its text is never shown.
    if bound != requested:
        raise TurnFailure(State.RECORD_UNAVAILABLE, "canonical")
    return names


def _file_types(rows: Sequence[tuple[object, ...]], requested: set[str]) -> dict[str, str | None]:
    types: dict[str, str | None] = {}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 2:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        doc_id, file_type = row
        if not (
            isinstance(doc_id, str) and doc_id in requested and doc_id not in types
            and (file_type is None or isinstance(file_type, str) and file_type in FILE_TYPES)
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        types[doc_id] = file_type
    if types.keys() != requested:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
    return types


type _FileProperties = tuple[str | None, str | None]


def _properties(rows: Sequence[tuple[object, ...]], requested: set[str]) -> dict[str, _FileProperties]:
    properties: dict[str, _FileProperties] = {}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 3:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        doc_id, created, author = row
        if not (
            isinstance(doc_id, str) and doc_id in requested and doc_id not in properties
            and (created is not None or author is not None)
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        try:
            properties[doc_id] = file_metadata(created, author)
        except ValueError:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical") from None
    return properties


def _matter_facts(
    rows: Sequence[tuple[object, ...]], chunks: Mapping[str, _Chunk], types: Mapping[str, str | None],
    properties: Mapping[str, _FileProperties],
) -> dict[str, MatterFacts]:
    anchors: dict[str, list[Anchor]] = defaultdict(list)
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 5:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        chunk_id, kind, start, end, attrs = row
        if not (
            isinstance(chunk_id, str) and chunk_id in chunks and isinstance(kind, str)
            and type(start) is int and type(end) is int
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        anchors[chunk_id].append((kind, start, end, attrs))
    try:
        facts = {}
        for key, chunk in chunks.items():
            created, author = properties.get(chunk.doc_id, (None, None))
            facts[key] = passage_facts(
                types[chunk.doc_id], chunk.char_start, chunk.char_end, anchors[key],
                file_created=created, file_author=author,
            )
        return facts
    except ValueError:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical") from None


def _valid_coordinate(value: str) -> bool:
    return bool(value) and not any(ord(c) < 32 or 127 <= ord(c) <= 159 or c in "\u2028\u2029" for c in value)


def _assertions(
    rows: Sequence[tuple[object, ...]], chunks: Mapping[str, _Chunk],
) -> tuple[dict[str, asserted.State], dict[str, set[int]], dict[str, dict[int, _Assertion]]]:
    states: dict[str, asserted.State] = {}
    ordinals: dict[str, set[int]] = {}
    by_document: dict[str, dict[int, _Assertion]] = defaultdict(dict)
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 7:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        chunk_id, state, ordinal, start, end, form, coordinate = row
        if not (
            isinstance(chunk_id, str) and (chunk := chunks.get(chunk_id)) is not None
            and isinstance(state, str) and state in get_args(asserted.State)
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        if states.setdefault(chunk.doc_id, cast(asserted.State, state)) != state:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        if all(value is None for value in row[2:]):
            if chunk_id in ordinals:
                raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
            ordinals[chunk_id] = set()
            continue
        if not (
            state == "read" and type(ordinal) is int and ordinal >= 0
            and type(start) is int and type(end) is int and 0 <= start < end
            and start < chunk.char_end and chunk.char_start < end
            and isinstance(form, str) and form in get_args(asserted.CiteForm)
            and (coordinate is None or isinstance(coordinate, str) and _valid_coordinate(coordinate))
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        # A straddling citation has one stored span and one pin across all its chunks.
        citation = _Assertion(ordinal, start, end, cast(asserted.CiteForm, form), coordinate)
        if by_document[chunk.doc_id].setdefault(ordinal, citation) != citation:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        if chunk_id in ordinals and (not ordinals[chunk_id] or ordinal in ordinals[chunk_id]):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        ordinals.setdefault(chunk_id, set()).add(ordinal)
    if ordinals.keys() != chunks.keys():
        raise TurnFailure(State.RECORD_UNAVAILABLE, "canonical")
    return states, ordinals, by_document


def _page_rows(rows: Sequence[tuple[object, ...]], chunks: Mapping[str, _Chunk]) -> dict[str, list[PageRow]]:
    pages: dict[str, list[PageRow]] = defaultdict(list)
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 5:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        chunk_id, label, start, end, scheme = row
        if not (
            isinstance(chunk_id, str) and (chunk := chunks.get(chunk_id)) is not None
            and isinstance(label, str) and label and isinstance(scheme, str)
            and type(start) is int and type(end) is int and 0 <= start < end
            and start < chunk.char_end and chunk.char_start < end
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        pages[chunk_id].append(PageRow(label, start, end))
    return pages


def _document_pages(
    rows: Sequence[tuple[object, ...]], requested: set[tuple[str, str]],
) -> dict[tuple[str, str], tuple[int, int | None]]:
    documents: dict[tuple[str, str], tuple[int, int | None]] = {}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 4:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        doc_id, pipeline, scheme_count, lowest = row
        if not (
            isinstance(doc_id, str) and isinstance(pipeline, str)
            and (key := (doc_id, pipeline)) in requested and key not in documents
            and type(scheme_count) is int and scheme_count > 0
            and (lowest is None or type(lowest) is int and lowest >= 0)
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
        documents[key] = (scheme_count, lowest)
    return documents


async def _fetch_rows(
    cursor: AsyncCursor[tuple[object, ...]], word: StageWord = "canonical",
) -> list[tuple[object, ...]]:
    try:
        return await cursor.fetchall()
    except DataError:
        raise TurnFailure(State.RECORD_REPLY_INVALID, word) from None


async def _read_spans(
    chunks: Mapping[str, _Chunk], cas_root: Path, read_object: _ReadObject,
    rows: Mapping[str, Mapping[int, _Assertion]] | None = None,
) -> tuple[Mapping[str, CanonicalSpan], dict[tuple[str, int], asserted.AssertedRow]]:
    host = RealHost()
    by_document: dict[str, list[str]] = defaultdict(list)
    for chunk_id, chunk in chunks.items():
        by_document[chunk.doc_id].append(chunk_id)
    read: dict[str, CanonicalSpan] = {}
    citations: dict[tuple[str, int], asserted.AssertedRow] = {}
    # One document's text is held at a time, so a turn's memory follows its largest document.
    for doc_id, chunk_ids in by_document.items():
        stored_hash = chunks[chunk_ids[0]].canonical_hash
        data = await asyncio.to_thread(read_object, host, stored_hash, root=cas_root)
        if isinstance(data, Problem):
            raise TurnFailure(State.RECORD_UNAVAILABLE, "canonical")
        try:
            document = data.decode("utf-8")
        except UnicodeDecodeError:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical") from None
        del data
        for chunk_id in chunk_ids:
            chunk = chunks[chunk_id]
            start, end = chunk.char_start, chunk.char_end
            if chunk.canonical_hash != stored_hash or end > len(document):
                raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
            text = document[start:end]
            if sha256(text.encode("utf-8")).hexdigest() != chunk.content_hash:
                raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
            read[chunk_id] = CanonicalSpan(chunk_id, doc_id, start, end, text)
        if rows is not None:
            for row in rows.get(doc_id, {}).values():
                if row.end > len(document):
                    raise TurnFailure(State.RECORD_REPLY_INVALID, "canonical")
                limit = row.end + asserted.PIN_WINDOW
                pin = asserted.read_pin(
                    row.form, document[row.start:row.end], document[row.end:limit], document_end=limit >= len(document),
                )
                citations[doc_id, row.ordinal] = asserted.AssertedRow(row.ordinal, row.form, row.coordinate, pin)
        del document
    return MappingProxyType({chunk_id: read[chunk_id] for chunk_id in chunks}), citations


async def read_canonical(
    record: RecordCoordinates, hits: Iterable[tuple[str, str]], cas_root: Path,
    *, kb_ids: tuple[str, ...] | None = None,
    connect: Connect = AsyncConnection.connect, read_object: _ReadObject = get,
    timeout: float = CANONICAL_TIMEOUT_SECONDS,
) -> CanonicalEvidence:
    """Read spans under one deadline, selecting the matter form when grants are supplied."""

    requested = dict(hits)
    connection: AsyncConnection[tuple[object, ...]] | None = None

    async def read_record_and_store() -> CanonicalEvidence:
        nonlocal connection
        password = record.password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise TurnFailure(State.RECORD_UNAVAILABLE, "canonical")
        connection = await connect(
            host=record.host, port=record.port, dbname=record.database_name,
            user=record.role, password=password, autocommit=True,
        )
        params = (list(requested),)
        names: dict[str, str] = {}
        matter_facts: dict[str, MatterFacts] = {}
        states: dict[str, asserted.State] = {}
        ordinals: dict[str, set[int]] = {}
        rows = None
        async with connection.cursor() as cursor:
            await cursor.execute(_CHUNKS_SQL, params)
            chunks = _chunks(await _fetch_rows(cursor), requested)
            if kb_ids is not None:
                doc_ids = set(requested.values())
                ordered = sorted(doc_ids)
                grants = (list(kb_ids), ordered)
                await cursor.execute(_NAMES_SQL, grants)
                names = _names(await _fetch_rows(cursor), doc_ids)
                await cursor.execute(_FILE_TYPES_SQL, (ordered,))
                types = _file_types(await _fetch_rows(cursor), doc_ids)
                await cursor.execute(_PROPERTIES_SQL, grants)
                properties = _properties(await _fetch_rows(cursor), doc_ids)
                await cursor.execute(_MATTER_ANCHORS_SQL, params)
                matter_facts = _matter_facts(await _fetch_rows(cursor), chunks, types, properties)
                await cursor.execute(_ASSERTED_SQL, (list(kb_ids), list(requested)))
                states, ordinals, rows = _assertions(await _fetch_rows(cursor), chunks)
                page_facts = dict.fromkeys(chunks, PageFacts((), 0, None))
            else:
                await cursor.execute(_PAGE_ROWS_SQL, params)
                pages = _page_rows(await _fetch_rows(cursor), chunks)
                await cursor.execute(_DOCUMENT_PAGES_SQL, params)
                documents = _document_pages(
                    await _fetch_rows(cursor), {(chunk.doc_id, chunk.pipeline) for chunk in chunks.values()},
                )
                page_facts = {}
                for chunk_id, chunk in chunks.items():
                    document = documents.get((chunk.doc_id, chunk.pipeline))
                    page_facts[chunk_id] = (
                        PageFacts((), 0, None) if document is None
                        else PageFacts(tuple(pages.get(chunk_id, ())), *document)
                    )
        spans, citations = await _read_spans(chunks, cas_root, read_object, rows)
        passages = {
            key: asserted.AssertedPassage(
                states[chunks[key].doc_id], tuple(citations[chunks[key].doc_id, ordinal] for ordinal in sorted(numbers)),
            )
            for key, numbers in ordinals.items()
        }
        return CanonicalEvidence(
            spans, MappingProxyType(page_facts), MappingProxyType(names), MappingProxyType(matter_facts),
            MappingProxyType(passages),
        )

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


async def read_bound_documents(
    record: RecordCoordinates, doc_ids: Iterable[str], *, kb_ids: tuple[str, ...], word: StageWord,
    connect: Connect = AsyncConnection.connect, timeout: float = CANONICAL_TIMEOUT_SECONDS,
) -> frozenset[str]:
    """Return the requested documents still bound by at least one granted base."""
    requested = set(doc_ids)
    connection: AsyncConnection[tuple[object, ...]] | None = None

    async def read() -> frozenset[str]:
        nonlocal connection
        password = record.password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise TurnFailure(State.RECORD_UNAVAILABLE, word)
        connection = await connect(
            host=record.host, port=record.port, dbname=record.database_name,
            user=record.role, password=password, autocommit=True,
        )
        async with connection.cursor() as cursor:
            await cursor.execute(_NAMES_SQL, (list(kb_ids), sorted(requested)))
            rows = await _fetch_rows(cursor, word)
        # A missing document is the answer, never a refusal: no granted base still binds it.
        return _bound_names(rows, requested, word)[0]

    task = asyncio.create_task(read())
    try:
        done, _ = await asyncio.wait((task,), timeout=timeout)
        if not done:
            raise TurnFailure(State.RETRIEVAL_TIMEOUT, word)
        return task.result()
    except (Error, OSError, ValueError):
        raise TurnFailure(State.RECORD_UNAVAILABLE, word) from None
    finally:
        if not task.done():
            task.cancel()
        with anyio.CancelScope(shield=True):
            try:
                if connection is not None:
                    await connection.close()
            finally:
                await asyncio.gather(task, return_exceptions=True)
