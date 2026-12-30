"""Write keyless matter vectors within the upload's remaining time."""

import logging
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field, replace
from typing import Any, Final

import psycopg

from gideon.host.index import header
from gideon.worker import binding, chunker, dense, lexical, settings

# exempt: mechanics, the finish write of the canonical text and the document rows;
# its expiry loses nothing since the first binding embeds the rest.
FINISH_SHARE_SECONDS: Final = 60
# exempt: mechanics, a poll's interval while the upload waits on its helper.
RECHECK_SECONDS: Final = 0.05
REASONS: Final = binding.BINDING_FAILURE_REASONS | {"deadline", "candidate"}
# Bounds each transaction by the time left, so a statement never outlives the cutoff.
STATEMENT_TIMEOUT_SQL: Final = "SELECT set_config('statement_timeout', %s, true)"
logger = logging.getLogger(__name__)


class _BoundedRecord(binding.PsycopgBindingRecord):
    """The binding record with every transaction bounded by the step's time left."""

    def __init__(self, remaining: Callable[[], float] | None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._remaining = remaining

    def _run(
        self, statements: tuple[tuple[str, tuple[object, ...]], ...], *, read: bool = False,
    ) -> list[tuple[Any, ...]]:
        if self._remaining is None:
            return super()._run(statements, read=read)
        bound = (STATEMENT_TIMEOUT_SQL, (str(max(1, int(self._remaining() * 1000))),))
        return super()._run((bound, *statements), read=read)


@dataclass(frozen=True, slots=True)
class Counts:
    """Distinct texts and acknowledged work when the finish can proceed."""

    texts: int = 0
    embedded: int = 0
    held: int = 0
    points: int = 0
    seconds: float = 0.0
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class Handle:
    """The finish's snapshot and the cleanup available once the writer reached its store."""

    counts: Counts
    _cleanup: Callable[[], bool] | None = field(default=None, repr=False)

    def drop(self) -> bool:
        """Wait for any outstanding write before removing the document's home."""

        return self._cleanup is not None and self._cleanup()


class _Stopped(Exception):
    """The finish needs its share of the deadline."""


class Homes:
    """Build one independent set of clients for each upload attempt."""

    def __init__(
        self, configuration: settings.Settings, *,
        record: Callable[..., binding.BindingRecord] = _BoundedRecord,
        store: Callable[..., binding.VectorStore] = dense.HttpxVectorStore,
        embedder: Callable[..., dense.Embedder] = dense.HttpxEmbedder,
        wait: Callable[[threading.Event, float], bool] = threading.Event.wait,
    ) -> None:
        self.configuration = configuration
        self.record, self.store, self.embedder = record, store, embedder
        self.wait = wait

    def drop(self, doc_id: str) -> bool:
        """List and discard a document's live home with fresh clients and no writer cutoff."""

        try:
            if not binding.HASH_PATTERN.fullmatch(doc_id):
                raise binding.BindingFailure("invalid")
            space = self.configuration.embed_space
            if not space:
                raise binding.BindingFailure("local")
            with ExitStack() as clients:
                record = self.record(None, connect=psycopg.connect, worker_settings=self.configuration)
                clients.callback(record.close)
                target = binding.target(record.generations(), space, require_live=True)
                if target.state != "live":
                    raise binding.BindingFailure("not-live")
                store = self.store(self.configuration)
                clients.callback(store.close)
                ids = store.keyless_ids(target.gen_id, doc_id)
                if ids:
                    record.settle_homes({target.gen_id: ids}, target, {})
                    store.delete_ids(target.gen_id, list(ids))
            return True
        except Exception as exc:  # noqa: BLE001 - cleanup cannot fail the guarded close.
            safe_doc = doc_id if isinstance(doc_id, str) and binding.HASH_PATTERN.fullmatch(doc_id) else "-"
            logger.info("home drop doc_id=%s reason=%s", safe_doc, _reason(exc))
            return False

    @contextmanager
    def __call__(
        self, doc_id: str, job_id: int, chunks: Sequence[chunker.NewChunk], text: str,
        deadline: float, monotonic: Callable[[], float],
    ) -> Iterator[Handle]:
        step = _Step(self, deadline - FINISH_SHARE_SECONDS, monotonic)
        helper: threading.Thread | None = None

        def join() -> None:
            step.stop.set()
            if helper is not None and helper.ident is not None:
                helper.join()

        def drop() -> bool:
            # A helper left behind at the cutoff may reach its store after the yield.
            join()
            return step.built_store and self.drop(doc_id)

        try:
            try:
                started = monotonic()
                helper = threading.Thread(target=step.run, args=(doc_id, chunks, text))
                helper.start()
                while not step.done.is_set():
                    left = step.cutoff - monotonic()
                    if left <= 0:
                        step.stop.set()
                        break
                    # Recheck the supplied clock even if the in-flight call never signals.
                    self.wait(step.done, min(left, RECHECK_SECONDS))
                ended = monotonic()
                answer = replace(step.counts, seconds=ended - started)
                if ended >= step.cutoff:
                    step.stop.set()
                    answer = replace(answer, reason="deadline")
            except Exception:  # noqa: BLE001 - a failed clock, thread start or wait must release the finish.
                step.stop.set()
                answer = replace(step.counts, reason="local")
            if step.cancellation is not None:
                cancellation = step.cancellation
                step.cancellation = None
                raise cancellation
            if answer.reason:
                safe_doc = doc_id if isinstance(doc_id, str) and binding.HASH_PATTERN.fullmatch(doc_id) else "-"
                logger.info("home job_id=%s doc_id=%s reason=%s texts=%d embedded=%d held=%d points=%d seconds=%.3f",
                            job_id if type(job_id) is int else "-", safe_doc, answer.reason, answer.texts, answer.embedded,
                            answer.held, answer.points, answer.seconds)
            yield Handle(answer, drop)
        finally:
            join()
            step.clients.close()
            if step.cancellation is not None:
                raise step.cancellation


def _reason(exc: Exception) -> str:
    if isinstance(exc, _Stopped):
        return "deadline"
    if isinstance(exc, (dense.DenseFailure, lexical.LexicalFailure)):
        return binding.store_failure(exc).reason
    if isinstance(exc, binding.BindingFailure):
        return exc.reason
    if isinstance(exc, psycopg.Error):
        return "database"
    return "local"


def _close(close: Callable[[], None]) -> None:
    with suppress(Exception):
        close()


class _Step:
    """One attempt. Only the helper writes progress, replacing the whole snapshot."""

    def __init__(self, factory: Homes, cutoff: float, monotonic: Callable[[], float]) -> None:
        self.factory, self.cutoff, self.monotonic = factory, cutoff, monotonic
        self.stop = threading.Event()
        self.done = threading.Event()
        self.clients = ExitStack()
        self.built_store = False
        self.counts = Counts()
        self.cancellation: BaseException | None = None

    def remaining(self) -> float:
        left = self.cutoff - self.monotonic()
        if self.stop.is_set() or left <= 0:
            raise _Stopped
        return left

    def connect(self, **kwargs: Any) -> psycopg.Connection[Any]:
        left = self.remaining()
        return psycopg.connect(**kwargs, connect_timeout=max(1, int(left)))

    def run(self, doc_id: str, chunks: Sequence[chunker.NewChunk], text: str) -> None:
        try:
            self.write(doc_id, chunks, text)
        except Exception as exc:  # noqa: BLE001 - the best-effort step reports no exception detail.
            self.counts = replace(self.counts, reason=_reason(exc))
        except BaseException as exc:  # noqa: BLE001 - propagate cancellation on the upload thread.
            self.cancellation = exc
        finally:
            self.done.set()

    def write(self, doc_id: str, chunks: Sequence[chunker.NewChunk], text: str) -> None:
        self.remaining()
        configuration = self.factory.configuration
        model, space, dimensions = configuration.embed_model, configuration.embed_space, configuration.embed_dimensions
        if not model or not space or not dimensions:
            raise binding.BindingFailure("local")
        self.remaining()
        record = self.factory.record(self.remaining, connect=self.connect, worker_settings=configuration)
        self.clients.callback(_close, record.close)
        self.remaining()
        target = binding.target(record.generations(), space, require_live=True)
        if target.state != "live":
            self.counts = replace(self.counts, reason="candidate")
            return
        binding.validate_chunks(doc_id, chunks)
        groups = dense.group_by_hash([
            (chunk, lexical.slice_for(text, chunk), "", header.BARE_HEADER_HASH) for chunk in chunks
        ])
        ids = binding.home_point_ids(doc_id, chunks)
        self.counts = replace(self.counts, texts=len(groups))
        self.remaining()
        store = self.factory.store(configuration, monotonic=self.monotonic, cutoff=self.cutoff)
        self.built_store = True
        self.clients.callback(_close, store.close)
        self.remaining()
        listed = store.keyless_ids(target.gen_id, doc_id)
        current = set(ids.values())
        stale = {identifier: digest for identifier, digest in listed.items() if identifier not in current}
        if stale:
            self.remaining()
            record.settle_homes({target.gen_id: stale}, target, {})
            self.remaining()
            store.delete_ids(target.gen_id, list(stale))

        existing, held = self.held_texts(record, store, target, ids, listed)
        batches = dense.pack_requests([group for group in groups if group.chunks[0].content_hash not in held])
        if not batches:
            return
        self.remaining()
        embedder = self.factory.embedder(model, dimensions, configuration, retry_waits=(), monotonic=self.monotonic, cutoff=self.cutoff)
        self.clients.callback(_close, embedder.close)
        for batch in batches:
            self.write_batch(record, store, embedder, target.gen_id, batch, ids, existing)

    def held_texts(
        self, record: binding.BindingRecord, store: binding.VectorStore, target: binding.Generation,
        ids: Mapping[str, str], listed: Mapping[str, str | None],
    ) -> tuple[dict[dense.EmbeddingKey, dense.LedgerRow], set[str]]:
        """Repair listed points missing their row and verify the remaining ledger pointers."""

        pairs = [(digest, header.BARE_HEADER_HASH) for digest in ids]
        self.remaining()
        existing = {(row.content_hash, row.header_hash): row for row in record.ledger_rows(target.embedding_space, pairs)}
        held = {digest for digest, identifier in ids.items() if identifier in listed}
        self.counts = replace(self.counts, held=len(held))
        repairs = [dense.LedgerRow(*pair, target.gen_id, ids[pair[0]]) for pair in pairs
                   if pair[0] in held and pair not in existing]
        if repairs:
            self.remaining()
            record.write_ledger(repairs, ())
        by_generation: dict[str, list[dense.LedgerRow]] = {}
        for row in existing.values():
            if row.content_hash not in held:
                by_generation.setdefault(row.gen_id, []).append(row)
        for name, rows in by_generation.items():
            self.remaining()
            found = store.retrieve(name, [row.point_id for row in rows])
            held.update(row.content_hash for row in rows if row.point_id in found)
            self.counts = replace(self.counts, held=len(held))
        return existing, held

    def write_batch(
        self, record: binding.BindingRecord, store: binding.VectorStore, embedder: dense.Embedder,
        name: str, batch: Sequence[dense.TextGroup], ids: Mapping[str, str], existing: Mapping[dense.EmbeddingKey, dense.LedgerRow],
    ) -> None:
        """Commit pointers only after the store has acknowledged the whole request."""

        self.remaining()
        reply = embedder.embed([group.text for group in batch])
        if len(reply.vectors) != len(batch):
            raise binding.BindingFailure("embed")
        self.counts = replace(self.counts, embedded=self.counts.embedded + len(batch))
        points: list[dense.Point] = []
        inserts: list[dense.LedgerRow] = []
        rehomes: list[dense.LedgerRow] = []
        for group, vector in zip(batch, reply.vectors, strict=True):
            chunk = group.chunks[0]
            identifier = ids[chunk.content_hash]
            fields = binding.payload_for(chunk, binding.HOME_WORD)
            payload = {key: fields[key] for key in ("doc_id", "profile", "dupe_cluster", "boilerplate")}
            points.append(dense.Point(identifier, vector, payload))
            pair = (chunk.content_hash, group.header_hash)
            row = dense.LedgerRow(*pair, name, identifier)
            (rehomes if pair in existing else inserts).append(row)
        for start in range(0, len(points), binding.UPSERT_POINTS):
            self.remaining()
            selected = points[start:start + binding.UPSERT_POINTS]
            binding.upsert(store, name, selected)
            self.counts = replace(self.counts, points=self.counts.points + len(selected))
        self.remaining()
        record.write_ledger(inserts, rehomes)
