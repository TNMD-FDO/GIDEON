"""The box's shared locks and the claim shape for their command holders.

Each lock is one specification — its path, the noun its refusal names, and the
fix its unreadable holder is given — over one mechanism: a flock whose file
carries the holder's record, a same-process holder passing as nested, and the
lock dying with its process. The paths stay under ``/run`` because it is a
root-only tmpfs that needs no cleanup after a reboot, and outside the backup
staging directory because restore's swap moves that directory as a whole.
The standing announcements read the two unavailability locks, which gate nothing.

``claim`` and ``release_claim`` are the shape a command holding a named
lock uses: the claim carries its passing row's fragment or its failed
``preconditions`` row, and the release lets go only of a lock this claim took.
``held_by`` reads the holder without taking the lock.
"""

import dataclasses
import datetime
import enum
import json
import math
import os
import time
from collections.abc import Callable

from gideon.host import report, sysio

LOCK_DIR = "/run/gideon"
LOCK_TABLE = "/proc/locks"
# exempt: an operational upper bound for a short frontend write, not a product figure.
MODEL_RECORDS_WAIT_SECONDS = 60
# exempt: an operational spacing between attempts, not a measured figure.
MODEL_RECORDS_POLL_SECONDS = 1
# exempt: an operational upper bound, not a product figure. A box stage that
# finds the engine lock held waits this long before it refuses, so a stage
# started seconds after another session's lister read outlasts a sibling
# converge (at most 59 s over 202 journaled runs from 2026-12-20 to 2027-01-01)
# or an apply (at most 243 s over 32), while the nightly's hours still refuse.
# The CI smoke job's 15 minutes, less the longest running smoke's 544 s, caps it.
ENGINE_WAIT_SECONDS = 300
# exempt: an operational spacing between attempts, not a measured figure.
ENGINE_POLL_SECONDS = 5


@dataclasses.dataclass(frozen=True, slots=True)
class Lock:
    """A box lock's path, operator-facing name, and wait instruction."""

    path: str
    noun: str
    wait_fix: str


BACKUP_LOCK = Lock(
    f"{LOCK_DIR}/backup.lock",
    "backup",
    "Wait for the running backup or restore to finish, then retry.",
)
ENGINE_LOCK = Lock(
    f"{LOCK_DIR}/engine.lock",
    "engine",
    "Wait for the running evaluation to finish, then retry.",
)
DRILL_LOCK = Lock(
    f"{LOCK_DIR}/drill.lock",
    "drill",
    "Wait for the running backup drill to finish, then retry.",
)
CORPUS_LOCK = Lock(
    f"{LOCK_DIR}/corpus.lock",
    "corpus",
    "Wait for the running corpus cut or install to finish, then retry.",
)
MATTERS_LOCK = Lock(
    f"{LOCK_DIR}/matters.lock",
    "matters",
    "Wait for the running matters check to finish, then retry.",
)
MODEL_RECORDS_LOCK = Lock(
    f"{LOCK_DIR}/model-records.lock",
    "model records",
    "Wait for the running frontend model write to finish (normally seconds), then retry.",
)
ARCHIVE_LOCK = Lock(
    f"{LOCK_DIR}/archive.lock",
    "archive push",
    "Wait for the running archive push to finish, then retry.",
)
WINDOW_LOCK = Lock(
    f"{LOCK_DIR}/window.lock",
    "maintenance window",
    "Wait for the running window command to finish, then retry.",
)
RETENTION_LOCK = Lock(
    f"{LOCK_DIR}/retention.lock",
    "retention sweep",
    "Wait for the running retention sweep to finish, then retry.",
)
RECONCILE_LOCK = Lock(
    f"{LOCK_DIR}/users-reconcile.lock",
    "users reconcile",
    "Wait for the running users reconcile to finish, then retry.",
)
IMPORT_LOCK = Lock(
    f"{LOCK_DIR}/matters-import.lock",
    "matters import",
    "An import is already walking. Wait for it to finish, then retry.",
)
REVIEW_LOCK = Lock(
    f"{LOCK_DIR}/review.lock",
    "feedback review",
    "Wait for the review sitting or candidates intake to finish, then retry.",
)
ANNOUNCEMENTS_SYNC_LOCK = Lock(
    f"{LOCK_DIR}/announcements-sync.lock",
    "announcements sync",
    "Wait for the running announcements sync or retention capture to finish; the next timer firing retries.",
)
UNAVAILABLE_LOCK = Lock(
    f"{LOCK_DIR}/unavailable.lock",
    "unavailability announcement",
    "Nothing waits on this lock; the next announcements sync follows the holder's exit.",
)
UNAVAILABLE_NESTED_LOCK = Lock(
    f"{LOCK_DIR}/unavailable-nested.lock",
    "nested unavailability announcement",
    "Nothing waits on this lock; the next announcements sync follows the holder's exit.",
)


@dataclasses.dataclass(frozen=True, slots=True)
class Record:
    """The command, process, and instant holding the shared lock."""

    command: str
    pid: int
    started: datetime.datetime

    def to_json(self) -> str:
        """Serialize the holder record as one deterministic JSON line."""

        return (
            json.dumps(
                {
                    "command": self.command,
                    "pid": self.pid,
                    "started": self.started.isoformat(),
                },
                separators=(",", ":"),
                sort_keys=True,
            )
            + "\n"
        )


def parse(text: str) -> Record | None:
    """Parse a holder record, returning ``None`` for unreadable text."""

    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(document, dict):
        return None

    command = document.get("command")
    pid = document.get("pid")
    started = document.get("started")
    if (
        not isinstance(command, str)
        or not command
        or not isinstance(pid, int)
        or isinstance(pid, bool)
        or not isinstance(started, str)
    ):
        return None
    try:
        instant = datetime.datetime.fromisoformat(started)
    except ValueError:
        return None
    if instant.tzinfo is None or instant.utcoffset() is None:
        return None
    return Record(command, pid, instant)


@dataclasses.dataclass(frozen=True, slots=True)
class Holding:
    """Whether another process holds the lock, and its record when readable."""

    held: bool
    record: Record | None


def held_by(io: sysio.Host, *, lock: Lock = BACKUP_LOCK) -> Holding:
    """Read the kernel's held flocks and the matching lock's holder record."""

    try:
        info = io.stat(lock.path)
    except FileNotFoundError:
        return Holding(False, None)
    identity = (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)
    for line in io.read_text(LOCK_TABLE).splitlines():
        fields = line.split()
        if len(fields) != 8 or fields[1] != "FLOCK":
            continue
        device = fields[5].split(":")
        if len(device) != 3:
            continue
        try:
            major, minor, inode = int(device[0], 16), int(device[1], 16), int(device[2], 10)
        except ValueError:
            continue
        if (major, minor, inode) == identity:
            return Holding(True, parse(io.read_text(lock.path)))
    return Holding(False, None)


class State(enum.Enum):
    """The result of trying to take the shared lock."""

    HELD = "held"
    NESTED = "nested"
    REFUSED = "refused"
    UNREADABLE = "unreadable"


@dataclasses.dataclass(frozen=True, slots=True)
class Outcome:
    """The lock state and any refusal to show the operator."""

    state: State
    problem: report.Problem | None = None
    holder: Record | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class Condition:
    """Allow a take with no problem, wait on a holder, or stop on an unreadable condition."""

    problem: report.Problem | None = None
    held: bool = False


@dataclasses.dataclass(frozen=True, slots=True)
class Claim:
    """A command's claim and any refusal, with held set for a competing holder."""

    taken: bool
    detail: str
    holder: Record | None
    refusal: report.StageResult | None
    held: bool = False


def take(
    io: sysio.LockingHost,
    *,
    command: str,
    now: datetime.datetime,
    lock: Lock = BACKUP_LOCK,
) -> Outcome:
    """Take the lock, pass a same-process holder, or describe its refusal."""

    io.mkdir(LOCK_DIR, mode=0o700, parents=True, exist_ok=True)
    record = Record(command, os.getpid(), now)
    holder_text = io.take_lock(lock.path, record.to_json())
    if holder_text is None:
        return Outcome(State.HELD)

    holder = parse(holder_text)
    if holder is not None and holder.pid == os.getpid():
        return Outcome(State.NESTED)
    if holder is None:
        # A holder between its flock and its write leaves the file empty.
        return Outcome(
            State.REFUSED,
            report.Problem(
                f"the {lock.noun} lock is held by another gideon command, its record unreadable.",
                lock.wait_fix,
            ),
        )
    return Outcome(
        State.REFUSED,
        report.Problem(
            f"the {lock.noun} lock is held by {holder.command} since "
            f"{holder.started.isoformat()} (pid {holder.pid}).",
            f"Wait for it to finish — ps -p {holder.pid} says whether it still runs "
            "— then retry.",
        ),
        holder,
    )


def _attempt(
    io: sysio.LockingHost,
    *,
    command: str,
    now: datetime.datetime,
    lock: Lock,
    condition: Callable[[], Condition] | None,
) -> Outcome:
    if condition is not None:
        current = condition()
        if current.problem is not None:
            state = State.REFUSED if current.held else State.UNREADABLE
            return Outcome(state, current.problem)
    return take(io, command=command, now=now, lock=lock)


def take_with_wait(
    io: sysio.LockingHost,
    *,
    command: str,
    now: datetime.datetime,
    lock: Lock = MODEL_RECORDS_LOCK,
    wait_seconds: float = MODEL_RECORDS_WAIT_SECONDS,
    poll_seconds: float = MODEL_RECORDS_POLL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    condition: Callable[[], Condition] | None = None,
) -> Outcome:
    """Take the lock at once or poll until it is available or the wait is spent."""

    if not math.isfinite(wait_seconds) or wait_seconds < 0:
        raise ValueError("lock wait must be finite and non-negative")
    if not math.isfinite(poll_seconds) or poll_seconds <= 0:
        raise ValueError("lock poll must be finite and positive")

    remaining = wait_seconds
    while True:
        outcome = _attempt(io, command=command, now=now, lock=lock, condition=condition)
        if outcome.state is not State.REFUSED or remaining <= 0:
            return outcome
        interval = min(poll_seconds, remaining)
        sleep(interval)
        remaining -= interval


def claim(
    io: sysio.LockingHost,
    *,
    command: str,
    now: datetime.datetime,
    lock: Lock = ENGINE_LOCK,
    wait_seconds: float | None = None,
    poll_seconds: float = MODEL_RECORDS_POLL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    condition: Callable[[], Condition] | None = None,
) -> Claim:
    """Take a command's lock, optionally waiting, and describe the outcome."""

    try:
        if wait_seconds is None:
            outcome = _attempt(io, command=command, now=now, lock=lock, condition=condition)
        else:
            outcome = take_with_wait(
                io, command=command, now=now, lock=lock,
                wait_seconds=wait_seconds, poll_seconds=poll_seconds, sleep=sleep,
                condition=condition,
            )
    except OSError as exc:
        refusal = report.StageResult(
            "preconditions",
            False,
            f"the {lock.noun} lock could not be taken: {exc}",
            f"Repair access to the {lock.noun} lock, then retry.",
        )
        return Claim(False, "", None, refusal)

    if outcome.state is State.HELD:
        return Claim(True, f"{lock.noun} lock taken", None, None)
    if outcome.state is State.NESTED:
        return Claim(False, f"{lock.noun} lock held by this process", None, None)

    problem = outcome.problem
    assert problem is not None
    refusal = report.StageResult("preconditions", False, problem.problem, problem.fix)
    return Claim(False, "", outcome.holder, refusal, held=outcome.state is State.REFUSED)


def release_claim(io: sysio.LockingHost, claim: Claim, *, lock: Lock = ENGINE_LOCK) -> None:
    """Release the lock only when this claim took it."""

    if claim.taken:
        release(io, lock=lock)


def release(io: sysio.LockingHost, *, lock: Lock = BACKUP_LOCK) -> None:
    """Release the shared lock held by this process."""

    io.release_lock(lock.path)
