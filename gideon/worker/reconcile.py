"""Reconcile frontend memberships with bindings and record unlinked upload claims."""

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
    "SELECT kb_id, doc_id, state, learned, own FROM public.kb_documents WHERE NOT starts_with(kb_id, 'session:')"
)
OWED_CONTAINERS_SQL: Final = (
    "SELECT b.kb_id, b.doc_id FROM public.kb_documents AS b "
    "JOIN public.documents AS d ON d.doc_id = b.doc_id "
    "WHERE b.state <> 'removing' AND d.status = 'ready' AND EXISTS ("
    "SELECT 1 FROM public.document_members AS m "
    "JOIN public.documents AS child ON child.doc_id = m.member AND child.status = 'ready' "
    "LEFT JOIN public.kb_documents AS held ON held.kb_id = b.kb_id AND held.doc_id = m.member "
    "WHERE m.container = b.doc_id AND (held.doc_id IS NULL OR held.state = 'removing'))"
)
HELD_PENDING_SQL: Final = "SELECT kb_id, doc_id FROM public.kb_documents WHERE state = 'pending' AND NOT own"
SESSION_REMOVING_SQL: Final = (
    "SELECT kb_id, doc_id FROM public.kb_documents WHERE state = 'removing' AND starts_with(kb_id, 'session:')"
)
FILES_SQL: Final = "SELECT file_id, doc_id FROM public.owui_files WHERE file_id = ANY(%s)"
LIVE_JOBS_SQL: Final = (
    "SELECT task_name, args->>'kb_id', args->>'doc_id' FROM public.procrastinate_jobs "
    "WHERE queue_name = %s AND status IN ('todo', 'doing') AND task_name <> %s"
)
OPEN_SQL: Final = "SELECT public.binding_open(%s, %s, %s, %s)"
CLOSE_SQL: Final = "SELECT public.binding_close(%s, %s, %s)"
MEMBERS_SQL: Final = "SELECT opened, refused FROM public.binding_members(%s, %s)"
ASK_SQL: Final = "SELECT public.binding_ask(%s, %s)"
CLAIMS_SQL: Final = "SELECT kept, unrecorded, removed FROM public.matter_claims_record(%s, %s, %s)"
CloseGuard = Literal["learned", "removing"]
CLOSE_GUARDS: Final[tuple[CloseGuard, ...]] = ("learned", "removing")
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
    own: bool


class FrontendReader(Protocol):
    """Read one consistent snapshot or raise ReconcileFailure."""

    def read(self) -> owuitables.Snapshot: ...
    def close(self) -> None: ...


class ReconcileRecord(Protocol):
    """Commit each correction alone and return None for a refused correction."""

    def bindings(self) -> Sequence[Binding]: ...
    def owed_containers(self) -> Sequence[tuple[str, str]]: ...
    def held_pending(self) -> Sequence[tuple[str, str]]: ...
    def session_removing(self) -> Sequence[tuple[str, str]]: ...
    def documents(self, file_ids: Sequence[str]) -> Mapping[str, str]: ...
    def live_jobs(self) -> Set[tuple[str, str, str]]: ...
    def binding_open(self, kb_id: str, doc_id: str, added_by: str, learned: bool) -> str | None: ...
    def binding_close(self, kb_id: str, doc_id: str, guard: CloseGuard | None = None) -> str | None: ...
    def binding_members(self, kb_id: str, doc_id: str) -> tuple[int, int] | None: ...
    def binding_ask(self, kb_id: str, doc_id: str) -> str | None: ...
    def record_claims(self, pairs: Set[tuple[str, str]], complete: bool) -> tuple[int, int, int] | None: ...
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
                    cursor.execute(owuitables.CLAIMS_STATEMENT, ())
                    claims = cursor.fetchall()
                connection.commit()
            finally:
                self.close()
            knowledge, memberships, files = rows
            return owuitables.build_snapshot(knowledge, memberships, files, (), claims)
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
            len(row) != 5 or not isinstance(row[0], str) or not isinstance(row[1], str)
            or row[2] not in binding.BINDING_STATES or type(row[3]) is not bool or type(row[4]) is not bool
            for row in rows
        ):
            raise ReconcileFailure("database")
        return tuple(Binding(*row) for row in rows)

    def _pairs(self, statement: str, parameters: tuple[object, ...] = ()) -> tuple[tuple[str, str], ...]:
        rows = self._read(statement, parameters)
        if any(len(row) != 2 or not all(isinstance(value, str) for value in row) for row in rows):
            raise ReconcileFailure("database")
        return tuple((first, second) for first, second in rows)

    def owed_containers(self) -> tuple[tuple[str, str], ...]:
        return self._pairs(OWED_CONTAINERS_SQL)

    def held_pending(self) -> tuple[tuple[str, str], ...]:
        return self._pairs(HELD_PENDING_SQL)

    def session_removing(self) -> tuple[tuple[str, str], ...]:
        return self._pairs(SESSION_REMOVING_SQL)

    def documents(self, file_ids: Sequence[str]) -> dict[str, str]:
        return dict(self._pairs(FILES_SQL, (list(file_ids),))) if file_ids else {}

    def live_jobs(self) -> set[tuple[str, str, str]]:
        # A home drop shares the queue but names no tenant, so it is no binding's job.
        rows = self._read(LIVE_JOBS_SQL, (binding.BINDING_QUEUE, binding.DROP_HOMES_TASK))
        if any(len(row) != 3 or not all(isinstance(value, str) for value in row) for row in rows):
            raise ReconcileFailure("database")
        return {(task, kb_id, doc_id) for task, kb_id, doc_id in rows}

    def _correct(self, statement: str, parameters: tuple[object, ...]) -> tuple[object, ...] | None:
        try:
            connection = self._get_connection()
        except documents.DocumentFailure as exc:
            raise ReconcileFailure(exc.reason, exc.error) from None
        try:
            with connection.cursor() as cursor:
                cursor.execute(statement, parameters)
                rows = cursor.fetchall()
            connection.commit()
        except psycopg.errors.RaiseException:
            # The schema function refused this correction alone; the run goes on.
            with suppress(psycopg.Error):
                connection.rollback()
            return None
        except psycopg.Error as exc:
            with suppress(psycopg.Error):
                connection.rollback()
            raise ReconcileFailure("database", type(exc).__name__) from None
        if len(rows) != 1:
            raise ReconcileFailure("database")
        return tuple(rows[0])

    def _text_answer(self, statement: str, parameters: tuple[object, ...]) -> str | None:
        row = self._correct(statement, parameters)
        if row is None:
            return None
        if len(row) != 1 or not isinstance(row[0], str):
            raise ReconcileFailure("database")
        return row[0]

    def binding_open(self, kb_id: str, doc_id: str, added_by: str, learned: bool) -> str | None:
        return self._text_answer(OPEN_SQL, (kb_id, doc_id, added_by, learned))

    def binding_close(self, kb_id: str, doc_id: str, guard: CloseGuard | None = None) -> str | None:
        return self._text_answer(CLOSE_SQL, (kb_id, doc_id, guard))

    def binding_members(self, kb_id: str, doc_id: str) -> tuple[int, int] | None:
        row = self._correct(MEMBERS_SQL, (kb_id, doc_id))
        if row is None:
            return None
        if len(row) != 2:
            raise ReconcileFailure("database")
        opened, refused = row
        if type(opened) is not int or type(refused) is not int or opened < 0 or refused < 0:
            raise ReconcileFailure("database")
        return opened, refused

    def binding_ask(self, kb_id: str, doc_id: str) -> str | None:
        answer = self._text_answer(ASK_SQL, (kb_id, doc_id))
        if answer not in (None, "asked", "waiting", "absent", "indexed", "not-live"):
            raise ReconcileFailure("database")
        return answer

    def record_claims(self, pairs: Set[tuple[str, str]], complete: bool) -> tuple[int, int, int] | None:
        kb_ids, file_ids = [], []
        for kb_id, file_id in sorted(pairs):
            kb_ids.append(kb_id)
            file_ids.append(file_id)
        row = self._correct(CLAIMS_SQL, (kb_ids, file_ids, complete))
        if row is None:
            return None
        if len(row) != 3:
            raise ReconcileFailure("database")
        kept, unrecorded, removed = row
        if type(kept) is not int or type(unrecorded) is not int or type(removed) is not int:
            raise ReconcileFailure("database")
        if min(kept, unrecorded, removed) < 0:
            raise ReconcileFailure("database")
        return kept, unrecorded, removed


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


def _busy_pairs(live_jobs: Set[tuple[str, str, str]]) -> set[tuple[str, str]]:
    return {(kb, doc) for task, kb, doc in live_jobs if task in (binding.BIND_TASK, binding.UNBIND_TASK)}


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
    active = {(row.kb_id, row.doc_id) for row in bindings if row.own and row.state != removing}
    opens = tuple((kb_id, doc_id, wanted[kb_id, doc_id][2]) for kb_id, doc_id in sorted(wanted.keys() - active))
    busy = _busy_pairs(live_jobs)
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
        if row.state == indexed or (row.state == pending and not row.own):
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


_MEMBERS: Final = "members"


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

    def members(
        self, owed: Sequence[tuple[str, str]], pending: Sequence[tuple[str, str]], removing: Sequence[tuple[str, str]],
        live_jobs: Set[tuple[str, str, str]], now: float,
    ) -> list[tuple[str, str, str]]:
        """Ask an owed container at once and a stuck row after a wait; only a repeated ask counts as stuck."""

        busy = _busy_pairs(live_jobs)
        outstanding = {}
        due = []
        with self._lock:
            for operation, pairs in ((_MEMBERS, owed), (binding.BIND_TASK, pending), (binding.UNBIND_TASK, removing)):
                for pair in pairs:
                    key = (operation, *pair)
                    if operation == _MEMBERS and key not in self._waits:
                        outstanding[key] = RetryWait(due=now + INTERVAL_SECONDS)
                        due.append(key)
                        continue
                    wait = self._waits.get(key, RetryWait())
                    outstanding[key], ready = wait.observe(now, busy=operation != _MEMBERS and pair in busy)
                    if ready:
                        due.append(key)
            self._before, self._waits = self._waits, MappingProxyType(outstanding)
        return due

    def stuck(self) -> int:
        with self._lock:
            return sum(wait.attempts > 0 for wait in self._waits.values())

    def restore(self, keys: Set[tuple[str, str, str]]) -> None:
        """Keep the earlier wait for each retry a failed run never reached."""

        with self._lock:
            waits = dict(self._waits)
            for key in keys:
                if key in self._before:
                    waits[key] = self._before[key]
                else:
                    waits.pop(key, None)
            self._waits = MappingProxyType(waits)


_RETRIES = RetryStore()
_MEMBER_RETRIES = RetryStore()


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

    def finish(self, corrections: Plan, counts: Counts, dropped: Mapping[str, int], *, member_stuck: int = 0) -> None:
        with self._lock:
            for kind in CORRECTION_KINDS:
                self._last[kind] = getattr(counts, kind)
                self._totals[kind] += self._last[kind]
            self._unmatched = corrections.unmatched
            self._room += counts.room
            self._stuck = member_stuck + sum(wait.attempts > 0 for wait in corrections.waits.values())
            for table in READ_TABLES:
                self._dropped[table] += dropped.get(table, 0)
            self._runs[corrections.outcome, ""] += 1

    def failed(self, reason: str, counts: Counts | None = None, *, stuck: int | None = None) -> None:
        """Count a failed run, keeping the corrections it committed before failing."""

        with self._lock:
            for kind in CORRECTION_KINDS:
                self._last[kind] = 0 if counts is None else getattr(counts, kind)
                self._totals[kind] += self._last[kind]
            if counts is not None:
                self._room += counts.room
            if stuck is not None:
                self._stuck = stuck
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


def _members(record: ReconcileRecord, retries: RetryStore, counts: Counts, clock: Callable[[], float]) -> None:
    """Repair container holds from the record alone, even when the frontend is down."""

    owed: Sequence[tuple[str, str]] = ()
    try:
        owed = record.owed_containers()
        pending = record.held_pending()
        removing = record.session_removing()
        jobs = record.live_jobs() if pending or removing else set()
        due = retries.members(owed, pending, removing, jobs, clock())
        for position, (operation, kb_id, doc_id) in enumerate(due):
            try:
                if operation == _MEMBERS:
                    result = record.binding_members(kb_id, doc_id)
                    if result is None:
                        counts.refused += 1
                    else:
                        opened, refused = result
                        counts.opened += opened
                        counts.room += refused
                else:
                    answer = record.binding_ask(kb_id, doc_id)
                    if answer is None:
                        counts.refused += 1
                    elif answer == "asked":
                        counts.asked_again += 1
            except ReconcileFailure:
                retries.restore(set(due[position:]))
                raise
    finally:
        logger.info(
            "binding members owed=%d opened=%d room=%d asked_again=%d refused=%d",
            len(owed), counts.opened, counts.room, counts.asked_again, counts.refused,
        )


def run(
    reader: FrontendReader, record: ReconcileRecord, *,
    measures: ReconcileMeasures = _MEASURES, retries: RetryStore = _RETRIES,
    member_retries: RetryStore = _MEMBER_RETRIES, clock: Callable[[], float] = time.monotonic,
) -> Counts:
    """Close only bindings that already stood when the frontend read began."""

    counts = Counts()
    try:
        _members(record, member_retries, counts, clock)
        bindings = record.bindings()
        # Taken before the frontend's snapshot, so a removal's lag is never understated.
        now = clock()
        snapshot = reader.read()
        documents = record.documents(sorted({file_id for _, file_id, _, _ in snapshot.memberships}))
        live_jobs = record.live_jobs()
    except ReconcileFailure as exc:
        measures.failed(exc.reason, counts, stuck=retries.stuck() + member_retries.stuck())
        raise

    corrections = retries.compare(snapshot, bindings, documents, live_jobs, now)
    measures.begin(corrections, now)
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
            # A held deletion still awaits the container's unbind.
            if answer in ("absent", CLOSE_CHANGED) or (answer == "held" and kind == "removed"):
                measures.absent(kb_id, doc_id)
            if answer is None:
                counts.refused += 1
            elif answer in (binding.BINDING_STATES[2], "held"):
                setattr(counts, kind, getattr(counts, kind) + 1)

    try:
        open_bindings(corrections.opens, "opened")
        # A removal closes only a binding the reconcile opened; a deletion closes every one.
        learned, removing = CLOSE_GUARDS
        close(corrections.removals, "removed", learned)
        close(corrections.deletions, "deleted", None)
        open_bindings(corrections.retry_opens, "asked_again")
        close(corrections.retry_closes, "asked_again", removing)
        complete = corrections.outcome == "complete" and snapshot.dropped_claims == 0
        claims = record.record_claims(snapshot.claims, complete)
        if claims is None:
            counts.refused += 1
    except ReconcileFailure as exc:
        # A lost record connection ends the run, which counts as failed.
        retries.restore({
            *((binding.BIND_TASK, kb_id, doc_id) for kb_id, doc_id, _ in corrections.retry_opens),
            *((binding.UNBIND_TASK, kb_id, doc_id) for kb_id, doc_id in corrections.retry_closes),
        } - attempted)
        measures.failed(exc.reason, counts, stuck=retries.stuck() + member_retries.stuck())
        raise
    measures.finish(corrections, counts, snapshot.dropped_rows, member_stuck=member_retries.stuck())
    logger.info(
        "binding reconcile outcome=%s opened=%d removed=%d deleted=%d unmatched=%d "
        "asked_again=%d room=%d refused=%d dropped=%d live_jobs=%d claims=%d",
        corrections.outcome, counts.opened, counts.removed, counts.deleted, corrections.unmatched,
        counts.asked_again, counts.room, counts.refused, corrections.dropped, corrections.live_jobs,
        claims[0] if claims is not None else 0,
    )
    return counts
