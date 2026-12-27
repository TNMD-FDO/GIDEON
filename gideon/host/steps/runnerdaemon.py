"""Converge the CI runner's independent rootless Docker daemon."""

import json
import stat
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath
from subprocess import SubprocessError, TimeoutExpired
from typing import cast

from gideon.host import report
from gideon.host.steps import (
    CheckResult,
    Disposition,
    PasswdEntry,
    ProvisionContext,
    StepFailure,
    apt_install,
)
from gideon.host.sysio import CompletedText, Host, LstatHost

CONTEXT_NAME = "gideon-runner"
STORE_DIRECTORY = "/data/runner-docker"
# The setup tool emits a trailing space after ExecStart when no flags are set.
DOCKER_UNIT = """\
[Unit]
Description=Docker Application Container Engine (Rootless)
Documentation=https://docs.docker.com/go/rootless/
Requires=dbus.socket

[Service]
Environment=PATH=/usr/bin:/sbin:/usr/sbin:/usr/local/sbin:/usr/local/bin:/bin
ExecStart=/usr/bin/dockerd-rootless.sh\x20
ExecReload=/bin/kill -s HUP $MAINPID
TimeoutSec=0
RestartSec=2
Restart=always
StartLimitBurst=3
StartLimitInterval=60s
LimitNOFILE=infinity
LimitNPROC=infinity
LimitCORE=infinity
TasksMax=infinity
Delegate=yes
Type=notify
NotifyAccess=all
KillMode=mixed

[Install]
WantedBy=default.target
"""

_ACCOUNT = "gh-runner"
_UNIT = "docker.service"
_PACKAGES = ("uidmap", "docker-ce-rootless-extras")
SUBID_FILES = ("/etc/subuid", "/etc/subgid")
_SUBID_COUNT = 65536
_LINGER = f"/var/lib/systemd/linger/{_ACCOUNT}"
_DAEMON_FILE = ".config/docker/daemon.json"
_UNIT_FILE = f".config/systemd/user/{_UNIT}"
# Omitting insecure-registries keeps Docker's default loopback trust.
_DAEMON_TEXT = json.dumps({"data-root": STORE_DIRECTORY}, indent=2) + "\n"
_DIRECTORIES = (".config", ".config/docker", ".config/systemd", ".config/systemd/user")
_DIRECTORY_MODE = 0o700
_FILE_MODE = 0o600
_PYTHON = "/usr/bin/python3"
# Run as the account. It reads the inherited standard input, since the account
# cannot reopen a pipe root created through /dev/stdin, and replaces the file
# in one rename so a reader never sees a partial text.
WRITER_PROGRAM = f"""\
import os, sys
path = sys.argv[1]
temporary = path + ".gideon-new"
data = sys.stdin.buffer.read()
try:
    os.unlink(temporary)
except FileNotFoundError:
    pass
descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o{_FILE_MODE:o})
with os.fdopen(descriptor, "wb") as stream:
    stream.write(data)
    stream.flush()
    os.fsync(stream.fileno())
os.chmod(temporary, 0o{_FILE_MODE:o})
os.replace(temporary, path)
"""
_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_WAIT_FIX = "Wait for the running job to finish, then re-run provision."
_RANGE_FIX = "Correct gh-runner's subordinate ranges in /etc/subuid and /etc/subgid, then re-run provision."
# exempt: a bound on systemd's start request and readiness, since the unit has no timeout.
START_TIMEOUT = 120.0
_READ_TIMEOUT = 30.0
POLL_INTERVAL = 1.0


def _fix() -> str:
    return f"Run {report.command('host provision --only gh-runner')}."


def _journal_fix(account: PasswdEntry) -> str:
    return (
        f"As root, run XDG_RUNTIME_DIR=/run/user/{account.uid} runuser -u {_ACCOUNT} -- "
        f"journalctl --user -u {_UNIT}, correct the problem, then re-run provision."
    )


def _result(
    detail: str, problem: str | None = None, *, fix: str | None = None
) -> CheckResult:
    if problem is None:
        return CheckResult(Disposition.CONVERGED, detail, "")
    return CheckResult(Disposition.DRIFT, problem, fix or _fix())


def _require(result: CheckResult) -> None:
    if result.disposition != Disposition.CONVERGED:
        raise StepFailure(result.detail, result.fix)


@dataclass(frozen=True)
class SubordinateRange:
    owner: str
    start: int
    end: int  # inclusive


def read_subordinate_ranges(host: Host, path: str) -> list[SubordinateRange]:
    """Read one subordinate-id file, treating absence as empty and reporting errors by path."""

    try:
        contents = host.read_text(path)
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"cannot read {path}") from exc

    entries = []
    try:
        for line in contents.splitlines():
            if not line.strip():
                continue
            owner, first, count = line.split(":")
            start, length = int(first), int(count)
            if not owner or start < 0 or length <= 0 or start + length > 2**32 - 1:
                raise ValueError
            entries.append(SubordinateRange(owner, start, start + length - 1))
    except ValueError as exc:
        raise ValueError(f"invalid subordinate range in {path}") from exc
    return entries


@dataclass(frozen=True)
class _Ranges:
    finding: CheckResult
    missing: tuple[str, ...]
    last: int | None


def _ranges(context: ProvisionContext, account: PasswdEntry) -> _Ranges:
    try:
        files = {path: read_subordinate_ranges(context.host, path) for path in SUBID_FILES}
    except ValueError as exc:
        return _Ranges(CheckResult(Disposition.UNFIXABLE, str(exc), _RANGE_FIX), (), None)
    all_ranges = [entry for entries in files.values() for entry in entries]
    owners = {_ACCOUNT, str(account.uid)}
    for entry in all_ranges:
        if entry.owner not in owners:
            continue
        if entry.end - entry.start + 1 < _SUBID_COUNT:
            return _Ranges(
                CheckResult(
                    Disposition.UNFIXABLE,
                    "gh-runner has a short subordinate range",
                    _RANGE_FIX,
                ),
                (),
                None,
            )
        if any(
            other.owner not in owners
            and entry.start <= other.end
            and other.start <= entry.end
            for other in all_ranges
        ):
            return _Ranges(
                CheckResult(
                    Disposition.UNFIXABLE,
                    "gh-runner has an overlapping subordinate range",
                    _RANGE_FIX,
                ),
                (),
                None,
            )
    missing = tuple(
        path
        for path, entries in files.items()
        if not any(e.owner in owners for e in entries)
    )
    finding = _result(
        "gh-runner has subordinate uid and gid ranges",
        f"subordinate range missing in {', '.join(missing)}" if missing else None,
    )
    return _Ranges(finding, missing, max((e.end for e in all_ranges), default=None))


def _store(
    context: ProvisionContext, account: PasswdEntry, *, repair: bool = False
) -> CheckResult:
    try:
        details = cast(LstatHost, context.host).lstat(STORE_DIRECTORY)
    except FileNotFoundError:
        if repair:
            context.host.mkdir(STORE_DIRECTORY, mode=0o700)
            context.host.chown(STORE_DIRECTORY, account.uid, account.gid)
        return _result("", f"{STORE_DIRECTORY} is missing")
    except OSError:
        return CheckResult(Disposition.UNFIXABLE, f"cannot lstat {STORE_DIRECTORY}", f"Restore access to {STORE_DIRECTORY}, then re-run provision.")
    if not stat.S_ISDIR(details.st_mode):
        return CheckResult(
            Disposition.UNFIXABLE,
            f"{STORE_DIRECTORY} is not a real directory",
            f"Move the foreign entry at {STORE_DIRECTORY} aside, then re-run provision.",
        )
    wrong_owner = (details.st_uid, details.st_gid) != (account.uid, account.gid)
    if wrong_owner and repair:
        context.host.chown(STORE_DIRECTORY, account.uid, account.gid)
    return _result(
        f"{STORE_DIRECTORY} is owned by {_ACCOUNT}",
        f"{STORE_DIRECTORY} has the wrong owner" if wrong_owner else None,
    )


@dataclass(frozen=True)
class _File:
    finding: CheckResult
    modified: datetime | None = None


@dataclass(frozen=True)
class _Unit:
    active: bool = False
    pid: int = 0
    enabled: bool = False
    reload: bool = False
    started: datetime | None = None


@dataclass(frozen=True)
class _Context:
    finding: CheckResult
    exists: bool
    endpoint_matches: bool
    default: bool


@dataclass
class _Reading:
    findings: dict[str, CheckResult]
    unit: _Unit
    cli: _Context
    write_unit: bool

    @property
    def needs_restart(self) -> bool:
        return self.write_unit or any(
            self.findings[name].disposition == Disposition.DRIFT
            for name in ("daemon-file", "answer", "restart-owed")
        )


class _CommandTimeout(StepFailure):
    """A bounded child did not finish."""


class _Daemon:
    def __init__(self, context: ProvisionContext, account: PasswdEntry) -> None:
        self.context = context
        self.account = account
        self.runtime = f"/run/user/{account.uid}"
        self.endpoint = f"unix://{self.runtime}/docker.sock"
        self.journal_fix = _journal_fix(account)

    def run(
        self,
        argv: Sequence[str],
        *,
        user: bool = False,
        input: str | None = None,
        timeout: float = _READ_TIMEOUT,
        exits: tuple[int, ...] = (0,),
        fix: str | None = None,
    ) -> CompletedText:
        env = {"PATH": _PATH, "LC_ALL": "C", "TZ": "UTC"}
        tool = argv[0]
        tool_fix = f"Restore {tool} and its command search path, then re-run provision."
        if user:
            argv = ["runuser", "-u", _ACCOUNT, "--", *argv]
            env["XDG_RUNTIME_DIR"] = self.runtime
        fix = fix or _fix()
        try:
            result = self.context.host.run(argv, input=input, env=env, timeout=timeout)
        except TimeoutExpired as exc:
            raise _CommandTimeout(f"{_UNIT}: {argv[0]} exceeded its deadline", fix) from exc
        except (OSError, UnicodeError) as exc:
            raise StepFailure(f"{argv[0]} could not run", tool_fix) from exc
        if result.returncode in (126, 127):
            raise StepFailure(f"{' '.join(argv)} exited {result.returncode}", tool_fix)
        if result.returncode not in exits:
            raise StepFailure(f"{' '.join(argv)} exited {result.returncode}", fix)
        return result

    def systemctl(
        self, *args: str, timeout: float = _READ_TIMEOUT, exits: tuple[int, ...] = (0,)
    ) -> CompletedText:
        return self.run(
            ["systemctl", "--user", f"--machine={_ACCOUNT}@.host", *args],
            timeout=timeout,
            exits=exits,
            fix=self.journal_fix,
        )

    def metadata(self, path: str) -> tuple[int, int, int, datetime] | None:
        # stat without -L reads the entry itself. A dangling link is also an
        # entry, even though test -e reports it absent.
        if (self.run(["test", "-e", path], user=True, exits=(0, 1)).returncode == 1
                and self.run(["test", "-L", path], user=True, exits=(0, 1)).returncode == 1):
            return None
        metadata = self.run(
            ["stat", "--format=%u %g %f %y", "--", path], user=True
        ).stdout.strip()
        try:
            uid, gid, mode, stamp = metadata.split(maxsplit=3)
            modified = datetime.fromisoformat(stamp)
            if modified.tzinfo is None:
                raise ValueError
            return int(uid), int(gid), int(mode, 16), modified
        except ValueError as exc:
            raise StepFailure(f"cannot read metadata for {path}", _fix()) from exc

    def directory(self, relative: str, *, repair: bool = False) -> CheckResult:
        path = str(PurePosixPath(self.account.home) / relative)
        metadata = self.metadata(path)
        if metadata is None:
            if repair:
                self.run(["install", "-d", "-m", f"{_DIRECTORY_MODE:04o}", path], user=True)
            return _result("", f"{path} is missing")
        uid, gid, bits, _ = metadata
        if not stat.S_ISDIR(bits):
            return CheckResult(
                Disposition.UNFIXABLE, f"{path} is not a real directory",
                f"Make {path} a real directory owned by {_ACCOUNT}, then re-run provision.",
            )
        if (uid, gid) != (self.account.uid, self.account.gid):
            return CheckResult(
                Disposition.UNFIXABLE, f"{path} has the wrong owner",
                f"Restore {_ACCOUNT}'s ownership of {path}, then re-run provision.",
            )
        if stat.S_IMODE(bits) != _DIRECTORY_MODE:
            if repair:
                self.run(["chmod", f"{_DIRECTORY_MODE:04o}", "--", path], user=True)
            return _result("", f"{path} must have mode {_DIRECTORY_MODE:04o}")
        return _result(f"{path} is correct")

    def directories(self) -> dict[str, CheckResult]:
        findings: dict[str, CheckResult] = {}
        for relative in _DIRECTORIES:
            parent = str(PurePosixPath(relative).parent)
            if parent in findings and findings[parent].disposition == Disposition.UNFIXABLE:
                findings[relative] = CheckResult(
                    Disposition.UNFIXABLE, f"cannot inspect {relative} beneath an unsafe directory",
                    findings[parent].fix,
                )
            else:
                findings[relative] = self.directory(relative)
        return findings

    def file(self, relative: str, expected: str, directories: dict[str, CheckResult]) -> _File:
        path = str(PurePosixPath(self.account.home) / relative)
        parent = directories[str(PurePosixPath(relative).parent)]
        if parent.disposition == Disposition.UNFIXABLE:
            return _File(CheckResult(Disposition.UNFIXABLE, f"cannot inspect {path} beneath an unsafe directory", parent.fix))
        metadata = self.metadata(path)
        if metadata is None:
            return _File(_result("", f"{path} is missing"))
        uid, gid, bits, modified = metadata
        owned = (uid, gid) == (self.account.uid, self.account.gid)
        if not stat.S_ISREG(bits):
            return _File(
                CheckResult(
                    Disposition.UNFIXABLE,
                    f"{path} is not a regular file",
                    f"Move the foreign entry at {path} aside as {_ACCOUNT}, then re-run provision.",
                ),
                modified,
            )
        text = self.run(["cat", "--", path], user=True).stdout
        problem = None
        if text != expected:
            problem = f"{path} differs from the release text"
        elif not owned or stat.S_IMODE(bits) != _FILE_MODE:
            problem = f"{path} must be owned by {_ACCOUNT} with mode {_FILE_MODE:04o}"
        return _File(_result(f"{path} is correct", problem), modified)

    def write_file(self, relative: str, text: str) -> None:
        path = PurePosixPath(self.account.home) / relative
        self.run(
            [_PYTHON, "-I", "-c", WRITER_PROGRAM, str(path)],
            user=True,
            input=text,
        )

    def unit(self, *, timeout: float = _READ_TIMEOUT) -> _Unit:
        result = self.systemctl(
            "show",
            "--timestamp=us+utc",
            "-p",
            "LoadState,ActiveState,MainPID,UnitFileState,NeedDaemonReload,ExecMainStartTimestamp",
            _UNIT,
            timeout=timeout,
            exits=(0, 1, 4),
        )
        fields = dict(
            line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
        )
        if fields.get("LoadState") == "not-found" and fields.get("MainPID", "0") == "0":
            return _Unit(reload=fields.get("NeedDaemonReload") == "yes")
        if result.returncode != 0:
            raise StepFailure(
                f"cannot read {_UNIT} (exit {result.returncode})", self.journal_fix
            )
        try:
            pid = int(fields["MainPID"])
            active = fields["ActiveState"] == "active"
            reload = fields["NeedDaemonReload"]
            if pid < 0 or reload not in ("yes", "no") or (active and not pid):
                raise ValueError
            started = (
                datetime.strptime(
                    fields["ExecMainStartTimestamp"], "%a %Y-%m-%d %H:%M:%S.%f %Z"
                ).replace(tzinfo=UTC)
                if pid
                else None
            )
        except (KeyError, ValueError) as exc:
            raise StepFailure(
                f"cannot read {_UNIT} state or start time", self.journal_fix
            ) from exc
        return _Unit(
            active,
            pid,
            fields.get("UnitFileState") == "enabled",
            reload == "yes",
            started,
        )

    def cli_context(self) -> _Context:
        output = self.run(
            ["docker", "--context=default", "context", "ls", "--format", "{{.Name}}"],
            user=True,
        )
        exists = CONTEXT_NAME in output.stdout.splitlines()
        matches = False
        if exists:
            endpoint = self.run(
                [
                    "docker",
                    "--context=default",
                    "context",
                    "inspect",
                    CONTEXT_NAME,
                    "--format",
                    "{{.Endpoints.docker.Host}}",
                ],
                user=True,
            )
            matches = endpoint.stdout.strip() == self.endpoint
        current = self.run(["docker", "context", "show"], user=True).stdout.strip()
        problem = None
        if not matches:
            problem = (
                f"Docker context {CONTEXT_NAME} is missing or has the wrong endpoint"
            )
        elif current != "default":
            problem = "the runner's current Docker context must be default"
        return _Context(
            _result(
                f"Docker context {CONTEXT_NAME} is correct and default is current",
                problem,
            ),
            exists,
            matches,
            current == "default",
        )

    def answer(self, *, timeout: float = _READ_TIMEOUT) -> CheckResult:
        try:
            result = self.run(
                [
                    "docker",
                    f"--context={CONTEXT_NAME}",
                    "info",
                    "--format",
                    "{{json .}}",
                ],
                user=True,
                exits=(0, 1),
                timeout=timeout,
                fix=self.journal_fix,
            )
        except _CommandTimeout:
            return _result("", f"{_UNIT} does not answer docker info before its deadline", fix=self.journal_fix)
        if result.returncode != 0:
            return _result(
                "", f"{_UNIT} does not answer docker info", fix=self.journal_fix
            )
        try:
            info = json.loads(result.stdout)
        except ValueError:
            info = None
        if not isinstance(info, dict):
            return _result("", f"{_UNIT} returned unreadable docker info", fix=self.journal_fix)
        security = info.get("SecurityOptions")
        registry = info.get("RegistryConfig")
        cidrs = registry.get("InsecureRegistryCIDRs") if isinstance(registry, dict) else None
        checks = {
            "SecurityOptions (rootless)": isinstance(security, list) and "name=rootless" in security,
            "DockerRootDir": info.get("DockerRootDir") == STORE_DIRECTORY,
            "Driver": info.get("Driver") == "overlayfs",
            "CgroupDriver": info.get("CgroupDriver") == "systemd",
            "RegistryConfig.InsecureRegistryCIDRs": isinstance(cidrs, list) and all(
                cidr in cidrs for cidr in ("127.0.0.0/8", "::1/128")
            ),
        }
        wrong = [name for name, correct in checks.items() if not correct]
        return _result(
            "rootless Docker answers with the expected settings",
            f"{_UNIT} docker info differs in {', '.join(wrong)}" if wrong else None,
            fix=self.journal_fix,
        )

    def inspect(self) -> _Reading:
        # dpkg-query's missing-package status is distinct from a missing tool.
        missing = []
        for package in _PACKAGES:
            result = self.run(
                ["dpkg-query", "-W", "-f=${Status} ${Version}\\n", package],
                exits=(0, 1),
            )
            fields = result.stdout.split()
            if result.returncode != 0 or len(fields) < 4 or fields[2] != "installed":
                missing.append(package)
        packages = _result(
            "rootless Docker packages installed",
            f"missing packages: {', '.join(missing)}" if missing else None,
        )
        ranges = _ranges(self.context, self.account)
        runtime = self.context.host.exists(self.runtime)
        linger = _result(
            "gh-runner lingers with a runtime directory",
            "gh-runner linger or runtime directory missing"
            if not (self.context.host.exists(_LINGER) and runtime)
            else None,
        )
        store = _store(self.context, self.account)
        directories = self.directories()
        daemon_file = self.file(_DAEMON_FILE, _DAEMON_TEXT, directories)
        unit_file = self.file(_UNIT_FILE, DOCKER_UNIT, directories)
        unit = self.unit() if runtime else _Unit()
        cli = self.cli_context()
        answer = (
            self.answer()
            if unit.active and cli.endpoint_matches
            else _result(
                "",
                f"{_UNIT} does not answer through {CONTEXT_NAME}",
                fix=self.journal_fix,
            )
        )
        owed = unit.reload or (
            unit.started is not None
            and any(
                file.modified is not None and file.modified > unit.started
                for file in (daemon_file, unit_file)
            )
        )
        findings = {
            "packages": packages,
            "subordinate-range": ranges.finding,
            "linger": linger,
            "store": store,
            **directories,
            "daemon-file": daemon_file.finding,
            "user-unit": unit_file.finding if unit_file.finding.disposition != Disposition.CONVERGED else _result(
                f"{_UNIT} is enabled and active",
                f"{_UNIT} is not enabled and active"
                if not (unit.enabled and unit.active)
                else None,
            ),
            "context": cli.finding,
            "answer": answer,
            "restart-owed": _result(
                "daemon has loaded its current files",
                "the daemon has not restarted since its files changed"
                if owed
                else None,
            ),
        }
        return _Reading(findings, unit, cli, unit_file.finding.disposition == Disposition.DRIFT)


def daemon_main_pid(context: ProvisionContext, account: PasswdEntry) -> int:
    """The runner daemon's main pid under the account's user manager, 0 when none runs."""
    return _Daemon(context, account).unit().pid


def _busy(busy: Callable[[], bool | CheckResult]) -> CheckResult | None:
    result = busy()
    if isinstance(result, CheckResult):
        return result
    if result:
        return CheckResult(
            Disposition.PENDING_INPUT,
            "a job is running on the box-jobs instance",
            _WAIT_FIX,
        )
    return None


def check(
    context: ProvisionContext,
    account: PasswdEntry,
    busy: Callable[[], bool | CheckResult],
) -> list[tuple[str, CheckResult]]:
    """Read the daemon's parts in convergence order, without changing the host."""
    try:
        reading = _Daemon(context, account).inspect()
        if reading.unit.pid and reading.needs_restart:
            blocked = _busy(busy)
            if blocked is not None:
                for name in ("daemon-file", "user-unit", "answer", "restart-owed"):
                    finding = reading.findings[name]
                    if finding.disposition == Disposition.DRIFT:
                        reading.findings[name] = CheckResult(
                            blocked.disposition,
                            f"{finding.detail}; {blocked.detail}",
                            blocked.fix,
                        )
        return list(reading.findings.items())
    except StepFailure as exc:
        return [
            ("runner-daemon", CheckResult(Disposition.UNFIXABLE, exc.detail, exc.fix))
        ]
    except (OSError, UnicodeError):
        return [
            (
                "runner-daemon",
                CheckResult(
                    Disposition.UNFIXABLE, "cannot read runner daemon state", _fix()
                ),
            )
        ]


def _guard(reading: _Reading, busy: Callable[[], bool | CheckResult]) -> None:
    for finding in reading.findings.values():
        if finding.disposition == Disposition.UNFIXABLE:
            _require(finding)
    if reading.unit.pid and reading.needs_restart:
        blocked = _busy(busy)
        if blocked is not None:
            _require(blocked)


def _remaining(daemon: _Daemon, deadline: float, clock: Callable[[], float]) -> float:
    remaining = deadline - clock()
    if remaining <= 0:
        raise StepFailure(
            f"{_UNIT} did not become ready before its deadline", daemon.journal_fix
        )
    return remaining


def wait_for_daemon(
    context: ProvisionContext,
    account: PasswdEntry,
    previous_pid: int,
    *,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Confirm a new active daemon process and its answer within the caller's deadline."""
    daemon = _Daemon(context, account)
    if deadline is None:
        deadline = clock() + START_TIMEOUT
    while True:
        unit = daemon.unit(timeout=_remaining(daemon, deadline, clock))
        remaining = _remaining(daemon, deadline, clock)
        if unit.active and unit.pid != previous_pid:
            if unit.reload:
                raise StepFailure(
                    f"{_UNIT} still needs daemon-reload", daemon.journal_fix
                )
            answer = daemon.answer(timeout=remaining)
            _remaining(daemon, deadline, clock)
            _require(answer)
            return
        sleep(min(POLL_INTERVAL, remaining))


def _add_ranges(daemon: _Daemon) -> None:
    ranges = _ranges(daemon.context, daemon.account)
    if ranges.finding.disposition == Disposition.UNFIXABLE:
        _require(ranges.finding)
    if not ranges.missing:
        return
    if ranges.last is None:
        # With no allocations yet, use the host's configured subordinate-id floor.
        try:
            settings = dict(
                line.split()[:2]
                for line in daemon.context.host.read_text(
                    "/etc/login.defs"
                ).splitlines()
                if line.split() and line.split()[0] in ("SUB_UID_MIN", "SUB_GID_MIN")
            )
            start = max(int(settings[key]) for key in ("SUB_UID_MIN", "SUB_GID_MIN"))
        except (KeyError, ValueError) as exc:
            raise StepFailure(
                "cannot read subordinate-id floors in /etc/login.defs", _RANGE_FIX
            ) from exc
    else:
        start = ranges.last + 1
    end = start + _SUBID_COUNT - 1
    if start < 1 or end >= 2**32 - 1:
        raise StepFailure(
            "no subordinate range available above existing allocations", _RANGE_FIX
        )
    argv = ["usermod"]
    for path, flag in zip(
        SUBID_FILES, ("--add-subuids", "--add-subgids"), strict=True
    ):
        if path in ranges.missing:
            argv.extend([flag, f"{start}-{end}"])
    daemon.run([*argv, _ACCOUNT], fix=_RANGE_FIX)
    _require(_ranges(daemon.context, daemon.account).finding)


def converge(
    context: ProvisionContext,
    account: PasswdEntry,
    busy: Callable[[], bool | CheckResult],
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Bring the runner daemon's parts into agreement, refusing a disruptive busy run."""
    daemon = _Daemon(context, account)
    try:
        _converge(daemon, busy, clock=clock, sleep=sleep)
    except (OSError, UnicodeError, SubprocessError) as exc:
        raise StepFailure(
            "cannot converge the runner daemon's host state", _fix()
        ) from exc


def _converge(
    daemon: _Daemon,
    busy: Callable[[], bool | CheckResult],
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> None:
    context, account = daemon.context, daemon.account
    reading = daemon.inspect()
    _guard(reading, busy)
    if all(finding.disposition == Disposition.CONVERGED for finding in reading.findings.values()):
        return
    if reading.findings["packages"].disposition == Disposition.DRIFT:
        try:
            apt_install(context, _PACKAGES)
        except (OSError, SubprocessError) as exc:
            raise StepFailure("cannot install the rootless Docker packages", _fix()) from exc
    _add_ranges(daemon)
    if reading.findings["linger"].disposition == Disposition.DRIFT:
        daemon.run(["loginctl", "enable-linger", _ACCOUNT])
        deadline = clock() + START_TIMEOUT
        while not context.host.exists(daemon.runtime):
            remaining = deadline - clock()
            if remaining <= 0:
                raise StepFailure(
                    f"{daemon.runtime} did not appear before its deadline",
                    f"Check loginctl show-user {_ACCOUNT} and systemctl status user@{account.uid}.service, then re-run provision.",
                )
            sleep(min(POLL_INTERVAL, remaining))
    # Re-read before changing files. Linger may have started an enabled daemon,
    # and a job may have arrived during the package install or runtime wait.
    reading = daemon.inspect()
    _guard(reading, busy)
    store = _store(context, account, repair=True)
    if store.disposition == Disposition.UNFIXABLE:
        _require(store)
    if any(reading.findings[path].disposition == Disposition.DRIFT for path in _DIRECTORIES):
        for path in _DIRECTORIES:
            result = daemon.directory(path, repair=True)
            if result.disposition == Disposition.UNFIXABLE:
                _require(result)
            _require(daemon.directory(path))
        # A repaired parent can expose a file that was previously unreadable.
        reading = daemon.inspect()
        _guard(reading, busy)
    wrote_daemon = reading.findings["daemon-file"].disposition == Disposition.DRIFT
    wrote_unit = reading.write_unit
    if wrote_daemon:
        daemon.write_file(_DAEMON_FILE, _DAEMON_TEXT)
    if wrote_unit:
        daemon.write_file(_UNIT_FILE, DOCKER_UNIT)
    if wrote_unit or reading.unit.reload:
        daemon.systemctl("daemon-reload")
    if not reading.unit.enabled:
        daemon.systemctl("enable", _UNIT)
    if not reading.cli.endpoint_matches:
        verb = "update" if reading.cli.exists else "create"
        daemon.run(
            [
                "docker",
                "--context=default",
                "context",
                verb,
                CONTEXT_NAME,
                "--docker",
                f"host={daemon.endpoint}",
            ],
            user=True,
        )
    if not reading.cli.default:
        daemon.run(
            ["docker", "--context=default", "context", "use", "default"], user=True
        )
    unit = daemon.unit()
    if not unit.active or reading.needs_restart:
        if unit.pid:
            blocked = _busy(busy)
            if blocked is not None:
                _require(blocked)
        deadline = clock() + START_TIMEOUT
        daemon.systemctl(
            "--no-block",
            "restart" if unit.pid else "start",
            _UNIT,
            timeout=_remaining(daemon, deadline, clock),
        )
        wait_for_daemon(
            context, account, unit.pid, deadline=deadline, clock=clock, sleep=sleep
        )
