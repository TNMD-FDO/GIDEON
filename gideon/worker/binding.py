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
DROP_HOMES_TASK: Final = "gideon.worker.tasks.drop_homes"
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
HOME_WORD: Final = "matter:home"
# The two-int key space is separate from the one-bigint locks 0080 and the keeping switch take.
WRITER_LOCK_CLASS: Final = 0x484F4D45  # exempt: mechanics, the document writer's session lock class.
# Waits for an upload still writing the document's home, then releases at commit.
WRITER_WAIT_SQL: Final = "SELECT pg_advisory_xact_lock(%s, hashtext(%s))"
# A drop commits its ledger deletion before touching points, so the lock lasts until close.
WRITER_LOCK_SQL: Final = "SELECT pg_advisory_lock(%s, hashtext(%s))"
DROP_READ_SQL: Final = "SELECT public.document_drop_read(%s, %s::uuid)"
DROP_SETTLE_SQL: Final = "SELECT public.document_drop_settle(%s, %s::uuid)"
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
    "SELECT kb_id, state FROM kb_documents WHERE doc_id = %s AND kb_id <> %s AND state IN ('pending', 'indexed') "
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
HOME_REHOME_SQL: Final = (
    "UPDATE chunk_embeddings AS e SET gen_id = %s, point_id = points.tenant_id, embedded_at = now() "
    "FROM unnest(%s::text[], %s::uuid[], %s::text[], %s::uuid[]) AS points(gen_id, old_id, content_hash, tenant_id) "
    "WHERE e.content_hash = points.content_hash AND e.header_hash = %s AND e.embedding_space = %s "
    "AND e.gen_id = points.gen_id AND e.point_id = points.old_id AND points.tenant_id IS NOT NULL"
)
# A moved row no longer matches its old generation and point.
HOME_DELETE_SQL: Final = (
    "DELETE FROM chunk_embeddings AS e USING "
    "unnest(%s::text[], %s::uuid[], %s::text[]) AS points(gen_id, old_id, content_hash) "
    "WHERE e.content_hash = points.content_hash AND e.header_hash = %s "
    "AND e.gen_id = points.gen_id AND e.point_id = points.old_id"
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


def home_point_key(doc_id: str, content_hash: str) -> str:
    """Name one document text independently of its chunk offsets."""

    return hashlib.sha256(f"{doc_id}\n{content_hash}\n{HOME_WORD}".encode()).hexdigest()


def home_point_id(doc_id: str, content_hash: str) -> str:
    """Name the keyless vector by its canonical UUID."""

    return str(uuid.UUID(hex=home_point_key(doc_id, content_hash)[:32]))


def home_point_ids(doc_id: str, chunks: Sequence[chunker.NewChunk]) -> dict[str, str]:
    """Map each distinct content hash to its document home."""

    return {digest: home_point_id(doc_id, digest) for digest in dict.fromkeys(chunk.content_hash for chunk in chunks)}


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


# Generation to point id to content hash, including points with no trustworthy hash.
type ListedHomes = Mapping[str, Mapping[str, str | None]]


class BindingRecord(Protocol):
    """Read the binding and document record, and commit its guarded transitions."""

    def state(self, kb_id: str, doc_id: str) -> str | None: ...
    def document(self, doc_id: str) -> Document | None: ...
    def chunks(self, doc_id: str) -> tuple[chunker.NewChunk, ...]: ...
    def generations(self) -> tuple[Generation, ...]: ...
    def ledger_rows(self, space: str, pairs: Sequence[dense.EmbeddingKey]) -> tuple[dense.LedgerRow, ...]: ...
    def write_ledger(self, inserts: Sequence[dense.LedgerRow], rehomes: Sequence[dense.LedgerRow]) -> None: ...
    def settle_homes(self, homes: ListedHomes, target: Generation, copies: Mapping[str, str]) -> None: ...
    def mark_indexed(self, kb_id: str, doc_id: str) -> bool: ...
    def wait_for_writer(self, doc_id: str) -> None: ...
    def lock_writer(self, doc_id: str) -> None: ...
    def read_drop(self, doc_id: str, drop_id: str) -> tuple[str, ...] | None: ...
    def delete_homes(self, homes: ListedHomes) -> None: ...
    def settle_drop(self, doc_id: str, drop_id: str) -> None: ...
    def settle(
        self, space: str, kb_id: str, doc_id: str, chunks: Sequence[chunker.NewChunk],
        homes: ListedHomes | None = None,
    ) -> bool: ...
    def delete_binding(self, kb_id: str, doc_id: str) -> bool: ...
    def close(self) -> None: ...


class VectorStore(Protocol):
    """Write and count binding points."""

    def present(self, name: str, ids: Sequence[str]) -> dict[str, lexical.TextKeys | None]: ...
    def retrieve(self, name: str, ids: Sequence[str]) -> dict[str, tuple[float, ...]]: ...
    def upsert(self, name: str, points: Sequence[dense.Point]) -> None: ...
    def keyless_ids(self, name: str, doc_id: str, *, absent: bool = False) -> dict[str, str | None]: ...
    def delete_ids(self, name: str, ids: Sequence[str], *, absent: bool = False) -> None: ...
    def delete_matching(self, name: str, terms: Mapping[str, str], *, absent: bool = False) -> None: ...
    def count(self, name: str, terms: Mapping[str, str], *, absent: bool = False) -> int: ...
    def close(self) -> None: ...


class LexicalStore(Protocol):
    """Write and count binding documents."""

    def bulk_index(self, name: str, documents: Sequence[tuple[str, Mapping[str, object]]]) -> int: ...
    def delete_matching(self, name: str, terms: Mapping[str, str], *, absent: bool = False) -> None: ...
    def count(self, name: str, terms: Mapping[str, str], *, absent: bool = False) -> int: ...
    def close(self) -> None: ...


def validate_chunks(doc_id: str, chunks: Sequence[chunker.NewChunk]) -> None:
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
        validate_chunks(doc_id, chunks)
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

    def settle_homes(self, homes: ListedHomes, target: Generation, copies: Mapping[str, str]) -> None:
        """Move usable rows first, then drop every remaining pointer to a listed point."""

        generations, identifiers, hashes = _home_points(homes)
        tenants = [copies.get(digest) for digest in hashes]
        self._run((
            (HOME_REHOME_SQL, (target.gen_id, generations, identifiers, hashes, tenants, header.BARE_HEADER_HASH, target.embedding_space)),
            (HOME_DELETE_SQL, (generations, identifiers, hashes, header.BARE_HEADER_HASH)),
        ))

    def wait_for_writer(self, doc_id: str) -> None:
        """Wait for an upload execution still holding the document, so its late upsert is listed."""

        self._run(((WRITER_WAIT_SQL, (WRITER_LOCK_CLASS, doc_id)),))

    def lock_writer(self, doc_id: str) -> None:
        """Keep the upload writer's session lock across commits until this record closes."""

        self._run(((WRITER_LOCK_SQL, (WRITER_LOCK_CLASS, doc_id)),))

    def read_drop(self, doc_id: str, drop_id: str) -> tuple[str, ...] | None:
        rows = self._run(((DROP_READ_SQL, (doc_id, drop_id)),), read=True)
        if not rows:
            return None
        # A standing drop with no hashes still needs a store listing for an interrupted upload.
        if rows == [(None,)]:
            return ()
        if any(len(row) != 1 or not isinstance(row[0], str) or not HASH_PATTERN.fullmatch(row[0]) for row in rows):
            raise BindingFailure("database")
        return tuple(row[0] for row in rows)

    def delete_homes(self, homes: ListedHomes) -> None:
        self._run(((HOME_DELETE_SQL, (*_home_points(homes), header.BARE_HEADER_HASH)),))

    def settle_drop(self, doc_id: str, drop_id: str) -> None:
        rows = self._run(((DROP_SETTLE_SQL, (doc_id, drop_id)),), read=True)
        if rows not in ([("settled",)], [("absent",)]):
            raise BindingFailure("database")

    def mark_indexed(self, kb_id: str, doc_id: str) -> bool:
        rows = self._run(((MARK_SQL, (kb_id, doc_id)),), read=True)
        if rows and rows != [("indexed",)]:
            raise BindingFailure("database")
        return bool(rows)

    def settle(
        self, space: str, kb_id: str, doc_id: str, chunks: Sequence[chunker.NewChunk],
        homes: ListedHomes | None = None,
    ) -> bool:
        """Only indexed tenants can supply replacements. Pending ones also keep the home."""

        hashes = [chunk.content_hash for chunk in chunks]
        identifiers = [point_id(chunk.chunk_id, kb_id) for chunk in chunks]
        connection = None
        try:
            connection = self._get_connection()
            with connection.cursor() as cursor:
                cursor.execute(SURVIVORS_SQL, (doc_id, kb_id))
                holders = cursor.fetchall()
                survivor = next((tenant for tenant, state in holders if state == "indexed"), None)
                if survivor is not None:
                    replacements = [point_id(chunk.chunk_id, survivor) for chunk in chunks]
                    cursor.execute(SETTLE_REHOME_SQL, (
                        hashes, identifiers, replacements, header.BARE_HEADER_HASH,
                        space, matterslayout.COLLECTION_NAME,
                    ))
                else:
                    cursor.execute(SETTLE_DELETE_SQL, (
                        hashes, identifiers, header.BARE_HEADER_HASH, space,
                        matterslayout.COLLECTION_NAME,
                    ))
                last = homes is not None and not holders
                if homes and last:
                    cursor.execute(HOME_DELETE_SQL, (*_home_points(homes), header.BARE_HEADER_HASH))
            connection.commit()
            return last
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


def _home_points(homes: ListedHomes) -> tuple[list[str], list[str], list[str]]:
    """Only points with a known ledger key can settle a row."""

    generations: list[str] = []
    identifiers: list[str] = []
    hashes: list[str] = []
    for name, points in homes.items():
        for identifier, digest in points.items():
            if digest is not None:
                generations.append(name)
                identifiers.append(identifier)
                hashes.append(digest)
    return generations, identifiers, hashes


def upsert(vector_store: VectorStore, gen_id: str, points: Sequence[dense.Point]) -> None:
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
    validate_chunks(doc_id, chunks)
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

        # An upload can die after the point is acknowledged but before its ledger commit.
        unlocated = {pair: home_point_id(doc_id, pair[0]) for pair in missing if pair not in copied_vectors}
        if unlocated:
            vectors = vector_store.retrieve(gen_id, list(unlocated.values()))
            copied_vectors.update({pair: vectors[identifier] for pair, identifier in unlocated.items() if identifier in vectors})

        fresh = [group for pair, group in missing.items() if pair not in copied_vectors]
        batches = dense.pack_requests(fresh)
        copied_points: list[dense.Point] = []
        rehomes: list[dense.LedgerRow] = []
        for pair, vector in copied_vectors.items():
            group = missing[pair]
            copied_points.extend(dense.Point(point_id(chunk.chunk_id, kb_id), vector, payload_for(chunk, kb_id))
                                 for chunk in group.chunks)
            recorded = existing.get(pair)
            if pair in unlocated:
                row = dense.LedgerRow(*pair, gen_id, point_id(group.chunks[0].chunk_id, kb_id))
                (rehomes if recorded is not None else repairs).append(row)
            elif pair in own and recorded is not None:
                rehomes.append(dense.LedgerRow(*pair, gen_id, own[pair]))
            elif pair not in own and recorded is not None and recorded.gen_id != gen_id:
                rehomes.append(dense.LedgerRow(*pair, gen_id, point_id(group.chunks[0].chunk_id, kb_id)))
        if copied_points:
            upsert(vector_store, gen_id, copied_points)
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
            upsert(vector_store, gen_id, points)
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


def target(generations: Sequence[Generation], space: str, *, require_live: bool) -> Generation:
    """Select the release generation a binding job writes."""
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


def _listed_homes(
    generations: Sequence[Generation], doc_id: str, store: VectorStore,
) -> dict[str, dict[str, str | None]]:
    return {row.gen_id: ids for row in generations if (ids := store.keyless_ids(row.gen_id, doc_id, absent=True))}


def _consume_homes(
    generations: Sequence[Generation], target: Generation, kb_id: str, doc_id: str,
    chunks: Sequence[chunker.NewChunk], record: BindingRecord, vector_store: VectorStore,
) -> None:
    """Settle the listed ledger pointers before deleting their points, even on a retry."""

    try:
        record.wait_for_writer(doc_id)
        homes = _listed_homes(generations, doc_id, vector_store)
        if homes:
            copies: dict[str, str] = {}
            for chunk in chunks:
                copies.setdefault(chunk.content_hash, point_id(chunk.chunk_id, kb_id))
            record.settle_homes(homes, target, copies)
            for name, ids in homes.items():
                vector_store.delete_ids(name, list(ids), absent=True)
        if vector_store.keyless_ids(target.gen_id, doc_id):
            raise BindingFailure("count-mismatch")
    except dense.DenseFailure as exc:
        raise store_failure(exc) from None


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
        generations = record.generations()
        generation = target(generations, configuration.embed_space, require_live=operation == "bind")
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
        marked = None
        if operation == "bind":
            _consume_homes(generations, generation, kb_id, doc_id, chunks, record, vector_store)
            marked = record.mark_indexed(kb_id, doc_id)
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


def validate_drop(doc_id: str, drop_id: str, job_id: int | None) -> None:
    """Check the deferred arguments before opening a writer session."""

    if (type(job_id) is not int or job_id < 1 or not isinstance(doc_id, str)
            or not HASH_PATTERN.fullmatch(doc_id) or not isinstance(drop_id, str)):
        raise BindingFailure("invalid")
    try:
        if str(uuid.UUID(drop_id)) != drop_id:
            raise BindingFailure("invalid")
    except ValueError:
        raise BindingFailure("invalid") from None


def log_drop(
    job_id: int | None, doc_id: str, result: str | BindingFailure, seconds: float, generations: int = 0, points: int = 0,
) -> None:
    """Restrict the report to checked ids and counts because a store refusal can contain payload text."""

    safe_doc = doc_id if isinstance(doc_id, str) and HASH_PATTERN.fullmatch(doc_id) else "-"
    outcome = f"reason={result.reason}" if isinstance(result, BindingFailure) else f"state={result}"
    logger.info("drop_homes job_id=%s doc_id=%s generations=%d points=%d %s seconds=%.3f",
                job_id if type(job_id) is int else "-", safe_doc, generations, points, outcome, seconds)


def drop_homes(
    doc_id: str, drop_id: str, job_id: int | None, record: BindingRecord, vector_store: VectorStore,
) -> None:
    """Keep the writer lock until close so a new upload cannot lose its homes during deletion."""

    started = time.monotonic()
    generations: Sequence[Generation] = ()
    deleted = 0
    try:
        validate_drop(doc_id, drop_id, job_id)
        generations = record.generations()
        _gate(generations)
        record.lock_writer(doc_id)
        hashes = record.read_drop(doc_id, drop_id)
        standing = None if hashes is None else record.document(doc_id)
        if hashes is None:
            state = "stale"
        elif standing is not None and standing.status == "ready":
            # A ready upload of the same bytes wrote its homes over these same point ids.
            record.settle_drop(doc_id, drop_id)
            state = "standing"
        elif standing is not None and standing.status == "processing":
            # The upload waits on this lock and has written nothing; the nightly ask runs the drop again.
            state = "waiting"
        else:
            # No row, or a failed upload, which holds no homes and drops none it did not write.
            homes = _listed_homes(generations, doc_id, vector_store)
            listed = {name: len(ids) for name, ids in homes.items()}
            # A repair can erase a point before its ledger row, so include the recorded hashes on every pass.
            known = {home_point_id(doc_id, digest): digest for digest in hashes}
            for row in generations:
                homes.setdefault(row.gen_id, {}).update(known)
            record.delete_homes(homes)
            for name, ids in homes.items():
                vector_store.delete_ids(name, list(ids), absent=True)
                deleted += listed.get(name, 0)
            for row in generations:
                if vector_store.keyless_ids(row.gen_id, doc_id, absent=True):
                    raise BindingFailure("count-mismatch")
            record.settle_drop(doc_id, drop_id)
            state = "settled"
        log_drop(job_id, doc_id, state, time.monotonic() - started, len(generations), deleted)
    except (BindingFailure, dense.DenseFailure, OSError, ValueError, KeyError, TypeError) as exc:
        if isinstance(exc, BindingFailure):
            failure = exc
        elif isinstance(exc, dense.DenseFailure):
            failure = store_failure(exc)
        else:
            failure = BindingFailure("local", type(exc).__name__)
        log_drop(job_id, doc_id, failure, time.monotonic() - started, len(generations), deleted)
        raise failure from None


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
        validate_chunks(doc_id, chunks)
        record.wait_for_writer(doc_id)
        homes = _listed_homes(generations, doc_id, vector_store)
        # The listed pairs span spaces. Settle them once, with the last tenant transaction.
        *earlier, final = dict.fromkeys(row.embedding_space for row in generations)
        for space in earlier:
            record.settle(space, kb_id, doc_id, chunks)
        last = record.settle(final, kb_id, doc_id, chunks, homes)
        terms = {"kb_id": kb_id, "doc_id": doc_id}
        for generation in generations:
            vector_store.delete_matching(generation.gen_id, terms, absent=True)
            lexical_store.delete_matching(generation.gen_id, terms, absent=True)
            dense_count = vector_store.count(generation.gen_id, terms, absent=True)
            lexical_count = lexical_store.count(generation.gen_id, terms, absent=True)
            if dense_count != 0 or lexical_count != 0:
                raise BindingFailure("count-mismatch")
        if last:
            for name, ids in homes.items():
                vector_store.delete_ids(name, list(ids), absent=True)
            for generation in generations:
                if vector_store.keyless_ids(generation.gen_id, doc_id, absent=True):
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
