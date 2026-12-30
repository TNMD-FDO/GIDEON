"""Recompute near-duplicate names for one matter and update both serving stores."""

from __future__ import annotations

import hashlib
import logging
import re
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from itertools import chain, groupby
from pathlib import Path
from typing import Any, Final, Protocol

import psycopg

from gideon.host.sysio import BytesHost, RealHost
from gideon.worker import (
    binding,
    chunker,
    dense,
    documents,
    dupes,
    lexical,
    settings,
    staging,
)

REGROUP_TASK: Final = "gideon.worker.tasks.regroup"  # exempt: queue registry identity.
REGROUP_QUEUE: Final = "grouping"  # exempt: queue dedicated to matter grouping.
REGROUP_PRIORITY: Final = 0  # exempt: uploads and bindings take precedence.
REGROUP_LOCK_PREFIX: Final = "regroup-"  # exempt: serialize jobs for the same tenant.
PAGE_SIZE: Final = 1000  # exempt: bound metadata in one store response.
BATCH_SIZE: Final = 256  # exempt: cap the ids in one partial write.
RETRY_WAIT: Final = 60  # exempt: space attempts during a store outage, in seconds.
REGROUP_FAILURE_REASONS: Final = frozenset({
    "invalid", "not-live", "space-mismatch", "missing-text", "text-mismatch", "store", "database", "local",
})
INDEXED_SQL: Final = (
    "SELECT d.canonical_text_sha256, c.chunk_id, c.doc_id, c.pipeline, c.ordinal, c.section_id, c.section_type, "
    "c.char_start, c.char_end, c.content_hash, c.token_count "
    "FROM kb_documents AS b JOIN documents AS d ON d.doc_id = b.doc_id "
    "JOIN chunks AS c ON c.doc_id = b.doc_id "
    "WHERE b.kb_id = %s AND b.state = 'indexed' AND d.profile = 'matter' ORDER BY c.doc_id, c.ordinal"
)

logger = logging.getLogger(__name__)


class RegroupFailure(Exception):
    """A content-free refusal with a closed reason vocabulary."""

    def __init__(self, reason: str) -> None:
        if reason not in REGROUP_FAILURE_REASONS:
            raise ValueError("unknown regroup failure reason")
        self.reason = reason
        super().__init__(reason)


class TransientRegroupFailure(RegroupFailure):
    """An unreachable service or exhausted throttling warrants another attempt."""


@dataclass(slots=True)
class RegroupCounts:
    """Scope and acknowledged changes in one attempt."""

    documents: int = 0
    chunks: int = 0
    texts: int = 0
    groups: int = 0
    grouped_chunks: int = 0
    dense: int = 0
    lexical: int = 0


class RegroupRecord(Protocol):
    """Read the matters generations and the tenant's indexed chunk spans."""

    def generations(self) -> Sequence[binding.Generation]: ...
    def indexed_chunks(self, kb_id: str) -> Sequence[tuple[str, chunker.NewChunk]]:
        """Pair each canonical hash with its chunk in document and ordinal order."""
        ...
    def close(self) -> None: ...


class PsycopgRegroupRecord(binding.PsycopgBindingRecord):
    """Read the binding generation and one ordered snapshot of the tenant's chunks."""

    def _run(
        self, statements: tuple[tuple[str, tuple[object, ...]], ...], *, read: bool = False,
    ) -> list[tuple[Any, ...]]:
        try:
            return super()._run(statements, read=read)
        except binding.BindingFailure as exc:
            # The binding record keeps the reason alone; its context still says whether the database was reached,
            # on the connect, a statement, or the commit alike.
            context = exc.__context__
            if isinstance(context, documents.DocumentFailure) and isinstance(context.__cause__, psycopg.OperationalError):
                raise TransientRegroupFailure("database") from None
            raise

    def indexed_chunks(self, kb_id: str) -> tuple[tuple[str, chunker.NewChunk], ...]:
        rows = self._run(((INDEXED_SQL, (kb_id,)),), read=True)
        return tuple((row[0], chunker.NewChunk(*row[1:])) for row in rows)


class MatterStore(Protocol):
    """Probe and walk one tenant's serving copies."""

    def count(self, name: str, terms: Mapping[str, str]) -> int: ...
    def matter_points(self, name: str, kb_id: str, size: int) -> Iterator[lexical.MatterPoint]: ...
    def close(self) -> None: ...


class VectorStore(MatterStore, Protocol):
    """Merge one cluster name into point payloads."""

    def set_payload(self, name: str, ids: Sequence[str], payload: Mapping[str, str | bool]) -> None: ...


class LexicalStore(MatterStore, Protocol):
    """Change cluster names and make the changes searchable."""

    def set_cluster(self, name: str, ids: Sequence[str], cluster: str) -> int: ...
    def refresh_index(self, name: str) -> None: ...


class _OrderedSignatures:
    """Read a sketch in content-hash order without copying the signatures."""

    def __init__(self, store: dupes.SignatureStore, positions: Mapping[str, int], hashes: list[str]) -> None:
        self.store = store
        self.indices = [positions[key] for key in hashes]
        self.ranks = {index: rank for rank, index in enumerate(self.indices)}

    def get(self, index: int) -> bytes:
        return self.store.get(self.indices[index])

    def band(self, band: int) -> Iterator[tuple[bytes, int]]:
        for key, index in self.store.band(band):
            if index in self.ranks:
                yield key, self.ranks[index]

    def open(self, path: Path, count: int) -> None:
        raise TypeError("read-only signature view")

    def put(self, index: int, sig: bytes) -> None:
        raise TypeError("read-only signature view")

    def close(self, remove: bool) -> None:
        raise TypeError("read-only signature view")


def cluster_names(kb_id: str, positions: Mapping[str, int], store: dupes.SignatureStore) -> dict[str, str]:
    """Map each content hash to its tenant's name given its position in the sketch."""

    # The first member of a band bucket is the only one compared with every other member.
    hashes = sorted(positions)
    roots = dupes.cluster(_OrderedSignatures(store, positions, hashes), len(hashes))
    names: dict[int, str] = {}
    for index, root in enumerate(roots):
        # Union keeps the lowest index, hence the smallest content hash.
        if index != root and root not in names:
            names[root] = hashlib.sha256(f"{kb_id}\n{hashes[root]}".encode()).hexdigest()
    return {key: names.get(root, key) for key, root in zip(hashes, roots, strict=True)}


@dataclass(frozen=True, slots=True)
class _Canonical:
    canonical_text_sha256: str


def _sketch(
    kb_id: str, rows: Sequence[tuple[str, chunker.NewChunk]], root: Path, host: BytesHost,
    path: Path, counts: RegroupCounts,
) -> dict[tuple[str, str], str]:
    """Verify every span, sketch each distinct text once and release the file before writing."""

    positions: dict[str, int] = {}
    hashes = {(chunk.doc_id, chunk.chunk_id): chunk.content_hash for _, chunk in rows}
    signatures = dupes.FileSignatures()
    try:
        signatures.open(path, len(set(hashes.values())))
        for _, document in groupby(rows, key=lambda row: row[1].doc_id):
            counts.documents += 1
            digest, first = next(document)
            if not isinstance(digest, str) or binding.HASH_PATTERN.fullmatch(digest) is None:
                raise RegroupFailure("invalid")
            text = lexical.canonical_text(_Canonical(digest), root, host)
            for key, chunk in chain(((digest, first),), document):
                if key != digest or chunk.pipeline != first.pipeline:
                    raise RegroupFailure("invalid")
                span = lexical.slice_for(text, chunk)
                if chunk.content_hash not in positions:
                    signatures.put(len(positions), dupes.signature(span))
                    positions[chunk.content_hash] = len(positions)
                    counts.texts += 1
                counts.chunks += 1
        names = cluster_names(kb_id, positions, signatures)
    finally:
        signatures.close(remove=True)
    counts.groups = len({name for key, name in names.items() if name != key})
    counts.grouped_chunks = sum(names[key] != key for key in hashes.values())
    return {identity: names[key] for identity, key in hashes.items()}


def _changes(
    points: Iterator[lexical.MatterPoint], kb_id: str, names: Mapping[tuple[str, str], str],
    identify: Callable[[str, str], str],
) -> Iterator[tuple[str, list[str]]]:
    """Check each serving id before using it and coalesce changed points by target name."""

    pending: dict[str, list[str]] = {}
    for point in points:
        if point.kb_id != kb_id or point.point_id != identify(point.chunk_id, kb_id):
            raise RegroupFailure("store")
        name = names.get((point.doc_id, point.chunk_id))
        if name is None or name == point.dupe_cluster:
            continue
        batch = pending.setdefault(name, [])
        batch.append(point.point_id)
        if len(batch) == BATCH_SIZE:
            yield name, pending.pop(name)
    yield from pending.items()


def _level(
    configuration: settings.Settings, kb_id: str, job_id: int, record: RegroupRecord,
    vector_store: VectorStore, lexical_store: LexicalStore, work_root: Path, host: BytesHost, counts: RegroupCounts,
) -> None:
    if configuration.embed_space is None:
        raise RegroupFailure("local")
    generation = binding.target(record.generations(), configuration.embed_space, require_live=True)
    name = generation.gen_id

    terms = {"kb_id": kb_id}
    vector_store.count(name, terms)
    lexical_store.count(name, terms)
    rows = record.indexed_chunks(kb_id)
    if not rows:
        return
    names = _sketch(kb_id, rows, configuration.upload_store_root, host, work_root / f"regroup-{job_id}.sigs", counts)
    del rows
    vectors = vector_store.matter_points(name, kb_id, PAGE_SIZE)
    for cluster, ids in _changes(vectors, kb_id, names, binding.point_id):
        vector_store.set_payload(name, ids, {"dupe_cluster": cluster})
        counts.dense += len(ids)
    hits = lexical_store.matter_points(name, kb_id, PAGE_SIZE)
    for cluster, ids in _changes(hits, kb_id, names, binding.point_key):
        counts.lexical += lexical_store.set_cluster(name, ids, cluster)
    if counts.lexical:
        lexical_store.refresh_index(name)


def failure_of(exc: Exception) -> RegroupFailure:
    if isinstance(exc, RegroupFailure):
        return exc
    if isinstance(exc, binding.BindingFailure):
        return RegroupFailure(exc.reason)
    if isinstance(exc, (dense.DenseFailure, lexical.LexicalFailure)):
        if exc.reason == "store" and exc.kind in {"transport", "timeout", "busy"}:
            return TransientRegroupFailure("store")
        return RegroupFailure(binding.store_failure(exc).reason)
    return RegroupFailure("local")


def regroup(
    configuration: settings.Settings, kb_id: str, job_id: int | None, record: RegroupRecord,
    vector_store: VectorStore, lexical_store: LexicalStore, *,
    work_root: Path = staging.WORK_ROOT, host: BytesHost | None = None,
) -> RegroupCounts:
    """Recompute one tenant's groups and level the serving copies from their current values."""

    started = time.monotonic()
    counts = RegroupCounts()
    valid_tenant = isinstance(kb_id, str) and re.fullmatch(binding.TENANT_PATTERN, kb_id) is not None
    job = job_id if type(job_id) is int and job_id > 0 else None
    reason = ""
    try:
        if not valid_tenant or job is None:
            raise RegroupFailure("invalid")
        _level(configuration, kb_id, job, record, vector_store, lexical_store, work_root, host or RealHost(), counts)
        return counts
    except (RegroupFailure, binding.BindingFailure, dense.DenseFailure, lexical.LexicalFailure,
            OSError, ValueError, KeyError, TypeError) as exc:
        failure = failure_of(exc)
        reason = f" reason={failure.reason}"
        raise failure from None
    finally:
        logger.info(
            "regroup job_id=%s kb_id=%s documents=%d chunks=%d texts=%d groups=%d grouped_chunks=%d dense=%d lexical=%d seconds=%.3f%s",
            job or "-", kb_id if valid_tenant else "-", counts.documents, counts.chunks, counts.texts, counts.groups, counts.grouped_chunks,
            counts.dense, counts.lexical, time.monotonic() - started, reason,
        )
