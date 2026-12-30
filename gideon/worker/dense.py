"""Project recorded chunks into vectors and maintain their embedding ledger."""

import itertools
import json
import logging
import math
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final, Literal, Protocol, cast

import httpx
import psycopg

import gideon.host.cas
import gideon.host.index.header as header
import gideon.host.index.matterslayout as matterslayout
from gideon.host.index.sample import source_id
from gideon.host.sysio import BytesHost, RealHost
from gideon.worker import caselaw, chunker, lexical, settings, staging, treatment

DENSE_TASK: Final = "gideon.worker.tasks.dense"
DENSE_QUEUE: Final = "index"
DENSE_LOCK_PREFIX: Final = "dense-"
DENSE_LOCK_SUFFIX: Final = ".dense.lock"
DENSE_FAILURE_REASONS: Final = frozenset({
    "invalid", "store", "embed", "database", "local", "busy",
    "config-mismatch", "chunk-too-long", "text-mismatch", "missing-text",
    "generation-mismatch",
})
DENSE_COUNT_KEYS: Final = (
    "dense_total", "dense_scope", "dense_present", "dense_copied",
    "dense_embedded", "dense_texts", "dense_tokens", "dense_requests",
    "dense_seconds", "dense_points", "dense_indexed", "dense_limit",
    "dense_hour_seconds", "dense_hour_tokens", "dense_hour_written",
    "dense_leveled",
    "dense_manifest",
)
SERVED_MODEL_PATTERN: Final = r"[A-Za-z0-9._-]{1,64}"
# exempt: the bound caps a job argument's vector width and its allocation.
DIMENSIONS_MAX: Final = 65_536
BULK_WRITERS: Final = 2  # E71 starting value: writers loading vectors into the stores at once.
# exempt: requests use the measured 32-text, 16384-token throughput batch.
EMBED_BATCH_TEXTS: Final = 32
EMBED_BATCH_TOKENS: Final = 16_384
# exempt: the server's measured input edge is 8191 tokens per text.
EMBED_TEXT_TOKEN_CAP: Final = 8_191
# exempt: bounded connection, read, write, and pool waits keep store failures finite.
HTTP_TIMEOUT: Final = httpx.Timeout(connect=10.0, read=60.0, write=60.0, pool=10.0)
# exempt: an embedding request gets the throughput probe's two-minute read bound.
EMBED_TIMEOUT: Final = httpx.Timeout(connect=10.0, read=120.0, write=60.0, pool=10.0)
# exempt: three increasing waits bound retries of temporary store pressure.
RETRY_WAITS: Final = (0.5, 1.0, 2.0)
# exempt: the waits total 455 s, more than four times the embedding server's
# measured start, the margin its ready bound is derived with, so a restart
# under its policy is absorbed.
EMBED_RETRY_WAITS: Final = (5.0, 30.0, 120.0, 300.0)
# exempt: one log and indexed-count callback per minute bound diagnostic overhead.
LOG_SECONDS: Final = 60.0
# exempt: the first-hour reading is one elapsed hour of the current attempt.
HOUR_SECONDS: Final = 3_600
# exempt: document batches bound metadata held while looking up chunk presence.
DOCUMENT_BATCH_SIZE: Final = 64
# exempt: presence lookups bound ids independently of a document's chunk count.
PRESENCE_BATCH: Final = 1_000
# exempt: retrieving vectors uses a smaller batch to bound resident memory.
RETRIEVE_BATCH: Final = 256
# exempt: five seconds between optimizer polls bound store traffic.
POLL_SECONDS: Final = 5.0
# exempt: a grey optimizer is triggered at most once a minute.
GREY_TRIGGER_SECONDS: Final = 60.0
# exempt: bulk loading raises the threshold in KB above any segment, avoiding zero's ambiguous readings.
FILL_INDEXING_THRESHOLD: Final = 100_000_000
# exempt: the normal threshold in KB is the store image's shipped default.
SHIPPED_INDEXING_THRESHOLD: Final = 10_000
# exempt: cosine, disk float16, RAM int8, and the graph's starting layout are the release's index config.
COLLECTION_CONFIG: Final[dict[str, Any]] = {
    "vectors": {"distance": "Cosine", "datatype": "float16", "on_disk": True},
    "hnsw_config": {"m": 16, "ef_construct": 100},
    "quantization_config": {"scalar": {"type": "int8", "always_ram": True}},
    "optimizers_config": {"indexing_threshold": SHIPPED_INDEXING_THRESHOLD},
}
PAYLOAD_INDEXES: Final = {
    "court": "keyword", "circuit": "keyword", "precedential": "keyword",
    "section_type": "keyword", "decided_date": "datetime",
    "dupe_cluster": "keyword", "boilerplate": "bool",
}
logger = logging.getLogger(__name__)


class DenseFailure(Exception):
    """A content-free refusal from the closed dense failure vocabulary."""

    def __init__(
        self, reason: str, *, error: str | None = None,
        kind: Literal["transport", "timeout", "busy", "rejected"] = "rejected",
    ) -> None:
        if reason not in DENSE_FAILURE_REASONS:
            raise ValueError("unknown dense failure reason")
        self.reason, self.error, self.kind = reason, error, kind
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class DenseCounts:
    """Integer progress and first-hour figures for one dense attempt."""

    dense_total: int = 0
    dense_scope: int = 0
    dense_present: int = 0
    dense_copied: int = 0
    dense_embedded: int = 0
    dense_texts: int = 0
    dense_tokens: int = 0
    dense_requests: int = 0
    dense_seconds: int = 0
    dense_points: int = 0
    dense_indexed: int = 0
    dense_limit: int = 0
    dense_hour_seconds: int = 0
    dense_hour_tokens: int = 0
    dense_hour_written: int = 0
    dense_leveled: int = 0
    dense_manifest: int = 0


@dataclass(frozen=True, slots=True)
class Point:
    """One deterministic point id, vector, and record-derived filter payload."""

    id: str
    vector: tuple[float, ...]
    payload: Mapping[str, str | bool]


@dataclass(frozen=True, slots=True)
class LedgerRow:
    """A text and header's vector home in the generation's embedding space."""

    content_hash: str
    header_hash: str
    gen_id: str
    point_id: str


type EmbeddingKey = tuple[str, str]


@dataclass(frozen=True, slots=True)
class EmbedReply:
    """Vectors in input order and the server's prompt-token count."""

    vectors: tuple[tuple[float, ...], ...]
    prompt_tokens: int


@dataclass(frozen=True, slots=True)
class TextGroup:
    """One embedding input and every chunk sharing its text and header hashes."""

    text: str
    chunks: tuple[chunker.NewChunk, ...]
    header_hash: str
    header_bytes: int


class GenerationRecord(Protocol):
    """Read the immutable scope and commit dense state and ledger rows together."""

    def read(self, name: str) -> lexical.Generation | None: ...
    def resume(self, name: str) -> None: ...
    def fail(self, name: str, reason: str) -> None: ...
    def scope_total(self, collection: str, source: str, snapshot: date, courts: Sequence[str], pipeline: str, limit: int | None = None) -> int: ...
    def chunk_counts(self, doc_ids: Sequence[str], pipeline: str) -> Mapping[str, int]: ...
    def documents(self, collection: str, source: str, snapshot: date, courts: Sequence[str], limit: int | None = None) -> Iterator[lexical.Document]: ...
    def chunks(self, doc_id: str, pipeline: str) -> tuple[chunker.NewChunk, ...]: ...
    def opinion(self, doc_id: str) -> caselaw.NewOpinion: ...
    def keys_for(self, name: str, hashes: Sequence[str]) -> dict[str, lexical.TextKeys]: ...
    def ledger_rows(self, space: str, collection: str, pairs: Sequence[EmbeddingKey]) -> tuple[LedgerRow, ...]: ...
    def start(self, name: str, counts: DenseCounts) -> None: ...
    def progress(self, name: str, counts: DenseCounts, inserts: Sequence[LedgerRow] = (), rehomes: Sequence[LedgerRow] = (), documents: Sequence[lexical.Document] = ()) -> DenseCounts: ...
    def finish(self, name: str, counts: DenseCounts, at: datetime, limited: bool) -> None: ...
    def close(self) -> None: ...


class VectorStore(Protocol):
    """Manage the collection, point presence, vector copies, and its optimizer."""

    def info(self, name: str) -> Mapping[str, Any] | None: ...
    def create(self, name: str, size: int) -> None: ...
    def ensure_indexes(self, name: str) -> None: ...
    def set_indexing(self, name: str, threshold: int) -> None: ...
    def present(self, name: str, ids: Sequence[str]) -> dict[str, lexical.TextKeys | None]: ...
    def retrieve(self, name: str, ids: Sequence[str]) -> dict[str, tuple[float, ...]]: ...
    def upsert(self, name: str, points: Sequence[Point]) -> None: ...
    def set_payload(self, name: str, ids: Sequence[str], payload: Mapping[str, str | bool]) -> None: ...
    def wait_green(self, name: str, progress: Callable[[int], None]) -> Mapping[str, Any]: ...
    def close(self) -> None: ...


class Embedder(Protocol):
    """Embed canonical slices with optional headers under one model and vector width."""

    def embed(self, texts: Sequence[str]) -> EmbedReply: ...
    def close(self) -> None: ...


class Pace(Protocol):
    """Wait before a writer submits an embedding request."""

    def wait_before(self) -> None: ...


class NoBackOff:
    """The shipped pacing policy permits each request immediately."""

    def wait_before(self) -> None:
        pass


def point_id(chunk_id: str) -> str:
    """Return the canonical UUID made from the chunk id's first 32 hex digits."""

    return str(uuid.UUID(hex=chunk_id[:32]))


def payload_for(
    chunk: chunker.NewChunk, opinion: caselaw.NewOpinion,
    geography: Mapping[str, treatment.Geography],
    keys: lexical.TextKeys,
) -> dict[str, str | bool]:
    """Project only the chunk id and record-derived filter keys."""

    payload: dict[str, str | bool] = {
        "chunk_id": chunk.chunk_id, "court": opinion.court,
        "decided_date": datetime.combine(opinion.decided_date, datetime.min.time(), UTC).isoformat(),
        "precedential": opinion.precedential, "section_type": chunk.section_type,
        "dupe_cluster": keys.dupe_cluster, "boilerplate": keys.boilerplate,
    }
    circuit = geography[opinion.court].circuit
    if circuit is not None:
        payload["circuit"] = circuit
    return payload


def group_by_hash(chunks_with_text: Sequence[tuple[chunker.NewChunk, str, str, str]]) -> tuple[TextGroup, ...]:
    """Keep the first representative of each text and header pair in input order."""

    groups: dict[EmbeddingKey, tuple[str, int, list[chunker.NewChunk]]] = {}
    for chunk, text, header_text, header_hash in chunks_with_text:
        pair = (chunk.content_hash, header_hash)
        if pair not in groups:
            groups[pair] = (header.embedding_input(header_text, text), len(header_text.encode("utf-8")), [])
        groups[pair][2].append(chunk)
    return tuple(TextGroup(text, tuple(chunks), header_hash, header_bytes)
                 for (_, header_hash), (text, header_bytes, chunks) in groups.items())


def pack_requests(representatives: Sequence[TextGroup]) -> tuple[tuple[TextGroup, ...], ...]:
    """Pack texts greedily under both batch bounds, refusing an overlong text."""

    requests: list[tuple[TextGroup, ...]] = []
    batch: list[TextGroup] = []
    tokens = 0
    for representative in representatives:
        count = max(chunk.token_count for chunk in representative.chunks) + representative.header_bytes
        if count > EMBED_TEXT_TOKEN_CAP:
            raise DenseFailure("chunk-too-long")
        if batch and (len(batch) >= EMBED_BATCH_TEXTS or tokens + count > EMBED_BATCH_TOKENS):
            requests.append(tuple(batch))
            batch, tokens = [], 0
        batch.append(representative)
        tokens += count
    if batch:
        requests.append(tuple(batch))
    return tuple(requests)


def _contains(reported: object, expected: Mapping[str, Any]) -> bool:
    if not isinstance(reported, Mapping):
        return False
    for key, value in expected.items():
        actual = reported.get(key)
        if isinstance(value, Mapping):
            if not _contains(actual, value):
                return False
        elif type(actual) is not type(value) or actual != value:
            return False
    return True


def config_matches(reported: Mapping[str, Any], dimensions: int) -> bool:
    """Compare the release's vector and graph keys while allowing store defaults."""

    return _contains(reported, {
        "params": {"vectors": {"size": dimensions, **COLLECTION_CONFIG["vectors"]}},
        "hnsw_config": COLLECTION_CONFIG["hnsw_config"],
        "quantization_config": COLLECTION_CONFIG["quantization_config"],
    })


DOCUMENTS_SQL: Final = lexical.DOCUMENTS_SQL + " LIMIT %s"
SCOPE_TOTAL_SQL: Final = (
    "SELECT COUNT(*) FROM chunks AS c JOIN (" + DOCUMENTS_SQL + ") AS scope "
    "ON scope.doc_id = c.doc_id WHERE c.pipeline = %s"
)
CHUNK_COUNTS_SQL: Final = (
    "SELECT doc_id, COUNT(*) FROM chunks WHERE doc_id = ANY(%s) AND pipeline = %s GROUP BY doc_id"
)
MANIFEST_INSERT_SQL: Final = (
    "INSERT INTO generation_documents (gen_id, source_id, canonical_text_sha256, doc_id) "
    "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING"
)
LEDGER_ROWS_SQL: Final = (
    "SELECT e.content_hash, e.header_hash, e.gen_id, e.point_id FROM chunk_embeddings AS e "
    "JOIN index_generations AS g ON g.gen_id = e.gen_id "
    "WHERE e.embedding_space = %s AND g.collection = %s AND (e.content_hash, e.header_hash) IN "
    "(SELECT * FROM unnest(%s::text[], %s::text[]))"
)
LEDGER_INSERT_SQL: Final = (
    "INSERT INTO chunk_embeddings (content_hash, header_hash, embedding_space, gen_id, point_id) "
    "SELECT %s, %s, embedding_space, gen_id, %s FROM index_generations WHERE gen_id = %s "
    "ON CONFLICT DO NOTHING"
)
LEDGER_REHOME_SQL: Final = (
    "UPDATE chunk_embeddings SET gen_id = %s, point_id = %s, embedded_at = now() "
    "WHERE content_hash = %s AND header_hash = %s AND embedding_space = "
    "(SELECT embedding_space FROM index_generations WHERE gen_id = %s)"
)
LEDGER_MATTERS_REHOME_SQL: Final = LEDGER_REHOME_SQL + (
    " AND EXISTS (SELECT 1 FROM index_generations AS home WHERE home.gen_id = chunk_embeddings.gen_id "
    f"AND home.collection = '{matterslayout.COLLECTION_NAME}' AND home.embedding_space = chunk_embeddings.embedding_space)"
)
START_SQL: Final = (
    "UPDATE index_generations SET counts = (counts - %s::text[]) || %s::jsonb WHERE gen_id = %s"
)
PROGRESS_SQL: Final = "UPDATE index_generations SET counts = counts || %s::jsonb WHERE gen_id = %s"
FINISH_SQL: Final = (
    "UPDATE index_generations SET counts = counts || %s::jsonb, dense_built_at = %s, "
    "built_at = CASE WHEN lexical_built_at IS NOT NULL THEN COALESCE(built_at, %s) ELSE NULL END, "
    "state = CASE WHEN state = 'building' AND lexical_built_at IS NOT NULL THEN 'built' ELSE state END "
    "WHERE gen_id = %s"
)


class PsycopgGenerations(lexical.PsycopgGenerations):
    """Reuse generation reads and connections, adding atomic dense ledger writes."""

    def scope_total(
        self, collection: str, source: str, snapshot: date, courts: Sequence[str],
        pipeline: str, limit: int | None = None,
    ) -> int:
        rows = self._run(SCOPE_TOTAL_SQL, (collection, source, snapshot, list(courts), limit, pipeline), read=True, corpus=True)
        if len(rows) != 1 or type(rows[0][0]) is not int or rows[0][0] < 0:
            raise DenseFailure("database")
        return rows[0][0]

    def documents(
        self, collection: str, source: str, snapshot: date, courts: Sequence[str],
        limit: int | None = None,
    ) -> Iterator[lexical.Document]:
        connection = self._connection(corpus=True)
        try:
            with connection.cursor(name="dense_documents") as cursor:
                cursor.itersize = DOCUMENT_BATCH_SIZE
                cursor.execute(DOCUMENTS_SQL, (collection, source, snapshot, list(courts), limit))
                for row in cursor:
                    yield lexical.Document(*row)
            connection.commit()
        except psycopg.Error as exc:
            with suppress(psycopg.Error):
                connection.rollback()
            raise DenseFailure("database", error=type(exc).__name__) from exc

    def chunk_counts(self, doc_ids: Sequence[str], pipeline: str) -> Mapping[str, int]:
        rows = self._run(CHUNK_COUNTS_SQL, (list(doc_ids), pipeline), read=True, corpus=True)
        return dict(rows)

    def ledger_rows(self, space: str, collection: str, pairs: Sequence[EmbeddingKey]) -> tuple[LedgerRow, ...]:
        content_hashes = [content_hash for content_hash, _ in pairs]
        header_hashes = [header_hash for _, header_hash in pairs]
        rows = self._run(LEDGER_ROWS_SQL, (space, collection, content_hashes, header_hashes), read=True)
        return tuple(LedgerRow(row[0], row[1], row[2], str(row[3])) for row in rows)

    def _write(
        self, name: str, counts: DenseCounts, statements: Sequence[tuple[str, tuple[object, ...]]],
        documents: Sequence[lexical.Document],
    ) -> DenseCounts:
        connection = self._connection()
        try:
            with connection.cursor() as cursor:
                for sql, parameters in statements:
                    cursor.execute(sql, parameters)
                inserted = 0
                for document in documents:
                    cursor.execute(MANIFEST_INSERT_SQL, (
                        name, source_id(document.source, document.opinion_id),
                        document.canonical_text_sha256, document.doc_id,
                    ))
                    inserted += cursor.rowcount
                updated = replace(counts, dense_manifest=counts.dense_manifest + inserted)
                cursor.execute(PROGRESS_SQL, (json.dumps(asdict(updated)), name))
            connection.commit()
            return updated
        except psycopg.Error as exc:
            with suppress(psycopg.Error):
                connection.rollback()
            raise DenseFailure("database", error=type(exc).__name__) from exc

    def start(self, name: str, counts: DenseCounts) -> None:
        self._run(START_SQL, (list(DENSE_COUNT_KEYS), json.dumps(asdict(counts)), name))

    # Dense progress replaces the lexical counter contract on the shared record.
    def progress(self, name: str, counts: DenseCounts, inserts: Sequence[LedgerRow] = (), rehomes: Sequence[LedgerRow] = (), documents: Sequence[lexical.Document] = ()) -> DenseCounts:  # type: ignore[override]
        return self._write(name, counts, [
            *((LEDGER_INSERT_SQL, (row.content_hash, row.header_hash, row.point_id, row.gen_id)) for row in inserts),
            *((LEDGER_REHOME_SQL, (row.gen_id, row.point_id, row.content_hash, row.header_hash, row.gen_id)) for row in rehomes),
        ], documents)

    # Dense finish records a vector timestamp and limit instead of lexical bytes.
    def finish(self, name: str, counts: DenseCounts, at: datetime, limited: bool) -> None:  # type: ignore[override]
        if limited:
            self._run(PROGRESS_SQL, (json.dumps(asdict(counts)), name))
        else:
            self._run(FINISH_SQL, (json.dumps(asdict(counts)), at, at, name))


def _canonical_id(value: object) -> str:
    if not isinstance(value, str):
        raise DenseFailure("store", error="InvalidPointId")
    try:
        return str(uuid.UUID(value))
    except ValueError as exc:
        raise DenseFailure("store", error="InvalidPointId") from exc


def _vector(value: object, reason: str, *, dimensions: int | None = None) -> tuple[float, ...]:
    if not isinstance(value, list) or not 0 < len(value) <= DIMENSIONS_MAX or dimensions is not None and len(value) != dimensions:
        raise DenseFailure(reason, error="InvalidVector")
    try:
        if any(type(number) not in (int, float) or not math.isfinite(number) for number in value):
            raise DenseFailure(reason, error="InvalidVector")
        return tuple(float(number) for number in value)
    except OverflowError as exc:
        raise DenseFailure(reason, error="InvalidVector") from exc


def _remaining(cutoff: float, monotonic: Callable[[], float], reason: str, wait: float = 0.0) -> float:
    left = cutoff - monotonic()
    if left <= wait:
        raise DenseFailure(reason, error="Deadline")
    return left


def _timeout(bounds: httpx.Timeout, left: float) -> httpx.Timeout:
    def cap(seconds: float | None) -> float:
        return left if seconds is None else min(left, seconds)

    return httpx.Timeout(
        connect=cap(bounds.connect), read=cap(bounds.read),
        write=cap(bounds.write), pool=cap(bounds.pool),
    )


class HttpxVectorStore:
    """Bounded Qdrant requests with endpoint-specific completion checks."""

    def __init__(
        self, worker_settings: settings.Settings | None = None, *,
        transport: httpx.BaseTransport | None = None, sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic, cutoff: float | None = None,
    ) -> None:
        try:
            configuration = worker_settings or settings.load_settings()
            self._client = httpx.Client(
                base_url=configuration.qdrant_url, headers={"api-key": settings.qdrant_key(configuration)},
                timeout=HTTP_TIMEOUT, follow_redirects=False, transport=transport,
            )
        except settings.WorkerSettingsError as exc:
            raise DenseFailure("local", error=type(exc).__name__) from exc
        self._sleep, self._monotonic, self._cutoff = sleep, monotonic, cutoff

    def _request(self, method: str, path: str, *, absent: bool = False, **kwargs: Any) -> httpx.Response:
        for attempt in range(len(RETRY_WAITS) + 1):
            if self._cutoff is not None:
                kwargs["timeout"] = _timeout(HTTP_TIMEOUT, _remaining(self._cutoff, self._monotonic, "store"))
            try:
                response = self._client.request(method, path, **kwargs)
            except httpx.HTTPError as exc:
                raise DenseFailure("store", error=type(exc).__name__, kind=lexical.transport_kind(exc)) from exc
            busy = response.status_code in {429, 503}
            if busy and attempt < len(RETRY_WAITS):
                response.close()
                if self._cutoff is not None:
                    _remaining(self._cutoff, self._monotonic, "store", RETRY_WAITS[attempt])
                self._sleep(RETRY_WAITS[attempt])
                continue
            if not (200 <= response.status_code < 300 or absent and response.status_code == 404):
                raise DenseFailure(
                    "store", error=f"HttpStatus{response.status_code // 100}xx", kind="busy" if busy else "rejected",
                )
            return response
        raise AssertionError("bounded request loop ended without a response")

    @staticmethod
    def _result(response: httpx.Response) -> Any:
        try:
            value = response.json()
        except ValueError as exc:
            raise DenseFailure("store", error="InvalidReply") from exc
        if not isinstance(value, dict) or value.get("status") != "ok" or "result" not in value:
            raise DenseFailure("store", error="InvalidReply")
        return value["result"]

    @staticmethod
    def _collection_name(name: object) -> str:
        if (
            not isinstance(name, str) or name in {".", ".."}
            or re.fullmatch(r"[A-Za-z0-9._-]+", name) is None
        ):
            raise DenseFailure("store", error="InvalidCollectionName")
        return name

    def collection_names(self) -> tuple[str, ...]:
        """Read the store's collection names in sorted order."""

        result = self._result(self._request("GET", "/collections"))
        collections = result.get("collections") if isinstance(result, dict) else None
        if not isinstance(collections, list):
            raise DenseFailure("store", error="InvalidCollections")
        return tuple(sorted({
            self._collection_name(entry.get("name") if isinstance(entry, dict) else None)
            for entry in collections
        }))

    def point_count(self, name: str) -> int | None:
        """Read a collection's exact point count, or None when it is absent."""

        checked = self._collection_name(name)
        response = self._request("POST", f"/collections/{checked}/points/count", absent=True, json={
            "exact": True,
        })
        if response.status_code == 404:
            return None
        result = self._result(response)
        count = result.get("count") if isinstance(result, dict) else None
        if type(count) is not int or count < 0:
            raise DenseFailure("store", error="InvalidCount")
        return count

    def info(self, name: str) -> Mapping[str, Any] | None:
        response = self._request("GET", f"/collections/{name}", absent=True)
        if response.status_code == 404:
            return None
        result = self._result(response)
        if not isinstance(result, dict):
            raise DenseFailure("store", error="InvalidInfo")
        config = result.get("config")
        optimizer = result.get("optimizer_status")
        valid_optimizer = optimizer == "ok" or isinstance(optimizer, dict) and isinstance(optimizer.get("error"), str)
        if (
            result.get("status") not in ("green", "yellow", "grey", "red") or not valid_optimizer
            or any(type(result.get(key)) is not int or result[key] < 0 for key in ("points_count", "indexed_vectors_count"))
            or not isinstance(result.get("payload_schema"), dict)
            or not isinstance(config, dict)
        ):
            raise DenseFailure("store", error="InvalidInfo")
        try:
            vectors = config["params"]["vectors"]
            threshold = config["optimizer_config"]["indexing_threshold"]
            valid_config = (
                isinstance(vectors, dict) and type(vectors.get("size")) is int and vectors["size"] > 0
                and isinstance(vectors.get("distance"), str)
                and (vectors.get("datatype") is None or isinstance(vectors["datatype"], str))
                and (vectors.get("on_disk") is None or type(vectors["on_disk"]) is bool)
                and isinstance(config["hnsw_config"], dict)
                and (config.get("quantization_config") is None or isinstance(config["quantization_config"], dict))
                and type(threshold) is int and threshold >= 0
            )
        except (KeyError, TypeError):
            valid_config = False
        if not valid_config:
            raise DenseFailure("store", error="InvalidInfo")
        return result

    def create(self, name: str, size: int) -> None:
        result = self._result(self._request("PUT", f"/collections/{name}", json={
            **COLLECTION_CONFIG, "vectors": {"size": size, **COLLECTION_CONFIG["vectors"]},
        }))
        if result is not True:
            raise DenseFailure("store", error="UnconfirmedCreation")

    def ensure_indexes(self, name: str) -> None:
        for field, schema in PAYLOAD_INDEXES.items():
            result = self._result(self._request("PUT", f"/collections/{name}/index", params={"wait": "true"}, json={
                "field_name": field, "field_schema": schema,
            }))
            self._completed(result)

    def set_indexing(self, name: str, threshold: int) -> None:
        self._patch_optimizer(name, {"indexing_threshold": threshold})

    def _patch_optimizer(self, name: str, config: Mapping[str, int]) -> None:
        result = self._result(self._request("PATCH", f"/collections/{name}", json={"optimizers_config": config}))
        if result is not True:
            raise DenseFailure("store", error="UnconfirmedOptimizer")

    @staticmethod
    def _completed(result: object) -> None:
        if not isinstance(result, dict) or result.get("status") != "completed":
            raise DenseFailure("store", error="IncompleteOperation")

    def _points(
        self, name: str, ids: Sequence[str], *, vectors: bool,
    ) -> dict[str, tuple[float, ...] | lexical.TextKeys | None]:
        found: dict[str, tuple[float, ...] | lexical.TextKeys | None] = {}
        bound = RETRIEVE_BATCH if vectors else PRESENCE_BATCH
        for start in range(0, len(ids), bound):
            selected = [_canonical_id(identifier) for identifier in ids[start:start + bound]]
            response = self._request("POST", f"/collections/{name}/points", absent=vectors, json={
                "ids": selected, "with_payload": False if vectors else ["dupe_cluster", "boilerplate"], "with_vector": vectors,
            })
            if response.status_code == 404:
                return {}
            result = self._result(response)
            if not isinstance(result, list) or len(result) > len(selected):
                raise DenseFailure("store", error="InvalidPoints")
            seen: set[str] = set()
            for row in result:
                if not isinstance(row, dict):
                    raise DenseFailure("store", error="InvalidPoints")
                identifier = _canonical_id(row.get("id"))
                if identifier not in selected or identifier in seen:
                    raise DenseFailure("store", error="InvalidPoints")
                seen.add(identifier)
                if vectors:
                    found[identifier] = _vector(row.get("vector"), "store")
                else:
                    payload = row.get("payload", {})
                    if not isinstance(payload, dict):
                        raise DenseFailure("store", error="InvalidPoints")
                    cluster_id, boilerplate = payload.get("dupe_cluster"), payload.get("boilerplate")
                    found[identifier] = (
                        lexical.TextKeys(cluster_id, boilerplate)
                        if isinstance(cluster_id, str) and type(boilerplate) is bool else None
                    )
        return found

    def present(self, name: str, ids: Sequence[str]) -> dict[str, lexical.TextKeys | None]:
        return cast(dict[str, lexical.TextKeys | None], self._points(name, ids, vectors=False))

    def retrieve(self, name: str, ids: Sequence[str]) -> dict[str, tuple[float, ...]]:
        return cast(dict[str, tuple[float, ...]], self._points(name, ids, vectors=True))

    def upsert(self, name: str, points: Sequence[Point]) -> None:
        result = self._result(self._request("PUT", f"/collections/{name}/points", params={"wait": "true"}, json={
            "points": [asdict(point) for point in points],
        }))
        self._completed(result)

    @staticmethod
    def _filter(terms: Mapping[str, str]) -> dict[str, Any]:
        return {"must": [{"key": key, "match": {"value": value}} for key, value in terms.items()]}

    def count(self, name: str, terms: Mapping[str, str], *, absent: bool = False) -> int:
        """Read the exact count of points matching every payload term."""

        response = self._request("POST", f"/collections/{name}/points/count", absent=absent, json={
            "filter": self._filter(terms), "exact": True,
        })
        if response.status_code == 404:
            return 0
        result = self._result(response)
        count = result.get("count") if isinstance(result, dict) else None
        if type(count) is not int or count < 0:
            raise DenseFailure("store", error="InvalidCount")
        return count

    def matter_points(self, name: str, kb_id: str, size: int) -> Iterator[lexical.MatterPoint]:
        """Scroll one tenant by point id with only its grouping fields."""

        if size <= 0:
            raise ValueError("page size must be positive")
        body: dict[str, Any] = {
            "filter": self._filter({"kb_id": kb_id}), "limit": size,
            "with_payload": lexical.MATTER_FIELDS, "with_vector": False,
        }
        previous = ""
        while True:
            result = self._result(self._request("POST", f"/collections/{name}/points/scroll", json=body))
            if (not isinstance(result, dict) or "next_page_offset" not in result
                    or not isinstance(result.get("points"), list) or len(result["points"]) > size):
                raise DenseFailure("store", error="InvalidScrollReply")
            for row in result["points"]:
                if not isinstance(row, dict):
                    raise DenseFailure("store", error="InvalidScrollReply")
                try:
                    point = lexical.MatterPoint.parse(_canonical_id(row.get("id")), row.get("payload"), kb_id)
                except ValueError as exc:
                    raise DenseFailure("store", error="InvalidScrollReply") from exc
                if point.point_id <= previous:
                    raise DenseFailure("store", error="InvalidScrollReply")
                previous = point.point_id
                yield point
            offset = result["next_page_offset"]
            if offset is None:
                return
            cursor = _canonical_id(offset)
            if not result["points"] or cursor <= previous:
                raise DenseFailure("store", error="InvalidScrollReply")
            body["offset"] = cursor

    def delete_matching(self, name: str, terms: Mapping[str, str], *, absent: bool = False) -> None:
        """Delete matching points and wait for the operation to complete."""

        response = self._request("POST", f"/collections/{name}/points/delete", absent=absent,
                                 params={"wait": "true"}, json={"filter": self._filter(terms)})
        if response.status_code != 404:
            self._completed(self._result(response))

    def keyless_ids(self, name: str, doc_id: str, *, absent: bool = False) -> dict[str, str | None]:
        """Read keyless points in id order, retaining even those with an unusable hash."""

        conditions = self._filter({"doc_id": doc_id})
        conditions["must"].append({"is_empty": {"key": "kb_id"}})
        body: dict[str, Any] = {
            "filter": conditions, "limit": PRESENCE_BATCH, "with_payload": ["dupe_cluster"], "with_vector": False,
        }
        ids: dict[str, str | None] = {}
        while True:
            response = self._request("POST", f"/collections/{name}/points/scroll", absent=absent, json=body)
            if response.status_code == 404:
                return {}
            result = self._result(response)
            points = result.get("points") if isinstance(result, dict) else None
            if not isinstance(points, list) or len(points) > PRESENCE_BATCH or "next_page_offset" not in result:
                raise DenseFailure("store", error="InvalidPoints")
            for point in points:
                identifier = _canonical_id(point.get("id") if isinstance(point, dict) else None)
                if (ids and identifier <= next(reversed(ids))) or identifier < body.get("offset", ""):
                    raise DenseFailure("store", error="InvalidPoints")
                payload = point.get("payload")
                digest = payload.get("dupe_cluster") if isinstance(payload, dict) else None
                ids[identifier] = digest if isinstance(digest, str) and re.fullmatch(staging.DIGEST_PATTERN, digest) else None
            if result["next_page_offset"] is None:
                return ids
            offset = _canonical_id(result["next_page_offset"])
            if not points or offset <= next(reversed(ids)):
                raise DenseFailure("store", error="InvalidPoints")
            body["offset"] = offset

    def delete_ids(self, name: str, ids: Sequence[str], *, absent: bool = False) -> None:
        """Wait for each bounded deletion by point id."""

        for start in range(0, len(ids), PRESENCE_BATCH):
            selected = [_canonical_id(identifier) for identifier in ids[start:start + PRESENCE_BATCH]]
            response = self._request("POST", f"/collections/{name}/points/delete", absent=absent,
                                     params={"wait": "true"}, json={"points": selected})
            if response.status_code == 404:
                return
            self._completed(self._result(response))

    def set_payload(self, name: str, ids: Sequence[str], payload: Mapping[str, str | bool]) -> None:
        for start in range(0, len(ids), PRESENCE_BATCH):
            selected = [_canonical_id(identifier) for identifier in ids[start:start + PRESENCE_BATCH]]
            result = self._result(self._request("POST", f"/collections/{name}/points/payload", params={"wait": "true"}, json={
                "payload": dict(payload), "points": selected,
            }))
            self._completed(result)

    def wait_green(self, name: str, progress: Callable[[int], None]) -> Mapping[str, Any]:
        last_progress = self._monotonic()
        last_trigger = last_progress - GREY_TRIGGER_SECONDS
        previous_green = False
        while True:
            info = self.info(name)
            if info is None or info["status"] == "red" or info["optimizer_status"] != "ok":
                raise DenseFailure("store", error="OptimizerFailure")
            now = self._monotonic()
            if now - last_progress >= LOG_SECONDS:
                progress(info["indexed_vectors_count"])
                last_progress = now
            if info["status"] == "grey" and now - last_trigger >= GREY_TRIGGER_SECONDS:
                self._patch_optimizer(name, {})
                last_trigger = now
            green = info["status"] == "green"
            if green and previous_green:
                return info
            previous_green = green
            self._sleep(POLL_SECONDS)

    def close(self) -> None:
        self._client.close()


class HttpxEmbedder:
    """Embed canonical slices with checked order, width, and token accounting."""

    def __init__(
        self, served_model: str, dimensions: int, worker_settings: settings.Settings | None = None, *,
        transport: httpx.BaseTransport | None = None, sleep: Callable[[float], None] = time.sleep,
        retry_waits: Sequence[float] = EMBED_RETRY_WAITS,
        monotonic: Callable[[], float] = time.monotonic, cutoff: float | None = None,
    ) -> None:
        if (
            not isinstance(served_model, str) or re.fullmatch(SERVED_MODEL_PATTERN, served_model) is None
            or type(dimensions) is not int or not 0 < dimensions <= DIMENSIONS_MAX
        ):
            raise DenseFailure("invalid")
        try:
            configuration = worker_settings or settings.load_settings()
            self._client = httpx.Client(
                base_url=configuration.embed_url, headers={"Authorization": f"Bearer {settings.embed_key(configuration)}"},
                timeout=EMBED_TIMEOUT, follow_redirects=False, transport=transport,
            )
        except settings.WorkerSettingsError as exc:
            raise DenseFailure("local", error=type(exc).__name__) from exc
        self._retry_waits, self._monotonic, self._cutoff = retry_waits, monotonic, cutoff
        self._served_model, self._dimensions, self._sleep = served_model, dimensions, sleep

    def embed(self, texts: Sequence[str]) -> EmbedReply:
        if not texts:
            return EmbedReply((), 0)
        for attempt in range(len(self._retry_waits) + 1):
            if attempt:
                wait = self._retry_waits[attempt - 1]
                if self._cutoff is not None:
                    _remaining(self._cutoff, self._monotonic, "embed", wait)
                self._sleep(wait)
            timeout = EMBED_TIMEOUT
            if self._cutoff is not None:
                timeout = _timeout(timeout, _remaining(self._cutoff, self._monotonic, "embed"))
            try:
                response = self._client.post("/v1/embeddings", timeout=timeout, json={"model": self._served_model, "input": list(texts)})
            except httpx.TransportError as exc:
                if attempt == len(self._retry_waits):
                    raise DenseFailure("embed", error=type(exc).__name__) from exc
                continue
            except httpx.HTTPError as exc:
                raise DenseFailure("embed", error=type(exc).__name__) from exc
            if response.status_code in {429, 503} and attempt < len(self._retry_waits):
                response.close()
                continue
            if not 200 <= response.status_code < 300:
                raise DenseFailure("embed", error=f"HttpStatus{response.status_code // 100}xx")
            return self._reply(response, len(texts))
        raise AssertionError("bounded embed loop ended without a response")

    def _reply(self, response: httpx.Response, count: int) -> EmbedReply:
        try:
            value = response.json()
            data, tokens = value["data"], value["usage"]["prompt_tokens"]
        except (ValueError, KeyError, TypeError) as exc:
            raise DenseFailure("embed", error="InvalidReply") from exc
        if not isinstance(data, list) or len(data) != count or type(tokens) is not int or tokens < 0:
            raise DenseFailure("embed", error="InvalidReply")
        vectors: list[tuple[float, ...]] = []
        for index, row in enumerate(data):
            if not isinstance(row, dict) or type(row.get("index")) is not int or row["index"] != index:
                raise DenseFailure("embed", error="InvalidOrder")
            vectors.append(_vector(row.get("embedding"), "embed", dimensions=self._dimensions))
        return EmbedReply(tuple(vectors), tokens)

    def close(self) -> None:
        self._client.close()


@dataclass(frozen=True, slots=True)
class _WriteOutcome:
    """One awaited request's ledger operations and counters."""

    inserts: tuple[LedgerRow, ...]
    rehomes: tuple[LedgerRow, ...]
    texts: int
    tokens: int
    points: int


@dataclass(slots=True)
class _Progress:
    """Main-thread counts, durable progress, and bounded log cadence."""

    name: str
    job: int
    record: GenerationRecord
    started: float
    monotonic: Callable[[], float]
    counts: DenseCounts
    last_log: float | None = None

    def elapsed(self, counts: DenseCounts) -> DenseCounts:
        return replace(counts, dense_seconds=round(max(0.0, self.monotonic() - self.started)))

    def commit(
        self, counts: DenseCounts, inserts: Sequence[LedgerRow] = (), rehomes: Sequence[LedgerRow] = (),
        documents: Sequence[lexical.Document] = (),
    ) -> None:
        now = self.monotonic()
        updated = replace(counts, dense_seconds=round(max(0.0, now - self.started)))
        if not updated.dense_hour_seconds and now - self.started >= HOUR_SECONDS:
            updated = replace(updated, dense_hour_seconds=updated.dense_seconds,
                              dense_hour_tokens=updated.dense_tokens,
                              dense_hour_written=updated.dense_copied + updated.dense_embedded)
        self.counts = self.record.progress(self.name, updated, inserts, rehomes, documents)
        self.log()

    def log(self, *, final: bool = False, reason: str | None = None) -> None:
        now = self.monotonic()
        previous = self.started if self.last_log is None else self.last_log
        if reason is None and now - previous < LOG_SECONDS and not (final and self.last_log is None):
            return
        logger.info("job_id=%s generation=%s%s %s", self.job, self.name,
                    f" reason={reason}" if reason is not None else "",
                    " ".join(f"{key}={value}" for key, value in asdict(self.counts).items()))
        self.last_log = now


def _parse_inputs(inputs: Mapping[str, object]) -> tuple[lexical.Inputs, str, int, int | None, str | None]:
    if not isinstance(inputs, Mapping):
        raise DenseFailure("invalid")
    values = dict(inputs)
    served_model = values.pop("served_model", None)
    dimensions = values.pop("dimensions", None)
    limit = values.pop("limit", None)
    header_id = values.pop("header", None)
    if (
        not isinstance(served_model, str) or re.fullmatch(SERVED_MODEL_PATTERN, served_model) is None
        or type(dimensions) is not int or not 0 < dimensions <= DIMENSIONS_MAX
        or limit is not None and (type(limit) is not int or limit < 1)
        or header_id is not None and (
            not isinstance(header_id, str) or re.fullmatch(header.HEADER_ID_PATTERN, header_id) is None
            or header_id not in header.HEADERS
        )
    ):
        raise DenseFailure("invalid")
    try:
        parsed = lexical.parse_inputs(values)
    except lexical.LexicalFailure as exc:
        raise DenseFailure("invalid", error=exc.error) from exc
    if header.header_for_space(parsed.embedding_space) != header_id:
        raise DenseFailure("invalid")
    return parsed, served_model, dimensions, cast(int | None, limit), header_id


def _embed_request(
    name: str, groups: Sequence[TextGroup], existing: Mapping[EmbeddingKey, LedgerRow],
    payloads: Mapping[str, Mapping[str, str | bool]], store: VectorStore, embedder: Embedder, pace: Pace,
) -> _WriteOutcome:
    pace.wait_before()
    try:
        reply = embedder.embed([group.text for group in groups])
    except httpx.HTTPError as exc:
        raise DenseFailure("embed", error=type(exc).__name__) from exc
    points: list[Point] = []
    inserts: list[LedgerRow] = []
    rehomes: list[LedgerRow] = []
    for group, vector in zip(groups, reply.vectors, strict=True):
        for chunk in group.chunks:
            points.append(Point(point_id(chunk.chunk_id), vector, payloads[chunk.chunk_id]))
        first = group.chunks[0]
        pair = (first.content_hash, group.header_hash)
        row = LedgerRow(*pair, name, point_id(first.chunk_id))
        (rehomes if pair in existing else inserts).append(row)
    store.upsert(name, points)
    return _WriteOutcome(tuple(inserts), tuple(rehomes), len(groups), reply.prompt_tokens, len(points))


def _embed_batches(
    pool: ThreadPoolExecutor, name: str, batches: Sequence[tuple[TextGroup, ...]], existing: Mapping[EmbeddingKey, LedgerRow],
    payloads: Mapping[str, Mapping[str, str | bool]], store: VectorStore, embedder: Embedder, pace: Pace,
    progress: _Progress, repairs: Sequence[LedgerRow], present: int, leveled: int,
    documents: Sequence[lexical.Document],
) -> None:
    pending: dict[Future[_WriteOutcome], None] = {}
    remaining = iter(batches)
    failures: list[BaseException] = []
    failure_lock = threading.Lock()
    written = 0

    def write(batch: Sequence[TextGroup]) -> _WriteOutcome:
        try:
            return _embed_request(name, batch, existing, payloads, store, embedder, pace)
        except BaseException as exc:
            with failure_lock:
                if not failures:
                    failures.append(exc)
            raise

    def raise_failure() -> None:
        with failure_lock:
            if failures:
                raise failures[0]

    def submit() -> None:
        raise_failure()
        batch = next(remaining, None)
        if batch is not None:
            pending[pool.submit(write, batch)] = None

    try:
        for _index in range(BULK_WRITERS):
            submit()
        while pending:
            completed, _running = wait(pending, return_when=FIRST_COMPLETED)
            raise_failure()
            for future in tuple(pending):
                if future not in completed:
                    continue
                outcome = future.result()
                written += 1
                progress.commit(replace(
                    progress.counts,
                    dense_present=progress.counts.dense_present + present,
                    dense_leveled=progress.counts.dense_leveled + leveled,
                    dense_embedded=progress.counts.dense_embedded + outcome.points,
                    dense_texts=progress.counts.dense_texts + outcome.texts,
                    dense_tokens=progress.counts.dense_tokens + outcome.tokens,
                    dense_requests=progress.counts.dense_requests + 1,
                ), (*repairs, *outcome.inserts), outcome.rehomes,
                    documents if written == len(batches) else ())
                repairs, present, leveled = (), 0, 0
                del pending[future]
            raise_failure()
            for _index in range(BULK_WRITERS - len(pending)):
                submit()
    finally:
        # Cancel queued work and join running requests before either client closes.
        for future in pending:
            future.cancel()
        if pending:
            wait(pending)


def _fill(
    parsed: lexical.Inputs, limit: int | None, header_id: str | None, record: GenerationRecord, store: VectorStore,
    embedder: Embedder, pace: Pace, store_root: Path, host: BytesHost, progress: _Progress,
) -> None:
    source = parsed.snapshot[:-staging.DATE_SUFFIX_LENGTH]
    snapshot = date.fromisoformat(parsed.snapshot[-10:])
    stream = lexical.selected_documents(
        parsed, record.documents(parsed.collection, source, snapshot, tuple(sorted(parsed.courts)), limit),
    )
    pool = ThreadPoolExecutor(max_workers=BULK_WRITERS)
    failed = False
    try:
        while documents := tuple(itertools.islice(stream, DOCUMENT_BATCH_SIZE)):
            chunks = {document.doc_id: record.chunks(document.doc_id, parsed.pipeline) for document in documents}
            all_chunks = [chunk for rows in chunks.values() for chunk in rows]
            ids = [point_id(chunk.chunk_id) for chunk in all_chunks]
            hashes = tuple(dict.fromkeys(chunk.content_hash for chunk in all_chunks))
            keys = record.keys_for(parsed.name, hashes) if hashes else {}
            present = store.present(parsed.name, ids) if ids else {}
            opinions: dict[str, caselaw.NewOpinion] = {}
            header_texts: dict[str, str] = {}
            pairs: dict[str, EmbeddingKey] = {}
            if header_id is None:
                pairs = {chunk.chunk_id: (chunk.content_hash, header.BARE_HEADER_HASH) for chunk in all_chunks}
            else:
                for doc_id, document_chunks in chunks.items():
                    opinion = record.opinion(doc_id)
                    opinions[doc_id] = opinion
                    for chunk in document_chunks:
                        line = header.compose(header_id, opinion.case_name, opinion.reporter_cites, opinion.docket,
                                              opinion.court, opinion.decided_date, chunk.section_type)
                        header_texts[chunk.chunk_id] = line
                        pairs[chunk.chunk_id] = (chunk.content_hash, header.header_hash(line))
            existing = {(row.content_hash, row.header_hash): row for row in record.ledger_rows(
                parsed.embedding_space, parsed.collection, tuple(dict.fromkeys(pairs.values())),
            )}
            repairs: dict[EmbeddingKey, LedgerRow] = {}
            missing: dict[EmbeddingKey, list[chunker.NewChunk]] = {}
            present_count = 0
            levels: dict[lexical.TextKeys, list[str]] = {}
            for chunk in all_chunks:
                identifier = point_id(chunk.chunk_id)
                pair = pairs[chunk.chunk_id]
                if identifier in present:
                    present_count += 1
                    current = keys[chunk.content_hash]
                    if present[identifier] != current:
                        levels.setdefault(current, []).append(identifier)
                    if pair not in existing:
                        repairs.setdefault(pair, LedgerRow(*pair, parsed.name, identifier))
                else:
                    missing.setdefault(pair, []).append(chunk)
            # Group matching pairs by generation for one retrieval per home.
            homes: dict[str, dict[EmbeddingKey, LedgerRow]] = {}
            for pair in missing:
                if pair in existing:
                    row = existing[pair]
                    homes.setdefault(row.gen_id, {})[pair] = row
            copied: dict[EmbeddingKey, tuple[float, ...]] = {}
            for home, rows in homes.items():
                vectors = store.retrieve(home, [row.point_id for row in rows.values()])
                for pair, row in rows.items():
                    vector = vectors.get(_canonical_id(row.point_id))
                    if vector is not None:
                        copied[pair] = vector
            payloads: dict[str, Mapping[str, str | bool]] = {}
            slices: list[tuple[chunker.NewChunk, str, str, str]] = []
            for document in documents:
                absent = [chunk for chunk in chunks[document.doc_id] if point_id(chunk.chunk_id) not in present]
                if not absent:
                    continue
                opinion = record.opinion(document.doc_id) if header_id is None else opinions[document.doc_id]
                for chunk in absent:
                    payloads[chunk.chunk_id] = payload_for(chunk, opinion, parsed.courts, keys[chunk.content_hash])
                fresh = [chunk for chunk in absent if pairs[chunk.chunk_id] not in copied]
                if fresh:
                    text = lexical.canonical_text(document, store_root, host)
                    slices.extend((chunk, lexical.slice_for(text, chunk), header_texts.get(chunk.chunk_id, ""),
                                   pairs[chunk.chunk_id][1]) for chunk in fresh)
            # Validate the entire batch before any embedding or point write.
            batches = pack_requests(group_by_hash(slices))
            leveled_count = 0
            for current, identifiers in levels.items():
                store.set_payload(parsed.name, identifiers, asdict(current))
                leveled_count += len(identifiers)
            manifest = tuple(document for document in documents if chunks[document.doc_id])
            if copied:
                points: list[Point] = []
                rehomes: list[LedgerRow] = []
                for pair, vector in copied.items():
                    selected = [Point(point_id(chunk.chunk_id), vector, payloads[chunk.chunk_id])
                                for chunk in missing[pair]]
                    points.extend(selected)
                    if existing[pair].gen_id != parsed.name:
                        rehomes.append(LedgerRow(*pair, parsed.name, selected[0].id))
                store.upsert(parsed.name, points)
                progress.commit(replace(progress.counts,
                                        dense_present=progress.counts.dense_present + present_count,
                                        dense_leveled=progress.counts.dense_leveled + leveled_count,
                                        dense_copied=progress.counts.dense_copied + len(points)),
                                tuple(repairs.values()), tuple(rehomes), manifest if not batches else ())
                repairs, present_count, leveled_count = {}, 0, 0
            if batches:
                _embed_batches(pool, parsed.name, batches, existing, payloads, store, embedder, pace,
                               progress, tuple(repairs.values()), present_count, leveled_count, manifest)
            elif repairs or present_count or leveled_count:
                progress.commit(replace(progress.counts, dense_present=progress.counts.dense_present + present_count,
                                        dense_leveled=progress.counts.dense_leveled + leveled_count),
                                tuple(repairs.values()), documents=manifest)
    except BaseException:
        failed = True
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        close = getattr(stream, "close", None)
        if close is not None:
            if failed:
                with suppress(Exception):
                    close()
            else:
                close()


def _sample_scope_total(parsed: lexical.Inputs, record: GenerationRecord, limit: int | None = None) -> int:
    """Count kept chunks and close the counting cursor before filling the stores."""

    source = parsed.snapshot[:-staging.DATE_SUFFIX_LENGTH]
    snapshot = date.fromisoformat(parsed.snapshot[-10:])
    stream = lexical.selected_documents(
        parsed, record.documents(parsed.collection, source, snapshot, tuple(sorted(parsed.courts)), limit),
    )
    failed = False
    try:
        total = 0
        while documents := tuple(itertools.islice(stream, DOCUMENT_BATCH_SIZE)):
            total += sum(record.chunk_counts([document.doc_id for document in documents], parsed.pipeline).values())
        return total
    except BaseException:
        failed = True
        raise
    finally:
        close = getattr(stream, "close", None)
        if close is not None:
            if failed:
                with suppress(Exception):
                    close()
            else:
                close()


def build(
    inputs: Mapping[str, object], job: int, record: GenerationRecord, store: VectorStore,
    embedder: Embedder, pace: Pace, store_root: Path = gideon.host.cas.ROOT, *,
    work_root: Path = staging.WORK_ROOT, host: BytesHost | None = None,
    clock: Callable[[], datetime] = lexical.utc_now, monotonic: Callable[[], float] = time.monotonic,
) -> DenseCounts:
    """Fill, resume, or copy a generation's vectors and atomically record progress."""

    progress: _Progress | None = None
    try:
        try:
            parsed, _served_model, dimensions, limit, header_id = _parse_inputs(inputs)
            if type(job) is not int or job < 1:
                raise DenseFailure("invalid")
            progress = _Progress(parsed.name, job, record, monotonic(), monotonic, DenseCounts())
            generation = record.read(parsed.name)
            if generation is None or generation.gen_id != parsed.name or generation.inputs_hash != parsed.inputs_hash or (
                generation.collection, generation.pipeline, generation.embedding_space
            ) != (parsed.collection, parsed.pipeline, parsed.embedding_space):
                raise DenseFailure("generation-mismatch")
            if generation.state not in {"building", "built", "failed"} and not (
                generation.state == "live" and parsed.sample is not None
            ):
                raise DenseFailure("invalid")
            with lexical.generation_lock(work_root / f"{parsed.name}{DENSE_LOCK_SUFFIX}"):
                if generation.state == "failed":
                    record.resume(parsed.name)
                info = store.info(parsed.name)
                if info is None:
                    store.create(parsed.name, dimensions)
                elif not config_matches(info["config"], dimensions):
                    raise DenseFailure("config-mismatch")
                store.ensure_indexes(parsed.name)
                store.set_indexing(parsed.name, FILL_INDEXING_THRESHOLD)
                source = parsed.snapshot[:-staging.DATE_SUFFIX_LENGTH]
                snapshot = date.fromisoformat(parsed.snapshot[-10:])
                scope = (parsed.collection, source, snapshot, tuple(sorted(parsed.courts)), parsed.pipeline)
                if parsed.sample is None:
                    total = record.scope_total(*scope)
                    scope_count = record.scope_total(*scope, limit)
                else:
                    total = _sample_scope_total(parsed, record)
                    scope_count = total if limit is None else _sample_scope_total(parsed, record, limit)
                progress.counts = DenseCounts(dense_total=total, dense_scope=scope_count, dense_limit=limit or 0)
                record.start(parsed.name, progress.counts)
                _fill(parsed, limit, header_id, record, store, embedder, pace, store_root, host or RealHost(), progress)
                store.set_indexing(parsed.name, SHIPPED_INDEXING_THRESHOLD)

                def indexed(count: int) -> None:
                    assert progress is not None
                    progress.commit(replace(progress.counts, dense_indexed=count))

                info = store.wait_green(parsed.name, indexed)
                counts = progress.elapsed(replace(progress.counts, dense_points=info["points_count"],
                                                  dense_indexed=info["indexed_vectors_count"]))
                if not counts.dense_hour_seconds and (limit is not None or monotonic() - progress.started >= HOUR_SECONDS):
                    counts = replace(counts, dense_hour_seconds=counts.dense_seconds,
                                     dense_hour_tokens=counts.dense_tokens,
                                     dense_hour_written=counts.dense_copied + counts.dense_embedded)
                record.finish(parsed.name, counts, clock(), limit is not None)
                progress.counts = counts
                try:
                    record.close()
                finally:
                    try:
                        store.close()
                    finally:
                        embedder.close()
        except lexical.LexicalFailure as exc:
            raise DenseFailure(exc.reason, error=exc.error) from exc
        except psycopg.Error as exc:
            raise DenseFailure("database", error=type(exc).__name__) from exc
        except httpx.HTTPError as exc:
            raise DenseFailure("store", error=type(exc).__name__) from exc
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise DenseFailure("local", error=type(exc).__name__) from exc
    except BaseException as exc:
        if isinstance(exc, DenseFailure):
            name = inputs.get("name") if isinstance(inputs, Mapping) else None
            if isinstance(name, str) and re.fullmatch(lexical.GENERATION_PATTERN, name) is not None and len(name.encode()) < 255:
                if exc.reason != "busy":
                    with suppress(DenseFailure, lexical.LexicalFailure, psycopg.Error, OSError):
                        record.fail(name, exc.reason)
                if type(job) is int and job > 0:
                    if progress is None:
                        progress = _Progress(name, job, record, monotonic(), monotonic, DenseCounts())
                    progress.log(final=True, reason=exc.reason)
        # Cleanup must not replace the first failure or outlive a writer request.
        for client in (record, store, embedder):
            with suppress(DenseFailure, lexical.LexicalFailure, psycopg.Error, httpx.HTTPError, OSError):
                client.close()
        raise
    else:
        assert progress is not None
        progress.log(final=True)
        return progress.counts
