"""Compare frontend memberships with matter bindings and correct the differences."""

import logging
import threading
import time
from bisect import bisect_left
from collections.abc import Callable, Mapping, Sequence, Set
from contextlib import suppress
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final, Literal, Protocol

import psycopg
import psycopg.errors

from gideon.host import owuitables

from . import binding, documents, room, settings

RECONCILE_TASK: Final = "gideon.worker.tasks.reconcile_bindings"
RECONCILE_QUEUE: Final = "maintenance"
RECONCILE_QUEUEING_LOCK: Final = "reconcile_bindings"
RECONCILE_LOCK: Final = "reconcile_bindings"
# exempt: membership changes and room readings both precede uploads.
RECONCILE_PRIORITY: Final = room.ROOM_PRIORITY
INTERVAL_SECONDS: Final = 30  # E86 starting value: time between membership reads.
RETRY_CAP_SECONDS: Final = 3600  # E86 starting value: longest wait for a stuck binding.
# The scheduler reads seconds in the last field.
RECONCILE_CRON: Final = f"* * * * * */{INTERVAL_SECONDS}"
RECONCILE_FAILURE_REASONS: Final = frozenset({"local", "frontend", "database"})
CORRECTION_KINDS: Final = ("opened", "removed", "deleted", "asked_again")
READ_TABLES: Final = ("public.knowledge", "public.knowledge_file", "public.file")
RUN_OUTCOMES: Final = (
    ("complete", ""), ("partial", ""), *(("failed", reason) for reason in sorted(RECONCILE_FAILURE_REASONS)),
)
# exempt: histogram edges show seconds around the read interval and longer delays.
LAG_BUCKETS: Final = (1, 5, 10, 15, 30, 45, 60, 90, 120, 300, 600, 1800, 3600)

# exempt: bound the sign-in to the local frontend store before the next run.
CONNECT_TIMEOUT: Final = 3
SNAPSHOT_SQL: Final = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
BINDINGS_SQL: Final = (
    "SELECT kb_id, doc_id, state, learned FROM public.kb_documents WHERE NOT starts_with(kb_id, 'session:')"
)
FILES_SQL: Final = "SELECT file_id, doc_id FROM public.owui_files WHERE file_id = ANY(%s)"
LIVE_JOBS_SQL: Final = (
    "SELECT task_name, args->>'kb_id', args->>'doc_id' FROM public.procrastinate_jobs "
    "WHERE queue_name = %s AND status IN ('todo', 'doing')"
)
OPEN_SQL: Final = "SELECT public.binding_open(%s, %s, %s, %s)"
CLOSE_SQL: Final = "SELECT public.binding_close(%s, %s)"
# A close decided from an earlier read takes the row's lock and checks it again,
# so a binding reopened since that read is never closed. The close's own lock is
# the same row's, so the lock order binding_open keeps is unchanged.
CloseGuard = Literal["learned", "removing"]
CLOSE_GUARDS: Final[Mapping[CloseGuard, str]] = MappingProxyType({
    "learned": (
        "SELECT 1 FROM public.kb_documents WHERE kb_id = %s AND doc_id = %s AND learned FOR UPDATE"
    ),
    "removing": (
        "SELECT 1 FROM public.kb_documents WHERE kb_id = %s AND doc_id = %s AND state = 'removing' FOR UPDATE"
    ),
})
# The answer for a guarded close whose row no longer matches its read.
CLOSE_CHANGED: Final = "changed"

logger = logging.getLogger(__name__)


class ReconcileFailure(Exception):
    """A failed comparison with a reason safe to log."""

    def __init__(self, reason: str, error: str | None = None) -> None:
        if reason not in RECONCILE_FAILURE_REASONS:
            raise ValueError("unknown reconcile failure reason")
        self.reason, self.error = reason, error
        super().__init__(reason)


@dataclass(frozen=True, slots=True, repr=False)
class Binding:
    kb_id: str
    doc_id: str
    state: str
    learned: bool


class FrontendReader(Protocol):
    """Read one consistent snapshot or raise ReconcileFailure."""

    def read(self) -> owuitables.Snapshot: ...
    def close(self) -> None: ...


class ReconcileRecord(Protocol):
    """Commit each correction alone and return None for a refused correction."""

    def bindings(self) -> Sequence[Binding]: ...
    def documents(self, file_ids: Sequence[str]) -> Mapping[str, str]: ...
    def live_jobs(self) -> Set[tuple[str, str, str]]: ...
    def binding_open(self, kb_id: str, doc_id: str, added_by: str, learned: bool) -> str | None: ...
    def binding_close(self, kb_id: str, doc_id: str, guard: CloseGuard | None = None) -> str | None: ...
    def close(self) -> None: ...


class PsycopgFrontendReader:
    """Release the frontend's read locks before validating the snapshot."""

    def __init__(
        self, worker_settings: settings.Settings, *, connect: Callable[..., Any] = psycopg.connect,
    ) -> None:
        self._settings = worker_settings
        self._connect = connect
        self._connection: Any | None = None

    def read(self) -> owuitables.Snapshot:
        try:
            connection = self._connect(
                **settings.reader_connection_kwargs(self._settings),
                connect_timeout=CONNECT_TIMEOUT, autocommit=False,
            )
            self._connection = connection
            try:
                with connection.cursor() as cursor:
                    cursor.execute(SNAPSHOT_SQL, ())
                    rows = []
                    for table in READ_TABLES:
                        cursor.execute(owuitables.STATEMENTS[table], ())
                        rows.append(cursor.fetchall())
                connection.commit()
            finally:
                self.close()
            knowledge, memberships, files = rows
            return owuitables.build_snapshot(knowledge, memberships, files, ())
        except Exception as exc:  # noqa: BLE001 - keep frontend rows and driver messages private.
            raise ReconcileFailure("frontend", type(exc).__name__) from None

    def close(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None:
            connection.close()


class PsycopgReconcileRecord(documents.PsycopgDocumentRecord):
    """Use the worker connection for short reads and independent binding transactions."""

    def _read(self, statement: str, parameters: tuple[object, ...]) -> list[tuple[Any, ...]]:
        try:
            return self._run(((statement, parameters),), read=True)
        except documents.DocumentFailure as exc:
            raise ReconcileFailure(exc.reason, exc.error) from None

    def bindings(self) -> tuple[Binding, ...]:
        rows = self._read(BINDINGS_SQL, ())
        if any(
            len(row) != 4 or not isinstance(row[0], str) or not isinstance(row[1], str)
            or row[2] not in binding.BINDING_STATES or type(row[3]) is not bool
            for row in rows
        ):
            raise ReconcileFailure("database")
        return tuple(Binding(*row) for row in rows)

    def documents(self, file_ids: Sequence[str]) -> dict[str, str]:
        if not file_ids:
            return {}
        rows = self._read(FILES_SQL, (list(file_ids),))
        if any(len(row) != 2 or not all(isinstance(value, str) for value in row) for row in rows):
            raise ReconcileFailure("database")
        return dict(rows)

    def live_jobs(self) -> set[tuple[str, str, str]]:
        rows = self._read(LIVE_JOBS_SQL, (binding.BINDING_QUEUE,))
        if any(len(row) != 3 or not all(isinstance(value, str) for value in row) for row in rows):
            raise ReconcileFailure("database")
        return {(task, kb_id, doc_id) for task, kb_id, doc_id in rows}

    def _correct(
        self, statement: str, parameters: tuple[object, ...], guard: str | None = None,
    ) -> str | None:
        try:
            connection = self._get_connection()
        except documents.DocumentFailure as exc:
            raise ReconcileFailure(exc.reason, exc.error) from None
        try:
            with connection.cursor() as cursor:
                if guard is not None:
                    cursor.execute(guard, parameters)
                    if not cursor.fetchall():
                        connection.commit()
                        return CLOSE_CHANGED
                cursor.execute(statement, parameters)
                rows = cursor.fetchall()
            connection.commit()
        except psycopg.errors.RaiseException:
            # The schema function refused this binding alone; the run goes on.
            with suppress(psycopg.Error):
                connection.rollback()
            return None
        except psycopg.Error as exc:
            with suppress(psycopg.Error):
                connection.rollback()
            raise ReconcileFailure("database", type(exc).__name__) from None
        if len(rows) != 1 or len(rows[0]) != 1 or not isinstance(rows[0][0], str):
            raise ReconcileFailure("database")
        return str(rows[0][0])

    def binding_open(self, kb_id: str, doc_id: str, added_by: str, learned: bool) -> str | None:
        return self._correct(OPEN_SQL, (kb_id, doc_id, added_by, learned))

    def binding_close(self, kb_id: str, doc_id: str, guard: CloseGuard | None = None) -> str | None:
        return self._correct(CLOSE_SQL, (kb_id, doc_id), None if guard is None else CLOSE_GUARDS[guard])


@dataclass(frozen=True, slots=True)
class RetryWait:
    """Keep the backoff across live jobs. Only time without a job counts toward the wait."""

    attempts: int = 0
    seconds: int = INTERVAL_SECONDS
    due: float | None = None

    def observe(self, now: float, *, busy: bool) -> tuple["RetryWait", bool]:
        """Return the next wait and whether this read calls for another attempt."""

        if busy:
            return RetryWait(self.attempts, self.seconds), False
        if self.due is None:
            return RetryWait(self.attempts, self.seconds, now + self.seconds), False
        if now < self.due:
            return self, False
        seconds = min(2 * self.seconds, RETRY_CAP_SECONDS)
        return RetryWait(self.attempts + 1, seconds, now + seconds), True


@dataclass(frozen=True, slots=True)
class Plan:
    outcome: Literal["complete", "partial", "failed"]
    opens: tuple[tuple[str, str, str], ...] = field(default=(), repr=False)
    removals: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    deletions: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    unmatched: int = 0
    dropped: int = 0
    live_jobs: int = 0
    retry_opens: tuple[tuple[str, str, str], ...] = field(default=(), repr=False)
    retry_closes: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    waits: Mapping[tuple[str, str, str], RetryWait] = field(default_factory=dict, repr=False)
    wanted: frozenset[tuple[str, str]] = field(default=frozenset(), repr=False)
    tenants: frozenset[str] = field(default=frozenset(), repr=False)
    # The pairs the binding read held, for the measures alone.
    present: frozenset[tuple[str, str]] = field(default=frozenset(), repr=False, compare=False)


def plan(
    snapshot: owuitables.Snapshot | None, bindings: Sequence[Binding], documents: Mapping[str, str],
    live_jobs: Set[tuple[str, str, str]],
    *, waits: Mapping[tuple[str, str, str], RetryWait] | None = None, now: float = 0.0,
) -> Plan:
    """Choose corrections from one read. Only complete reads establish absence."""

    previous = {} if waits is None else waits
    if snapshot is None:
        return Plan("failed", waits=previous)
    dropped = sum(snapshot.dropped_rows.values())
    tenants = {kb_id for kb_id, _, _ in snapshot.knowledge_bases}
    files = {file_id for file_id, _ in snapshot.files}
    wanted: dict[tuple[str, str], tuple[int, str, str]] = {}
    unmatched = 0
    for kb_id, file_id, added_by, created_at in snapshot.memberships:
        if kb_id not in tenants or file_id not in files or kb_id.startswith("session:"):
            continue
        doc_id = documents.get(file_id)
        if doc_id is None:
            unmatched += 1
            continue
        pair = (kb_id, doc_id)
        candidate = (created_at, file_id, added_by)
        if pair not in wanted or candidate < wanted[pair]:
            wanted[pair] = candidate

    pending, indexed, removing = binding.BINDING_STATES
    active = {(row.kb_id, row.doc_id) for row in bindings if row.state != removing}
    opens = tuple((kb_id, doc_id, wanted[kb_id, doc_id][2]) for kb_id, doc_id in sorted(wanted.keys() - active))
    busy = {(kb_id, doc_id) for task, kb_id, doc_id in live_jobs if task in (binding.BIND_TASK, binding.UNBIND_TASK)}
    outstanding: dict[tuple[str, str, str], RetryWait] = {}
    retry_opens = []
    retry_closes = []
    removals = []
    deletions = []
    for row in bindings:
        pair = (row.kb_id, row.doc_id)
        if row.kb_id.startswith("session:"):
            continue
        if not dropped and pair not in wanted and row.state != removing:
            if row.kb_id not in tenants:
                deletions.append(pair)
            elif row.learned:
                removals.append(pair)
            continue
        if row.state == indexed:
            continue

        task = binding.BIND_TASK if row.state == pending else binding.UNBIND_TASK
        key = (task, *pair)
        if dropped and pair not in wanted:
            # A partial read cannot establish a change of operation from absence.
            if key in previous:
                outstanding[key] = previous[key]
            continue
        if row.state == removing and pair in wanted:
            continue

        wait = previous.get(key, RetryWait())
        outstanding[key], due = wait.observe(now, busy=pair in busy)
        if not due:
            continue
        if task == binding.BIND_TASK:
            retry_opens.append((*pair, wanted[pair][2]))
        else:
            retry_closes.append(pair)
    return Plan(
        "partial" if dropped else "complete", opens, tuple(sorted(removals)), tuple(sorted(deletions)),
        unmatched=unmatched, dropped=dropped, live_jobs=len(live_jobs),
        retry_opens=tuple(sorted(retry_opens)), retry_closes=tuple(sorted(retry_closes)),
        waits=MappingProxyType(outstanding),
        wanted=frozenset(wanted), tenants=frozenset(tenants),
        present=frozenset((row.kb_id, row.doc_id) for row in bindings),
    )


class RetryStore:
    """Share outstanding waits across the worker's synchronous task slots."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._waits: Mapping[tuple[str, str, str], RetryWait] = {}
        self._before: Mapping[tuple[str, str, str], RetryWait] = {}

    def compare(
        self, snapshot: owuitables.Snapshot, bindings: Sequence[Binding], documents: Mapping[str, str],
        live_jobs: Set[tuple[str, str, str]], now: float,
    ) -> Plan:
        with self._lock:
            corrections = plan(snapshot, bindings, documents, live_jobs, waits=self._waits, now=now)
            self._before, self._waits = self._waits, corrections.waits
            return corrections

    def restore(self, keys: Set[tuple[str, str, str]]) -> None:
        """Keep the earlier wait for each retry a failed run never reached."""

        with self._lock:
            waits = dict(self._waits)
            for key in keys & self._before.keys():
                waits[key] = self._before[key]
            self._waits = MappingProxyType(waits)


_RETRIES = RetryStore()


@dataclass(slots=True)
class Counts:
    opened: int = 0
    removed: int = 0
    deleted: int = 0
    asked_again: int = 0
    room: int = 0
    refused: int = 0


@dataclass(frozen=True, slots=True)
class ReconcileSnapshot:
    """Listener values with no tenant, document, or file ids."""

    last: Mapping[str, int]
    totals: Mapping[str, int]
    unmatched: int
    room: int
    stuck: int
    dropped: Mapping[str, int]
    runs: Mapping[tuple[str, str], int]
    lag_buckets: tuple[int, ...]
    lag_sum: float
    unobserved: int
    unobserved_sum: float


@dataclass(frozen=True, slots=True)
class _Timing:
    start: float
    observed: bool


class ReconcileMeasures:
    """Share run counts and removal timings with the listener and unbind slots."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        """Start with no readings, as on a worker restart."""

        with self._lock:
            self._last = dict.fromkeys(CORRECTION_KINDS, 0)
            self._totals = self._last.copy()
            self._unmatched = self._room = self._stuck = 0
            self._dropped = dict.fromkeys(READ_TABLES, 0)
            self._runs = dict.fromkeys(RUN_OUTCOMES, 0)
            self._previous: float | None = None
            self._wanted: frozenset[tuple[str, str]] = frozenset()
            self._tenants: frozenset[str] = frozenset()
            self._timings: dict[tuple[str, str], _Timing] = {}
            self._buckets = [0] * (len(LAG_BUCKETS) + 1)
            self._sum = 0.0
            self._unobserved = 0
            self._unobserved_sum = 0.0

    def begin(self, corrections: Plan, now: float) -> None:
        """Register losses before a close can release a job to another slot."""

        with self._lock:
            for pair in self._timings.keys() & corrections.wanted:
                self._timings.pop(pair, None)
            if corrections.outcome != "complete":
                return
            # A row gone from a complete read ends its timing, which a stale
            # removing row may have opened after its unbind already reported.
            for pair in self._timings.keys() - corrections.present:
                self._timings.pop(pair, None)
            # Include rows already removing, even when an unbind is still live.
            closing = set(corrections.removals) | set(corrections.deletions)
            closing.update((kb, doc) for task, kb, doc in corrections.waits if task == binding.UNBIND_TASK)
            for pair in closing:
                if pair in self._timings:
                    continue
                deleted = pair[0] not in corrections.tenants
                seen = pair[0] in self._tenants if deleted else pair in self._wanted
                if seen and self._previous is not None:
                    self._timings[pair] = _Timing(self._previous, True)
                else:
                    self._timings[pair] = _Timing(now, False)
            self._previous = now
            self._wanted = corrections.wanted
            self._tenants = corrections.tenants

    def absent(self, kb_id: str, doc_id: str) -> None:
        with self._lock:
            self._timings.pop((kb_id, doc_id), None)

    def removed(self, kb_id: str, doc_id: str, now: float) -> None:
        """Finish an observed removal once, after both stores have been checked."""

        with self._lock:
            timing = self._timings.pop((kb_id, doc_id), None)
            if timing is None:
                return
            seconds = now - timing.start
            if not timing.observed:
                self._unobserved += 1
                self._unobserved_sum += seconds
                return
            self._buckets[bisect_left(LAG_BUCKETS, seconds)] += 1
            self._sum += seconds

    def finish(self, corrections: Plan, counts: Counts, dropped: Mapping[str, int]) -> None:
        with self._lock:
            for kind in CORRECTION_KINDS:
                self._last[kind] = getattr(counts, kind)
                self._totals[kind] += self._last[kind]
            self._unmatched = corrections.unmatched
            self._room += counts.room
            self._stuck = sum(wait.attempts > 0 for wait in corrections.waits.values())
            for table in READ_TABLES:
                self._dropped[table] += dropped.get(table, 0)
            self._runs[corrections.outcome, ""] += 1

    def failed(self, reason: str, counts: Counts | None = None) -> None:
        """Count a failed run, keeping the corrections it committed before failing."""

        with self._lock:
            for kind in CORRECTION_KINDS:
                self._last[kind] = 0 if counts is None else getattr(counts, kind)
                self._totals[kind] += self._last[kind]
            if counts is not None:
                self._room += counts.room
            self._unmatched = 0
            self._runs["failed", reason] += 1

    def snapshot(self) -> ReconcileSnapshot:
        with self._lock:
            return ReconcileSnapshot(
                MappingProxyType(self._last.copy()), MappingProxyType(self._totals.copy()),
                self._unmatched, self._room, self._stuck, MappingProxyType(self._dropped.copy()),
                MappingProxyType(self._runs.copy()), tuple(self._buckets), self._sum, self._unobserved,
                self._unobserved_sum,
            )


_MEASURES = ReconcileMeasures()


def read_measures() -> ReconcileSnapshot:
    """Read the worker's frozen reconcile figures."""

    return _MEASURES.snapshot()


def reset_measures() -> None:
    """Isolate runs in tests sharing a worker process."""

    _MEASURES.reset()


def report_removal(kb_id: str, doc_id: str) -> None:
    """Report a row the unbind job removed after checking both stores."""

    _MEASURES.removed(kb_id, doc_id, time.monotonic())


def record_failure(reason: str) -> None:
    """Count a refusal before the run could open its clients."""

    _MEASURES.failed(reason)


def run(
    reader: FrontendReader, record: ReconcileRecord, *,
    measures: ReconcileMeasures = _MEASURES, retries: RetryStore = _RETRIES, clock: Callable[[], float] = time.monotonic,
) -> Counts:
    """Close only bindings that already stood when the frontend read began."""

    try:
        bindings = record.bindings()
        # Taken before the frontend's snapshot, so a removal's lag is never understated.
        now = clock()
        snapshot = reader.read()
        documents = record.documents(sorted({file_id for _, file_id, _, _ in snapshot.memberships}))
        live_jobs = record.live_jobs()
    except ReconcileFailure as exc:
        measures.failed(exc.reason)
        raise

    corrections = retries.compare(snapshot, bindings, documents, live_jobs, now)
    measures.begin(corrections, now)
    counts = Counts()

    attempted: set[tuple[str, str, str]] = set()

    def open_bindings(rows: Sequence[tuple[str, str, str]], kind: str) -> None:
        for kb_id, doc_id, added_by in rows:
            answer = record.binding_open(kb_id, doc_id, added_by, learned=True)
            attempted.add((binding.BIND_TASK, kb_id, doc_id))
            if answer == room.ROOM_REASON:
                counts.room += 1
            elif answer is None:
                counts.refused += 1
            else:
                setattr(counts, kind, getattr(counts, kind) + 1)

    def close(pairs: Sequence[tuple[str, str]], kind: str, guard: CloseGuard | None) -> None:
        for kb_id, doc_id in pairs:
            answer = record.binding_close(kb_id, doc_id, guard)
            attempted.add((binding.UNBIND_TASK, kb_id, doc_id))
            if answer in ("absent", CLOSE_CHANGED):
                measures.absent(kb_id, doc_id)
            if answer is None:
                counts.refused += 1
            elif answer == binding.BINDING_STATES[2]:
                setattr(counts, kind, getattr(counts, kind) + 1)

    try:
        open_bindings(corrections.opens, "opened")
        # A removal closes only a binding the reconcile opened; a deletion closes every one.
        close(corrections.removals, "removed", "learned")
        close(corrections.deletions, "deleted", None)
        open_bindings(corrections.retry_opens, "asked_again")
        close(corrections.retry_closes, "asked_again", "removing")
    except ReconcileFailure as exc:
        # A lost record connection ends the run, which counts as failed.
        retries.restore({
            *((binding.BIND_TASK, kb_id, doc_id) for kb_id, doc_id, _ in corrections.retry_opens),
            *((binding.UNBIND_TASK, kb_id, doc_id) for kb_id, doc_id in corrections.retry_closes),
        } - attempted)
        measures.failed(exc.reason, counts)
        raise
    measures.finish(corrections, counts, snapshot.dropped_rows)
    logger.info(
        "binding reconcile outcome=%s opened=%d removed=%d deleted=%d unmatched=%d "
        "asked_again=%d room=%d refused=%d dropped=%d live_jobs=%d",
        corrections.outcome, counts.opened, counts.removed, counts.deleted, corrections.unmatched,
        counts.asked_again, counts.room, counts.refused, corrections.dropped, corrections.live_jobs,
    )
    return counts
