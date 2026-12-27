"""Write and remove a tenant's matter binding in both derived stores."""

import hashlib
import logging
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Final, Literal, Protocol, cast

import psycopg

import gideon.host.index.header as header
import gideon.host.index.matterslayout as matterslayout
from gideon.host.sysio import BytesHost, RealHost
from gideon.worker import chunker, dense, documents, lexical, settings

BIND_TASK: Final = "gideon.worker.tasks.bind"
UNBIND_TASK: Final = "gideon.worker.tasks.unbind"
FILL_TASK: Final = "gideon.worker.tasks.fill"
BINDING_QUEUE: Final = "binding"
BINDING_PRIORITY: Final = 1  # exempt: bindings precede corpus jobs alongside uploads.
FILL_PRIORITY: Final = 0  # exempt: fills share the priority of corpus jobs.
BINDING_STATES: Final = ("pending", "indexed", "removing")
BINDING_FAILURE_REASONS: Final = frozenset({
    "invalid", "not-live", "space-mismatch", "missing-text", "text-mismatch",
    "chunk-too-long", "embed", "store", "database", "count-mismatch", "local",
})
TENANT_PATTERN: Final = r"(session:)?[A-Za-z0-9_-]{1,128}"
HASH_PATTERN: Final = re.compile(r"[0-9a-f]{64}")

STATE_SQL: Final = "SELECT state FROM kb_documents WHERE kb_id = %s AND doc_id = %s"
DOCUMENT_SQL: Final = "SELECT status, canonical_text_sha256 FROM documents WHERE doc_id = %s AND profile = 'matter'"
CHUNKS_SQL: Final = (
    "SELECT chunk_id, doc_id, pipeline, ordinal, section_id, section_type, char_start, char_end, "
    "content_hash, token_count FROM chunks WHERE doc_id = %s ORDER BY ordinal"
)
GENERATIONS_SQL: Final = "SELECT gen_id, embedding_space, state FROM index_generations WHERE collection = %s"
LIVE_SQL: Final = "SELECT gen_id, embedding_space FROM index_generations WHERE collection = %s AND state = 'live'"
MARK_SQL: Final = (
    "UPDATE kb_documents SET state = 'indexed', indexed_at = now() "
    "WHERE kb_id = %s AND doc_id = %s AND state = 'pending' RETURNING state"
)
SURVIVORS_SQL: Final = (
    "SELECT kb_id FROM kb_documents WHERE doc_id = %s AND kb_id <> %s AND state = 'indexed' "
    'ORDER BY kb_id COLLATE "C" FOR SHARE'
)
# Both settlement statements reach a row by the ledger's key, then hold it to the departing point.
SETTLE_REHOME_SQL: Final = (
    "UPDATE chunk_embeddings AS e SET point_id = points.survivor_id, embedded_at = now() "
    "FROM index_generations AS home, unnest(%s::text[], %s::uuid[], %s::uuid[]) AS points(content_hash, old_id, survivor_id) "
    "WHERE e.content_hash = points.content_hash AND e.header_hash = %s AND e.embedding_space = %s "
    "AND e.point_id = points.old_id AND e.gen_id = home.gen_id AND home.collection = %s "
    "AND home.embedding_space = e.embedding_space"
)
SETTLE_DELETE_SQL: Final = (
    "DELETE FROM chunk_embeddings AS e USING index_generations AS home, "
    "unnest(%s::text[], %s::uuid[]) AS points(content_hash, old_id) "
    "WHERE e.content_hash = points.content_hash AND e.header_hash = %s AND e.embedding_space = %s "
    "AND e.point_id = points.old_id AND e.gen_id = home.gen_id AND home.collection = %s "
    "AND home.embedding_space = e.embedding_space"
)
# exempt: a request bound well under the vector store's body limit at the release's widths.
UPSERT_POINTS: Final = 256
DELETE_BINDING_SQL: Final = "DELETE FROM kb_documents WHERE kb_id = %s AND doc_id = %s AND state = 'removing' RETURNING state"

logger = logging.getLogger(__name__)


class BindingFailure(Exception):
    """A content-free binding refusal from the closed reason vocabulary."""

    def __init__(self, reason: str, error: str | None = None) -> None:
        if reason not in BINDING_FAILURE_REASONS:
            raise ValueError("unknown binding failure reason")
        self.reason, self.error = reason, error
        super().__init__(reason)


def store_failure(exc: dense.DenseFailure | lexical.LexicalFailure) -> BindingFailure:
    """Translate a derived-store client's refusal into the binding vocabulary."""

    reason = {"generation-mismatch": "not-live", "busy": "local"}.get(exc.reason, exc.reason)
    return BindingFailure(reason if reason in BINDING_FAILURE_REASONS else "store", exc.error)


def validate_arguments(kb_id: str, doc_id: str) -> None:
    """Refuse off-grammar tenant and document identities before reading them."""

    if (not isinstance(kb_id, str) or re.fullmatch(TENANT_PATTERN, kb_id) is None
            or not isinstance(doc_id, str) or HASH_PATTERN.fullmatch(doc_id) is None):
        raise BindingFailure("invalid")


def point_key(chunk_id: str, kb_id: str) -> str:
    """Name one chunk's serving copy under the tenant."""

    return hashlib.sha256(f"{chunk_id}\n{kb_id}".encode()).hexdigest()


def point_id(chunk_id: str, kb_id: str) -> str:
    """Name the corresponding vector point by its canonical UUID."""

    return str(uuid.UUID(hex=point_key(chunk_id, kb_id)[:32]))


def payload_for(chunk: chunker.NewChunk, kb_id: str) -> dict[str, str | bool]:
    """Project the record-derived matter payload."""

    payload: dict[str, str | bool] = {
        "kb_id": kb_id, "chunk_id": chunk.chunk_id, "doc_id": chunk.doc_id,
        "profile": "matter", "section_type": chunk.section_type,
        "dupe_cluster": chunk.content_hash, "boilerplate": False,
    }
    return payload


def lexical_document(chunk: chunker.NewChunk, kb_id: str, text_slice: str) -> dict[str, object]:
    """Project a matter chunk into the lexical mapping."""

    fields: dict[str, object] = {
        **payload_for(chunk, kb_id), "text": text_slice, "content_hash": chunk.content_hash,
        "ordinal": chunk.ordinal, "char_start": chunk.char_start, "char_end": chunk.char_end,
        "token_count": chunk.token_count,
    }
    return fields


@dataclass(frozen=True, slots=True)
class Document:
    """The matter document's status and canonical object, if ready."""

    status: str
    canonical_text_sha256: str | None


@dataclass(frozen=True, slots=True)
class Generation:
    """A recorded matters generation, its embedding space and state."""

    gen_id: str
    embedding_space: str
    state: str


@dataclass(frozen=True, slots=True)
class BindingCounts:
    """Counts from one binding write and its store read-back."""

    chunks: int
    present: int
    copied: int
    embedded: int
    texts: int
    dense: int
    lexical: int


class BindingRecord(Protocol):
    """Read the binding and document record, and commit its guarded transitions."""

    def state(self, kb_id: str, doc_id: str) -> str | None: ...
    def document(self, doc_id: str) -> Document | None: ...
    def chunks(self, doc_id: str) -> tuple[chunker.NewChunk, ...]: ...
    def generations(self) -> tuple[Generation, ...]: ...
    def ledger_rows(self, space: str, pairs: Sequence[dense.EmbeddingKey]) -> tuple[dense.LedgerRow, ...]: ...
    def write_ledger(self, inserts: Sequence[dense.LedgerRow], rehomes: Sequence[dense.LedgerRow]) -> None: ...
    def mark_indexed(self, kb_id: str, doc_id: str) -> bool: ...
    def settle(self, space: str, kb_id: str, doc_id: str, chunks: Sequence[chunker.NewChunk]) -> None: ...
    def delete_binding(self, kb_id: str, doc_id: str) -> bool: ...
    def close(self) -> None: ...


class VectorStore(Protocol):
    """Write and count binding points."""

    def present(self, name: str, ids: Sequence[str]) -> dict[str, lexical.TextKeys | None]: ...
    def retrieve(self, name: str, ids: Sequence[str]) -> dict[str, tuple[float, ...]]: ...
    def upsert(self, name: str, points: Sequence[dense.Point]) -> None: ...
    def delete_matching(self, name: str, terms: Mapping[str, str], *, absent: bool = False) -> None: ...
    def count(self, name: str, terms: Mapping[str, str], *, absent: bool = False) -> int: ...
    def close(self) -> None: ...


class LexicalStore(Protocol):
    """Write and count binding documents."""

    def bulk_index(self, name: str, documents: Sequence[tuple[str, Mapping[str, object]]]) -> int: ...
    def delete_matching(self, name: str, terms: Mapping[str, str], *, absent: bool = False) -> None: ...
    def count(self, name: str, terms: Mapping[str, str], *, absent: bool = False) -> int: ...
    def close(self) -> None: ...


def _validate_chunks(doc_id: str, chunks: Sequence[chunker.NewChunk]) -> None:
    if len({chunk.pipeline for chunk in chunks}) > 1 or any(chunk.doc_id != doc_id for chunk in chunks):
        raise BindingFailure("invalid")


class PsycopgBindingRecord(documents.PsycopgDocumentRecord):
    """Use the document writer's record connection for binding transactions."""

    def _run(
        self, statements: tuple[tuple[str, tuple[object, ...]], ...], *, read: bool = False,
    ) -> list[tuple[Any, ...]]:
        try:
            return super()._run(statements, read=read)
        except documents.DocumentFailure as exc:
            raise BindingFailure(exc.reason, exc.error) from None

    def state(self, kb_id: str, doc_id: str) -> str | None:
        rows = self._run(((STATE_SQL, (kb_id, doc_id)),), read=True)
        if not rows:
            return None
        if len(rows) != 1 or len(rows[0]) != 1 or rows[0][0] not in BINDING_STATES:
            raise BindingFailure("database")
        return rows[0][0]

    def document(self, doc_id: str) -> Document | None:
        rows = self._run(((DOCUMENT_SQL, (doc_id,)),), read=True)
        if not rows:
            return None
        if len(rows) != 1 or len(rows[0]) != 2:
            raise BindingFailure("database")
        return Document(*rows[0])

    def chunks(self, doc_id: str) -> tuple[chunker.NewChunk, ...]:
        rows = self._run(((CHUNKS_SQL, (doc_id,)),), read=True)
        chunks = tuple(chunker.NewChunk(*row) for row in rows)
        _validate_chunks(doc_id, chunks)
        return chunks

    def generations(self) -> tuple[Generation, ...]:
        rows = self._run(((GENERATIONS_SQL, (matterslayout.COLLECTION_NAME,)),), read=True)
        if any(len(row) != 3 or not all(isinstance(value, str) for value in row) for row in rows):
            raise BindingFailure("database")
        return tuple(Generation(*row) for row in rows)

    def ledger_rows(self, space: str, pairs: Sequence[dense.EmbeddingKey]) -> tuple[dense.LedgerRow, ...]:
        content_hashes = [content_hash for content_hash, _ in pairs]
        header_hashes = [header_hash for _, header_hash in pairs]
        rows = self._run(((dense.LEDGER_ROWS_SQL, (space, matterslayout.COLLECTION_NAME, content_hashes, header_hashes)),), read=True)
        return tuple(dense.LedgerRow(row[0], row[1], row[2], str(row[3])) for row in rows)

    def write_ledger(self, inserts: Sequence[dense.LedgerRow], rehomes: Sequence[dense.LedgerRow]) -> None:
        self._run((
            *((dense.LEDGER_INSERT_SQL, (row.content_hash, row.header_hash, row.point_id, row.gen_id)) for row in inserts),
            *((dense.LEDGER_MATTERS_REHOME_SQL, (row.gen_id, row.point_id, row.content_hash, row.header_hash, row.gen_id)) for row in rehomes),
        ))

    def mark_indexed(self, kb_id: str, doc_id: str) -> bool:
        rows = self._run(((MARK_SQL, (kb_id, doc_id)),), read=True)
        if rows and rows != [("indexed",)]:
            raise BindingFailure("database")
        return bool(rows)

    def survivors(self, cursor: Any, kb_id: str, doc_id: str) -> tuple[str, ...]:
        """Lock the other indexed bindings through the settlement transaction."""

        cursor.execute(SURVIVORS_SQL, (doc_id, kb_id))
        return tuple(row[0] for row in cursor.fetchall())

    def settle(self, space: str, kb_id: str, doc_id: str, chunks: Sequence[chunker.NewChunk]) -> None:
        """Move or delete the departing points' ledger rows before store deletion."""

        hashes = [chunk.content_hash for chunk in chunks]
        identifiers = [point_id(chunk.chunk_id, kb_id) for chunk in chunks]
        connection = None
        try:
            connection = self._get_connection()
            with connection.cursor() as cursor:
                survivors = self.survivors(cursor, kb_id, doc_id)
                if survivors:
                    replacements = [point_id(chunk.chunk_id, survivors[0]) for chunk in chunks]
                    cursor.execute(SETTLE_REHOME_SQL, (
                        hashes, identifiers, replacements, header.BARE_HEADER_HASH,
                        space, matterslayout.COLLECTION_NAME,
                    ))
                else:
                    cursor.execute(SETTLE_DELETE_SQL, (
                        hashes, identifiers, header.BARE_HEADER_HASH, space,
                        matterslayout.COLLECTION_NAME,
                    ))
            connection.commit()
        except BaseException as exc:
            if connection is not None:
                with suppress(psycopg.Error):
                    connection.rollback()
            if isinstance(exc, documents.DocumentFailure):
                raise BindingFailure(exc.reason, exc.error) from None
            if isinstance(exc, psycopg.Error):
                raise BindingFailure("database", type(exc).__name__) from None
            raise

    def delete_binding(self, kb_id: str, doc_id: str) -> bool:
        rows = self._run(((DELETE_BINDING_SQL, (kb_id, doc_id)),), read=True)
        if rows and rows != [("removing",)]:
            raise BindingFailure("database")
        return bool(rows)

    def close(self) -> None:
        try:
            super().close()
        except documents.DocumentFailure as exc:
            raise BindingFailure(exc.reason, exc.error) from None


def _upsert(vector_store: VectorStore, gen_id: str, points: Sequence[dense.Point]) -> None:
    """Send the points in bounded requests; one repeated text can expand to many."""

    for start in range(0, len(points), UPSERT_POINTS):
        vector_store.upsert(gen_id, points[start:start + UPSERT_POINTS])


def _repairs(
    gen_id: str, present: Mapping[str, object], held: Mapping[dense.EmbeddingKey, str],
    existing: Mapping[dense.EmbeddingKey, dense.LedgerRow], missing: Mapping[dense.EmbeddingKey, object],
    vector_store: VectorStore,
) -> tuple[list[dense.LedgerRow], list[dense.LedgerRow]]:
    """Name a present point for each text whose ledger row is absent, or homed on a lost point.

    A run killed between an acknowledged upsert and its ledger commit leaves either case. A text
    with an absent chunk takes the copy path for that chunk, which re-homes a lost home itself.
    """

    inserts = [dense.LedgerRow(*pair, gen_id, identifier) for pair, identifier in held.items() if pair not in existing]
    unverified: dict[str, dict[dense.EmbeddingKey, dense.LedgerRow]] = {}
    for pair in held:
        row = existing.get(pair)
        if row is not None and pair not in missing and not (row.gen_id == gen_id and row.point_id in present):
            unverified.setdefault(row.gen_id, {})[pair] = row
    rehomes: list[dense.LedgerRow] = []
    for home, rows in unverified.items():
        # The retrieval answers a dropped home generation as holding nothing, where presence refuses.
        found = vector_store.retrieve(home, [row.point_id for row in rows.values()])
        rehomes.extend(dense.LedgerRow(*pair, gen_id, held[pair])
                       for pair, row in rows.items() if row.point_id not in found)
    return inserts, rehomes


def write_binding(
    gen_id: str, space: str, kb_id: str, doc_id: str, chunks: Sequence[chunker.NewChunk], text: str,
    record: BindingRecord, vector_store: VectorStore, lexical_store: LexicalStore, embedder: dense.Embedder,
) -> BindingCounts:
    """Fill one binding in the given generation and read both counts back."""

    validate_arguments(kb_id, doc_id)
    _validate_chunks(doc_id, chunks)
    try:
        slices = [(chunk, lexical.slice_for(text, chunk)) for chunk in chunks]
        identifiers = [point_id(chunk.chunk_id, kb_id) for chunk in chunks]
        present = vector_store.present(gen_id, identifiers)
        pairs = tuple(dict.fromkeys((chunk.content_hash, header.BARE_HEADER_HASH) for chunk in chunks))
        existing = {(row.content_hash, row.header_hash): row for row in record.ledger_rows(space, pairs)}
        groups = dense.group_by_hash([
            (chunk, text_slice, "", header.BARE_HEADER_HASH) for chunk, text_slice in slices
            if point_id(chunk.chunk_id, kb_id) not in present
        ])
        missing = {(group.chunks[0].content_hash, group.header_hash): group for group in groups}
        held: dict[dense.EmbeddingKey, str] = {}
        for chunk, identifier in zip(chunks, identifiers, strict=True):
            if identifier in present:
                held.setdefault((chunk.content_hash, header.BARE_HEADER_HASH), identifier)
        repairs, repair_rehomes = _repairs(gen_id, present, held, existing, missing, vector_store)
        homes: dict[str, dict[dense.EmbeddingKey, dense.LedgerRow]] = {}
        for pair in missing:
            if pair in existing:
                home = existing[pair]
                homes.setdefault(home.gen_id, {})[pair] = home
        copied_vectors: dict[dense.EmbeddingKey, tuple[float, ...]] = {}
        for home_name, rows in homes.items():
            vectors = vector_store.retrieve(home_name, [row.point_id for row in rows.values()])
            for pair, row in rows.items():
                if row.point_id in vectors:
                    copied_vectors[pair] = vectors[row.point_id]
        # A text this binding already partly holds, with no usable home, copies from its own point.
        own = {pair: held[pair] for pair in missing if pair not in copied_vectors and pair in held}
        if own:
            vectors = vector_store.retrieve(gen_id, list(own.values()))
            copied_vectors.update({pair: vectors[identifier] for pair, identifier in own.items() if identifier in vectors})

        fresh = [group for pair, group in missing.items() if pair not in copied_vectors]
        batches = dense.pack_requests(fresh)
        copied_points: list[dense.Point] = []
        rehomes: list[dense.LedgerRow] = []
        for pair, vector in copied_vectors.items():
            group = missing[pair]
            copied_points.extend(dense.Point(point_id(chunk.chunk_id, kb_id), vector, payload_for(chunk, kb_id))
                                 for chunk in group.chunks)
            recorded = existing.get(pair)
            if pair in own and recorded is not None:
                rehomes.append(dense.LedgerRow(*pair, gen_id, own[pair]))
            elif pair not in own and recorded is not None and recorded.gen_id != gen_id:
                rehomes.append(dense.LedgerRow(*pair, gen_id, point_id(group.chunks[0].chunk_id, kb_id)))
        if copied_points:
            _upsert(vector_store, gen_id, copied_points)
            record.write_ledger(repairs, [*repair_rehomes, *rehomes])
            repairs, repair_rehomes = [], []

        embedded = 0
        for batch in batches:
            reply = embedder.embed([group.text for group in batch])
            if len(reply.vectors) != len(batch):
                raise BindingFailure("embed")
            points: list[dense.Point] = []
            inserts = list(repairs)
            rehomes = list(repair_rehomes)
            for group, vector in zip(batch, reply.vectors, strict=True):
                points.extend(dense.Point(point_id(chunk.chunk_id, kb_id), vector, payload_for(chunk, kb_id))
                              for chunk in group.chunks)
                first = group.chunks[0]
                pair = (first.content_hash, group.header_hash)
                row = dense.LedgerRow(*pair, gen_id, point_id(first.chunk_id, kb_id))
                (rehomes if pair in existing else inserts).append(row)
            _upsert(vector_store, gen_id, points)
            record.write_ledger(inserts, rehomes)
            repairs, repair_rehomes = [], []
            embedded += len(points)
        if repairs or repair_rehomes:
            record.write_ledger(repairs, repair_rehomes)
        lexical_store.bulk_index(gen_id, [
            (point_key(chunk.chunk_id, kb_id), lexical_document(chunk, kb_id, text_slice)) for chunk, text_slice in slices
        ])
        terms = {"kb_id": kb_id, "doc_id": doc_id}
        dense_count = vector_store.count(gen_id, terms)
        lexical_count = lexical_store.count(gen_id, terms)
        if dense_count != len(chunks) or lexical_count != len(chunks):
            raise BindingFailure("count-mismatch")
        return BindingCounts(len(chunks), len(present), len(copied_points), embedded, len(fresh), dense_count, lexical_count)
    except (dense.DenseFailure, lexical.LexicalFailure) as exc:
        raise store_failure(exc) from None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise BindingFailure("local", type(exc).__name__) from None


def log_failure(operation: Literal["bind", "unbind", "fill"], job_id: int | None, doc_id: str,
                failure: BindingFailure, seconds: float, chunks: int = 0) -> None:
    """Report a refusal without printing even an off-grammar argument."""

    safe_doc = doc_id if isinstance(doc_id, str) and HASH_PATTERN.fullmatch(doc_id) else "-"
    logger.info("%s job_id=%s doc_id=%s chunks=%d reason=%s seconds=%.3f",
                operation, job_id if type(job_id) is int else "-", safe_doc, chunks, failure.reason, seconds)


def _gate(generations: Sequence[Generation]) -> None:
    """Act on a binding only while one matters generation serves, whatever its layout."""

    if sum(row.state == "live" for row in generations) != 1:
        raise BindingFailure("not-live")


def _target(generations: Sequence[Generation], space: str, *, require_live: bool) -> Generation:
    if require_live:
        _gate(generations)
    prefix = f"{matterslayout.COLLECTION_NAME}__m{matterslayout.LAYOUT_NUMBER}__"
    for row in generations:
        if row.gen_id == prefix + space and row.state in ("building", "built", "live"):
            if row.embedding_space != space:
                raise BindingFailure("space-mismatch")
            return row
    if any(row.gen_id.startswith(prefix) and row.embedding_space != space for row in generations):
        raise BindingFailure("space-mismatch")
    raise BindingFailure("not-live")


def bind(
    configuration: settings.Settings, kb_id: str, doc_id: str, job_id: int,
    record: BindingRecord, vector_store: VectorStore, lexical_store: LexicalStore, embedder: dense.Embedder,
    *, host: BytesHost | None = None,
) -> BindingCounts | None:
    """Index a pending binding in the release's generation and guard its final mark."""

    return _index_binding("bind", configuration, kb_id, doc_id, job_id, record, vector_store, lexical_store, embedder, host=host)


def fill(
    configuration: settings.Settings, kb_id: str, doc_id: str, job_id: int,
    record: BindingRecord, vector_store: VectorStore, lexical_store: LexicalStore, embedder: dense.Embedder,
    *, host: BytesHost | None = None,
) -> BindingCounts | None:
    """Copy an indexed binding into the release's candidate generation."""

    return _index_binding("fill", configuration, kb_id, doc_id, job_id, record, vector_store, lexical_store, embedder, host=host)


def _index_binding(
    operation: Literal["bind", "fill"], configuration: settings.Settings, kb_id: str, doc_id: str, job_id: int,
    record: BindingRecord, vector_store: VectorStore, lexical_store: LexicalStore, embedder: dense.Embedder,
    *, host: BytesHost | None,
) -> BindingCounts | None:
    started = time.monotonic()
    chunks: tuple[chunker.NewChunk, ...] = ()
    try:
        validate_arguments(kb_id, doc_id)
        if type(job_id) is not int or job_id < 1:
            raise BindingFailure("invalid")
        if configuration.embed_model is None or configuration.embed_space is None or configuration.embed_dimensions is None:
            raise BindingFailure("local")
        expected = "pending" if operation == "bind" else "indexed"
        if record.state(kb_id, doc_id) != expected:
            logger.info("%s job_id=%d doc_id=%s chunks=0 state=skip seconds=%.3f", operation, job_id, doc_id, time.monotonic() - started)
            return None
        document = record.document(doc_id)
        if document is None or document.status != "ready":
            logger.info("%s job_id=%d doc_id=%s chunks=0 state=not-ready seconds=%.3f", operation, job_id, doc_id, time.monotonic() - started)
            return None
        generation = _target(record.generations(), configuration.embed_space, require_live=operation == "bind")
        if operation == "fill" and generation.state == "live":
            logger.info("fill job_id=%d doc_id=%s chunks=0 state=live seconds=%.3f", job_id, doc_id, time.monotonic() - started)
            return None
        chunks = record.chunks(doc_id)
        if not isinstance(document.canonical_text_sha256, str) or HASH_PATTERN.fullmatch(document.canonical_text_sha256) is None:
            raise BindingFailure("invalid")
        try:
            text = lexical.canonical_text(cast(lexical.CanonicalDocument, document), configuration.upload_store_root, host or RealHost())
        except lexical.LexicalFailure as exc:
            raise store_failure(exc) from None
        counts = write_binding(generation.gen_id, generation.embedding_space, kb_id, doc_id, chunks, text,
                               record, vector_store, lexical_store, embedder)
        marked = record.mark_indexed(kb_id, doc_id) if operation == "bind" else None
        logger.info("%s job_id=%d doc_id=%s chunks=%d present=%d copied=%d embedded=%d texts=%d dense=%d lexical=%d marked=%s seconds=%.3f",
                    operation, job_id, doc_id, counts.chunks, counts.present, counts.copied, counts.embedded, counts.texts, counts.dense,
                    counts.lexical, marked, time.monotonic() - started)
        return counts
    except BindingFailure as failure:
        log_failure(operation, job_id, doc_id, failure, time.monotonic() - started, len(chunks))
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        local_failure = BindingFailure("local", type(exc).__name__)
        log_failure(operation, job_id, doc_id, local_failure, time.monotonic() - started, len(chunks))
        raise local_failure from None


def unbind(
    configuration: settings.Settings, kb_id: str, doc_id: str, job_id: int,
    record: BindingRecord, vector_store: VectorStore, lexical_store: LexicalStore,
) -> bool | None:
    """Clear a removing binding and guard its record deletion on zero store counts."""

    started = time.monotonic()
    chunks: tuple[chunker.NewChunk, ...] = ()
    try:
        validate_arguments(kb_id, doc_id)
        if type(job_id) is not int or job_id < 1:
            raise BindingFailure("invalid")
        if configuration.embed_space is None:
            raise BindingFailure("local")
        if record.state(kb_id, doc_id) != "removing":
            logger.info("unbind job_id=%d doc_id=%s chunks=0 state=skip seconds=%.3f", job_id, doc_id, time.monotonic() - started)
            return None
        generations = record.generations()
        _gate(generations)
        chunks = record.chunks(doc_id)
        _validate_chunks(doc_id, chunks)
        for space in dict.fromkeys(row.embedding_space for row in generations):
            record.settle(space, kb_id, doc_id, chunks)
        terms = {"kb_id": kb_id, "doc_id": doc_id}
        for generation in generations:
            vector_store.delete_matching(generation.gen_id, terms, absent=True)
            lexical_store.delete_matching(generation.gen_id, terms, absent=True)
            dense_count = vector_store.count(generation.gen_id, terms, absent=True)
            lexical_count = lexical_store.count(generation.gen_id, terms, absent=True)
            if dense_count != 0 or lexical_count != 0:
                raise BindingFailure("count-mismatch")
        removed = record.delete_binding(kb_id, doc_id)
        logger.info("unbind job_id=%d doc_id=%s chunks=%d dense=%d lexical=%d removed=%s seconds=%.3f",
                    job_id, doc_id, len(chunks), dense_count, lexical_count, removed, time.monotonic() - started)
        return removed
    except (BindingFailure, dense.DenseFailure, lexical.LexicalFailure, OSError, ValueError, KeyError, TypeError) as exc:
        if isinstance(exc, BindingFailure):
            failure = exc
        elif isinstance(exc, (dense.DenseFailure, lexical.LexicalFailure)):
            failure = store_failure(exc)
        else:
            failure = BindingFailure("local", type(exc).__name__)
        log_failure("unbind", job_id, doc_id, failure, time.monotonic() - started, len(chunks))
        raise failure from None
