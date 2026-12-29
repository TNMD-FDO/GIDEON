"""Reseed the lexical store on fresh data or roll back to its previous root."""

import argparse
import contextlib
import os
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

from gideon.host import (
    announcesync,
    apply,
    backuplock,
    derivedstores,
    owui,
    report,
    site,
    stack,
)
from gideon.host.index import bindingcheck, lexical, record, reserve
from gideon.host.render.opensearch import (
    OPENSEARCH_DATA_ROOT,
    OPENSEARCH_PASSWORD_SECRET_NAME,
    OPENSEARCH_SERVICE_NAME,
    OPENSEARCH_TURN_SECRET_NAME,
)
from gideon.host.report import Problem, StageResult
from gideon.host.stages import site_problem
from gideon.host.steps.disk import opensearch_data_root_permissions
from gideon.host.sysio import Host, LockingHost, PathLike, RealHost

COMMAND_PATH = "index reseed"
_ROLLBACK_PATH = f"{COMMAND_PATH} --rollback"


class ReseedHost(LockingHost, Protocol):
    """Host operations for reseeding, including durable directory changes."""

    def sync_directory(self, path: PathLike) -> None: ...

    def make_owned_directory(self, path: PathLike, uid: int, gid: int, mode: int) -> None: ...

    def staging_problem(self, path: PathLike) -> str | None: ...


class RealReseedHost(RealHost):
    """The real host, preparing a new root where no other account can reach it."""

    def staging_problem(self, path: PathLike) -> str | None:
        """Name why the parent one level up cannot stage a root for *path*, or None."""

        target = Path(path)
        staging_parent = target.parent.parent
        try:
            parent_facts = os.lstat(staging_parent)
            device = os.lstat(target.parent).st_dev
        except OSError as exc:
            return f"{staging_parent} could not be read ({type(exc).__name__})"
        if not stat.S_ISDIR(parent_facts.st_mode) or parent_facts.st_uid != os.geteuid():
            return f"{staging_parent} is not a directory owned by this account"
        if parent_facts.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return f"{staging_parent} is writable by a group or other accounts"
        if parent_facts.st_dev != device:
            return f"{staging_parent} is not on the filesystem of {target.parent}"
        return None

    def make_owned_directory(self, path: PathLike, uid: int, gid: int, mode: int) -> None:
        # The root's parent is writable by the service account, so the root is
        # made and given its owner and mode one level up, in a parent only this
        # account can change, then published by one rename on the same filesystem.
        target = Path(path)
        problem = self.staging_problem(target)
        if problem is not None:
            raise PermissionError(problem)
        staging = target.parent.parent / f".{target.name}.new"
        if os.path.lexists(staging):
            os.rmdir(staging)
        os.mkdir(staging, 0o700)
        os.chown(staging, uid, gid)
        os.chmod(staging, mode)
        # A rename never follows a link at its target and replaces only an empty
        # directory, so what stands at the path afterwards is the root made here.
        os.rename(staging, target)


@dataclass(frozen=True, slots=True)
class ReseedPaths:
    """The live root and the sibling paths used to exchange it."""

    data: Path = Path(OPENSEARCH_DATA_ROOT)
    aside: Path = derivedstores.OPENSEARCH_RESEED_ASIDE
    removing: Path = derivedstores.OPENSEARCH_RESEED_REMOVING
    discard: Path = derivedstores.OPENSEARCH_RESEED_DISCARD


@dataclass(frozen=True, slots=True)
class Reading:
    """The lexical store's per-index counts and sizes and its alias targets."""

    counts: Mapping[str, int]
    bytes: Mapping[str, int]
    aliases: Mapping[str, tuple[str, ...]]


@dataclass(slots=True)
class _Stage:
    name: str
    started: float
    monotonic: Callable[[], float]

    def finish(self, detail: str, fix: str = "") -> None:
        elapsed = self.monotonic() - self.started
        report.print_stage(StageResult(self.name, not fix, f"{detail} ({elapsed:.1f} s)", fix))

    def advance(self, name: str, detail: str) -> None:
        self.finish(detail)
        self.begin(name)

    def begin(self, name: str) -> None:
        self.name = name
        self.started = self.monotonic()


@dataclass(slots=True)
class _Announcement:
    io: ReseedHost
    rendered_dir: PathLike
    hostname: str
    timezone: ZoneInfo
    site_path: PathLike
    command: str
    clock: Callable[[], datetime]
    client_factory: Callable[..., owui.Client] | None
    handle: announcesync.RaiseHandle | None = None

    def raise_banner(self) -> str:
        self.handle, row = announcesync.raise_announcement(
            self.io, self.rendered_dir, command=self.command, hostname=self.hostname,
            timezone=self.timezone, site_path=self.site_path, now=self.clock(), client_factory=self.client_factory,
        )
        return row.detail

    def clear(self, stage: _Stage) -> None:
        if self.handle is None:
            return
        row = announcesync.clear_announcement(
            self.io, self.rendered_dir, self.handle, hostname=self.hostname,
            timezone=self.timezone, site_path=self.site_path, now=self.clock(), client_factory=self.client_factory,
        )
        self.handle = None
        if row is None:
            return
        try:
            stage.finish(row.detail, row.fix)
        except OSError:
            # A closed output must not turn a cleared banner into an internal error.
            with contextlib.suppress(OSError):
                print(f"{row.name}: {row.detail}", file=sys.stderr)


class _Refusal(Exception):
    def __init__(self, problem: Problem) -> None:
        super().__init__(problem.problem)
        self.problem = problem


def _require[T](result: T | Problem) -> T:
    if isinstance(result, Problem):
        raise _Refusal(result)
    return result


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _again(command_path: str = COMMAND_PATH) -> str:
    return f"Run {report.command(command_path)} again."


def _rollback_fix() -> str:
    return f"Run {report.command(_ROLLBACK_PATH)}."


def _with_retry(fix: str, command_path: str = COMMAND_PATH) -> str:
    if report.command(command_path) in fix:
        return fix
    return f"{fix} {_again(command_path)}" if fix else _again(command_path)


def _run(io: Host, argv: Sequence[str], action: str, fix: str) -> str:
    try:
        result = io.run(argv)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise _Refusal(Problem(
            f"{action} could not run ({type(exc).__name__})",
            f"Restore access to {argv[0]}. {fix}",
        )) from exc
    if result.returncode != 0:
        if result.returncode == 127:
            fix = f"Restore access to {argv[0]}. {fix}"
        raise _Refusal(Problem(
            f"{action} failed (exit {result.returncode}): {report.command_detail(result)}", fix,
        ))
    return result.stdout


def _parent_entries(io: Host, path: Path) -> list[str]:
    try:
        return io.listdir(path.parent)
    except OSError as exc:
        raise _Refusal(Problem(
            f"could not list {path.parent} ({type(exc).__name__})",
            f"Make {path.parent} readable.",
        )) from exc


def _root_identity(io: Host, root: Path, permissions: tuple[int, int, int]) -> None:
    uid, gid, mode = permissions
    fix = (
        f"Make {root} a plain directory owned by {uid}:{gid} with mode {mode:04o} "
        "on its parent's filesystem."
    )
    # GNU stat does not follow a symlink unless asked to dereference it.
    raw = _run(io, ("stat", "--format=%f %u %g %d", "--", str(root)), f"reading {root}", fix)
    try:
        raw_mode, raw_uid, raw_gid, raw_device = raw.split()
        root_mode = int(raw_mode, 16)
        root_uid, root_gid, root_device = int(raw_uid), int(raw_gid), int(raw_device)
        parent_device = io.stat(root.parent).st_dev
    except (OSError, ValueError) as exc:
        raise _Refusal(Problem(f"could not read the directory identity of {root}", fix)) from exc
    if (
        not stat.S_ISDIR(root_mode) or stat.S_IMODE(root_mode) != mode
        or (root_uid, root_gid) != (uid, gid) or root_device != parent_device
    ):
        raise _Refusal(Problem(f"{root} does not match the OpenSearch data root layout", fix))


def _store_ready(
    io: Host, rendered_dir: PathLike, sleep: Callable[[float], None], *, wait_seconds: float | None = None,
) -> None:
    ready, detail, service = apply.wait_for_services(
        io, rendered_dir, (OPENSEARCH_SERVICE_NAME,), sleep,
        exact=False, require_healthy=True, attempts=1, wait_seconds=wait_seconds, fail_on_command_error=True,
    )
    if not ready:
        raise _Refusal(Problem(detail, f"Check Docker Compose access and run {stack.logs_fix(rendered_dir, service)}."))


def _check_project(io: Host, rendered_dir: PathLike, command_path: str) -> None:
    job = _require(lexical.live_index_job(io, rendered_dir, report.command(command_path)))
    if job is not None:
        raise _Refusal(Problem(f"index job {job} is queued or running", "Wait for the job to finish."))
    if command_path == COMMAND_PATH:
        outstanding = _require(bindingcheck.outstanding_jobs(io, rendered_dir, command_path=command_path))
        if outstanding:
            raise _Refusal(Problem(f"{outstanding} binding jobs are queued or running", "Wait for the binding jobs to finish."))
    services = _require(stack.declared_services(io, rendered_dir))
    if OPENSEARCH_SERVICE_NAME not in services:
        raise _Refusal(Problem(
            "the rendered Compose file declares no OpenSearch service",
            report.apply_fix(),
        ))


def _check_staging(io: ReseedHost, root: Path) -> None:
    # Read while nothing has changed, since both forms make a root through it.
    problem = io.staging_problem(root)
    if problem is not None:
        raise _Refusal(Problem(
            f"a new data root cannot be prepared: {problem}",
            f"Make {root.parent.parent} a directory owned by root, writable by no group or other account, "
            f"on the filesystem of {root.parent}.",
        ))


def _preconditions(
    io: ReseedHost, rendered_dir: PathLike, paths: ReseedPaths,
    permissions: tuple[int, int, int], sleep: Callable[[float], None],
) -> None:
    _check_project(io, rendered_dir, COMMAND_PATH)
    _store_ready(io, rendered_dir, sleep)
    for secret in (OPENSEARCH_PASSWORD_SECRET_NAME, OPENSEARCH_TURN_SECRET_NAME):
        _require(derivedstores.store_secret(io, secret))
    _root_identity(io, paths.data, permissions)
    _check_staging(io, paths.data)


def _read(io: Host, rendered_dir: PathLike) -> Reading:
    indices = _require(derivedstores.opensearch_indices(io, rendered_dir))
    sizes: dict[str, int] = {}
    for index in indices:
        if index.primary_bytes is None:
            raise _Refusal(Problem(
                f"OpenSearch index {index.name} is closed",
                f"Open or delete {index.name}, then run {report.command(COMMAND_PATH)} again.",
            ))
        sizes[index.name] = index.primary_bytes
    counts: dict[str, int] = {}
    if sizes:
        password = _require(derivedstores.store_secret(io, OPENSEARCH_PASSWORD_SECRET_NAME))
        for name in sizes:
            count = _require(derivedstores.opensearch_document_count(io, rendered_dir, password, name))
            if count is None:
                raise _Refusal(Problem(f"OpenSearch index {name} disappeared during the reading", _again()))
            counts[name] = count
    aliases = _require(derivedstores.opensearch_aliases(io, rendered_dir))
    return Reading(counts, sizes, aliases)


def _check_space(io: Host, data: Path, needed: int) -> str:
    _, free = _require(reserve.read_free_bytes(io, path=data))
    detail = f"{free} bytes free on the filesystem containing {data}, {needed} primary bytes needed"
    if free < needed:
        raise _Refusal(Problem(detail, f"Free space on the filesystem containing {data}."))
    return detail


def _snapshot(
    io: Host, rendered_dir: PathLike, names: tuple[str, ...], now: datetime,
    monotonic: Callable[[], float],
) -> str:
    _require(derivedstores.snapshot_opensearch(io, rendered_dir, now, monotonic))
    newest = _require(derivedstores.newest_opensearch_snapshot(io, rendered_dir))
    expected = derivedstores.opensearch_snapshot_name(now)
    if newest is None or newest.name != expected:
        found = "none" if newest is None else newest.name
        raise _Refusal(Problem(f"expected newest snapshot {expected}, found {found}", _again()))
    if newest.state != "SUCCESS" or newest.successful_shards != newest.total_shards or newest.failed_shards:
        raise _Refusal(Problem(
            f"snapshot {expected} is {newest.state}: {newest.successful_shards}/{newest.total_shards} "
            f"successful shards, {newest.failed_shards} failed", _again(),
        ))
    if newest.indices != names:
        raise _Refusal(Problem(
            f"snapshot {expected} has indices {', '.join(newest.indices) or 'none'}, "
            f"expected {', '.join(names)}", _again(),
        ))
    return f"snapshot {expected} verified ({newest.total_shards} successful shards)"


def _compose(io: Host, rendered_dir: PathLike, *args: str) -> None:
    service = OPENSEARCH_SERVICE_NAME
    _run(io, stack.compose_argv(rendered_dir, *args, service),
         f"Compose {args[0]} for {service}", f"Run {stack.logs_fix(rendered_dir, service)}.")


def _start(io: Host, rendered_dir: PathLike, sleep: Callable[[float], None]) -> None:
    _compose(io, rendered_dir, "up", "-d", "--no-deps")
    _store_ready(io, rendered_dir, sleep, wait_seconds=apply.STORE_TIER_WAIT_SECONDS)


def _rename(io: Host, source: Path, target: Path) -> None:
    fix = f"Inspect {source} and {target}."
    if target.name in _parent_entries(io, target):
        raise _Refusal(Problem(f"rename target already exists: {target}", fix))
    _run(io, ("mv", "-T", "--", str(source), str(target)), f"renaming {source} to {target}", fix)


def _sync_directory(io: ReseedHost, directory: Path) -> None:
    try:
        io.sync_directory(directory)
    except OSError as exc:
        raise _Refusal(Problem(f"could not sync {directory} ({type(exc).__name__})",
                               f"Check the filesystem containing {directory}.")) from exc


def _make_root(io: ReseedHost, root: Path, permissions: tuple[int, int, int]) -> None:
    uid, gid, mode = permissions
    try:
        io.make_owned_directory(root, uid, gid, mode)
    except OSError as exc:
        raise _Refusal(Problem(f"could not prepare {root} ({type(exc).__name__})", "")) from exc
    _sync_directory(io, root)
    _sync_directory(io, root.parent)


def _remove_root(io: Host, root: Path) -> None:
    _run(io, ("rm", "-rf", "--one-file-system", "--", str(root)), f"removing {root}", "")


def _removal_pending(io: Host, paths: ReseedPaths) -> bool:
    _require(derivedstores.unfinished_reseed(io, command_path=COMMAND_PATH, aside=paths.aside, discard=paths.discard))
    return paths.removing.name in _parent_entries(io, paths.data)


def _locations(paths: ReseedPaths, entries: Sequence[str]) -> str:
    return ", ".join(
        f"{path} ({'present' if path.name in entries else 'absent'})"
        for path in (paths.aside, paths.data, paths.discard, paths.removing)
    )


def _compare(io: Host, rendered_dir: PathLike, before: Reading) -> str:
    if before.counts:
        after = _read(io, rendered_dir)
        if after.counts.keys() != before.counts.keys():
            raise _Refusal(Problem(
                f"restored indices {', '.join(sorted(after.counts)) or 'none'} differ from "
                f"the original indices {', '.join(sorted(before.counts))}", "",
            ))
        for name, count in before.counts.items():
            if after.counts[name] != count:
                raise _Refusal(Problem(
                    f"index {name} has {after.counts[name]} documents after recovery, expected {count}", "",
                ))
        if after.aliases != before.aliases:
            changed = sorted(name for name in before.aliases.keys() | after.aliases.keys()
                             if before.aliases.get(name) != after.aliases.get(name))
            raise _Refusal(Problem(f"restored alias targets differ for {', '.join(changed)}", ""))
    rows = _require(record.read_generations(io, rendered_dir, command_path=COMMAND_PATH))
    readers = _require(derivedstores.verify_turn_readers(
        io, rendered_dir, tuple(row.gen_id for row in rows if row.state == "live"),
        stores=(OPENSEARCH_SERVICE_NAME,), lexical_fix=f"{_rollback_fix()} Then run {report.command('apply')}.",
    ))
    return f"verified {len(before.counts)} indices, {len(before.aliases)} aliases; {readers.clause}"


def _run_forward(
    io: ReseedHost, rendered_dir: PathLike, paths: ReseedPaths, stage: _Stage,
    clock: Callable[[], datetime], sleep: Callable[[float], None],
    prepare: Callable[[], tuple[_Announcement, str]],
) -> int:
    announcement: _Announcement | None = None
    stop_attempted = False
    swapped = False
    removal_started = False
    try:
        announcement, lock_detail = prepare()
        if _removal_pending(io, paths):
            removal_started = True
            _remove_root(io, paths.removing)
            stage.finish(f"finished removing the old data root at {paths.removing}")
            return 0
        permissions = opensearch_data_root_permissions()
        _preconditions(io, rendered_dir, paths, permissions, sleep)
        stage.advance("reading", f"{lock_detail}; OpenSearch healthy; verified {paths.data}")

        before = _read(io, rendered_dir)
        names = tuple(sorted(before.counts))
        needed = sum(before.bytes.values())
        space = _check_space(io, paths.data, needed)
        indices = ", ".join(f"{name} ({before.counts[name]} documents, {before.bytes[name]} bytes)" for name in names)
        stage.advance("snapshot", f"indices: {indices or 'none'}; aliases: {len(before.aliases)}; {space}")

        snapshot_detail = "skipped (no index)"
        if names:
            snapshot_detail = _snapshot(io, rendered_dir, names, clock(), stage.monotonic)
            snapshot_detail += f"; {_check_space(io, paths.data, needed)}"
        stage.advance("announce", snapshot_detail)
        stage.advance("stop", announcement.raise_banner())

        down_since = stage.started
        stop_attempted = True
        _compose(io, rendered_dir, "stop")
        stage.advance("swap", "OpenSearch stopped")

        _rename(io, paths.data, paths.aside)
        swapped = True
        _sync_directory(io, paths.data.parent)
        _make_root(io, paths.data, permissions)
        stage.advance("start", f"moved {paths.data} to {paths.aside}; created an empty root")

        _start(io, rendered_dir, sleep)
        stage.advance("recover", "OpenSearch started and healthy")

        recovery_detail = "skipped (no index)"
        if names:
            recovered = _require(derivedstores.recover_opensearch(io, rendered_dir, stage.monotonic))
            if recovered.names != names:
                raise _Refusal(Problem(
                    f"recovered indices {', '.join(recovered.names) or 'none'}, expected {', '.join(names)}", "",
                ))
            recovery_detail = derivedstores.recovery_clause(recovered)
        stage.advance("compare", recovery_detail)

        compared = _compare(io, rendered_dir, before)
        downtime = stage.monotonic() - down_since
        stage.advance("remove", compared)

        _rename(io, paths.aside, paths.removing)
        removal_started = True
        _sync_directory(io, paths.removing.parent)
        _remove_root(io, paths.removing)
        stage.advance("clear", f"removed the old data root at {paths.removing}")
        announcement.clear(stage)
        stage.begin("summary")
        stage.finish(f"OpenSearch reseeded; unavailable for {downtime:.1f} s")
        print(report.next_step("apply"))
        return 0
    except (_Refusal, KeyboardInterrupt, OSError, subprocess.SubprocessError, ValueError) as exc:
        # A failed child, a bad reply, or a stage row that cannot be written
        # still leaves the store as the stage it stopped in requires.
        if isinstance(exc, _Refusal):
            interrupted = False
            detail, fix = exc.problem.problem, exc.problem.fix
        else:
            interrupted = True
            detail = "interrupted" if isinstance(exc, KeyboardInterrupt) else f"stopped by {type(exc).__name__}"
            fix = ""
            try:
                # A rename can take effect before its child reports completion.
                if stage.name == "swap" and not swapped:
                    entries = _parent_entries(io, paths.data)
                    swapped = paths.aside.name in entries and paths.data.name not in entries
                if stage.name == "remove" and not removal_started:
                    entries = _parent_entries(io, paths.data)
                    removal_started = paths.removing.name in entries and paths.aside.name not in entries
            except _Refusal as unreadable:
                stage.finish(f"{detail}; {unreadable.problem.problem}", _with_retry(
                    f"Inspect {paths.data}, {paths.aside}, and {paths.removing} before proceeding.",
                ))
                return 1
        if removal_started:
            detail += f"; reseed complete, OpenSearch remains running, cleanup path: {paths.removing}"
            if interrupted:
                fix = f"If {paths.removing} remains, run {report.command(COMMAND_PATH)} to finish the removal."
        elif swapped:
            detail += f"; kept the old data root at {paths.aside}"
            rollback = _rollback_fix()
            if stage.name == "start" and fix:
                fix = f"{fix} {rollback}"
            elif not fix.startswith(rollback):
                fix = rollback
            try:
                _compose(io, rendered_dir, "stop")
            except _Refusal as stop_error:
                detail += f"; could not stop the new store: {stop_error.problem.problem}"
                fix = f"{stop_error.problem.fix} {fix}"
            else:
                detail += "; the new store is stopped"
        elif stop_attempted:
            try:
                _start(io, rendered_dir, sleep)
            except _Refusal as start_error:
                detail += f"; could not restart the untouched store: {start_error.problem.problem}"
                fix = f"{fix} {start_error.problem.fix}"
            else:
                detail += "; OpenSearch restarted on its untouched root"
        elif interrupted:
            detail += "; nothing changed in the live store or its data root"
        try:
            stage.finish(detail, _with_retry(fix))
        except OSError:
            # The recovery command must still reach the operator when the rows cannot.
            print(report.refusal(COMMAND_PATH, f"{stage.name}: {detail}", _with_retry(fix)), file=sys.stderr)
        return 1
    finally:
        if announcement is not None and announcement.handle is not None:
            announcement.clear(_Stage("clear", stage.monotonic(), stage.monotonic))


def _run_rollback(
    io: ReseedHost, rendered_dir: PathLike, paths: ReseedPaths, stage: _Stage,
    sleep: Callable[[float], None], prepare: Callable[[], tuple[_Announcement, str]],
) -> int:
    announcement: _Announcement | None = None
    try:
        announcement, lock_detail = prepare()
        _check_project(io, rendered_dir, _ROLLBACK_PATH)
        entries = _parent_entries(io, paths.data)
        aside = paths.aside.name in entries
        live = paths.data.name in entries
        discard = paths.discard.name in entries
        if not aside and not discard:
            stage.finish(f"{lock_detail}; nothing to roll back")
            return 0

        if (aside and live and discard) or (discard and not aside and not live) or paths.removing.name in entries:
            raise _Refusal(Problem(
                f"cannot roll back this combination of directories: {_locations(paths, entries)}",
                "Inspect the listed paths and resolve the unexpected layout.",
            ))

        if aside:
            permissions = opensearch_data_root_permissions()
            _root_identity(io, paths.aside, permissions)
            if not live and not discard:
                _check_staging(io, paths.discard)
            stage.advance("announce", f"{lock_detail}; verified {paths.aside}")
            stage.advance("stop", announcement.raise_banner())
            _compose(io, rendered_dir, "stop")
            stage.advance("swap", "OpenSearch stopped")

            if live:
                _rename(io, paths.data, paths.discard)
                _sync_directory(io, paths.discard.parent)
            elif not discard:
                _make_root(io, paths.discard, permissions)
            _rename(io, paths.aside, paths.data)
            _sync_directory(io, paths.data.parent)
            stage.advance("start", f"restored {paths.data} from {paths.aside}; kept {paths.discard}")
        else:
            stage.advance("announce", f"{lock_detail}; resuming with {paths.data} in place and {paths.discard} kept")
            stage.advance("start", announcement.raise_banner())

        _start(io, rendered_dir, sleep)
        stage.advance("verify", "OpenSearch started and healthy")

        verified = _read(io, rendered_dir)
        counts = ", ".join(f"{name} ({count} documents)" for name, count in sorted(verified.counts.items()))
        aliases = "; ".join(f"{alias} -> {', '.join(names)}" for alias, names in sorted(verified.aliases.items()))
        stage.advance("remove", f"service user signed in; indices: {counts or 'none'}; aliases: {aliases or 'none'}")

        _remove_root(io, paths.discard)
        stage.advance("clear", f"removed {paths.discard}")
        announcement.clear(stage)
        stage.begin("summary")
        stage.finish("OpenSearch rollback complete")
        print(report.next_step(COMMAND_PATH))
        return 0
    except _Refusal as exc:
        stage.finish(exc.problem.problem, _with_retry(exc.problem.fix, _ROLLBACK_PATH))
        return 1
    except KeyboardInterrupt:
        try:
            locations = _locations(paths, _parent_entries(io, paths.data))
        except _Refusal as unreadable:
            locations = f"{paths.aside}, {paths.data}, {paths.discard}, {paths.removing} ({unreadable.problem.problem})"
        stage.finish(f"interrupted; paths left: {locations}", _again(_ROLLBACK_PATH))
        return 1
    finally:
        if announcement is not None and announcement.handle is not None:
            announcement.clear(_Stage("clear", stage.monotonic(), stage.monotonic))


def run_index_reseed(
    args: argparse.Namespace, *, host: ReseedHost | None = None,
    rendered_dir: PathLike = "/etc/gideon/rendered", site_path: PathLike = "/etc/gideon/site.yaml",
    paths: ReseedPaths = ReseedPaths(), clock: Callable[[], datetime] = _utc_now,
    sleep: Callable[[float], None] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
    client_factory: Callable[..., owui.Client] | None = None,
) -> int:
    """Reseed the production lexical store or restore its previous root."""

    io = RealReseedHost() if host is None else host
    command_path = _ROLLBACK_PATH if args.rollback else COMMAND_PATH
    if io.geteuid() != 0:
        print(report.refusal(COMMAND_PATH, "root privileges are required.",
                             report.root_fix(command_path)), file=sys.stderr)
        return 2

    stage = _Stage("preconditions", monotonic(), monotonic)
    locks = ExitStack()

    def prepare() -> tuple[_Announcement, str]:
        loaded = site.load_site(Path(site_path), host=io)
        if loaded.errors or loaded.config is None:
            fix = " ".join(dict.fromkeys(error.fix for error in loaded.errors))
            raise _Refusal(Problem(site_problem(loaded) or "the site file is invalid", fix))

        label = report.command_name(command_path)
        corpus = backuplock.claim(io, command=label, now=clock(), lock=backuplock.CORPUS_LOCK)
        if corpus.refusal is not None:
            raise _Refusal(Problem(corpus.refusal.detail, corpus.refusal.fix))
        if not corpus.taken:
            raise _Refusal(Problem("a corpus command is already running in this process", "Wait for it to finish."))
        locks.callback(backuplock.release_claim, io, corpus, lock=backuplock.CORPUS_LOCK)
        try:
            backup = backuplock.take(io, command=label, now=clock(), lock=backuplock.BACKUP_LOCK)
        except OSError as exc:
            raise _Refusal(Problem("backup lock could not be taken", "Repair access to the backup lock.")) from exc
        if backup.state is backuplock.State.REFUSED:
            assert backup.problem is not None
            raise _Refusal(backup.problem)
        if backup.state is backuplock.State.HELD:
            locks.callback(backuplock.release, io, lock=backuplock.BACKUP_LOCK)
        backup_detail = "backup lock taken" if backup.state is backuplock.State.HELD else "backup lock held by this process"
        engine = backuplock.claim(io, command=label, now=clock(), lock=backuplock.ENGINE_LOCK)
        if engine.refusal is not None:
            raise _Refusal(Problem(engine.refusal.detail, engine.refusal.fix))
        if not engine.taken:
            raise _Refusal(Problem("an engine command is already running in this process", "Wait for it to finish."))
        locks.callback(backuplock.release_claim, io, engine, lock=backuplock.ENGINE_LOCK)
        outcome = apply.take_matters_lock(io, command_path=command_path, now=clock(), sleep=sleep)
        if outcome.problem is not None:
            raise _Refusal(outcome.problem)
        if outcome.state is backuplock.State.HELD:
            locks.callback(backuplock.release, io, lock=backuplock.MATTERS_LOCK)
        lock_detail = f"{corpus.detail}; {backup_detail}; {engine.detail}"
        config = loaded.config
        announcement = _Announcement(
            io, rendered_dir, config.hostname, ZoneInfo(config.office.timezone), site_path,
            label, clock, client_factory,
        )
        return announcement, lock_detail

    with locks:
        if args.rollback:
            return _run_rollback(io, rendered_dir, paths, stage, sleep, prepare)
        return _run_forward(io, rendered_dir, paths, stage, clock, sleep, prepare)
