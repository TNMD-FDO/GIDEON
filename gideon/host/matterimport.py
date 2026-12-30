"""Walk one production into a matter and record the files in arrival order."""

import argparse
import json
import re
import signal
import subprocess
import sys
import time
import unicodedata
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Protocol

from gideon.host import (
    agentsession,
    audit,
    backuplock,
    cas,
    importwalk,
    keptturns,
    owui,
    report,
    stack,
    users,
)
from gideon.host.index import reserve
from gideon.host.owuifeedbackshapes import ID_SHAPE
from gideon.host.report import Problem
from gideon.host.sysio import Host, LockingHost, PathLike, RealHost

COMMAND_PATH: Final = "matters import"
IMPORT_ROLE: Final = "gideon_import"
INTENT_KIND: Final = "matter_import"
APPLIED_KIND: Final = "matter_import_walked"
OUTCOMES: Final = ("not read", "waiting", "reading", "read", "searchable")
REASONS: Final = ("too-large", "empty", "link", "special", "unreadable", "path")
# exempt: bound the number of file rows in one psql input and transaction.
BATCH_SIZE: Final = 100
SESSION_PREFIX: Final = ("setsid", "--wait")
# exempt: the plain transcript's spacing and the terminal's redraw interval.
PROGRESS_FILES: Final = 1000
_LIVE_SECONDS: Final = 0.2

_SQLSTATE: Final = re.compile(
    r"^(?:psql:<stdin>:[0-9]+: )?(?:ERROR|FATAL):[ \t]+([0-9A-Z]{5})[ \t]*$", re.MULTILINE,
)
# Connection startup can precede psql's SQLSTATE verbosity setting.
_MISSING_ROLE: Final = re.compile(rf'FATAL:[ \t]+role "{IMPORT_ROLE}" does not exist[ \t]*$', re.MULTILINE)
_FIND: Final = "SELECT status, id FROM public.import_find($1::jsonb->>0, $1::jsonb->>1)"
_BEGIN: Final = "SELECT status, id FROM public.import_begin(($1::jsonb->>0)::uuid, $1::jsonb->>1, $1::jsonb->>2)"
_KNOWN: Final = "SELECT path_key, size, mtime_ns FROM public.import_known(($1::jsonb->>0)::uuid)"
_PUT: Final = "SELECT inserted, already_listed FROM public.import_put(($1::jsonb->>0)::uuid, $1::jsonb->1)"
_SEAL: Final = "SELECT public.import_seal(($1::jsonb->>0)::uuid)"
_LIST: Final = (
    "SELECT json_build_array(path, production, outcome, reason) "
    "FROM public.import_list(($1::jsonb->>0)::uuid, ($1::jsonb->>1)::boolean)"
)
_COUNTS: Final = "SELECT json_build_array(files, outcome, reason) FROM public.import_counts(($1::jsonb->>0)::uuid)"


class MatterImportHost(importwalk.ImportHost, LockingHost, Protocol):
    """The source and store operations plus the lock held for one walk."""


def _refuse(problem: Problem) -> int:
    print(report.refusal(COMMAND_PATH, problem.problem, problem.fix), file=sys.stderr)
    return 1


class _Record:
    """Each call binds a single JSON parameter on the child's standard input."""

    def __init__(self, host: Host, rendered_dir: PathLike) -> None:
        self._host = host
        # A terminal's interrupt reaches its whole foreground group. In a session
        # of its own the record's child finishes its batch while the walk stops.
        self._argv = [
            *SESSION_PREFIX,
            *keptturns.psql_argv(rendered_dir, IMPORT_ROLE, keptturns.KEEPER_DATABASE, "-v", "VERBOSITY=sqlstate"),
        ]
        self._fix = f"Run {stack.logs_fix(rendered_dir, keptturns.POSTGRES_SERVICE)}, then retry."

    def _call(self, statement: str, payload: object) -> str | Problem:
        try:
            child = self._host.run(self._argv, input=keptturns.bind_script(statement, payload))
        except (OSError, subprocess.SubprocessError, UnicodeError):
            return Problem("the import record command could not run.", self._fix)
        if child.returncode != 0:
            diagnostic = child.stderr or ""
            match = _SQLSTATE.search(diagnostic)
            state = match[1] if match else None
            detail = f"the import record failed with exit code {child.returncode}"
            if state:
                detail += f" (SQLSTATE {state})"
            if state in {"42883", "42P01", "42704", "28000"} or _MISSING_ROLE.search(diagnostic):
                return Problem(detail + ".", report.apply_fix())
            return Problem(detail + ".", self._fix)
        return child.stdout if isinstance(child.stdout, str) else self._invalid()

    def _invalid(self) -> Problem:
        return Problem("the import record returned an invalid reply.", self._fix)

    def find(self, matter_id: str, name: str) -> str | Problem | None:
        reply = self._call(_FIND, [matter_id, name])
        if isinstance(reply, Problem):
            return reply
        row = reply.removesuffix("\n")
        if row == "unknown|":
            return None
        status, _, value = row.partition("|")
        if status == "other-matter" and ID_SHAPE.fullmatch(value) and value != matter_id:
            return Problem(
                f"matter {value} already holds this production name.",
                "Choose a new production name, then retry.",
            )
        if status == "standing":
            try:
                if str(uuid.UUID(value)) == value:
                    return value
            except ValueError:
                pass
        return self._invalid()

    def known(self, import_id: str) -> dict[str, tuple[int, int]] | Problem:
        reply = self._call(_KNOWN, [import_id])
        if isinstance(reply, Problem):
            return reply
        rows: dict[str, tuple[int, int]] = {}
        for line in reply.splitlines():
            match = re.fullmatch(r"([0-9a-f]{64})\|([0-9]{1,19})\|(-?[0-9]{1,19})", line)
            if not match or match[1] in rows:
                return self._invalid()
            rows[match[1]] = (int(match[2]), int(match[3]))
        return rows

    def begin(self, import_id: str, matter_id: str, name: str) -> Problem | None:
        reply = self._call(_BEGIN, [import_id, matter_id, name])
        if isinstance(reply, Problem):
            return reply
        if reply.removesuffix("\n") not in (f"begun|{import_id}", f"standing|{import_id}"):
            return self._invalid()
        return None

    def put(self, import_id: str, batch: Sequence[importwalk.Result]) -> int | Problem:
        rows = [
            {
                "path_key": result.entry.path_key,
                "path": result.entry.path,
                "size": result.entry.size,
                "mtime_ns": result.entry.mtime_ns,
                "sha256": result.sha256,
                "reason": result.reason,
            }
            for result in batch
        ]
        reply = self._call(_PUT, [import_id, rows])
        if isinstance(reply, Problem):
            return reply
        match = re.fullmatch(r"([0-9]{1,19})\|([0-9]{1,19})\n?", reply)
        if not match:
            return self._invalid()
        inserted, listed = int(match[1]), int(match[2])
        if inserted + listed != len(batch):
            return self._invalid()
        return listed

    def seal(self, import_id: str) -> Problem | None:
        reply = self._call(_SEAL, [import_id])
        if isinstance(reply, Problem):
            return reply
        # A single void result in psql's tuples-only mode is one blank row.
        if reply != "\n":
            return self._invalid()
        return None

    def _rows(self, reply: str, width: int) -> Iterator[tuple[list[object], str, str] | Problem]:
        """Decode one JSON array per record so pipes in a path stay in that field."""

        for line in reply.splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                yield self._invalid()
                return
            if not isinstance(row, list) or len(row) != width:
                yield self._invalid()
                return
            outcome, reason = row[-2:]
            if outcome not in OUTCOMES:
                yield self._invalid()
                return
            if outcome == "not read":
                # The document can also supply a failure word outside the walk's vocabulary.
                if not isinstance(reason, str) or (reason not in REASONS and not re.fullmatch(r"[a-z]+(?:-[a-z]+)*", reason)):
                    yield self._invalid()
                    return
            elif reason is not None:
                yield self._invalid()
                return
            yield row[:-2], outcome, reason or ""

    def listing(self, import_id: str, name: str, every: bool) -> list[str] | Problem:
        reply = self._call(_LIST, [import_id, every])
        if isinstance(reply, Problem):
            return reply
        lines = []
        for row in self._rows(reply, 4):
            if isinstance(row, Problem):
                return row
            (path, production), outcome, reason = row
            if (
                not isinstance(path, str) or not path or len(path) > importwalk.MAX_PATH_CHARS
                or any(unicodedata.category(char) in {"Cc", "Cs", "Zl", "Zp"} for char in path)
                or production != name or (not every and outcome != "not read")
            ):
                return self._invalid()
            lines.append("\t".join((path, name, outcome, reason)))
        return lines

    def counts(self, import_id: str) -> dict[tuple[str, str], int] | Problem:
        reply = self._call(_COUNTS, [import_id])
        if isinstance(reply, Problem):
            return reply
        totals: dict[tuple[str, str], int] = {}
        for row in self._rows(reply, 3):
            if isinstance(row, Problem):
                return row
            (files,), outcome, reason = row
            if type(files) is not int or files <= 0:
                return self._invalid()
            key = outcome, reason
            if key in totals:
                return self._invalid()
            totals[key] = files
        return totals


def _list(
    io: Host, rendered_dir: PathLike, matter_id: str, name: str, every: bool, in_session: Callable[[], bool] | None,
) -> int:
    if io.geteuid() != 0:
        return _refuse(Problem("root is required", report.root_fix("matters import <matter-id> <name> --list")))
    active = agentsession.in_agent_session(io) if in_session is None else in_session()
    if active:
        return _refuse(Problem("an agent session cannot list imported files.", "Run the list outside the agent session."))
    record = _Record(io, rendered_dir)
    found = record.find(matter_id, name)
    if isinstance(found, Problem):
        return _refuse(found)
    if found is None:
        return _refuse(Problem("the production name is unknown.", "Check the production name and retry."))
    lines = record.listing(found, name, every)
    if isinstance(lines, Problem):
        return _refuse(lines)
    for line in lines:
        print(line)
    return 0


@dataclass(slots=True)
class _Counts:
    walked: int = 0
    read: int = 0
    stored_bytes: int = 0
    already_listed: int = 0
    changed: int = 0
    not_read: dict[str, int] = field(default_factory=dict)

    def remaining(
        self, entries: Sequence[importwalk.Entry], known: dict[str, tuple[int, int]],
    ) -> list[importwalk.Entry]:
        """A known key keeps its original row even when the copy has changed."""

        pending = []
        for entry in entries:
            previous = known.get(entry.path_key)
            if previous is None:
                pending.append(entry)
            elif previous == (entry.size, entry.mtime_ns):
                self.already_listed += 1
            else:
                self.changed += 1
        self.walked = self.already_listed + self.changed
        return pending

    def closing_line(self, import_id: str, matter_id: str) -> str:
        return (
            f"Import {import_id} for matter {matter_id}: {self.walked} walked, {self.read} read, "
            f"{self.stored_bytes} stored bytes, {self.already_listed} already listed, "
            f"{self.changed} changed, {sum(self.not_read.values())} not read."
        )


@contextmanager
def _stop_requests() -> Iterator[Callable[[], bool]]:
    """Finish the current file and its batch before acting on a stop."""

    requested = False

    def stop(signum: int, frame: object) -> None:
        nonlocal requested
        requested = True

    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        for sig in previous:
            signal.signal(sig, stop)
        yield lambda: requested
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


@contextmanager
def _progress(
    files: int, size: int, *, plain: bool, clock: Callable[[], float],
) -> Iterator[Callable[[_Counts], None]]:
    """Flush milestones for a pipe and overwrite one line on a terminal."""

    live = not plain and sys.stdout.isatty()
    next_tick = 0.0
    next_file = PROGRESS_FILES
    drawn = False

    def update(counts: _Counts) -> None:
        nonlocal next_file, next_tick, drawn
        if live:
            now = clock()
            if drawn and now < next_tick and counts.walked < files:
                return
            next_tick = now + _LIVE_SECONDS
            drawn = True
            print(f"\rProgress: {counts.walked}/{files} files, {counts.stored_bytes}/{size} bytes", end="", flush=True)
        else:
            while next_file <= counts.walked:
                print(f"Progress: {next_file}/{files} files, {counts.stored_bytes}/{size} bytes", flush=True)
                next_file += PROGRESS_FILES

    try:
        yield update
    finally:
        if drawn:
            print(flush=True)


def _read_batches(
    record: _Record, import_id: str, walk: importwalk.Walk, pending: Sequence[importwalk.Entry],
    counts: _Counts, stopped: Callable[[], bool], progress: Callable[[_Counts], None],
) -> Problem | None:
    batch: list[importwalk.Result] = []

    def flush() -> Problem | None:
        listed = record.put(import_id, batch)
        if isinstance(listed, Problem):
            return listed
        counts.already_listed += listed
        batch.clear()
        return None

    def until_stop() -> Iterator[importwalk.Entry]:
        for entry in pending:
            if stopped():
                return
            yield entry

    if counts.walked:
        progress(counts)
    for result in walk.read(until_stop()):
        if isinstance(result, Problem):
            return result
        counts.walked += 1
        if result.reason is None:
            counts.read += 1
            counts.stored_bytes += result.entry.size
        else:
            counts.not_read[result.reason] = counts.not_read.get(result.reason, 0) + 1
        batch.append(result)
        if len(batch) == BATCH_SIZE and (problem := flush()):
            return problem
        progress(counts)
    return flush() if batch else None


def _walk(
    io: importwalk.ImportHost, rendered_dir: PathLike, folder: Path, store_root: PathLike, matter_id: str, name: str,
    *, plain: bool, clock: Callable[[], float], stopped: Callable[[], bool],
) -> int:
    """Find the name and keep the folder pinned through the seal."""

    record = _Record(io, rendered_dir)
    found = record.find(matter_id, name)
    if isinstance(found, Problem):
        return _refuse(found)
    import_id = found if found is not None else str(uuid.uuid4())
    with importwalk.walk(io, folder, store_root=store_root, stopped=stopped) as walk:
        if isinstance(walk, Problem):
            return _refuse(walk)
        if stopped():
            # A stop during the enumeration leaves the name unclaimed.
            print("The walk was stopped before any write. Run the same command again to start it.")
            return 1
        known = record.known(import_id) if found is not None else {}
        if isinstance(known, Problem):
            return _refuse(known)
        counts = _Counts()
        pending = counts.remaining(walk.entries, known)
        files = sum(entry.reason is None for entry in pending)
        size = sum(entry.bytes_to_store for entry in pending)
        space = reserve.read_free_bytes(io)
        if isinstance(space, Problem):
            return _refuse(space)
        _, free = space
        if size > free:
            return _refuse(Problem(
                f"the import needs {size} bytes but the data volume has {free} free bytes.",
                f"Free space under /data as {reserve.RUNBOOK_ROW} says, then retry.",
            ))

        if stopped():
            print("The walk was stopped before any write. Run the same command again to start it.")
            return 1

        run_id = str(uuid.uuid4())

        def write(kind: str, detail: dict[str, object]) -> str | None:
            row = audit.AuditRow(
                run_id=run_id, kind=kind, actor_user_id=None, user_id=None, chat_id=None, kb_ids=(matter_id,),
                detail={"import_id": import_id, "name": name, **detail},
            )
            return audit.write_rows(io, rendered_dir, (row,))

        if write(INTENT_KIND, {"files_to_read": files, "bytes_to_read": size}) is not None:
            return _refuse(Problem("the intent audit write failed. Nothing was changed.", users.audit_fix()))
        if problem := record.begin(import_id, matter_id, name):
            return _refuse(problem)
        with _progress(len(walk.entries), size, plain=plain, clock=clock) as progress:
            if problem := _read_batches(record, import_id, walk, pending, counts, stopped, progress):
                return _refuse(problem)
        if stopped():
            print(counts.closing_line(import_id, matter_id))
            print("The walk was stopped. Run the same command again to continue it.")
            return 1
        if problem := record.seal(import_id):
            return _refuse(problem)
        if write(APPLIED_KIND, asdict(counts)) is not None:
            return _refuse(Problem("the import was sealed but its applied audit row is unconfirmed.", users.audit_fix()))
        totals = record.counts(import_id)
        if isinstance(totals, Problem):
            return _refuse(totals)
    print(counts.closing_line(import_id, matter_id))
    if counts.changed:
        print("Changed files keep their original rows. Use a new production name to read them again.")
    for (outcome, reason), count in totals.items():
        label = f"{outcome} ({reason})" if reason else outcome
        print(f"{label}: {count}")
    if any(outcome == "not read" for outcome, _ in totals):
        print(report.next_step(f"matters import {matter_id} {name} --list"))
    return 0


def run_matters_import(
    args: argparse.Namespace,
    *,
    host: MatterImportHost | None = None,
    rendered_dir: PathLike = users.RENDERED_DIR,
    site_path: PathLike = users.SITE_PATH,
    client_factory: Callable[..., owui.Client] | None = None,
    store_root: PathLike = cas.ROOT,
    import_home: PathLike = importwalk.IMPORT_HOME,
    in_session: Callable[[], bool] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Import one named production into a matter."""

    io = host or RealHost()
    if not ID_SHAPE.fullmatch(args.matter_id):
        return _refuse(Problem("the matter id is invalid.", "Use the knowledge base id from its address in the frontend."))
    if not importwalk.NAME_SHAPE.fullmatch(args.name):
        return _refuse(Problem("the production name is invalid.", "Use YYYY-MM-DD-NN with digits and hyphens only."))
    if (mode := getattr(args, "list", None)) is not None:
        return _list(io, rendered_dir, args.matter_id, args.name, mode == "all", in_session)

    prepared = users.prepare_reconcile(io, COMMAND_PATH, site_path, client_factory, sleep)
    if isinstance(prepared, Problem):
        return _refuse(prepared)
    _, admin_client = prepared
    try:
        bases = admin_client().knowledge_all()
    except (owui.OwuiError, OSError) as exc:
        return _refuse(Problem(*users.frontend_failure(exc)))
    if not any(base.id == args.matter_id for base in bases):
        return _refuse(Problem(
            "the frontend does not hold this matter.",
            "Use the knowledge base id from its address in the frontend.",
        ))

    folder = importwalk.check_wall(io, import_home, args.name)
    if isinstance(folder, Problem):
        return _refuse(folder)
    if audit.probe(io, rendered_dir) is not None:
        return _refuse(Problem("the audit writer is unavailable.", users.audit_fix()))

    claim = backuplock.claim(
        io, command=report.command_name(COMMAND_PATH), now=datetime.now(UTC), lock=backuplock.IMPORT_LOCK,
    )
    if claim.refusal is not None:
        return _refuse(Problem(claim.refusal.detail, claim.refusal.fix))
    if not claim.taken:
        return _refuse(Problem("an import is already walking in this process.", backuplock.IMPORT_LOCK.wait_fix))
    try:
        with _stop_requests() as stopped:
            return _walk(
                io, rendered_dir, folder, store_root, args.matter_id, args.name,
                plain=getattr(args, "plain", False), clock=clock, stopped=stopped,
            )
    finally:
        backuplock.release_claim(io, claim, lock=backuplock.IMPORT_LOCK)
