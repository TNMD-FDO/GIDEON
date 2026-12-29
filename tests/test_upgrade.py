"""Upgrade and rollback contracts over fake hosts and a temporary Git clone."""

import argparse
import ast
import contextlib
import io
import itertools
import json
import os
import shutil
import stat
import subprocess
import sys
import unittest
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest.mock import Mock, call, patch
from zoneinfo import ZoneInfo

from forms_harness import COMMAND_PREFIXES, command_form
from test_announcements import site_with_kept_turns, window_query_argv
from test_apply import lock_stat, lock_table
from test_owui import ADMIN_KEY, Frontend, banner_row, factory_for
from test_style import FakeTerminal, terminal_output

import gideon
from gideon.host import (
    announcements,
    announcesync,
    audit,
    backuplock,
    backupset,
    derivedstores,
    keptturns,
    nogpu,
    owui,
    releasetag,
    report,
    secrets,
    sessionhook,
    style,
    sysio,
    upgrade,
)
from gideon.host.checks import CheckReport, PreflightCheck, PreflightContext, Severity
from gideon.host.cotenants import ACKNOWLEDGE_DISRUPTION_FLAG
from gideon.host.render.owui import BANNERS_ROUTE
from gideon.host.render.systemd import MATTERS_LOCK_WAIT_SECONDS
from gideon.host.site import load_site
from gideon.host.steps import (
    CheckResult,
    Disposition,
    ProvisionContext,
    Step,
    devwrappers,
    session,
)
from gideon.host.steps.site_dirs import AGE_IDENTITY_PATH
from gideon.host.sysio import Command, PathLike
from tools.exportboundary import absent_from_export

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config/site.example.yaml"
RENDERED = "/etc/gideon/rendered"
CHECKOUT = "/opt/gideon"
PYTHON = "/usr/bin/python3"
OWNER = "csa"
FROM_COMMIT = "a" * 40
TARGET_COMMIT = "b" * 40
NOW = datetime(2026, 9, 3, 1, 0, tzinfo=UTC)
CURRENT = upgrade.Version.parse(gideon.__version__)
# Tags relative to the running version, never typed: a higher patch, its pre-release
# (above the current version), and the current version's own pre-release (below it).
HIGHER = f"v{CURRENT.major}.{CURRENT.minor}.{CURRENT.patch + 1}"
HIGHER_PRE = f"{HIGHER}-rc.1"
LOWER_PRE = f"v{CURRENT}-rc.1"
NEXT_MAJOR = f"v{CURRENT.major + 1}.0.0"
NEXT_MAJOR_PATCH = f"v{CURRENT.major + 1}.0.1"
SECOND_MAJOR_PATCH = f"v{CURRENT.major + 2}.0.1"
FORWARD_ROWS = [
    "preconditions", "fetch", "signature", "version", "preflight", "backup", "audit-intent",
    "announce", "checkout", "provision", "preflight", "apply", "verify",
    "worker-verify", "engine-verify", "audit-applied", "clear",
]
ROLLBACK_ROWS = [
    "preconditions", "select", "plan", "safety", "audit-intent", "announce", "stop", "identity", "checkout",
    "wrappers", "render", "restore", "units", "apply", "verify",
    "worker-verify", "engine-verify", "audit-applied", "clear",
]
# The release a rollback returns to: the current version's own pre-release, so the
# fictitious set names a release other than the running one.
PREVIOUS = LOWER_PRE.removeprefix("v")
UNPARSABLE = "release: [\n"
MARKER = f"{backupset.STAGING}/rollback.json"
APPLIED_RECORD = f"{RENDERED}/applied.yaml"
SYSTEMD_DIR = "/etc/systemd/system"
FIND_UNIT_LINKS = ("find", SYSTEMD_DIR, "-type", "l", "-printf", r"%P\t%l\n")
DAEMON_RELOAD = ("systemctl", "daemon-reload")


def marker_json(label: str, *, restore_needed: bool = True, restored: bool = False) -> str:
    return json.dumps(
        {"set_label": label, "restore_needed": restore_needed, "restored": restored, "started": NOW.isoformat()},
        sort_keys=True,
    ) + "\n"
_site = load_site(EXAMPLE).config
assert _site is not None
HOSTNAME = _site.hostname
ZONE = ZoneInfo(_site.office.timezone)


def completed(
    argv: Sequence[str], *, returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(argv), returncode, stdout, stderr)


def applied_record(release: str, *units: str) -> str:
    files: dict[str, dict[str, object]] = {f"systemd/{unit}": {} for unit in units}
    return f"release: {release}\nfiles: {json.dumps(files)}\n"


def manifest_json(
    label: str,
    *,
    release: str,
    commit: str = FROM_COMMIT,
    finished: datetime = NOW,
    recipients: tuple[str, ...] = ("age1" + "a" * 58,),
) -> str:
    entry = backupset.Entry("config.yaml", "f", 7, 0, 0, 0o644, 100.0, "a" * 64)
    return backupset.Manifest(
        1,
        label,
        backupset.kind_of(label) or backupset.Kind.LABELLED,
        finished - timedelta(minutes=5),
        finished,
        release,
        CHECKOUT,
        commit,
        HOSTNAME,
        None,
        "backup-label",
        "full",
        finished,
        {"gideon": {"public.users": 2}, "openwebui": {}},
        {"etc-gideon": (entry,)},
        "c" * 64,
        recipients,
        backupset.LinkVerdict(1, 1),
        "d" * 64,
    ).to_json()


HEALTHY = [
    {"Service": "postgres", "State": "running", "Health": "healthy"},
    {"Service": "caddy", "State": "running", "Health": ""},
]


class FixedStep(Step):
    def __init__(self, name: str, disposition: Disposition) -> None:
        self.name = name
        self.summary = name
        self.disposition = disposition
        self.apply_calls = 0

    def check(self, context: ProvisionContext) -> CheckResult:
        del context
        return CheckResult(self.disposition, self.disposition.value, "step fix")

    def apply(self, context: ProvisionContext) -> None:
        del context
        self.apply_calls += 1


class FixedCheck(PreflightCheck):
    def __init__(self, name: str, report: CheckReport) -> None:
        self.name = name
        self.summary = name
        self.report = report

    def run(self, context: PreflightContext) -> CheckReport:
        del context
        return self.report


class FakeHost:
    """A checkout owned by ``owner_uid``, git answering as configured, children by exit code."""

    def __init__(
        self,
        *,
        owner_uid: int = 1000,
        dirty: bool = False,
        fetch_ok: bool = True,
        signed: bool = True,
        tag_present: bool = True,
        cached_commit: str | None = None,
        head: str = FROM_COMMIT,
        tree_version: str | None = None,
        notes: Mapping[str, str] | None = None,
        sets: Mapping[str, str] | None = None,
        applied_release: str | None = None,
        failing_child: str | None = None,
        version_output: str | None = None,
        ps_rows: Sequence[Mapping[str, str]] = HEALTHY,
        euid: int = 0,
        render_release: str | None = None,
        commit_present: bool = True,
        points_at: Sequence[str] = (),
        stack_after_apply: Sequence[Mapping[str, str]] = HEALTHY,
        declared: Sequence[str] = ("postgres", "caddy"),
        apply_records: bool = True,
        identity_present: bool = False,
        identity_unlink_error: bool = False,
        unit_links: Mapping[str, str] | None = None,
        restored_applied_record: str | None = None,
        restored_site_text: str | None = None,
    ) -> None:
        self.owner_uid = owner_uid
        self.dirty = dirty
        self.fetch_ok = fetch_ok
        self.signed = signed
        self.tag_present = tag_present
        self.cached_commit = cached_commit
        self.fetched = False
        self.head = head
        self.tree_version = tree_version
        self.notes = dict(notes or {})
        self.applied_release = applied_release
        self.failing_child = failing_child
        self.version_output = version_output
        self.ps_rows = list(ps_rows)
        self.euid = euid
        self.commit_present = commit_present
        self.stack_after_apply = list(stack_after_apply)
        self.declared = list(declared)
        self.apply_records = apply_records
        self.identity_unlink_error = identity_unlink_error
        self.points_at = list(points_at)
        self.tag = ""
        self.unit_links = dict(unit_links or {})
        self.restored_applied_record = restored_applied_record
        self.restored_site_text = restored_site_text
        self.disable_returncodes: dict[str, int] = {}
        self.unit_load_states: dict[str, str] = {}
        self.disable_removes_links: dict[str, bool] = {}
        self.reset_failed_returncodes: dict[str, int] = {}
        self.active_states: dict[str, str] = {}
        self.find_overrides: dict[int, OSError | subprocess.CompletedProcess[str]] = {}
        self.find_reads = 0
        self.reload_returncode = 0
        self.read_errors: dict[str, OSError] = {}
        self.calls: list[tuple[tuple[str, ...], str | None, bool]] = []
        self.child_environments: list[Mapping[str, str] | None] = []
        self.files: dict[str, str] = {str(EXAMPLE): EXAMPLE.read_text()}
        self.links: dict[str, str] = {}
        self.held_files: dict[str, str] = {}
        self.apply_locks: list[set[str]] = []
        self.lock_log: list[tuple[str, str]] = []
        self.reseed_entries: list[str] = []
        self.reseed_lock_reads: list[set[str]] = []
        self.files[f"{CHECKOUT}/config/release-signers"] = "# Fictitious release signers.\n"
        for path in (
            ROOT / "host.lock",
            ROOT / "models.lock",
            ROOT / "config/egress.yaml",
            ROOT / "courts.yaml",
        ):
            self.files[os.fspath(path)] = path.read_text()
        if identity_present:
            self.files[os.fspath(AGE_IDENTITY_PATH)] = "identity\n"
        self.sets = dict(sets or {})
        for label, text in self.sets.items():
            self.files[os.path.join(backupset.set_dir(label), backupset.MANIFEST_NAME)] = text
        if applied_release is not None:
            self.files[APPLIED_RECORD] = applied_record(applied_release)
        self.set_commit = head  # what backup run records for a set taken now
        self.writes: list[tuple[str, str]] = []
        self.unlinked: list[str] = []
        if render_release == UNPARSABLE:
            self.files[f"{RENDERED}/manifest.yaml"] = UNPARSABLE
        elif render_release is not None:
            self.files[f"{RENDERED}/manifest.yaml"] = f"release: {render_release}\nfiles: {{}}\n"

    def add_set(self, label: str, *, release: str, commit: str | None = None) -> None:
        """What a backup run leaves behind: a complete set naming the checkout's commit."""

        self.sets[label] = manifest_json(label, release=release, commit=commit or self.set_commit)
        self.files[os.path.join(backupset.set_dir(label), backupset.MANIFEST_NAME)] = self.sets[label]

    def git_calls(self) -> list[tuple[str, ...]]:
        return [call[0] for call in self.calls if "git" in call[0][:4]]

    def run(
        self,
        argv: Command,
        *,
        check: bool = False,
        input: str | None = None,
        cwd: PathLike | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del check, timeout
        command = tuple(argv)
        self.calls.append((command, None if cwd is None else os.fspath(cwd), passthrough))
        if command == (PYTHON, "-m", "gideon", "apply"):
            self.apply_locks.append(set(self.held_files))
        if list(argv) == keptturns.psql_argv(
            RENDERED, keptturns.KEEPER_ROLE, keptturns.KEEPER_DATABASE, "--single-transaction",
        ):
            reply = "unchanged\n1234\n" if "SELECT 'on'," in (input or "") else "unchanged\n"
            return subprocess.CompletedProcess(list(argv), 0, reply, "")
        if command == window_query_argv(RENDERED):
            assert input is not None and "FROM public.maintenance_window_events" in input
            return completed(command)
        if command[:2] == ("getent", "passwd"):
            return completed(command, stdout=f"{OWNER}:x:{self.owner_uid}:{self.owner_uid}::/home/{OWNER}:/bin/bash\n")
        if command[:3] == ("docker", "compose", "version"):
            return completed(command)
        if command[:2] == ("docker", "compose") and command[-2:] == ("--format", "json"):
            return completed(command, stdout=json.dumps(self.ps_rows))
        if command[:2] == ("docker", "compose") and command[-2:] == ("config", "--services"):
            return completed(command, stdout="".join(f"{name}\n" for name in self.declared))
        if command == FIND_UNIT_LINKS:
            self.find_reads += 1
            override = self.find_overrides.get(self.find_reads)
            if isinstance(override, OSError):
                raise override
            if override is not None:
                return override
            return completed(command, stdout="".join(f"{path}\t{target}\n" for path, target in self.unit_links.items()))
        if command == DAEMON_RELOAD:
            return completed(command, returncode=self.reload_returncode)
        if command[:3] == ("systemctl", "disable", "--now"):
            unit = command[3]
            code = self.disable_returncodes.get(unit, 0)
            if self.disable_removes_links.get(unit, code == 0):
                self.unit_links = {path: target for path, target in self.unit_links.items() if Path(path).name != unit}
            return completed(command, returncode=code, stderr="example disable failed\n" if code else "")
        if command[:2] == ("systemctl", "reset-failed"):
            code = self.reset_failed_returncodes.get(command[2], 0)
            return completed(command, returncode=code, stderr="example reset failed\n" if code else "")
        if command[:4] == ("systemctl", "show", "--property=ActiveState", "--value"):
            return completed(command, stdout=f"{self.active_states.get(command[4], 'inactive')}\n")
        if command[:4] == ("systemctl", "show", "--property=LoadState", "--value"):
            return completed(command, stdout=f"{self.unit_load_states.get(command[4], 'loaded')}\n")
        git = command[3:] if command[:2] == ("sudo", "-u") else command
        if git and git[0] == "git":
            return self._git(command, git[1:])
        if command[1:3] == ("-m", "gideon"):
            self.child_environments.append(env)
            arguments = command[3:]
            if arguments == ("--version",):
                # The new tree answers with the version its __init__ declares.
                answer = self.version_output
                if answer is None:
                    answer = f"gideon {self.tree_version or self.tag.removeprefix('v')}\n"
                return completed(command, stdout=answer)
            failed = " ".join(arguments) == self.failing_child
            if arguments[:1] == ("restore",) and not failed:
                if self.restored_applied_record is not None:
                    self.files[APPLIED_RECORD] = self.restored_applied_record
                if self.restored_site_text is not None:
                    self.files[str(EXAMPLE)] = self.restored_site_text
            if arguments == ("apply",) and not failed:
                self.ps_rows = list(self.stack_after_apply)  # apply brings the stack up
                if self.apply_records:  # and records the tree's release after verify
                    release = self.tree_version or self.tag.removeprefix("v")
                    self.files[APPLIED_RECORD] = applied_record(release)
            return completed(command, returncode=int(failed))
        return completed(command)

    def _git(self, command: tuple[str, ...], arguments: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        if arguments[:3] == ("-c", f"gpg.ssh.allowedSignersFile={CHECKOUT}/config/release-signers", "verify-tag"):
            if self.signed:
                return completed(command, stdout='Good "git" signature for fictitious-release\n')
            return subprocess.CompletedProcess(command, 1, "No principal matched.\n", "Untrusted signature.\n")
        if arguments == ("rev-parse", "--is-inside-work-tree"):
            return completed(command, stdout="true\n")
        if arguments == ("status", "--porcelain", "--untracked-files=no"):
            return completed(command, stdout=" M gideon/cli.py\n" if self.dirty else "")
        if arguments == ("fetch", "--tags", "--force", "origin"):
            self.fetched = True
            return completed(command, returncode=int(not self.fetch_ok))
        if arguments == ("rev-parse", "HEAD"):
            return completed(command, stdout=f"{self.head}\n")
        if arguments[0] == "rev-parse" and arguments[1].endswith("^{commit}"):
            if not self.tag_present:
                return completed(command, returncode=128)
            commit = TARGET_COMMIT if self.fetched else self.cached_commit or TARGET_COMMIT
            return completed(command, stdout=f"{commit}\n")
        if arguments[0] == "show" and arguments[1].endswith(":gideon/__init__.py"):
            self.tag = arguments[1].split(":", 1)[0]
            version = self.tree_version or self.tag.removeprefix("v")
            return completed(command, stdout=f'"""GIDEON."""\n\n__version__ = "{version}"\n')
        if arguments[0] == "show" and ":docs/release-notes/" in arguments[1]:
            path = arguments[1].split(":", 1)[1]
            if path not in self.notes:
                return completed(command, returncode=128)
            return completed(command, stdout=self.notes[path])
        if arguments[:2] == ("checkout", "--detach"):
            self.head = TARGET_COMMIT
            return completed(command)
        if arguments[:2] == ("cat-file", "-e"):
            return completed(command, returncode=int(not self.commit_present))
        if arguments[:2] == ("tag", "--points-at"):
            return completed(command, stdout="".join(f"{tag}\n" for tag in self.points_at))
        raise AssertionError(f"unexpected git call: {arguments}")

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        key = os.fspath(path)
        if key in self.read_errors:
            raise self.read_errors[key]
        if key == backuplock.LOCK_TABLE:
            return lock_table(self.held_files)
        if key in self.held_files:
            return self.held_files[key]
        try:
            return self.files[key]
        except KeyError as exc:
            raise FileNotFoundError(key) from exc

    def read_bytes(self, path: PathLike) -> bytes:
        return self.read_text(path).encode("utf-8")

    def exists(self, path: PathLike) -> bool:
        return os.fspath(path) in self.files

    def write_text(self, path: PathLike, text: str, *, encoding: str = "utf-8", mode: int = 0o644) -> None:
        del encoding, mode
        self.writes.append((os.fspath(path), text))
        self.files[os.fspath(path)] = text

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        if os.fspath(path) == os.fspath(AGE_IDENTITY_PATH) and self.identity_unlink_error:
            raise OSError("identity unlink refused")
        self.unlinked.append(os.fspath(path))
        if os.fspath(path) not in self.files and os.fspath(path) not in self.links and not missing_ok:
            raise FileNotFoundError(os.fspath(path))
        self.files.pop(os.fspath(path), None)
        self.links.pop(os.fspath(path), None)

    def listdir(self, path: PathLike) -> list[str]:
        if os.fspath(path) in {"/data", "/etc/gideon"}:
            return [Path(key).name for key in self.files if Path(key).parent == Path(path)]
        if os.fspath(path) == os.fspath(derivedstores.OPENSEARCH_RESEED_ASIDE.parent):
            self.reseed_lock_reads.append(set(self.held_files))
            return list(self.reseed_entries)
        if os.fspath(path) == backupset.SETS_DIR and self.sets:
            return list(self.sets)
        raise FileNotFoundError(os.fspath(path))

    def stat(self, path: PathLike) -> os.stat_result:
        key = os.fspath(path)
        if key in self.held_files:
            return lock_stat(self.held_files, key)
        if key == CHECKOUT:
            return os.stat_result((0o40755, 1, 0, 1, self.owner_uid, self.owner_uid, 0, 0, 0, 0))
        if key == os.fspath(AGE_IDENTITY_PATH) and key in self.files:
            return os.stat_result((0o100400, 1, 0, 1, 0, 0, 9, 0, 0, 0))
        raise FileNotFoundError(key)

    def lstat(self, path: PathLike) -> os.stat_result:
        key = os.fspath(path)
        if key in {"/data", "/etc/gideon"}:
            return os.stat_result((stat.S_IFDIR | 0o755, 1, 0, 1, 0, 0, 0, 0, 0, 0))
        if key in self.links:
            return os.stat_result((stat.S_IFLNK | 0o777, 1, 0, 1, 0, 0, 0, 0, 0, 0))
        if key in self.files:
            return os.stat_result((stat.S_IFREG | 0o644, 1, 0, 1, 0, 0, 0, 0, 0, 0))
        return self.stat(path)

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        assert os.fspath(path) == backuplock.LOCK_DIR

    def take_lock(self, path: PathLike, record: str) -> str | None:
        key = os.fspath(path)
        self.lock_log.append(("take", key))
        if key in self.held_files:
            return self.held_files[key]
        self.held_files[key] = record
        return None

    def release_lock(self, path: PathLike) -> None:
        key = os.fspath(path)
        self.lock_log.append(("release", key))
        self.held_files.pop(key, None)

    def geteuid(self) -> int:
        return self.euid


class FakeAudit:
    """Records rows; ``fail_first`` refuses the first write only (Postgres down at intent)."""

    def __init__(self, *, write_problem: str | None = None, fail_first: bool = False) -> None:
        self.write_problem = write_problem
        self.fail_first = fail_first
        self.writes = 0
        self.rows: list[audit.AuditRow] = []

    def write_rows(self, io: FakeHost, rendered_dir: PathLike, rows: tuple[audit.AuditRow, ...]) -> str | None:
        del io, rendered_dir
        self.writes += 1
        if self.write_problem is not None or (self.fail_first and self.writes == 1):
            return self.write_problem or "audit writer failed: exit 1"
        self.rows.extend(rows)
        return None


class FakeRunners:
    """The current tree's in-process preflight and backup run, by exit code.

    A successful backup run leaves a complete set on the host it is bound to,
    recording ``set_commit`` when given, else the host's current commit.
    """

    def __init__(self, *, preflight: int = 0, backup: int = 0, set_commit: str | None = None) -> None:
        self.codes = {"preflight": preflight, "backup": backup}
        self.set_commit = set_commit
        self.host: FakeHost | None = None
        self.calls: list[tuple[str, argparse.Namespace]] = []

    def mapping(self) -> dict[str, upgrade.Runner]:
        return {name: self._runner(name) for name in self.codes}

    def _runner(self, name: str) -> upgrade.Runner:
        def run(child: argparse.Namespace) -> int:
            self.calls.append((name, child))
            code = self.codes[name]
            if name == "backup" and code == 0 and self.host is not None:
                self.host.add_set(child.label, release=str(CURRENT), commit=self.set_commit)
            return code

        return run


def rows_of(text: str) -> list[str]:
    names = set(FORWARD_ROWS) | set(ROLLBACK_ROWS)
    return [line.split(":", 1)[0] for line in text.splitlines() if line.split(":", 1)[0] in names and " — " in line]


def git_as_owner(*arguments: str) -> tuple[str, ...]:
    return ("sudo", "-u", OWNER, "git", *arguments)


def git(root: Path, *arguments: str) -> str:
    result = subprocess.run(["git", *arguments], cwd=root, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise AssertionError(f"git {' '.join(arguments)} failed: {result.stderr}")
    return result.stdout.strip()


def release_note_path(tag: str) -> str:
    return f"docs/release-notes/{tag}.md"


class CommandRunner(unittest.TestCase):
    """The in-process invocation both paths' tests share."""

    def run_upgrade(
        self,
        host: Any,
        *,
        tag: str | None = HIGHER,
        acknowledge: bool = False,
        disruption: bool = False,
        rollback: bool = False,
        runners: FakeRunners | None = None,
        audit_backend: FakeAudit | None = None,
        preflight_runner: upgrade.Runner | None = None,
        client_factory: Callable[..., owui.Client] | None = None,
        sleep: Callable[[float], None] = lambda _: None,
    ) -> tuple[int, str, str, FakeRunners, FakeAudit]:
        nested = runners or FakeRunners()
        if isinstance(host, FakeHost):
            nested.host = host
        backend = audit_backend or FakeAudit()
        phase_runners = nested.mapping()
        if preflight_runner is not None:
            phase_runners["preflight"] = preflight_runner
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = upgrade.run_upgrade(
                argparse.Namespace(
                    command_path="upgrade",
                    tag=tag,
                    rollback=rollback,
                    acknowledge_breaking=acknowledge,
                    acknowledge_disruption=disruption,
                ),
                host=host,
                site_path=EXAMPLE,
                rendered_dir=RENDERED,
                checkout=CHECKOUT,
                runners=phase_runners,
                python=PYTHON,
                now=NOW,
                sleep=sleep,
                audit=backend,
                client_factory=client_factory,
            )
        return code, out.getvalue(), err.getvalue(), nested, backend

    def run_rollback(self, host: Any, **kwargs: Any) -> tuple[int, str, str, FakeRunners, FakeAudit]:
        kwargs.setdefault("tag", None)
        return self.run_upgrade(host, rollback=True, **kwargs)


def current_preflight_runner(
    host: FakeHost,
    *,
    steps: Sequence[Step],
    checks: Sequence[PreflightCheck],
) -> upgrade.Runner:
    def run(child: argparse.Namespace) -> int:
        return upgrade._run_current_preflight(
            child,
            host=cast(upgrade.UpgradeHost, host),
            site_path=EXAMPLE,
            lock_path=ROOT / "host.lock",
            models_path=ROOT / "models.lock",
            egress_path=ROOT / "config/egress.yaml",
            courts_path=ROOT / "courts.yaml",
            steps=steps,
            checks=checks,
        )

    return run


class PrecheckoutPreflight(CommandRunner):
    """The current tree reports provision state before backup and checkout."""

    def test_unconverged_steps_reach_new_tree_provision(self) -> None:
        for disposition in (
            Disposition.DRIFT,
            Disposition.UNFIXABLE,
            Disposition.PENDING_INPUT,
            Disposition.REBOOT_REQUIRED,
        ):
            with self.subTest(disposition=disposition):
                host = FakeHost(applied_release=HIGHER.removeprefix("v"))
                step = FixedStep("lagging", disposition)
                code, out, err, runners, backend = self.run_upgrade(
                    host,
                    preflight_runner=current_preflight_runner(
                        host, steps=[step], checks=[]
                    ),
                )
                self.assertEqual(code, 0, out + err)
                self.assertIn(
                    f"lagging: warn — {disposition.value} "
                    f"Fix: {upgrade._PREFLIGHT_ADVISORY_FIX}",
                    out,
                )
                self.assertIn(
                    "preflight: ok — preflight completed; 1 unconverged provision "
                    "step: lagging; the new release's provision converges it",
                    out,
                )
                self.assertIn(
                    ((PYTHON, "-m", "gideon", "host", "provision"), CHECKOUT, True),
                    host.calls,
                )
                self.assertEqual([name for name, _ in runners.calls], ["backup"])
                self.assertEqual(
                    [row.detail["phase"] for row in backend.rows],
                    ["intent", "applied"],
                )
                self.assertEqual(step.apply_calls, 0)

    def test_stage_names_only_warned_steps_in_registry_order(self) -> None:
        host = FakeHost(applied_release=HIGHER.removeprefix("v"))
        code, out, err, _, _ = self.run_upgrade(
            host,
            preflight_runner=current_preflight_runner(
                host,
                steps=[
                    FixedStep("first", Disposition.DRIFT),
                    FixedStep("ready", Disposition.CONVERGED),
                    FixedStep("last", Disposition.PENDING_INPUT),
                ],
                checks=[FixedCheck("service", CheckReport(Severity.WARN, "caution"))],
            ),
        )
        self.assertEqual(code, 0, out + err)
        self.assertIn("service: warn — caution", out)
        self.assertIn(
            "preflight: ok — preflight completed; 2 unconverged provision "
            "steps: first, last; the new release's provision converges them",
            out,
        )

    def test_install_time_warning_does_not_change_stage_row(self) -> None:
        host = FakeHost(applied_release=HIGHER.removeprefix("v"))
        code, out, err, _, _ = self.run_upgrade(
            host,
            preflight_runner=current_preflight_runner(
                host,
                steps=[FixedStep("ready", Disposition.CONVERGED)],
                checks=[FixedCheck("service", CheckReport(Severity.WARN, "caution"))],
            ),
        )
        self.assertEqual(code, 0, out + err)
        self.assertIn("service: warn — caution", out)
        self.assertIn("preflight: ok — preflight completed\n", out)
        self.assertNotIn("unconverged provision", out)

    def test_install_time_refusal_stops_before_backup_and_audit(self) -> None:
        host = FakeHost()
        code, out, err, runners, backend = self.run_upgrade(
            host,
            preflight_runner=current_preflight_runner(
                host,
                steps=[FixedStep("lagging", Disposition.DRIFT)],
                checks=[
                    FixedCheck(
                        "service", CheckReport(Severity.REFUSE, "unavailable", "repair")
                    )
                ],
            ),
        )
        self.assertEqual(code, 1, out + err)
        self.assertIn("lagging: warn — drift", out)
        self.assertIn("service: refuse — unavailable Fix: repair", out)
        self.assertIn("preflight: refuse — preflight refused (exit 1)", out)
        self.assertEqual(runners.calls, [])
        self.assertEqual(host.sets, {})
        self.assertEqual(backend.rows, [])
        self.assertNotIn(("checkout", "--detach", HIGHER), [call[-3:] for call in host.git_calls()])

    def test_default_runner_passes_advisory_fix_and_observer(self) -> None:
        host = FakeHost()
        observed: list[upgrade.preflight.ObservedRow] = []
        child = argparse.Namespace(command_path="preflight", observe=observed.append)
        with patch.object(upgrade.preflight, "run_preflight", return_value=0) as run:
            code = upgrade._default_runners(
                cast(upgrade.UpgradeHost, host), site_path=EXAMPLE, rendered_dir=RENDERED
            )["preflight"](child)
        self.assertEqual(code, 0)
        run.assert_called_once_with(
            child,
            host=host,
            site_path=EXAMPLE,
            lock_path=None,
            models_path=None,
            egress_path=None,
            courts_path=None,
            steps=None,
            checks=None,
            advisory_fix=upgrade._PREFLIGHT_ADVISORY_FIX,
            observer=observed.append,
        )


class UpgradeTests(CommandRunner):
    """The forward path: ``upgrade <tag>``."""

    def test_signature_refusal_stops_after_fetch_in_both_command_forms(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                prefix = "gideon" if installed else "sudo python3 -m gideon"
                host = FakeHost(signed=False)

                code, out, err, runners, backend = self.run_upgrade(host)

                self.assertEqual(code, 1, out + err)
                self.assertEqual(err, "")
                self.assertEqual(rows_of(out), ["preconditions", "fetch", "signature"])
                self.assertIn(
                    f"signature: refuse — tag {HIGHER} is not signed by the release key: "
                    "Untrusted signature. | No principal matched. Fix: The tag was not "
                    "installed. Confirm the tag on the project's tags page and release "
                    f"note, then re-run {prefix} upgrade {HIGHER}. If it was signed by "
                    f"a newer key, first run {prefix} upgrade <tag> for the release whose "
                    "config/release-signers carries it. See docs/runbooks/install-upgrade.md §2.\n",
                    out,
                )
                if installed:
                    self.assertNotIn("python3 -m gideon", out)
                self.assertEqual(host.head, FROM_COMMIT)
                self.assertEqual(host.writes, [])
                self.assertEqual(runners.calls, [])
                self.assertEqual(backend.rows, [])
                self.assertEqual(host.git_calls()[-1], git_as_owner(
                    "-c", f"gpg.ssh.allowedSignersFile={CHECKOUT}/config/release-signers",
                    "verify-tag", HIGHER,
                ))

    def test_missing_signers_refuses_with_restore_fix_in_both_command_forms(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                prefix = "gideon" if installed else "sudo python3 -m gideon"
                host = FakeHost()
                signers = f"{CHECKOUT}/config/release-signers"
                del host.files[signers]

                code, out, err, runners, backend = self.run_upgrade(host)

                self.assertEqual(code, 1, out + err)
                self.assertEqual(err, "")
                self.assertEqual(rows_of(out), ["preconditions", "fetch", "signature"])
                self.assertIn(
                    f"signature: refuse — release signers file {signers} is missing "
                    f"Fix: Restore {signers} from the installed release tag as {OWNER}, "
                    f"then re-run {prefix} upgrade {HIGHER}. "
                    "See docs/runbooks/release-files.md §12.\n",
                    out,
                )
                self.assertEqual(host.git_calls()[-1], git_as_owner("rev-parse", "HEAD"))
                self.assertEqual(host.head, FROM_COMMIT)
                self.assertEqual(host.writes, [])
                self.assertEqual(runners.calls, [])
                self.assertEqual(backend.rows, [])

    def test_verifier_that_cannot_run_refuses_with_its_problem_and_fix(self) -> None:
        for problem in (OSError("ssh-keygen unavailable"), subprocess.SubprocessError("verifier unavailable")):
            with self.subTest(problem=problem), patch.object(releasetag, "run_git", side_effect=problem):
                row = upgrade._signature_stage(
                    cast(sysio.Host, FakeHost()), checkout=Path(CHECKOUT),
                    owner=releasetag.CheckoutOwner(OWNER, 1000), tag=HIGHER,
                )
                self.assertFalse(row.ok)
                self.assertEqual(row.name, "signature")
                self.assertEqual(row.detail, f"tag {HIGHER} is not signed by the release key: {problem}")
                self.assertIn("upgrade " + HIGHER, row.fix)
                self.assertIn("docs/runbooks/install-upgrade.md §2", row.fix)

    def test_fixes_follow_the_run_form(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                prefix = "gideon" if installed else "sudo python3 -m gideon"
                upgrade_command = f"{prefix} upgrade"
                rollback_command = f"{upgrade_command} --rollback"
                cases = (
                    (
                        FakeHost(),
                        FakeRunners(preflight=2),
                        False,
                        f"Fix: Correct the refusal, then re-run {upgrade_command} {HIGHER}.",
                    ),
                    (
                        FakeHost(failing_child="host provision"),
                        FakeRunners(),
                        False,
                        f"Fix: Reboot if asked or correct the refusal, then re-run {upgrade_command} {HIGHER}, with {ACKNOWLEDGE_DISRUPTION_FLAG} when the provision row above asks for it; to abandon, {rollback_command} moves the checkout back.",
                    ),
                    (
                        FakeHost(failing_child="apply"),
                        FakeRunners(),
                        False,
                        f"Fix: Run {rollback_command}.",
                    ),
                    (
                        rollback_host(failing_child="apply"),
                        FakeRunners(),
                        True,
                        f"Fix: Correct the refusal, then re-run {rollback_command}.",
                    ),
                    (
                        rollback_host(sets={}),
                        FakeRunners(),
                        True,
                        f"Fix: Go back by hand: {prefix} restore --from staging --set <label> of an earlier set, then {prefix} apply.",
                    ),
                )
                for host, runners, rollback, fix in cases:
                    with self.subTest(fix=fix):
                        code, out, _, _, _ = self.run_upgrade(
                            host, tag=None if rollback else HIGHER, rollback=rollback, runners=runners
                        )
                        self.assertEqual(code, 1, out)
                        self.assertIn(fix, out)
                        if installed:
                            self.assertNotIn("python3 -m gideon", out)

    def test_new_tree_children_inherit_the_invocation_environment(self) -> None:
        for host, rollback in (
            (FakeHost(applied_release=HIGHER.removeprefix("v")), False),
            (rollback_host(), True),
        ):
            with self.subTest(rollback=rollback), patch.dict(os.environ, {report.GIDEON_SESSION_WRAPPER: "1"}):
                code, out, err, _, _ = self.run_upgrade(
                    host, tag=None if rollback else HIGHER, rollback=rollback
                )
                self.assertEqual(code, 0, out + err)
                self.assertGreater(len(host.child_environments), 0)
                self.assertEqual(host.child_environments, [None] * len(host.child_environments))

    def test_upgrade_children_receive_the_session_wrapper_invocation(self) -> None:
        with TemporaryDirectory() as temporary, patch.dict(os.environ, {report.GIDEON_SESSION_WRAPPER: "1"}):
            checkout = Path(temporary)
            package = checkout / "gideon"
            package.mkdir()
            (package / "__init__.py").touch()
            observation = checkout / "example-invocation.json"
            (package / "__main__.py").write_text(
                "import json, os, sys\nfrom pathlib import Path\n"
                f"Path({observation.name!r}).write_text(json.dumps([sys.argv[1:], "
                f"os.environ.get({report.GIDEON_SESSION_WRAPPER!r})]))\n"
            )
            for styled in (False, True):
                for arguments in (("host", "provision"), ("apply",)):
                    with self.subTest(styled=styled, arguments=arguments), contextlib.ExitStack() as stack:
                        if styled:
                            stack.enter_context(terminal_output(FakeTerminal(), FakeTerminal()))
                        live = stack.enter_context(style.live_run("upgrade", enabled=styled, threaded=False))
                        self.assertEqual(live.drawing, styled)
                        observation.unlink(missing_ok=True)
                        result = upgrade._child_stage(
                            sysio.RealHost(), live=live, executable=sys.executable, checkout=checkout,
                            name=arguments[-1], arguments=arguments, fix="Correct the example child.",
                        )
                        self.assertTrue(result.ok, result.detail)
                        self.assertEqual(json.loads(observation.read_text()), [list(arguments), "1"])

    def test_forward_path_stage_order_argv_and_rows(self) -> None:
        host = FakeHost(applied_release=HIGHER.removeprefix("v"))
        code, out, err, runners, backend = self.run_upgrade(host)

        self.assertEqual(code, 0, out + err)
        self.assertEqual(rows_of(out), FORWARD_ROWS)
        self.assertEqual(
            host.git_calls(),
            [
                git_as_owner("rev-parse", "--is-inside-work-tree"),
                git_as_owner("status", "--porcelain", "--untracked-files=no"),
                git_as_owner("rev-parse", f"{HIGHER}^{{commit}}"),
                git_as_owner("fetch", "--tags", "--force", "origin"),
                git_as_owner("rev-parse", f"{HIGHER}^{{commit}}"),
                git_as_owner("rev-parse", "HEAD"),
                git_as_owner("-c", f"gpg.ssh.allowedSignersFile={CHECKOUT}/config/release-signers", "verify-tag", HIGHER),
                git_as_owner("show", f"{HIGHER}:gideon/__init__.py"),
                git_as_owner("checkout", "--detach", HIGHER),
            ],
        )
        for command, cwd, _ in host.calls:
            if "git" in command[:4]:
                self.assertEqual(cwd, CHECKOUT, command)
        children = [(call[0][3:], call[1], call[2]) for call in host.calls if call[0][:3] == (PYTHON, "-m", "gideon")]
        self.assertEqual(
            children,
            [
                (("host", "provision"), CHECKOUT, True),
                (("preflight",), CHECKOUT, True),
                (("apply",), CHECKOUT, True),
                (("--version",), CHECKOUT, False),
                (("worker", "verify"), CHECKOUT, True),
                (("engine", "verify"), CHECKOUT, True),
            ],
        )
        self.assertEqual([name for name, _ in runners.calls], ["preflight", "backup"])
        backup_args = runners.calls[1][1]
        self.assertTrue(backup_args.full)
        self.assertEqual(backup_args.label, f"pre-{HIGHER}")
        self.assertIn(f"backup: ok — fresh pre-upgrade set pre-{HIGHER}", out)
        self.assertIn(f"checkout: ok — checked out {HIGHER} as {OWNER}", out)
        self.assertIn("verify: ok — ", out)
        self.assertEqual([row.detail["phase"] for row in backend.rows], ["intent", "applied"])
        intent, applied = backend.rows
        self.assertEqual(intent.kind, "upgrade")
        self.assertEqual(intent.detail["from_version"], str(CURRENT))
        self.assertEqual(intent.detail["to_tag"], HIGHER)
        self.assertEqual(intent.detail["from_commit"], FROM_COMMIT)
        self.assertEqual(intent.detail["to_commit"], TARGET_COMMIT)
        self.assertEqual(intent.detail["set_label"], f"pre-{HIGHER}")
        self.assertEqual(applied.run_id, intent.run_id)
        durations = applied.detail["durations"]
        assert isinstance(durations, Mapping)
        self.assertIn("new-tree-preflight", durations)
        self.assertIn("apply", durations)
        self.assertIn("signature", durations)
        self.assertNotIn("announce", durations)
        self.assertNotIn("clear", durations)

    def test_no_gpu_marker_does_not_add_flags_to_child_argv(self) -> None:
        host = FakeHost(applied_release=HIGHER.removeprefix("v"))
        host.files[os.fspath(nogpu.NO_GPU_PATH)] = "declared\n"

        code, out, err, _, _ = self.run_upgrade(host)

        self.assertEqual(code, 0, out + err)
        children = [
            call[0][3:]
            for call in host.calls
            if call[0][:3] == (PYTHON, "-m", "gideon")
        ]
        self.assertEqual(
            children,
            [
                ("host", "provision"),
                ("preflight",),
                ("apply",),
                ("--version",),
                ("worker", "verify"),
                ("engine", "verify"),
            ],
        )

    def test_disruption_acknowledgment_reaches_only_the_provision_child(self) -> None:
        host = FakeHost(applied_release=HIGHER.removeprefix("v"))

        code, out, err, _, _ = self.run_upgrade(host, disruption=True)

        self.assertEqual(code, 0, out + err)
        children = [
            call[0][3:]
            for call in host.calls
            if call[0][:3] == (PYTHON, "-m", "gideon")
        ]
        self.assertEqual(
            children,
            [
                ("host", "provision", ACKNOWLEDGE_DISRUPTION_FLAG),
                ("preflight",),
                ("apply",),
                ("--version",),
                ("worker", "verify"),
                ("engine", "verify"),
            ],
        )

    def test_failed_acknowledged_provision_names_the_flag_in_its_fix(self) -> None:
        host = FakeHost(
            failing_child=f"host provision {ACKNOWLEDGE_DISRUPTION_FLAG}"
        )

        code, out, _, _, _ = self.run_upgrade(host, disruption=True)

        self.assertEqual(code, 1, out)
        provision_row = next(line for line in out.splitlines() if line.startswith("provision: refuse —"))
        self.assertIn(
            f"re-run sudo python3 -m gideon upgrade {HIGHER}, with "
            f"{ACKNOWLEDGE_DISRUPTION_FLAG} when the provision row above asks for it",
            provision_row,
        )

    def test_a_root_owned_checkout_runs_git_without_sudo(self) -> None:
        host = FakeHost(owner_uid=0, applied_release=HIGHER.removeprefix("v"))
        code, out, _, _, _ = self.run_upgrade(host)
        self.assertEqual(code, 0, out)
        self.assertTrue(all(call[0] == "git" for call in host.git_calls()))

    def test_version_rules(self) -> None:
        cases: list[tuple[str, dict[str, Any], bool, int, str]] = [
            (LOWER_PRE, {}, False, 1, "upgrade --rollback"),
            (f"v{CURRENT}", {}, False, 0, "checkout already at"),
            (HIGHER_PRE, {}, False, 0, f"target {HIGHER_PRE.removeprefix('v')}"),
            (HIGHER, {"tree_version": HIGHER_PRE.removeprefix("v")}, False, 1, "names a tree at version"),
        ]
        for tag, host_kwargs, acknowledge, expected_code, text in cases:
            with self.subTest(tag=tag):
                head = TARGET_COMMIT if tag == f"v{CURRENT}" else FROM_COMMIT
                sets = {}
                if tag == f"v{CURRENT}":
                    # A re-run at the current version: the checkout stands at the tag
                    # and an earlier attempt's set for another release is what it reuses.
                    sets = {f"pre-{tag}": manifest_json(f"pre-{tag}", release="1000.0.0")}
                host = FakeHost(head=head, sets=sets, applied_release=tag.removeprefix("v"), **host_kwargs)
                code, out, _, _, _ = self.run_upgrade(host, tag=tag, acknowledge=acknowledge)
                self.assertEqual(code, expected_code, out)
                self.assertIn(text, out)

    def test_a_lower_tag_names_rollback_and_restore(self) -> None:
        code, out, _, runners, backend = self.run_upgrade(FakeHost(), tag=LOWER_PRE)
        self.assertEqual(code, 1)
        self.assertIn(f"version: refuse — target {LOWER_PRE} is lower than the current version {CURRENT}", out)
        self.assertIn("sudo python3 -m gideon upgrade --rollback", out)
        self.assertIn("sudo python3 -m gideon restore --from staging", out)
        self.assertEqual(runners.calls, [])
        self.assertEqual(backend.rows, [])

    def test_a_major_cross_prints_the_breaking_section_and_needs_the_flag(self) -> None:
        note = (
            "# Release v9\n\n## What is new\n\nEverything.\n\n## Breaking\n\n"
            "The site key `office.short_name` is required.\n\n## Notes\n\nNone.\n"
        )
        without = FakeHost(notes={release_note_path(NEXT_MAJOR): note})
        code, out, _, runners, _ = self.run_upgrade(without, tag=NEXT_MAJOR)
        self.assertEqual(code, 1)
        self.assertIn("## Breaking\n\nThe site key `office.short_name` is required.", out)
        self.assertNotIn("Everything.", out)
        self.assertNotIn("## Notes", out)
        self.assertIn(f"re-run upgrade {NEXT_MAJOR} --acknowledge-breaking", out)
        self.assertEqual(runners.calls, [])

        with_flag = FakeHost(
            notes={release_note_path(NEXT_MAJOR): note},
            applied_release=NEXT_MAJOR.removeprefix("v"),
        )
        code, out, _, _, _ = self.run_upgrade(with_flag, tag=NEXT_MAJOR, acknowledge=True)
        self.assertEqual(code, 0, out)
        self.assertIn("The site key `office.short_name` is required.", out)
        self.assertEqual(rows_of(out), FORWARD_ROWS)

        no_breaking = FakeHost(
            notes={release_note_path(NEXT_MAJOR): "# Release\n\n## What is new\n\nNothing.\n"}
        )
        code, out, _, _, _ = self.run_upgrade(no_breaking, tag=NEXT_MAJOR)
        self.assertEqual(code, 1)
        self.assertIn("Breaking: the release notes name none.", out)

    def test_a_cross_to_a_later_patch_prints_the_major_release_note(self) -> None:
        major_section = "The site key `office.short_name` is required."
        major_note = f"# Release\n\n## Breaking\n\n{major_section}\n\n## Notes\n\nNone.\n"
        host = FakeHost(notes={release_note_path(NEXT_MAJOR): major_note})

        code, out, _, _, _ = self.run_upgrade(host, tag=NEXT_MAJOR_PATCH)

        self.assertEqual(code, 1)
        self.assertIn(f"## Breaking\n\n{major_section}", out)
        self.assertIn(f"re-run upgrade {NEXT_MAJOR_PATCH} --acknowledge-breaking", out)
        self.assertIn(
            git_as_owner("show", f"{NEXT_MAJOR_PATCH}:docs/release-notes/{NEXT_MAJOR}.md"),
            host.git_calls(),
        )

    def test_crossing_two_majors_prints_sections_in_release_order(self) -> None:
        first = "The first major changes the site contract."
        second = "The second major changes the storage contract."
        target = "The patch release has one operator note."
        notes = {
            release_note_path(NEXT_MAJOR): f"## Breaking\n\n{first}\n\n## Notes\n",
            release_note_path(f"v{CURRENT.major + 2}.0.0"): f"## Breaking\n\n{second}\n\n## Notes\n",
            release_note_path(SECOND_MAJOR_PATCH): f"## Breaking\n\n{target}\n\n## Notes\n",
        }
        host = FakeHost(notes=notes)

        code, out, _, _, _ = self.run_upgrade(host, tag=SECOND_MAJOR_PATCH)

        self.assertEqual(code, 1)
        self.assertLess(out.index(first), out.index(second))
        self.assertLess(out.index(second), out.index(target))
        self.assertIn(f"re-run upgrade {SECOND_MAJOR_PATCH} --acknowledge-breaking", out)

    def test_a_major_cross_with_no_release_note_names_none(self) -> None:
        host = FakeHost(notes={})

        code, out, _, _, _ = self.run_upgrade(host, tag=NEXT_MAJOR)

        self.assertEqual(code, 1)
        self.assertIn("Breaking: the release notes name none.", out)

    def test_pre_upgrade_set_rule(self) -> None:
        plain = f"pre-{HIGHER}"
        suffixed = f"{plain}-{backupset.nightly_label(NOW)}"
        with self.subTest(case="fresh plain label"):
            _, out, _, runners, _ = self.run_upgrade(FakeHost(applied_release=HIGHER.removeprefix("v")))
            self.assertEqual(runners.calls[1][1].label, plain)
            self.assertIn(f"backup: ok — fresh pre-upgrade set {plain}", out)
        with self.subTest(case="plain label taken and the checkout not moved"):
            host = FakeHost(sets={plain: manifest_json(plain, release=str(CURRENT))}, applied_release=HIGHER.removeprefix("v"))
            _, out, _, runners, backend = self.run_upgrade(host)
            self.assertEqual(runners.calls[1][1].label, suffixed)
            self.assertIn("never crossed the checkout", out)
            self.assertEqual(backend.rows[0].detail["set_label"], suffixed)
        with self.subTest(case="a partial leftover counts as taken"):
            host = FakeHost(sets={f"{plain}{backupset.PARTIAL_SUFFIX}": ""}, applied_release=HIGHER.removeprefix("v"))
            _, _, _, runners, _ = self.run_upgrade(host)
            self.assertEqual(runners.calls[1][1].label, suffixed)
        with self.subTest(case="checkout at the tag reuses the set naming another release"):
            older = manifest_json(plain, release=str(CURRENT), finished=NOW - timedelta(hours=2))
            newer = manifest_json(suffixed, release=str(CURRENT), finished=NOW - timedelta(hours=1))
            host = FakeHost(head=TARGET_COMMIT, sets={plain: older, suffixed: newer}, applied_release=HIGHER.removeprefix("v"))
            code, out, _, runners, backend = self.run_upgrade(host)
            self.assertEqual(code, 0, out)
            self.assertEqual([name for name, _ in runners.calls], ["preflight"])
            self.assertIn(f"backup: ok — reused {suffixed} taken at ", out)
            self.assertIn(f"for commit {FROM_COMMIT}", out)
            self.assertIn(f"checkout: ok — checkout already at {HIGHER}", out)
            self.assertNotIn(("checkout", "--detach", HIGHER), [call[-3:] for call in host.git_calls()])
            self.assertEqual(backend.rows[0].detail["set_label"], suffixed)
        with self.subTest(case="checkout at the tag with no set naming another release refuses"):
            host = FakeHost(
                head=TARGET_COMMIT,
                sets={
                    plain: manifest_json(plain, release=HIGHER.removeprefix("v")),
                    "pre-other": manifest_json("pre-other", release=str(CURRENT)),
                },
            )
            code, out, _, runners, backend = self.run_upgrade(host)
            self.assertEqual(code, 1)
            self.assertIn(f"backup: refuse — checkout is already at {HIGHER}, but no pre-upgrade set", out)
            self.assertIn("restore --from staging --set <label>", out)
            self.assertEqual([name for name, _ in runners.calls], ["preflight"])
            self.assertEqual(backend.rows, [])

    def test_next_step_by_failure_position(self) -> None:
        before = f"Correct the refusal, then re-run sudo python3 -m gideon upgrade {HIGHER}."
        after_checkout = f"re-run sudo python3 -m gideon upgrade {HIGHER}; to abandon, sudo python3 -m gideon upgrade --rollback moves the checkout back."
        provision_fix = f"re-run sudo python3 -m gideon upgrade {HIGHER}, with {ACKNOWLEDGE_DISRUPTION_FLAG} when the provision row above asks for it; to abandon, sudo python3 -m gideon upgrade --rollback moves the checkout back."
        rollback = "Fix: Run sudo python3 -m gideon upgrade --rollback."
        cases: list[tuple[str, FakeHost, FakeRunners, str, str, list[str]]] = [
            ("preflight", FakeHost(), FakeRunners(preflight=2), "preflight", before, []),
            ("backup", FakeHost(), FakeRunners(backup=2), "backup", before, []),
            ("provision", FakeHost(failing_child="host provision"), FakeRunners(), "provision", provision_fix, ["intent", "failed"]),
            ("new preflight", FakeHost(failing_child="preflight"), FakeRunners(), "preflight", after_checkout, ["intent", "failed"]),
            ("apply", FakeHost(failing_child="apply"), FakeRunners(), "apply", rollback, ["intent", "failed"]),
            ("verify", FakeHost(version_output="gideon 999.0.0\n"), FakeRunners(), "verify", rollback, ["intent", "failed"]),
            ("engine verify", FakeHost(failing_child="engine verify"), FakeRunners(), "engine-verify", rollback, ["intent", "failed"]),
        ]
        for name, host, runners, row, fix, phases in cases:
            with self.subTest(case=name):
                code, out, _, _, backend = self.run_upgrade(host, runners=runners)
                self.assertEqual(code, 1, out)
                failing = [line for line in out.splitlines() if line.startswith(f"{row}: refuse — ")]
                self.assertEqual(len(failing), 1, out)
                self.assertIn(fix, failing[0])
                self.assertEqual([r.detail["phase"] for r in backend.rows], phases)
                if phases:
                    self.assertIn(backend.rows[-1].detail["failed_phase"], ("provision", "new-tree-preflight", "apply", "verify", "engine-verify"))
                    self.assertEqual(rows_of(out)[-2:], ["audit-applied", "clear"])
                    self.assertEqual(host.lock_log[-3:], [
                        ("release", backuplock.UNAVAILABLE_LOCK.path),
                        ("take", backuplock.ANNOUNCEMENTS_SYNC_LOCK.path),
                        ("release", backuplock.ANNOUNCEMENTS_SYNC_LOCK.path),
                    ])
                    self.assertEqual(host.held_files, {})
                else:
                    self.assertEqual(host.lock_log, [])
                self.assertNotIn("audit-applied: ok — upgrade applied", out)

    def test_the_fresh_set_must_record_the_checkout_commit(self) -> None:
        host = FakeHost(applied_release=HIGHER.removeprefix("v"))
        code, out, _, _, backend = self.run_upgrade(host, runners=FakeRunners(set_commit="unknown"))
        self.assertEqual(code, 1)
        self.assertIn(
            f"backup: refuse — set pre-{HIGHER} records commit unknown, not the checkout's {FROM_COMMIT}, "
            f"so a rollback could not find it Fix: Make git -C {CHECKOUT} rev-parse HEAD answer as root, "
            f"then re-run sudo python3 -m gideon upgrade {HIGHER}.",
            out,
        )
        self.assertEqual(backend.rows, [])
        self.assertNotIn(git_as_owner("checkout", "--detach", HIGHER), host.git_calls())

    def test_verify_judges_every_declared_service_not_only_the_containers(self) -> None:
        host = FakeHost(
            applied_release=HIGHER.removeprefix("v"),
            declared=("postgres", "caddy", "open-webui"),
        )
        code, out, _, _, _ = self.run_upgrade(host)
        self.assertEqual(code, 1)
        self.assertIn("verify: refuse — service open-webui has no container", out)

    def test_verify_checks_the_applied_record_and_the_stack(self) -> None:
        stale = FakeHost(applied_release=str(CURRENT), apply_records=False)
        code, out, _, _, _ = self.run_upgrade(stale)
        self.assertEqual(code, 1)
        self.assertIn(f"verify: refuse — applied record names {CURRENT}, expected {HIGHER.removeprefix('v')}", out)

        unhealthy = FakeHost(
            declared=("postgres",),
            stack_after_apply=[{"Service": "postgres", "State": "running", "Health": "starting"}],
        )
        code, out, _, _, _ = self.run_upgrade(unhealthy)
        self.assertEqual(code, 1)
        self.assertIn("verify: refuse — service postgres is not healthy", out)

    def test_fetch_failure_with_and_without_the_tag(self) -> None:
        present = FakeHost(fetch_ok=False, applied_release=HIGHER.removeprefix("v"))
        code, out, _, _, _ = self.run_upgrade(present)
        self.assertEqual(code, 0, out)
        self.assertIn(
            f"fetch: ok — fetch failed; tag {HIGHER} was already present at {TARGET_COMMIT}, continuing\n",
            out,
        )

        absent = FakeHost(fetch_ok=False, tag_present=False)
        code, out, _, runners, _ = self.run_upgrade(absent)
        self.assertEqual(code, 1)
        self.assertIn(
            f"fetch: refuse — fetch failed and tag {HIGHER} is not present Fix: Run git fetch --tags --force origin in {CHECKOUT} as {OWNER}, then re-run sudo python3 -m gideon upgrade {HIGHER}.",
            out,
        )
        self.assertEqual(runners.calls, [])

        cached = "c" * 40
        moved = FakeHost(
            fetch_ok=False,
            cached_commit=cached,
            applied_release=HIGHER.removeprefix("v"),
        )
        code, out, _, _, _ = self.run_upgrade(moved)
        self.assertEqual(code, 0, out)
        self.assertIn(
            f"fetch: ok — fetch failed; tag {HIGHER} was already present at {TARGET_COMMIT}, "
            f"continuing; moved from {cached} by this fetch\n",
            out,
        )

    def test_fetch_names_a_moved_tag_and_checks_out_its_new_commit(self) -> None:
        cached = "c" * 40
        host = FakeHost(cached_commit=cached, applied_release=HIGHER.removeprefix("v"))

        code, out, _, _, backend = self.run_upgrade(host)

        self.assertEqual(code, 0, out)
        self.assertIn(
            f"fetch: ok — fetched tags; {HIGHER} resolves to {TARGET_COMMIT}; "
            f"moved from {cached} by this fetch\n",
            out,
        )
        self.assertEqual(backend.rows[0].detail["to_commit"], TARGET_COMMIT)
        self.assertIn(git_as_owner("checkout", "--detach", HIGHER), host.git_calls())

    def test_a_dirty_checkout_refuses_before_anything_else(self) -> None:
        host = FakeHost(dirty=True)
        code, out, _, runners, _ = self.run_upgrade(host)
        self.assertEqual(code, 1)
        self.assertIn(
            f"preconditions: refuse — checkout is dirty Fix: Commit or stash the checkout's changes as {OWNER}, "
            f"then re-run sudo python3 -m gideon upgrade {HIGHER}.",
            out,
        )
        self.assertEqual(host.git_calls()[-1], git_as_owner("status", "--porcelain", "--untracked-files=no"))
        self.assertEqual(runners.calls, [])

    def test_pre_run_refusals(self) -> None:
        cases = [
            (FakeHost(euid=1000), HIGHER, "gideon upgrade: root is required."),
            (FakeHost(), None, "gideon upgrade: a target tag is required."),
            (FakeHost(), "1.2.3", "gideon upgrade: target tag is invalid: 1.2.3."),
            (FakeHost(), "v1.2", "gideon upgrade: target tag is invalid: v1.2."),
        ]
        for host, tag, expected in cases:
            with self.subTest(tag=tag):
                code, out, err, runners, _ = self.run_upgrade(host, tag=tag)
                self.assertEqual(code, 1)
                self.assertIn(expected, err)
                self.assertIn("Fix: ", err)
                self.assertEqual(out, "")
                self.assertEqual(host.calls, [])
                self.assertEqual(runners.calls, [])


class VersionPrecedence(unittest.TestCase):
    def test_semver_precedence_over_pre_release_identifiers(self) -> None:
        parse = upgrade.Version.parse
        ordered = [
            "1.0.0-2", "1.0.0-1a", "1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta",
            "1.0.0-beta", "1.0.0-beta.2", "1.0.0-beta.10", "1.0.0-rc.1", "1.0.0",
            "1.0.1-rc.2", "1.0.1-rc.10", "1.0.1", "1.1.0", "2.0.0-rc.1", "2.0.0",
        ]
        versions = [parse(text) for text in ordered]
        for lower, higher in itertools.pairwise(versions):
            with self.subTest(lower=str(lower), higher=str(higher)):
                self.assertLess(lower, higher)
                self.assertGreater(higher, lower)
        self.assertEqual(parse("1.0.0-rc.1"), parse("v1.0.0-rc.1"))
        self.assertEqual(str(parse("v3.2.1-beta.4")), "3.2.1-beta.4")

    def test_tag_grammar(self) -> None:
        for bad in ("1.2.3", "v1.2", "v01.2.3", "v1.2.3-rc.01", "v1.2.3+build", "vx.y.z", ""):
            with self.subTest(tag=bad), self.assertRaises(ValueError):
                upgrade.Version.from_tag(bad)
        self.assertEqual(upgrade.Version.from_tag("v1.2.3-rc.1").prerelease, ("rc", "1"))


class ModuleShape(unittest.TestCase):
    def test_upgrade_has_no_function_level_import(self) -> None:
        # After the checkout stage the tree under the running process is another
        # release's; a function-level import would load that tree's file.
        tree = ast.parse((ROOT / "gideon/host/upgrade.py").read_text())
        nested = [
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.Import, ast.ImportFrom)) and node not in tree.body
        ]
        self.assertEqual(nested, [])


class RealCloneFetchTests(unittest.TestCase):
    """A moved tag in a real clone reaches the commit at origin."""

    def test_fetch_moves_a_cached_tag_to_origins_commit(self) -> None:
        tag = "v9.9.9"
        with TemporaryDirectory() as directory:
            root = Path(directory)
            origin = root / "origin"
            checkout = root / "checkout"
            origin.mkdir()
            git(origin, "init", "-q")
            git(origin, "config", "user.name", "Fixture Author")
            git(origin, "config", "user.email", "fixture@example.invalid")
            payload = origin / "payload.txt"
            payload.write_text("first\n", encoding="utf-8")
            git(origin, "add", "payload.txt")
            git(origin, "commit", "-qm", "first")
            git(origin, "tag", tag)
            first_commit = git(origin, "rev-parse", f"{tag}^{{commit}}")
            git(root, "clone", "-q", str(origin), str(checkout))
            clone_head = git(checkout, "rev-parse", "HEAD")
            self.assertEqual(clone_head, first_commit)

            payload.write_text("second\n", encoding="utf-8")
            git(origin, "commit", "-qam", "second")
            git(origin, "tag", "-f", tag)
            origin_commit = git(origin, "rev-parse", f"{tag}^{{commit}}")
            self.assertNotEqual(origin_commit, first_commit)

            plain_fetch = subprocess.run(
                ["git", "fetch", "--tags", "origin"],
                cwd=checkout,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(plain_fetch.returncode, 0, plain_fetch.stderr)
            self.assertEqual(git(checkout, "rev-parse", f"{tag}^{{commit}}"), first_commit)

            row, target_commit, from_commit = upgrade._fetch_stage(
                sysio.RealHost(),
                checkout=checkout,
                owner=releasetag.CheckoutOwner("root", 0),
                tag=tag,
            )
            self.assertTrue(row.ok, row.detail)
            self.assertEqual(
                row.detail,
                f"fetched tags; {tag} resolves to {origin_commit}; "
                f"moved from {first_commit} by this fetch",
            )
            self.assertEqual(target_commit, origin_commit)
            self.assertEqual(from_commit, clone_head)
            self.assertEqual(git(checkout, "rev-parse", f"{tag}^{{commit}}"), origin_commit)


@unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen is not installed")
class RealGitSignatureTests(unittest.TestCase):
    """Verify real tag shapes against the installed tree's trusted key."""

    def setUp(self) -> None:
        if shutil.which("git") is None:
            self.skipTest("git is not installed")
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        global_config = self.root / "gitconfig"
        global_config.write_text(
            "[user]\nname = Fictitious Release Maintainer\nemail = release@example.invalid\n",
            encoding="utf-8",
        )
        environment = patch.dict(os.environ, {
            "GIT_CONFIG_GLOBAL": str(global_config), "GIT_CONFIG_NOSYSTEM": "1",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.release_key = self.root / "release-key"
        self.foreign_key = self.root / "foreign-key"
        for key in (self.release_key, self.foreign_key):
            result = subprocess.run(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        self.signers = self.checkout / "config/release-signers"
        self.signers.parent.mkdir()
        self.signers.write_text(
            'fictitious-release namespaces="git" '
            + self.release_key.with_suffix(".pub").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        git(self.checkout, "init", "-q")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-qm", "fictitious installed trust")
        self.installed_commit = git(self.checkout, "rev-parse", "HEAD")
        # The target trusts the foreign key; verification must use the running tree.
        self.signers.write_text(
            'fictitious-foreign namespaces="git" '
            + self.foreign_key.with_suffix(".pub").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        git(self.checkout, "commit", "-qam", "fictitious target trust")
        self.target_commit = git(self.checkout, "rev-parse", "HEAD")
        git(self.checkout, "checkout", "-q", "--detach", self.installed_commit)

    def sign_tag(self, key: Path, tag: str = HIGHER) -> None:
        git(
            self.checkout, "-c", "gpg.format=ssh", "-c", f"user.signingkey={key}",
            "tag", "-s", "-m", tag, tag, self.target_commit,
        )

    def verify(self, tag: str = HIGHER, *, expected_head: str | None = None) -> report.StageResult:
        if expected_head is None:
            expected_head = self.installed_commit
        row = upgrade._signature_stage(
            sysio.RealHost(), checkout=self.checkout,
            owner=releasetag.CheckoutOwner("root", 0), tag=tag,
        )
        self.assertEqual(git(self.checkout, "rev-parse", "HEAD"), expected_head)
        self.assertNotEqual(expected_head, self.target_commit)
        return row

    def assert_refused(self, tag: str = HIGHER, *, expected_head: str | None = None) -> None:
        row = self.verify(tag, expected_head=expected_head)
        self.assertFalse(row.ok, row.detail)
        self.assertEqual(row.name, "signature")
        self.assertIn(f"tag {tag} is not signed by the release key: ", row.detail)
        self.assertIn("upgrade " + tag, row.fix)
        self.assertIn("docs/runbooks/install-upgrade.md §2", row.fix)

    def test_release_key_tag_passes_using_the_running_tree_signers(self) -> None:
        self.sign_tag(self.release_key)

        row = self.verify()

        self.assertTrue(row.ok, row.detail)
        self.assertEqual(row.fix, "")
        self.assertIn(f"tag {HIGHER} is signed by the release key", row.detail)
        self.assertIn('Good "git" signature for fictitious-release', row.detail)
        self.assertNotEqual(
            git(self.checkout, "show", f"{HIGHER}:config/release-signers"),
            self.signers.read_text(encoding="utf-8").strip(),
        )

    def test_lightweight_tag_refuses_without_checkout(self) -> None:
        git(self.checkout, "tag", HIGHER, self.target_commit)

        self.assert_refused()

    def test_unsigned_annotated_tag_refuses_without_checkout(self) -> None:
        git(self.checkout, "tag", "-a", "-m", HIGHER, HIGHER, self.target_commit)

        self.assert_refused()

    def test_foreign_key_tag_refuses_even_when_the_target_trusts_it(self) -> None:
        self.sign_tag(self.foreign_key)

        self.assert_refused()

    def assert_detached(self) -> None:
        result = subprocess.run(
            ["git", "symbolic-ref", "-q", "HEAD"],
            cwd=self.checkout, capture_output=True, text=True, check=False,
        )
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)

    def test_trust_commit_accepts_new_key_and_refuses_old_key(self) -> None:
        self.sign_tag(self.foreign_key)
        self.assert_refused()

        self.assert_detached()

        signers = self.signers.relative_to(self.checkout).as_posix()
        target = f"refs/tags/{HIGHER}"
        git(self.checkout, "restore", f"--source={target}", "--", signers)
        git(self.checkout, "-c", f"gpg.ssh.allowedSignersFile={signers}", "verify-tag", target)
        self.assertEqual(git(self.checkout, "for-each-ref", "--format=%(tag)", target), HIGHER)
        status = git(self.checkout, "status", "--porcelain", "--untracked-files=no")
        self.assertEqual(status, f"M {signers}")

        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull}):
            git(
                self.checkout, "-c", "user.name=Fictitious Checkout Owner",
                "-c", "user.email=owner@example.invalid", "commit", "-m",
                "Trust the new release key", "--", signers,
            )
        trust_commit = git(self.checkout, "rev-parse", "HEAD")
        branch = f"trust-{NOW.date()}"
        git(self.checkout, "branch", branch)
        self.assert_detached()
        self.assertEqual(git(self.checkout, "rev-parse", branch), trust_commit)

        row = self.verify(expected_head=trust_commit)
        self.assertTrue(row.ok, row.detail)
        self.assertIn('Good "git" signature for fictitious-foreign', row.detail)

        self.sign_tag(self.release_key, NEXT_MAJOR)
        self.assert_refused(NEXT_MAJOR, expected_head=trust_commit)


def rollback_host(**kwargs: Any) -> FakeHost:
    """A box whose new release rendered, with one pre-upgrade set for the previous one."""

    defaults: dict[str, Any] = {
        "head": TARGET_COMMIT,
        "tree_version": PREVIOUS,
        "applied_release": PREVIOUS,
        "render_release": HIGHER.removeprefix("v"),
        "points_at": (LOWER_PRE,),
        "sets": {f"pre-{HIGHER}": manifest_json(f"pre-{HIGHER}", release=PREVIOUS)},
    }
    defaults.update(kwargs)
    return FakeHost(**defaults)


class WorkerVerifyTests(CommandRunner):
    def test_worker_refusal_stops_before_engine_and_records_the_gate(self) -> None:
        for path, host in (
            ("forward", FakeHost(failing_child="worker verify")),
            ("restore needed", rollback_host(failing_child="worker verify")),
            ("checkout-only", rollback_host(render_release=PREVIOUS, failing_child="worker verify")),
        ):
            with self.subTest(path=path):
                if path == "forward":
                    code, out, err, _, backend = self.run_upgrade(host)
                    stages = FORWARD_ROWS
                else:
                    code, out, err, _, backend = self.run_rollback(host)
                    stages = ROLLBACK_ROWS
                    self.assertIn(f"plan: ok — {path}", out)
                self.assertEqual((code, err), (1, ""), out)
                self.assertEqual(
                    rows_of(out), [*stages[:stages.index("worker-verify") + 1], "audit-applied", "clear"]
                )
                children = [argv[3:] for argv, _, _ in host.calls if argv[:3] == (PYTHON, "-m", "gideon")]
                self.assertEqual(children[-2:], [("--version",), ("worker", "verify")])
                self.assertNotIn(("engine", "verify"), children)
                self.assertEqual([row.detail["phase"] for row in backend.rows], ["intent", "failed"])
                failed = backend.rows[-1].detail
                self.assertEqual(failed["failed_phase"], "worker-verify")
                durations = failed["durations"]
                assert isinstance(durations, Mapping)
                self.assertEqual(list(durations)[-2:], ["verify", "worker-verify"])
                self.assertEqual(host.held_files, {})

    def test_worker_fixes_in_both_command_forms(self) -> None:
        for installed, prefix in COMMAND_PREFIXES.items():
            forward = (
                f"Run {prefix} logs gideon-worker, then run {prefix} worker verify by hand. "
                f"When it passes, re-run {prefix} upgrade {HIGHER}. "
                f"Run {prefix} upgrade --rollback {HIGHER} only if that hand run fails again."
            )
            rollback = (
                "Do not go live. Follow the fix on worker verify's failed row above, "
                f"then run {prefix} worker verify by hand. "
                f"When it passes, re-run {prefix} upgrade --rollback"
            )
            for rolling_back, tag, fix in (
                (False, HIGHER, forward),
                (True, None, f"{rollback}."),
                (True, HIGHER, f"{rollback} {HIGHER}."),
            ):
                with self.subTest(installed=installed, rollback=rolling_back, tag=tag), command_form(installed):
                    host = rollback_host() if rolling_back else FakeHost()
                    host.failing_child = "worker verify"
                    code, out, _, _, _ = self.run_upgrade(host, tag=tag, rollback=rolling_back)
                    self.assertEqual(code, 1, out)
                    row = next(line for line in out.splitlines() if line.startswith("worker-verify: refuse"))
                    self.assertEqual(row.partition(" Fix: ")[2], fix)

    def test_same_tag_after_worker_refusal_reuses_the_set_and_reaches_the_gate(self) -> None:
        host = FakeHost(failing_child="worker verify")
        code, out, _, _, failed = self.run_upgrade(host)
        self.assertEqual(code, 1, out)
        self.assertEqual(failed.rows[-1].detail["failed_phase"], "worker-verify")
        label = failed.rows[0].detail["set_label"]
        self.assertEqual(host.head, TARGET_COMMIT)
        host.failing_child = None
        host.calls.clear()
        with patch.object(gideon, "__version__", HIGHER.removeprefix("v")):
            code, out, _, runners, backend = self.run_upgrade(host)
        self.assertEqual(code, 0, out)
        self.assertEqual([name for name, _ in runners.calls], ["preflight"])
        self.assertEqual(backend.rows[0].detail["set_label"], label)
        self.assertIn(f"backup: ok — reused {label} taken at ", out)
        self.assertFalse(any("checkout" in command for command in host.git_calls()))
        self.assertIn("worker-verify: ok — worker verify completed", out)
        self.assertEqual(rows_of(out), FORWARD_ROWS)

    def test_rollback_after_worker_refusal_resumes_the_selected_set_without_restoring_twice(self) -> None:
        label = f"pre-{HIGHER}"
        other = f"pre-{NEXT_MAJOR}"
        for tag in (None, HIGHER):
            with self.subTest(tag=tag):
                sets = {label: manifest_json(label, release=PREVIOUS, finished=NOW - timedelta(hours=1))}
                if tag is not None:
                    sets[other] = manifest_json(other, release=PREVIOUS, finished=NOW)
                host = rollback_host(sets=sets, failing_child="worker verify")
                code, out, _, _, backend = self.run_rollback(host, tag=tag)
                self.assertEqual(code, 1, out)
                self.assertEqual(backend.rows[-1].detail["failed_phase"], "worker-verify")
                marker = host.files[MARKER]
                record = json.loads(marker)
                self.assertEqual(record["set_label"], label)
                self.assertTrue(record["restored"])

                # The fake git checkout always moves to TARGET_COMMIT, even on rollback.
                host.head = FROM_COMMIT
                host.failing_child = None
                with patch.object(gideon, "__version__", PREVIOUS):
                    if tag is not None:
                        code, out, _, _, refused = self.run_rollback(host)
                        self.assertEqual(code, 1, out)
                        self.assertIn(f"select: ok — selected {other};", out)
                        self.assertEqual(rows_of(out), ["preconditions", "select", "plan"])
                        self.assertIn(f"plan: refuse — a rollback of {label}", out)
                        self.assertEqual(refused.rows, [])
                        self.assertEqual(host.files[MARKER], marker)
                    code, out, _, _, _ = self.run_rollback(host, tag=tag)
                self.assertEqual(code, 0, out)
                self.assertIn(f"plan: ok — resuming the rollback of {label}", out)
                self.assertIn("restore: ok — skipped (already restored by the earlier run)", out)
                self.assertIn(backuplock.BACKUP_LOCK.path, host.apply_locks[-1])
                self.assertNotIn(backuplock.MATTERS_LOCK.path, host.apply_locks[-1])
                self.assertEqual(host.held_files, {})
                self.assertIn("worker-verify: ok — worker verify completed", out)
                self.assertEqual(rows_of(out), ROLLBACK_ROWS)
                self.assertNotIn(MARKER, host.files)
                restores = [argv[3:] for argv, _, _ in host.calls if argv[3:4] == ("restore",)]
                self.assertEqual(restores, [("restore", "--from", "staging", "--set", label)])


class AnnouncementLifecycle(CommandRunner):
    def frontend_for(self, host: FakeHost) -> Frontend:
        frontend = Frontend()
        frontend.keys["u-admin"] = ADMIN_KEY
        host.files[os.fspath(secrets.secret_path("gideon_admin_api_key"))] = ADMIN_KEY
        host.files[f"{RENDERED}/compose.yaml"] = "services: {}\n"
        return frontend

    def assert_announcement_spans_disruption(self, *, rollback: bool) -> None:
        host = rollback_host() if rollback else FakeHost()
        frontend = self.frontend_for(host)
        command = report.command_name("upgrade --rollback" if rollback else "upgrade")
        record = backuplock.Record(command, os.getpid(), NOW)
        banner = announcements.command_announcement(record, None, NOW, ZONE)
        first = "_rollback_stop_stage" if rollback else "_checkout_stage"
        stage = getattr(upgrade, first)

        def at_disruption(*args: Any) -> report.StageResult:
            expected = {backuplock.UNAVAILABLE_LOCK.path: record.to_json()}
            if rollback:
                expected[backuplock.BACKUP_LOCK.path] = record.to_json()
                expected[backuplock.MATTERS_LOCK.path] = record.to_json()
            self.assertEqual(host.held_files, expected)
            self.assertEqual([row["id"] for row in frontend.banners], [banner.id])
            return stage(*args)

        with patch.object(upgrade, first, side_effect=at_disruption) as disruptive_stage:
            code, out, err, _, _ = self.run_upgrade(
                host, tag=None if rollback else HIGHER, rollback=rollback, client_factory=factory_for(frontend),
            )

        self.assertEqual((code, err), (0, ""), out)
        disruptive_stage.assert_called_once()
        self.assertEqual(rows_of(out), ROLLBACK_ROWS if rollback else FORWARD_ROWS)
        self.assertIn(f"announce: ok — raised {banner.id}\n", out)
        self.assertTrue(out.endswith(f"clear: ok — cleared {banner.id}\n"), out)
        sync_events = [
            ("take", backuplock.ANNOUNCEMENTS_SYNC_LOCK.path), ("release", backuplock.ANNOUNCEMENTS_SYNC_LOCK.path),
        ]
        expected_log = [("take", backuplock.UNAVAILABLE_LOCK.path), *sync_events]
        if rollback:
            expected_log[:0] = [("take", backuplock.BACKUP_LOCK.path), ("take", backuplock.MATTERS_LOCK.path)]
            expected_log.append(("release", backuplock.MATTERS_LOCK.path))
            expected_log.append(("release", backuplock.BACKUP_LOCK.path))
        expected_log.extend([("release", backuplock.UNAVAILABLE_LOCK.path), *sync_events])
        self.assertEqual(host.lock_log, expected_log)
        self.assertEqual(host.held_files, {})
        self.assertEqual(frontend.banners, [])

    def test_announcement_stands_before_checkout_or_stop_and_clears_after_the_last_row(self) -> None:
        for rollback in (False, True):
            with self.subTest(rollback=rollback):
                self.assert_announcement_spans_disruption(rollback=rollback)

    def test_upgrade_raises_and_clears_with_the_site_kept_turn_policy(self) -> None:
        host = FakeHost()
        host.files[str(EXAMPLE)] = site_with_kept_turns(host.files[str(EXAMPLE)], "1y")
        frontend = self.frontend_for(host)
        notice = announcements.kept_turn_announcement("1y")
        assert isinstance(notice, announcements.Announcement)
        checkout = upgrade._checkout_stage

        def at_checkout(*args: Any) -> report.StageResult:
            record = backuplock.parse(host.held_files[backuplock.UNAVAILABLE_LOCK.path])
            assert record is not None
            command = announcements.command_announcement(record, None, NOW, ZONE)
            self.assertEqual(frontend.banners, [{"title": None, **banner_row(item)} for item in (command, notice)])
            return checkout(*args)

        with (
            patch.object(upgrade, "_checkout_stage", side_effect=at_checkout) as switched,
            patch.object(announcesync, "raise_announcement", wraps=announcesync.raise_announcement) as raised,
            patch.object(announcesync, "clear_announcement", wraps=announcesync.clear_announcement) as cleared,
        ):
            code, out, err, _, _ = self.run_upgrade(host, client_factory=factory_for(frontend))

        self.assertEqual((code, err), (0, ""), out)
        switched.assert_called_once()
        raised.assert_called_once()
        cleared.assert_called_once()
        self.assertEqual(raised.call_args.kwargs["site_path"], EXAMPLE)
        self.assertEqual(cleared.call_args.kwargs["site_path"], EXAMPLE)
        self.assertEqual(frontend.banners, [{"title": None, **banner_row(notice)}])

    def test_rollback_clear_reads_the_restored_kept_turn_policy(self) -> None:
        original = EXAMPLE.read_text()
        for before, after in (("off", "60d"), ("60d", "off")):
            with self.subTest(before=before, after=after):
                restored = site_with_kept_turns(original, after)
                host = rollback_host(restored_site_text=restored)
                host.files[str(EXAMPLE)] = site_with_kept_turns(original, before)
                frontend = self.frontend_for(host)
                with (
                    patch.object(announcesync, "raise_announcement", wraps=announcesync.raise_announcement) as raised,
                    patch.object(announcesync, "clear_announcement", wraps=announcesync.clear_announcement) as cleared,
                ):
                    code, out, err, _, _ = self.run_rollback(host, client_factory=factory_for(frontend))

                self.assertEqual((code, err), (0, ""), out)
                self.assertTrue(any(argv[3:4] == ("restore",) for argv, _, _ in host.calls))
                self.assertEqual(host.files[str(EXAMPLE)], restored)
                raised.assert_called_once()
                cleared.assert_called_once()
                self.assertEqual(raised.call_args.kwargs["site_path"], EXAMPLE)
                self.assertEqual(cleared.call_args.kwargs["site_path"], EXAMPLE)
                expected = announcements.kept_turn_announcement(after)
                assert expected is None or isinstance(expected, announcements.Announcement)
                self.assertEqual(frontend.banners, [] if expected is None else [{"title": None, **banner_row(expected)}])
                self.assertEqual(host.held_files, {})

    def test_rollback_with_an_invalid_restored_site_releases_without_sync(self) -> None:
        host = rollback_host(restored_site_text="retention: [fictitious invalid YAML", failing_child="apply")
        frontend = self.frontend_for(host)
        with (
            patch.object(announcesync, "release_announcement", wraps=announcesync.release_announcement) as released,
            patch.object(announcesync, "clear_announcement", wraps=announcesync.clear_announcement) as cleared,
        ):
            code, out, err, _, _ = self.run_rollback(host, client_factory=factory_for(frontend))

        self.assertEqual((code, err), (1, ""), out)
        self.assertIn("apply: refuse", out)
        released.assert_called_once()
        cleared.assert_not_called()
        row = out.splitlines()[-1]
        failure = load_site(EXAMPLE, host=cast(sysio.Host, host))
        self.assertTrue(failure.errors)
        self.assertIn(f"clear: ok — lock released, banner list left standing: could not load {EXAMPLE}", row)
        for error in failure.errors:
            self.assertIn(report.one_line(error.problem), row)
        self.assertIn(f"Fix: Correct {EXAMPLE}, then run {report.command('announcements sync')}.", row)
        self.assertEqual(host.held_files, {})
        self.assertIn(("release", backuplock.UNAVAILABLE_LOCK.path), host.lock_log)
        self.assertEqual([argv for argv, _, _ in host.calls if argv == window_query_argv(RENDERED)], [window_query_argv(RENDERED)])
        self.assertEqual(frontend.calls, [("GET", BANNERS_ROUTE), ("POST", BANNERS_ROUTE), ("GET", BANNERS_ROUTE)])
        [banner] = frontend.banners
        self.assertEqual(banner["id"], released.call_args.args[1].id)

    def test_checkout_only_rollback_reads_the_same_site_file_again_for_clear(self) -> None:
        host = rollback_host(applied_release=PREVIOUS, render_release=PREVIOUS)
        original = site_with_kept_turns(host.files[str(EXAMPLE)], "90d")
        host.files[str(EXAMPLE)] = original
        frontend = self.frontend_for(host)
        with (
            patch.object(upgrade.site, "load_site", wraps=load_site) as loaded,
            patch.object(announcesync, "raise_announcement", wraps=announcesync.raise_announcement) as raised,
            patch.object(announcesync, "clear_announcement", wraps=announcesync.clear_announcement) as cleared,
        ):
            code, out, err, _, _ = self.run_rollback(host, client_factory=factory_for(frontend))

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("restore: ok — skipped (the new release never applied)", out)
        self.assertFalse(any(argv[3:4] == ("restore",) for argv, _, _ in host.calls))
        self.assertEqual(host.files[str(EXAMPLE)], original)
        self.assertEqual([call.args for call in loaded.call_args_list], [(EXAMPLE,)] * 4)
        self.assertEqual(raised.call_args.kwargs["site_path"], EXAMPLE)
        self.assertEqual(cleared.call_args.kwargs["site_path"], EXAMPLE)
        notice = announcements.kept_turn_announcement("90d")
        assert isinstance(notice, announcements.Announcement)
        self.assertEqual(frontend.banners, [{"title": None, **banner_row(notice)}])

    def test_exception_after_checkout_clears_the_announcement(self) -> None:
        for rollback in (False, True):
            with self.subTest(rollback=rollback):
                host = rollback_host() if rollback else FakeHost()
                frontend = self.frontend_for(host)
                backend = FakeAudit()
                with (
                    patch.object(upgrade, "_verify_stage", side_effect=KeyboardInterrupt),
                    patch.object(upgrade, "print_stage", wraps=upgrade.print_stage) as printed,
                    self.assertRaises(KeyboardInterrupt),
                ):
                    self.run_upgrade(
                        host, tag=None if rollback else HIGHER, rollback=rollback,
                        client_factory=factory_for(frontend), audit_backend=backend,
                    )

                rows = [call.args[0] for call in printed.call_args_list]
                self.assertEqual([row.name for row in rows][-2:], ["apply", "clear"])
                announced = next(row for row in rows if row.name == "announce")
                identifier = announced.detail.removeprefix("raised ")
                self.assertEqual(rows[-1], report.StageResult("clear", True, f"cleared {identifier}", ""))
                self.assertEqual(host.held_files, {})
                self.assertEqual(frontend.banners, [])
                self.assertEqual([row.detail["phase"] for row in backend.rows], ["intent"])

    def test_early_refusal_neither_raises_nor_clears(self) -> None:
        for rollback, expected_last in ((False, "audit-intent"), (True, "safety")):
            with self.subTest(rollback=rollback):
                host = rollback_host() if rollback else FakeHost()
                with (
                    patch.object(announcesync, "raise_announcement") as raise_notice,
                    patch.object(announcesync, "clear_announcement") as clear_notice,
                ):
                    code, out, err, _, backend = self.run_upgrade(
                        host, tag=None if rollback else HIGHER, rollback=rollback,
                        audit_backend=FakeAudit(fail_first=True),
                        runners=FakeRunners(backup=1 if rollback else 0),
                    )
                self.assertEqual((code, err), (1, ""), out)
                self.assertEqual(rows_of(out)[-1], expected_last)
                raise_notice.assert_not_called()
                clear_notice.assert_not_called()
                expected_log = [
                    ("take", backuplock.BACKUP_LOCK.path), ("take", backuplock.MATTERS_LOCK.path),
                    ("release", backuplock.MATTERS_LOCK.path), ("release", backuplock.BACKUP_LOCK.path),
                ] if rollback else []
                self.assertEqual(host.lock_log, expected_log)
                self.assertEqual(host.held_files, {})
                self.assertEqual(backend.rows, [])


class RollbackTests(CommandRunner):
    """``upgrade --rollback [<tag>]``: the pre-upgrade set restored, the previous release applied."""

    def test_unfinished_reseed_refuses_before_the_marker_safety_or_disruption(self) -> None:
        cases = (
            (HIGHER.removeprefix("v"), derivedstores.OPENSEARCH_RESEED_ASIDE, None),
            (PREVIOUS, derivedstores.OPENSEARCH_RESEED_DISCARD, HIGHER),
        )
        for render_release, path, tag in cases:
            with self.subTest(render_release=render_release, path=path):
                host = rollback_host(render_release=render_release)
                host.reseed_entries.append(path.name)
                with patch.object(announcesync, "raise_announcement") as announce:
                    code, out, err, runners, backend = self.run_rollback(host, tag=tag)

                self.assertEqual((code, err), (1, ""), out)
                self.assertEqual(rows_of(out), ["preconditions"])
                row = out.splitlines()[-1]
                self.assertIn(f"preconditions: refuse — an unfinished OpenSearch reseed left {path}", row)
                self.assertNotIn(MARKER, host.files)
                self.assertFalse(any(written == MARKER for written, _ in host.writes))
                retry = report.command("upgrade --rollback" if tag is None else f"upgrade --rollback {tag}")
                self.assertIn(f"Run {report.command('index reseed --rollback')}, then run {retry} again.", row)
                self.assertEqual(runners.calls, [])
                self.assertEqual(backend.rows, [])
                announce.assert_not_called()
                self.assertFalse(any(command[-1] == "down" for command, _, _ in host.calls))
                self.assertFalse(any("checkout" in command for command in host.git_calls()))
                self.assertFalse(any(command[:3] == (PYTHON, "-m", "gideon") for command, _, _ in host.calls))
                self.assertEqual(host.reseed_lock_reads, [{backuplock.BACKUP_LOCK.path}])
                self.assertEqual(host.reseed_entries, [path.name])
                self.assertEqual(host.held_files, {})

    def test_expired_matters_wait_refuses_before_selection_marker_or_stop_and_releases_backup(self) -> None:
        host = rollback_host()
        path = backuplock.MATTERS_LOCK.path
        holder = backuplock.Record("fixture promotion", os.getpid() + 1, NOW)
        host.held_files[path] = holder.to_json()
        before = host.files.copy()
        pauses: list[float] = []
        code, out, err, runners, audit = self.run_rollback(host, tag=HIGHER, sleep=pauses.append)
        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual(rows_of(out), ["preconditions"])
        self.assertIn(f"matters lock is held by {holder.command}", out)
        self.assertIn(f"Wait for {holder.command} to finish", out)
        self.assertIn(report.command(f"upgrade --rollback {HIGHER}"), out)
        self.assertEqual(sum(pauses), MATTERS_LOCK_WAIT_SECONDS)
        self.assertEqual(host.held_files, {path: holder.to_json()})
        self.assertEqual(host.files, before)
        self.assertFalse(host.writes)
        self.assertFalse(runners.calls)
        self.assertFalse(audit.rows)
        self.assertFalse(any(argv[-1] == "down" or "checkout" in argv for argv, _, _ in host.calls))
        self.assertEqual(host.lock_log[-1], ("release", backuplock.BACKUP_LOCK.path))

    def test_rollback_lock_access_error_refuses_before_disruption_and_releases_backup(self) -> None:
        host = rollback_host()
        take = host.take_lock

        def denied(path: PathLike, record: str) -> str | None:
            if path == backuplock.MATTERS_LOCK.path:
                raise PermissionError("fictitious access failure")
            return take(path, record)

        with patch.object(host, "take_lock", side_effect=denied):
            code, out, err, _, _ = self.run_rollback(host, sleep=self.fail)
        self.assertEqual(code, 1, err)
        self.assertEqual(rows_of(out), ["preconditions"])
        self.assertIn("Repair access to the matters lock", out)
        self.assertIn(report.command("upgrade --rollback"), out)
        self.assertNotIn(MARKER, host.files)
        self.assertFalse(host.held_files)

    def test_restoring_rollback_waits_then_releases_both_locks_after_stop_before_checkout(self) -> None:
        host = rollback_host()
        locking_host = cast(sysio.LockingHost, host)
        path = backuplock.BACKUP_LOCK.path
        matters = backuplock.MATTERS_LOCK.path
        prior = backuplock.Record("fixture check", os.getpid() + 1, NOW).to_json()
        host.held_files[matters] = prior
        runners = FakeRunners()
        mapping = runners.mapping()
        run_backup = mapping["backup"]
        run_command = host.run
        observations: list[str] = []

        def finish(seconds: float) -> None:
            self.assertGreater(seconds, 0)
            self.assertIn(path, host.held_files)
            self.assertNotIn(MARKER, host.files)
            self.assertFalse(host.writes)
            self.assertEqual(host.held_files.pop(matters), prior)
            observations.append("wait")

        def safety(child: argparse.Namespace) -> int:
            holder = host.held_files[path]
            self.assertIn(matters, host.held_files)
            nested = backuplock.take(locking_host, command=report.command_name("backup run"), now=NOW)
            self.assertIs(nested.state, backuplock.State.NESTED)
            code = run_backup(child)
            self.assertEqual(host.held_files[path], holder)
            observations.append("safety")
            return code

        def run(argv: Command, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            command = tuple(argv)
            if command[:2] == ("docker", "compose") and command[-1] == "down":
                self.assertIn(path, host.held_files)
                self.assertIn(matters, host.held_files)
                result = run_command(argv, **kwargs)
                self.assertEqual(result.returncode, 0)
                self.assertIn(path, host.held_files)
                self.assertIn(matters, host.held_files)
                observations.append("stop")
                return result
            if command == git_as_owner("checkout", "--detach", LOWER_PRE):
                self.assertNotIn(matters, host.held_files)
                observations.append("checkout")
            if command[:4] == (PYTHON, "-m", "gideon", "restore"):
                self.assertNotIn(path, host.held_files)
                self.assertNotIn(matters, host.held_files)
                outcome = backuplock.take(locking_host, command=report.command_name("restore"), now=NOW)
                self.assertIs(outcome.state, backuplock.State.HELD)
                backuplock.release(locking_host)
                observations.append("restore")
            return run_command(argv, **kwargs)

        mapping["backup"] = safety
        with patch.object(runners, "mapping", return_value=mapping), patch.object(host, "run", side_effect=run):
            code, out, err, _, _ = self.run_rollback(host, runners=runners, sleep=finish)

        self.assertEqual(code, 0, out + err)
        self.assertEqual(host.reseed_lock_reads, [{path, matters}])
        self.assertEqual(observations, ["wait", "safety", "stop", "checkout", "restore"])
        self.assertEqual(host.held_files, {})

    def test_checkout_only_holds_backup_lock_until_apply_returns(self) -> None:
        for failing_child in (None, "apply"):
            with self.subTest(failing_child=failing_child):
                self.assert_checkout_only_backup_lock(failing_child)

    def assert_checkout_only_backup_lock(self, failing_child: str | None) -> None:
        path = backuplock.BACKUP_LOCK.path
        host = rollback_host(render_release=PREVIOUS, failing_child=failing_child)
        locking_host = cast(sysio.LockingHost, host)
        run_command = host.run
        competing_pid = os.getpid() + 1
        observations: list[str] = []

        def run(argv: Command, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            command = tuple(argv)
            if command == git_as_owner("checkout", "--detach", LOWER_PRE):
                self.assertNotIn(backuplock.MATTERS_LOCK.path, host.held_files)
                with patch.object(backuplock.os, "getpid", return_value=competing_pid):
                    outcome = backuplock.take(locking_host, command=report.command_name("backup run"), now=NOW)
                self.assertIs(outcome.state, backuplock.State.REFUSED)
                self.assertEqual(
                    outcome.holder, backuplock.Record(report.command_name("upgrade --rollback"), os.getpid(), NOW),
                )
                observations.append("checkout")
            if command == (PYTHON, "-m", "gideon", "apply"):
                self.assertIn(path, host.held_files)
                self.assertNotIn(backuplock.MATTERS_LOCK.path, host.held_files)
                observations.append("apply")
            return run_command(argv, **kwargs)

        def print_row(row: report.StageResult) -> None:
            if row.name == "apply":
                self.assertNotIn(path, host.held_files)
                observations.append("apply returned")
            report.print_stage(row)

        with patch.object(host, "run", side_effect=run), patch.object(upgrade, "print_stage", side_effect=print_row):
            code, out, err, _, _ = self.run_rollback(host)

        self.assertEqual(code, int(failing_child is not None), out + err)
        self.assertIn("stop: ok — skipped", out)
        self.assertEqual([action for action, key in host.lock_log if key == backuplock.MATTERS_LOCK.path], ["take", "release"])
        self.assertEqual(host.reseed_lock_reads, [{path}])
        self.assertEqual(observations, ["checkout", "apply", "apply returned"])
        self.assertEqual(host.held_files, {})

    def test_rollback_releases_backup_lock_when_stop_or_checkout_refuses(self) -> None:
        for stage in ("stop", "checkout"):
            with self.subTest(stage=stage):
                self.assert_failed_rollback_releases_backup_lock(stage)

    def assert_failed_rollback_releases_backup_lock(self, stage: str) -> None:
        host = rollback_host() if stage == "stop" else rollback_host(render_release=PREVIOUS)
        run_command = host.run

        def run(argv: Command, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            command = tuple(argv)
            if command[-1] == "down" or command == git_as_owner("checkout", "--detach", LOWER_PRE):
                self.assertIn(backuplock.BACKUP_LOCK.path, host.held_files)
                self.assertEqual(backuplock.MATTERS_LOCK.path in host.held_files, stage == "stop")
                return completed(command, returncode=7, stderr=f"example {stage} failure")
            return run_command(argv, **kwargs)

        with patch.object(host, "run", side_effect=run):
            code, out, err, _, _ = self.run_rollback(host)

        self.assertEqual(code, 1, out + err)
        self.assertIn(f"{stage}: refuse", out)
        self.assertEqual(host.held_files, {})

    def test_rollback_interrupt_during_stop_releases_matters_and_backup_without_checkout(self) -> None:
        host = rollback_host()
        command = host.run

        def interrupt(argv: Command, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if argv[-1] == "down":
                self.assertIn(backuplock.MATTERS_LOCK.path, host.held_files)
                self.assertIn(backuplock.BACKUP_LOCK.path, host.held_files)
                raise KeyboardInterrupt
            return command(argv, **kwargs)

        with patch.object(host, "run", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.run_rollback(host)
        self.assertFalse(host.held_files)
        self.assertFalse(any("checkout" in call for call in host.git_calls()))

    def test_resumed_rollback_reads_unfinished_reseed_again(self) -> None:
        host = rollback_host(failing_child="apply")
        path = backuplock.BACKUP_LOCK.path
        code, out, err, _, _ = self.run_rollback(host)
        self.assertEqual(code, 1, out + err)
        self.assertIn("apply: refuse", out)
        self.assertTrue(json.loads(host.files[MARKER])["restored"])
        self.assertEqual(host.reseed_lock_reads, [{path}])
        self.assertEqual(host.held_files, {})
        host.failing_child = None
        host.calls.clear()
        host.reseed_entries.append(derivedstores.OPENSEARCH_RESEED_DISCARD.name)

        with patch.object(gideon, "__version__", PREVIOUS):
            code, out, err, runners, _ = self.run_rollback(host)

        self.assertEqual(code, 1, out + err)
        self.assertEqual(rows_of(out), ["preconditions"])
        self.assertIn("preconditions: refuse — an unfinished OpenSearch reseed", out)
        self.assertTrue(json.loads(host.files[MARKER])["restored"])
        self.assertEqual(host.reseed_lock_reads, [{path}, {path}])
        self.assertEqual(runners.calls, [])
        self.assertFalse(any(command[:3] == (PYTHON, "-m", "gideon") for command, _, _ in host.calls))
        self.assertEqual(host.held_files, {})

    def test_forward_upgrade_has_no_reseed_guard_of_its_own(self) -> None:
        host = FakeHost()
        host.reseed_entries.append(derivedstores.OPENSEARCH_RESEED_ASIDE.name)

        code, out, err, _, _ = self.run_upgrade(host)

        self.assertEqual(code, 0, out + err)
        self.assertEqual(host.reseed_lock_reads, [])
        self.assertNotIn(("take", backuplock.BACKUP_LOCK.path), host.lock_log)

    def test_disruption_acknowledgment_does_not_change_rollback_children_or_rows(self) -> None:
        plain_host = rollback_host()
        acknowledged_host = rollback_host()

        plain_code, plain_out, plain_err, _, _ = self.run_rollback(plain_host)
        acknowledged_code, acknowledged_out, acknowledged_err, _, _ = self.run_rollback(
            acknowledged_host, disruption=True
        )

        self.assertEqual(plain_code, 0, plain_out + plain_err)
        self.assertEqual(acknowledged_code, 0, acknowledged_out + acknowledged_err)
        self.assertEqual(rows_of(plain_out), ROLLBACK_ROWS)
        self.assertEqual(rows_of(acknowledged_out), ROLLBACK_ROWS)
        self.assertEqual(
            [call[0][3:] for call in plain_host.calls if call[0][:3] == (PYTHON, "-m", "gideon")],
            [call[0][3:] for call in acknowledged_host.calls if call[0][:3] == (PYTHON, "-m", "gideon")],
        )

    def test_rollback_restores_the_newest_pre_upgrade_set(self) -> None:
        plain = f"pre-{HIGHER}"
        suffixed = f"{plain}-{backupset.nightly_label(NOW - timedelta(hours=1))}"
        host = rollback_host(
            sets={
                plain: manifest_json(plain, release=PREVIOUS, finished=NOW - timedelta(hours=3)),
                suffixed: manifest_json(suffixed, release=PREVIOUS, finished=NOW - timedelta(hours=1)),
                # Newer, but never rollback material: an operator's label and a safety set.
                "pre-other": manifest_json("pre-other", release=PREVIOUS, finished=NOW - timedelta(minutes=30)),
                f"pre-rollback-{backupset.nightly_label(NOW)}": manifest_json(
                    f"pre-rollback-{backupset.nightly_label(NOW)}", release=PREVIOUS, finished=NOW - timedelta(minutes=10)
                ),
            }
        )
        code, out, err, runners, backend = self.run_rollback(host)

        self.assertEqual(code, 0, out + err)
        self.assertEqual(rows_of(out), ROLLBACK_ROWS)
        self.assertIn(f"select: ok — selected {suffixed}; release={PREVIOUS}; commit={FROM_COMMIT}; archive_through=", out)
        self.assertIn(f"plan: ok — restore needed; rendered manifest names {HIGHER.removeprefix('v')}, not {PREVIOUS}", out)
        safety_label = f"pre-rollback-{backupset.nightly_label(NOW)}"
        self.assertIn(f"safety: ok — whole stack running; safety set {safety_label} taken", out)
        self.assertEqual([name for name, _ in runners.calls], ["backup"])
        self.assertTrue(runners.calls[0][1].full)
        self.assertEqual(runners.calls[0][1].label, safety_label)
        self.assertIn("stop: ok — stack stopped", out)
        self.assertIn(f"checkout: ok — checked out {LOWER_PRE} for {FROM_COMMIT} as {OWNER}", out)
        self.assertIn("wrappers: ok — skipped (not the build box)", out)

        git = host.git_calls()
        self.assertIn(git_as_owner("cat-file", "-e", f"{FROM_COMMIT}^{{commit}}"), git)
        self.assertIn(git_as_owner("tag", "--points-at", FROM_COMMIT), git)
        self.assertEqual(git[-1], git_as_owner("checkout", "--detach", LOWER_PRE))
        commands = [call[0] for call in host.calls]
        down = next(index for index, command in enumerate(commands) if command[:2] == ("docker", "compose") and command[-1] == "down")
        children = [(call[0][3:], call[1], call[2]) for call in host.calls if call[0][:3] == (PYTHON, "-m", "gideon")]
        self.assertEqual(
            children,
            [
                (("render",), CHECKOUT, True),
                (("restore", "--from", "staging", "--set", suffixed), CHECKOUT, True),
                (("apply",), CHECKOUT, True),
                (("--version",), CHECKOUT, False),
                (("worker", "verify"), CHECKOUT, True),
                (("engine", "verify"), CHECKOUT, True),
            ],
        )
        restore_index = next(index for index, command in enumerate(commands) if command[3:4] == ("restore",))
        self.assertLess(down, restore_index)

        marker_writes = [json.loads(text) for path, text in host.writes if path == MARKER]
        self.assertEqual([m["restored"] for m in marker_writes], [False, True])
        self.assertEqual({m["set_label"] for m in marker_writes}, {suffixed})
        self.assertLess(
            next(index for index, call in enumerate(host.calls) if call[0][-1] == "down"),
            len(host.calls),
        )
        self.assertNotIn(MARKER, host.files)
        self.assertEqual(host.unlinked, [MARKER])
        # Removed only once the applied row is written: the row's write precedes the unlink.
        self.assertEqual(backend.writes, 2)

        self.assertEqual([row.kind for row in backend.rows], ["rollback", "rollback"])
        intent, applied = backend.rows
        self.assertEqual(intent.detail["phase"], "intent")
        self.assertEqual(intent.detail["set_label"], suffixed)
        self.assertEqual(intent.detail["from_version"], str(CURRENT))
        self.assertEqual(intent.detail["to_release"], PREVIOUS)
        self.assertEqual(intent.detail["commit"], FROM_COMMIT)
        self.assertTrue(intent.detail["restore_needed"])
        self.assertEqual(applied.detail["phase"], "applied")
        self.assertTrue(applied.detail["intent_recorded"])
        self.assertEqual(applied.detail["wrappers"], "skipped")
        self.assertEqual(applied.run_id, intent.run_id)
        durations = applied.detail["durations"]
        assert isinstance(durations, Mapping)
        self.assertNotIn("announce", durations)
        self.assertNotIn("clear", durations)

    def test_identity_stage_removes_identity_for_one_recipient_set(self) -> None:
        host = rollback_host(identity_present=True)
        code, out, err, _runners, _backend = self.run_rollback(host)

        self.assertEqual(code, 0, out + err)
        self.assertNotIn(os.fspath(AGE_IDENTITY_PATH), host.files)
        self.assertIn(
            "identity: ok — box identity removed: the set's tree seals to one recipient",
            out,
        )

    def test_identity_stage_keeps_identity_for_two_recipient_set(self) -> None:
        label = f"pre-{HIGHER}"
        host = rollback_host(
            identity_present=True,
            sets={
                label: manifest_json(
                    label,
                    release=PREVIOUS,
                    recipients=("age1" + "a" * 58, "age1" + "c" * 58),
                )
            },
        )
        code, out, err, _runners, _backend = self.run_rollback(host)

        self.assertEqual(code, 0, out + err)
        self.assertIn(os.fspath(AGE_IDENTITY_PATH), host.files)
        self.assertIn(
            "identity: ok — box identity kept: the set's tree seals to 2 recipients",
            out,
        )

    def test_identity_stage_accepts_an_absent_identity(self) -> None:
        host = rollback_host()
        code, out, err, _runners, _backend = self.run_rollback(host)

        self.assertEqual(code, 0, out + err)
        self.assertIn(
            "identity: ok — box identity already absent: the set's tree seals to one recipient",
            out,
        )

    def test_checkout_only_rollback_still_runs_identity_stage(self) -> None:
        host = rollback_host(
            applied_release=PREVIOUS,
            render_release=PREVIOUS,
            identity_present=True,
        )
        code, out, err, _runners, _backend = self.run_rollback(host)

        self.assertEqual(code, 0, out + err)
        self.assertNotIn(os.fspath(AGE_IDENTITY_PATH), host.files)
        self.assertIn("identity: ok — box identity removed", out)
        self.assertIn("plan: ok — checkout-only", out)

    def test_failed_identity_unlink_stops_before_checkout(self) -> None:
        host = rollback_host(identity_present=True, identity_unlink_error=True)
        code, out, err, _runners, _backend = self.run_rollback(host)

        self.assertEqual(code, 1)
        self.assertIn("identity: refuse — box identity could not be removed", out)
        self.assertIn("Correct the refusal, then re-run sudo python3 -m gideon upgrade --rollback", out)
        self.assertNotIn(
            git_as_owner("checkout", "--detach", LOWER_PRE), host.git_calls()
        )

    def test_rollback_selects_by_tag_and_refuses_without_a_set(self) -> None:
        plain = f"pre-{HIGHER}"
        other = f"pre-{NEXT_MAJOR}"
        host = rollback_host(
            sets={
                plain: manifest_json(plain, release=PREVIOUS, finished=NOW - timedelta(hours=3)),
                other: manifest_json(other, release=PREVIOUS, finished=NOW - timedelta(hours=1)),
            }
        )
        code, out, _, _, _ = self.run_rollback(host, tag=HIGHER)
        self.assertEqual(code, 0, out)
        self.assertIn(f"select: ok — selected {plain};", out)

        code, out, _, _, backend = self.run_rollback(rollback_host(sets={other: manifest_json(other, release=PREVIOUS)}), tag=HIGHER)
        self.assertEqual(code, 1)
        self.assertIn(f"select: refuse — no complete pre-upgrade set is available for {HIGHER} Fix: Go back by hand: sudo python3 -m gideon restore --from staging --set <label>", out)
        self.assertEqual(backend.rows, [])

        code, out, _, runners, _ = self.run_rollback(rollback_host(sets={"pre-other": manifest_json("pre-other", release=PREVIOUS)}))
        self.assertEqual(code, 1)
        self.assertIn("select: refuse — no complete pre-upgrade set is available Fix: Go back by hand", out)
        self.assertEqual(runners.calls, [])

    def test_rollback_refuses_when_nothing_would_change_or_the_commit_is_gone(self) -> None:
        same = rollback_host(
            sets={f"pre-{HIGHER}": manifest_json(f"pre-{HIGHER}", release=str(CURRENT))},
            applied_release=str(CURRENT),
        )
        code, out, _, _, _ = self.run_rollback(same)
        self.assertEqual(code, 1)
        self.assertIn(f"select: refuse — the running tree and the applied record are both at {CURRENT}; there is nothing to roll back to Fix: Run sudo python3 -m gideon restore --from staging --set pre-{HIGHER} for the data alone.", out)

        gone = rollback_host(commit_present=False)
        code, out, _, _, _ = self.run_rollback(gone)
        self.assertEqual(code, 1)
        self.assertIn(f"select: refuse — set pre-{HIGHER} names commit {FROM_COMMIT}, which is not in the checkout Fix: Run git fetch --tags --force origin in the checkout as its owner, then re-run sudo python3 -m gideon upgrade --rollback.", out)
        self.assertFalse(any(command[-1] == "down" for command, _, _ in gone.calls))

    def test_a_rollback_stopped_after_its_checkout_resumes_from_the_previous_tree(self) -> None:
        # The previous tree runs this re-run: its version equals the set's release,
        # while the applied record still names the release being left.
        host = rollback_host(head=FROM_COMMIT, applied_release=HIGHER.removeprefix("v"), render_release=PREVIOUS)
        with patch.object(gideon, "__version__", PREVIOUS):
            code, out, _, _, _ = self.run_rollback(host)
        self.assertEqual(code, 0, out)
        self.assertIn(f"; resuming after a checkout to {PREVIOUS} (the applied record names {HIGHER.removeprefix('v')})", out)
        self.assertIn(f"checkout: ok — checkout already at {FROM_COMMIT}", out)

        finished = rollback_host(head=FROM_COMMIT, applied_release=PREVIOUS, render_release=PREVIOUS)
        with patch.object(gideon, "__version__", PREVIOUS):
            code, out, _, _, _ = self.run_rollback(finished)
        self.assertEqual(code, 1)
        self.assertIn(f"select: refuse — the running tree and the applied record are both at {PREVIOUS}; there is nothing to roll back to Fix: Run sudo python3 -m gideon restore --from staging --set pre-{HIGHER} for the data alone.", out)

    def test_a_recorded_rollback_resumes_where_it_stopped(self) -> None:
        label = f"pre-{HIGHER}"
        with self.subTest(case="restore failed past its files stage"):
            # The files stage restored the rendered manifest and the applied record,
            # so both name the set's release; only the record says the restore is pending.
            host = rollback_host(
                head=FROM_COMMIT, render_release=PREVIOUS, applied_release=PREVIOUS, ps_rows=[],
            )
            host.files[MARKER] = marker_json(label)
            with patch.object(gideon, "__version__", PREVIOUS):
                code, out, _, runners, _ = self.run_rollback(host)
            self.assertEqual(code, 0, out)
            self.assertIn(f"plan: ok — resuming the rollback of {label} begun {NOW.isoformat()}; the restore is still pending", out)
            self.assertIn("safety: ok — partial or stopped stack", out)
            self.assertIn("units: ok — no stale unit is linked\n", out)
            self.assertEqual(runners.calls, [])
            children = [call[0][3:] for call in host.calls if call[0][:3] == (PYTHON, "-m", "gideon")]
            self.assertEqual(children[:2], [("render",), ("restore", "--from", "staging", "--set", label)])
            self.assertNotIn(MARKER, host.files)
        with self.subTest(case="apply or verify failed after the restore"):
            host = rollback_host(head=FROM_COMMIT, render_release=PREVIOUS, applied_release=PREVIOUS)
            host.files[MARKER] = marker_json(label, restored=True)
            with patch.object(gideon, "__version__", PREVIOUS):
                code, out, _, _, _ = self.run_rollback(host)
            self.assertEqual(code, 0, out)
            self.assertIn("; the restore is done", out)
            self.assertIn("restore: ok — skipped (already restored by the earlier run)", out)
            self.assertIn("units: ok — no stale unit is linked\n", out)
            children = [call[0][3:] for call in host.calls if call[0][:3] == (PYTHON, "-m", "gideon")]
            self.assertEqual(children, [("apply",), ("--version",), ("worker", "verify"), ("engine", "verify")])
            self.assertFalse(any(command[-1] == "down" for command, _, _ in host.calls))
        with self.subTest(case="a record for another set"):
            host = rollback_host()
            host.files[MARKER] = marker_json(f"pre-{NEXT_MAJOR}")
            code, out, _, _, backend = self.run_rollback(host)
            self.assertEqual(code, 1)
            self.assertIn(f"plan: refuse — a rollback of pre-{NEXT_MAJOR} begun {NOW.isoformat()} is in progress Fix: Re-run sudo python3 -m gideon upgrade --rollback {NEXT_MAJOR} to finish it, or Check {MARKER};", out)
            self.assertEqual(backend.rows, [])
            self.assertFalse(any(command[-1] == "down" for command, _, _ in host.calls))
        for case, text, reason in (
            ("not json", "{not json", "is malformed:"),
            ("a string for a flag", marker_json(label).replace("false", '"false"'), "must be true or false"),
            ("restored without a restore", marker_json(label, restore_needed=False, restored=True), "restored without a restore needed"),
            ("an operator label", marker_json("pre-other"), "not a pre-upgrade set label"),
            ("an extra field", marker_json(label).replace("{", '{"extra": 1, ', 1), "exactly the four rollback fields"),
            ("a bad instant", marker_json(label).replace(NOW.isoformat(), "yesterday"), "not an ISO 8601 instant"),
        ):
            with self.subTest(case=case):
                host = rollback_host()
                host.files[MARKER] = text
                code, out, _, _, _ = self.run_rollback(host)
                self.assertEqual(code, 1, out)
                self.assertIn(f"select: refuse — {MARKER} is malformed", out)
                self.assertIn(reason, out)
                self.assertIn(f"Fix: Check {MARKER}; remove it when the rollback it names is over, then re-run sudo python3 -m gideon upgrade --rollback.", out)
                self.assertFalse(any(command[-1] == "down" for command, _, _ in host.calls))
        with self.subTest(case="the applied row failed after verify"):
            # The record must survive a failed row, or the re-run would find nothing to do.
            host = rollback_host()
            code, out, _, _, backend = self.run_rollback(host, audit_backend=FakeAudit(write_problem="audit writer failed: exit 1"))
            self.assertEqual(code, 1)
            self.assertIn("audit-applied: refuse — rollback applied: audit writer failed: exit 1", out)
            self.assertIn(MARKER, host.files)
            self.assertEqual(host.unlinked, [])
            again = rollback_host(head=FROM_COMMIT, render_release=PREVIOUS, applied_release=PREVIOUS)
            again.files[MARKER] = host.files[MARKER]
            with patch.object(gideon, "__version__", PREVIOUS):
                code, out, _, _, backend = self.run_rollback(again)
            self.assertEqual(code, 0, out)
            self.assertIn("restore: ok — skipped (already restored by the earlier run)", out)
            self.assertEqual([row.detail["phase"] for row in backend.rows], ["intent", "applied"])
            self.assertNotIn(MARKER, again.files)

    def test_a_declared_service_without_a_container_is_not_a_whole_stack(self) -> None:
        host = rollback_host(declared=("postgres", "caddy", "open-webui"), stack_after_apply=[
            {"Service": "postgres", "State": "running", "Health": "healthy"},
            {"Service": "caddy", "State": "running", "Health": ""},
            {"Service": "open-webui", "State": "running", "Health": "healthy"},
        ])
        code, out, _, runners, _ = self.run_rollback(host)
        self.assertEqual(code, 0, out)
        self.assertIn("safety: ok — partial or stopped stack", out)
        self.assertEqual(runners.calls, [])

    def test_plan_stage_restores_unless_the_render_manifest_names_the_set_release(self) -> None:
        with self.subTest(case="checkout-only"):
            host = rollback_host(render_release=PREVIOUS)
            code, out, _, runners, backend = self.run_rollback(host)
            self.assertEqual(code, 0, out)
            self.assertIn(f"plan: ok — checkout-only; rendered manifest names {PREVIOUS}, so the new release never completed a render", out)
            self.assertIn("safety: ok — skipped (the new release never applied)", out)
            self.assertIn("stop: ok — skipped (the new release never applied)", out)
            self.assertIn("restore: ok — skipped (the new release never applied)", out)
            self.assertIn("units: ok — skipped (the new release never applied)\n", out)
            self.assertEqual(runners.calls, [])
            self.assertFalse(any(command[-1] == "down" for command, _, _ in host.calls))
            children = [call[0][3:] for call in host.calls if call[0][:3] == (PYTHON, "-m", "gideon")]
            self.assertEqual(children, [("apply",), ("--version",), ("worker", "verify"), ("engine", "verify")])
            self.assertFalse(backend.rows[0].detail["restore_needed"])
        for case, render_release, reason in (
            ("missing", None, "rendered manifest is missing"),
            ("unparsable", UNPARSABLE, "rendered manifest is unparsable"),
            ("newer", HIGHER.removeprefix("v"), f"rendered manifest names {HIGHER.removeprefix('v')}, not {PREVIOUS}"),
        ):
            with self.subTest(case=case):
                host = rollback_host(render_release=render_release)
                code, out, _, _, _ = self.run_rollback(host)
                self.assertEqual(code, 0, out)
                self.assertIn(f"plan: ok — restore needed; {reason}", out)
                self.assertTrue(any(command[-1] == "down" for command, _, _ in host.calls))

    def test_safety_set_only_for_a_whole_stack_taken_by_the_current_tree(self) -> None:
        for case, rows in (
            ("partial", [{"Service": "postgres", "State": "running", "Health": "healthy"}, {"Service": "caddy", "State": "exited", "Health": ""}]),
            ("stopped", []),
        ):
            with self.subTest(case=case):
                host = rollback_host(ps_rows=rows)
                code, out, _, runners, _ = self.run_rollback(host)
                self.assertEqual(code, 0, out)
                self.assertIn("safety: ok — partial or stopped stack; anything written since the upgrade began is not preserved", out)
                self.assertEqual(runners.calls, [])
                self.assertTrue(any(command[-1] == "down" for command, _, _ in host.calls))
        with self.subTest(case="safety set refused"):
            host = rollback_host()
            code, out, _, _, backend = self.run_rollback(host, runners=FakeRunners(backup=2))
            self.assertEqual(code, 1)
            self.assertIn("safety: refuse — backup run refused (exit 2) Fix: Correct backup run's refusal above, or stop the stack with docker compose -f /etc/gideon/rendered/compose.yaml down to roll back without a safety set, then re-run sudo python3 -m gideon upgrade --rollback.", out)
            self.assertFalse(any(command[-1] == "down" for command, _, _ in host.calls))
            self.assertEqual(backend.rows, [])

    def test_a_deferred_intent_row_is_said_and_carried(self) -> None:
        host = rollback_host()
        code, out, _, _, backend = self.run_rollback(host, audit_backend=FakeAudit(fail_first=True))
        self.assertEqual(code, 0, out)
        self.assertIn("audit-intent: ok — rollback intent deferred: rollback intent recorded: audit writer failed: exit 1", out)
        self.assertEqual(rows_of(out), ROLLBACK_ROWS)
        self.assertEqual([row.detail["phase"] for row in backend.rows], ["applied"])
        self.assertFalse(backend.rows[0].detail["intent_recorded"])

    def test_a_failed_child_records_the_failure_and_names_the_re_run(self) -> None:
        label = f"pre-{HIGHER}"
        for case, failing, row in (
            ("restore", f"restore --from staging --set {label}", "restore"),
            ("apply", "apply", "apply"),
            ("engine verify", "engine verify", "engine-verify"),
        ):
            with self.subTest(case=case):
                host = rollback_host(failing_child=failing)
                code, out, _, _, backend = self.run_rollback(host)
                self.assertEqual(code, 1)
                self.assertIn(f"{row}: refuse — {failing} failed (exit 1); its rows above carry the fix", out)
                expected_fix = (
                    "Do not go live on this engine. Follow the fix on engine verify's failed row above"
                    if row == "engine-verify"
                    else "Correct the refusal, then re-run sudo python3 -m gideon upgrade --rollback."
                )
                self.assertIn(expected_fix, out)
                self.assertEqual([r.detail["phase"] for r in backend.rows], ["intent", "failed"])
                self.assertEqual(backend.rows[-1].detail["failed_phase"], row)
                self.assertTrue(backend.rows[-1].detail["intent_recorded"])
                self.assertEqual(backend.rows[-1].detail["wrappers"], "skipped")
                self.assertEqual(rows_of(out)[-2:], ["audit-applied", "clear"])
                self.assertEqual(host.lock_log[-3:], [
                    ("release", backuplock.UNAVAILABLE_LOCK.path),
                    ("take", backuplock.ANNOUNCEMENTS_SYNC_LOCK.path),
                    ("release", backuplock.ANNOUNCEMENTS_SYNC_LOCK.path),
                ])
                self.assertEqual(host.held_files, {})

    def test_rollback_engine_verify_points_to_the_restored_trees_fix_in_both_forms(self) -> None:
        # The restored tree may predate the logs command, so the parent names no log read of its own.
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                host = rollback_host(failing_child="engine verify")
                code, out, err, _, backend = self.run_rollback(host)
                self.assertEqual((code, err), (1, ""))
                row = next(line for line in out.splitlines() if line.startswith("engine-verify: refuse"))
                detail, _, fix = row.partition(" Fix: ")
                self.assertEqual(detail, "engine-verify: refuse — engine verify failed (exit 1); its rows above carry the fix")
                self.assertEqual(
                    fix,
                    "Do not go live on this engine. Follow the fix on engine verify's failed row above, "
                    f"correct the engine or driver, then run {report.command('engine verify')} by hand.",
                )
                self.assertNotIn(" logs ", fix)
                self.assertEqual(backend.rows[-1].detail["failed_phase"], "engine-verify")

    def test_checkout_uses_the_commit_without_a_tag_and_skips_when_already_there(self) -> None:
        untagged = rollback_host(points_at=("not-a-release", ""))
        code, out, _, _, _ = self.run_rollback(untagged)
        self.assertEqual(code, 0, out)
        self.assertEqual(untagged.git_calls()[-1], git_as_owner("checkout", "--detach", FROM_COMMIT))

        there = rollback_host(head=FROM_COMMIT, render_release=PREVIOUS)
        code, out, _, _, _ = self.run_rollback(there)
        self.assertEqual(code, 0, out)
        self.assertIn(f"checkout: ok — checkout already at {FROM_COMMIT}", out)
        self.assertNotIn(("checkout", "--detach"), [call[-3:-1] for call in there.git_calls()])

    def test_rollback_pre_run_refusals(self) -> None:
        code, _, err, _, _ = self.run_rollback(FakeHost(euid=1000))
        self.assertEqual(code, 1)
        self.assertEqual(
            err,
            "gideon upgrade: root is required. "
            "Fix: Run python3 -m gideon upgrade --rollback as root, for example with sudo.\n",
        )
        code, _, err, _, _ = self.run_rollback(FakeHost(), tag="1.2.3")
        self.assertEqual(code, 1)
        self.assertIn("gideon upgrade: target tag is invalid: 1.2.3. Fix: Use a tag matching v<major>.<minor>.<patch>", err)


LATER_TIMER = "example-later.timer"
LATER_SERVICE = "example-later.service"
KEPT_TIMER = "example-kept.timer"
KEPT_SERVICE = "example-kept.service"
WANTS_LINK = f"timers.target.wants/{LATER_TIMER}"
TIMER_LINKS = f"{SYSTEMD_DIR}/{LATER_TIMER}, {SYSTEMD_DIR}/{WANTS_LINK}"
SERVICE_LINK = f"{SYSTEMD_DIR}/{LATER_SERVICE}"
PAIR_FIX = (
    f"Still linked: {LATER_TIMER} ({TIMER_LINKS}); {LATER_SERVICE} ({SERVICE_LINK}). "
    f"Run sudo systemctl disable --now {LATER_TIMER}, sudo systemctl disable --now {LATER_SERVICE}."
)
TIMER_FIX = f"Still linked: {LATER_TIMER} ({TIMER_LINKS}). Run sudo systemctl disable --now {LATER_TIMER}."
SERVICE_FIX = f"Still linked: {LATER_SERVICE} ({SERVICE_LINK}). Run sudo systemctl disable --now {LATER_SERVICE}."
LISTING_FIX = (
    f"List the leftover unit links with sudo find {SYSTEMD_DIR} -xtype l "
    f"'(' -name '*.timer' -o -name '*.service' ')' "
    f"-lname '{RENDERED}/systemd/*' '!' -lname '{RENDERED}/systemd/*/*' -printf '%p -> %l\\n', "
    "then run sudo systemctl disable --now <unit> for each unit listed."
)


def rendered_unit_links(*paths: str) -> dict[str, str]:
    return {path: f"{RENDERED}/systemd/{Path(path).name}" for path in paths}


def disable(unit: str) -> tuple[str, ...]:
    return ("systemctl", "disable", "--now", unit)


def reset_failed(unit: str) -> tuple[str, ...]:
    return ("systemctl", "reset-failed", unit)


def active_state(unit: str) -> tuple[str, ...]:
    return ("systemctl", "show", "--property=ActiveState", "--value", unit)


def load_state(unit: str) -> tuple[str, ...]:
    return ("systemctl", "show", "--property=LoadState", "--value", unit)


def systemd_calls(host: FakeHost) -> list[tuple[str, ...]]:
    return [command for command, _, _ in host.calls if command[0] in {"find", "systemctl"}]


class RollbackRenderTests(CommandRunner):
    def test_render_runs_in_the_checkout_before_restore_and_skips_without_a_pending_restore(self) -> None:
        label = f"pre-{HIGHER}"
        for path, skip in (
            ("restoring", None),
            ("checkout-only", "the new release never applied"),
            ("resumed", "already restored by the earlier run"),
        ):
            with self.subTest(path=path):
                host = rollback_host(**({} if skip is None else {"render_release": PREVIOUS}))
                if path == "resumed":
                    host.files[MARKER] = marker_json(label, restored=True)
                code, out, err, _, _ = self.run_rollback(host)
                self.assertEqual((code, err), (0, ""), out)
                self.assertEqual(rows_of(out), ROLLBACK_ROWS)
                self.assertEqual(tuple(rows_of(out)), upgrade.ROLLBACK_STAGES)
                children = [(argv[3:], cwd) for argv, cwd, _ in host.calls if argv[:3] == (PYTHON, "-m", "gideon")]
                if skip is None:
                    self.assertIn("render: ok — render completed\n", out)
                    self.assertEqual(children[:2], [
                        (("render",), CHECKOUT),
                        (("restore", "--from", "staging", "--set", label), CHECKOUT),
                    ])
                else:
                    self.assertIn(f"render: ok — skipped ({skip})\n", out)
                    self.assertIn(f"restore: ok — skipped ({skip})\n", out)
                    self.assertEqual(children, [
                        (("apply",), CHECKOUT), (("--version",), CHECKOUT),
                        (("worker", "verify"), CHECKOUT), (("engine", "verify"), CHECKOUT),
                    ])

    def test_render_failure_stops_before_restore_with_two_command_fix(self) -> None:
        for installed in (False, True):
            for tag in (None, HIGHER):
                with self.subTest(installed=installed, tag=tag), command_form(installed):
                    host = rollback_host(failing_child="render")
                    code, out, err, _, backend = self.run_rollback(host, tag=tag)
                    self.assertEqual((code, err), (1, ""), out)
                    retry = report.command("upgrade --rollback" if tag is None else f"upgrade --rollback {tag}")
                    row = next(line for line in out.splitlines() if line.startswith("render:"))
                    self.assertEqual(row,
                        "render: refuse — render failed (exit 1); its rows above carry the fix "
                        f"Fix: Correct the refusal, then run sudo python3 -m gideon render from the checkout at {CHECKOUT}. "
                        f"Then re-run {retry}.",
                    )
                    self.assertEqual(rows_of(out), ROLLBACK_ROWS[:ROLLBACK_ROWS.index("render") + 1] + ["audit-applied", "clear"])
                    self.assertEqual(
                        [(argv[3:], cwd) for argv, cwd, _ in host.calls if argv[:3] == (PYTHON, "-m", "gideon")],
                        [(("render",), CHECKOUT)],
                    )
                    self.assertEqual(backend.rows[-1].detail["failed_phase"], "render")
                    self.assertEqual(host.files[MARKER], marker_json(f"pre-{HIGHER}"))

    def test_after_a_failed_render_and_by_hand_render_the_pending_restore_runs(self) -> None:
        host = rollback_host(failing_child="render")
        code, out, _, _, _ = self.run_rollback(host)
        self.assertEqual(code, 1, out)
        self.assertIn("render: refuse", out)

        resumed = rollback_host(head=FROM_COMMIT, render_release=PREVIOUS, applied_release=PREVIOUS, ps_rows=[])
        resumed.files[MARKER] = host.files[MARKER]
        with patch.object(gideon, "__version__", PREVIOUS):
            code, out, err, _, _ = self.run_rollback(resumed)
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("the restore is still pending", out)
        children = [argv[3:] for argv, _, _ in resumed.calls if argv[:3] == (PYTHON, "-m", "gideon")]
        self.assertEqual(children[:2], [("render",), ("restore", "--from", "staging", "--set", f"pre-{HIGHER}")])
        self.assertNotIn(MARKER, resumed.files)


class RollbackWrappersTests(CommandRunner):
    """The build box's wrappers and session adapters follow the rollback target."""

    def setUp(self) -> None:
        self.current = os.fspath(devwrappers.SNAPSHOT_HOME / "current")
        self.newer_copy = os.fspath(devwrappers.SNAPSHOT_HOME / "example-newer-copy")
        self.older_copy = os.fspath(devwrappers.SNAPSHOT_HOME / "example-older-copy")
        # Every wrapper this release lists is withdrawn; a file it does not list, such as a runner wrapper, stays.
        self.install_wrappers = tuple(os.fspath(devwrappers.WRAPPER_HOME / spec.name) for spec in devwrappers.WRAPPERS)
        self.kept_wrappers = (os.fspath(devwrappers.WRAPPER_HOME / "gideon-mask"),)
        self.withdrawals = (self.current, *self.install_wrappers)
        self.adapter_files = {
            sessionhook.CODEX_REQUIREMENTS: session.codex_requirements(),
            sessionhook.OPENCODE_CONFIG: f"// {session.MANAGED_MARKER}\n{{}}\n",
            sessionhook.PLUGIN_FILE: "// fictitious plugin\n",
            sessionhook.ADAPTER_PROGRAM: "# fictitious adapter\n",
        }
        self.adapter_paths = tuple(self.adapter_files)
        self.target_adapter_files = {path: text + "\n" for path, text in self.adapter_files.items()}
        self.provision = (("host", "provision", "--only", "session-hook"),
                          ("host", "provision", "--only", "dev-wrappers"))

    def host(self, *, build_box: bool = True, carries_wrappers: bool = True, **kwargs: Any) -> FakeHost:
        host = rollback_host(**kwargs)
        if build_box:
            host.files[os.fspath(nogpu.BUILD_BOX_PATH)] = "example build box\n"
        if carries_wrappers:
            host.files[os.fspath(Path(CHECKOUT) / Path(devwrappers.__file__).relative_to(ROOT))] = "# example step\n"
        host.links[self.current] = self.newer_copy
        for path in (*self.install_wrappers, *self.kept_wrappers):
            host.files[path] = "example wrapper\n"
        host.files.update(self.adapter_files)
        return host

    def assert_withdrawn(self, host: FakeHost) -> None:
        self.assertNotIn(self.current, host.links)
        self.assertFalse(set(self.install_wrappers) & host.files.keys())
        self.assertTrue(set(self.kept_wrappers) <= host.files.keys())

    def assert_adapter_files(self, host: FakeHost, expected: Mapping[str, str]) -> None:
        self.assertEqual({path: host.files[path] for path in self.adapter_paths if path in host.files}, expected)
        self.assertFalse(set(self.adapter_paths) & host.links.keys())

    def assert_children(self, host: FakeHost, steps: Sequence[tuple[str, ...]], *, restores: bool = True) -> None:
        expected = [((PYTHON, "-m", "gideon", *arguments), CHECKOUT, True) for arguments in steps]
        if restores:
            expected.append(((PYTHON, "-m", "gideon", "render"), CHECKOUT, True))
            expected.append(((PYTHON, "-m", "gideon", "restore", "--from", "staging", "--set", f"pre-{HIGHER}"),
                             CHECKOUT, True))
        expected.extend([
            ((PYTHON, "-m", "gideon", "apply"), CHECKOUT, True),
            ((PYTHON, "-m", "gideon", "--version"), CHECKOUT, False),
            ((PYTHON, "-m", "gideon", "worker", "verify"), CHECKOUT, True),
            ((PYTHON, "-m", "gideon", "engine", "verify"), CHECKOUT, True),
        ])
        self.assertEqual([call for call in host.calls if call[0][:3] == (PYTHON, "-m", "gideon")], expected)

    def run_with_children(
        self, host: FakeHost, *, target_adapters: bool = True, kept_adapters: Mapping[str, str] | None = None,
    ) -> tuple[int, str, str, FakeRunners, FakeAudit]:
        run = host.run
        kept = dict(kept_adapters or {})
        target = self.target_adapter_files if target_adapters else kept

        def child(argv: Command, **kwargs: Any) -> sysio.CompletedText:
            arguments = tuple(argv[3:]) if tuple(argv[:3]) == (PYTHON, "-m", "gideon") else ()
            if arguments in self.provision:
                # Both children must see the wrapper withdrawal, including on a resumed rollback.
                self.assert_withdrawn(host)
                self.assert_adapter_files(host, kept if arguments == self.provision[0] else target)
            result = run(argv, **kwargs)
            if arguments == self.provision[0] and target_adapters:
                # The session step writes its files before proving the adapter.
                host.files.update(target)
            if arguments == self.provision[1]:
                # Export can publish the link before writing every wrapper.
                host.links[self.current] = self.older_copy
                if result.returncode != 0:
                    host.files[self.install_wrappers[0]] = "example partial write\n"
            return result

        with patch.object(host, "run", side_effect=child):
            return self.run_rollback(host)

    def assert_repair(self, out: str) -> None:
        row, = [line for line in out.splitlines() if line.startswith("wrappers:")]
        self.assertIn("Once the rollback has finished", row)
        commands = [report.command(" ".join(args)) for args in self.provision]
        self.assertLess(row.index(commands[0]), row.index(commands[1]))

    def test_interrupted_rollback_recovery_names_the_adapters_and_stops_sessions(self) -> None:
        relative = "docs/agents/wrappers.md"
        if absent_from_export(relative, ROOT):
            self.skipTest("the agents' wrapper recovery document is absent from the exported tree")
        paragraphs = (ROOT / relative).read_text(encoding="utf-8").split("\n\n")
        index, = (i for i, paragraph in enumerate(paragraphs) if paragraph.startswith("After an interrupted rollback,"))
        self.assertIn("starts no Codex or OpenCode session", paragraphs[index])
        self.assertIn("stops any running", paragraphs[index])
        step, = (line for line in paragraphs[index + 1].splitlines() if line.startswith("3. "))
        for withdrawal, marker in session.ADAPTER_WITHDRAWALS:
            self.assertIn(f"`{withdrawal}`", step)
            if marker is not None:
                self.assertIn(f"`{marker}`", step)
        self.assertIn("only when its first line", step)
        self.assertIn("another party's and is kept", step)
        self.assertIn("Read back that each removed path is gone", step)

    def test_office_skips_without_reading_or_touching_the_wrappers(self) -> None:
        host = self.host(build_box=False)
        with (
            patch.object(host, "exists", wraps=host.exists) as exists,
            patch.object(host, "read_text", wraps=host.read_text) as read,
            patch.object(host, "lstat", wraps=host.lstat) as lstat,
            patch.object(host, "unlink", wraps=host.unlink) as unlink,
            patch.object(host, "run", wraps=host.run) as run,
        ):
            row = upgrade._rollback_wrappers_stage(cast(sysio.LstatHost, host), live=style.LiveRun.inert("upgrade"), executable=PYTHON,
                                                   checkout=Path(CHECKOUT), tag=LOWER_PRE)
            self.assertEqual(row, report.StageResult("wrappers", True, "skipped (not the build box)", ""))
            exists.assert_called_once_with(nogpu.BUILD_BOX_PATH)
            read.assert_not_called()
            lstat.assert_not_called()
            unlink.assert_not_called()
            run.assert_not_called()
        code, out, err, _, backend = self.run_with_children(host)
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(report.stage_line(row), out)
        self.assertEqual(host.links[self.current], self.newer_copy)
        self.assertTrue(set(self.install_wrappers) <= host.files.keys())
        self.assert_adapter_files(host, self.adapter_files)
        self.assert_children(host, ())
        self.assertEqual(backend.rows[-1].detail["wrappers"], "skipped")

    def test_reconverges_before_restore_on_all_three_rollback_paths(self) -> None:
        for path in ("restoring", "checkout-only", "resumed"):
            with self.subTest(path=path):
                host = self.host(render_release=HIGHER.removeprefix("v") if path == "restoring" else PREVIOUS,
                                 head=FROM_COMMIT if path == "resumed" else TARGET_COMMIT)
                if path == "resumed":
                    host.files[MARKER] = marker_json(f"pre-{HIGHER}", restored=True)
                code, out, err, _, backend = self.run_with_children(host)
                self.assertEqual((code, err), (0, ""), out)
                self.assertEqual(rows_of(out), ROLLBACK_ROWS)
                self.assertIn(f"wrappers: ok — re-converged {LOWER_PRE}", out)
                self.assertEqual(host.links[self.current], self.older_copy)
                self.assertFalse(set(self.install_wrappers) & host.files.keys())
                self.assertEqual([name for name in host.unlinked if name in self.withdrawals], list(self.withdrawals))
                self.assertEqual([name for name in host.unlinked if name in self.adapter_paths], list(self.adapter_paths))
                self.assert_adapter_files(host, self.target_adapter_files)
                self.assert_children(host, self.provision, restores=path == "restoring")
                self.assertEqual(backend.rows[-1].detail["wrappers"], "re-converged")
                durations = backend.rows[-1].detail["durations"]
                assert isinstance(durations, Mapping)
                self.assertIn("wrappers", durations)
                if path != "resumed":
                    checkout = next(i for i, call in enumerate(host.calls) if call[0] == git_as_owner("checkout", "--detach", LOWER_PRE))
                    provision = next(i for i, call in enumerate(host.calls) if call[0][3:] == self.provision[0])
                    self.assertLess(checkout, provision)

    def test_tree_predating_wrappers_stays_withdrawn_and_restores(self) -> None:
        host = self.host(carries_wrappers=False)
        code, out, err, _, backend = self.run_with_children(host)
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("wrappers: ok — withdrawn (the release predates the session wrappers)", out)
        self.assert_withdrawn(host)
        self.assert_adapter_files(host, {})
        self.assert_children(host, ())
        self.assertEqual(backend.rows[-1].detail["wrappers"], "withdrawn")

    def test_adapter_withdrawal_reads_markers_unlinks_in_order_and_reads_back(self) -> None:
        host = self.host()
        operations = Mock()
        with (
            patch.object(host, "read_text", wraps=host.read_text) as read,
            patch.object(host, "unlink", wraps=host.unlink) as unlink,
            patch.object(host, "lstat", wraps=host.lstat) as lstat,
        ):
            operations.attach_mock(read, "read_text")
            operations.attach_mock(unlink, "unlink")
            operations.attach_mock(lstat, "lstat")
            self.assertEqual(upgrade._withdraw_adapters(cast(sysio.LstatHost, host)), ([], []))
            self.assertEqual(operations.mock_calls, [
                call.read_text(sessionhook.CODEX_REQUIREMENTS),
                call.unlink(sessionhook.CODEX_REQUIREMENTS, missing_ok=True),
                call.read_text(sessionhook.OPENCODE_CONFIG),
                call.unlink(sessionhook.OPENCODE_CONFIG, missing_ok=True),
                call.unlink(sessionhook.PLUGIN_FILE, missing_ok=True),
                call.unlink(sessionhook.ADAPTER_PROGRAM, missing_ok=True),
                *(call.lstat(path) for path in self.adapter_paths),
            ])
            self.assert_adapter_files(host, {})
            operations.reset_mock()
            self.assertEqual(upgrade._withdraw_adapters(cast(sysio.LstatHost, host)), ([], []))
            self.assertEqual(operations.mock_calls, [
                call.read_text(sessionhook.CODEX_REQUIREMENTS),
                call.read_text(sessionhook.OPENCODE_CONFIG),
                call.unlink(sessionhook.PLUGIN_FILE, missing_ok=True),
                call.unlink(sessionhook.ADAPTER_PROGRAM, missing_ok=True),
                call.lstat(sessionhook.PLUGIN_FILE), call.lstat(sessionhook.ADAPTER_PROGRAM),
            ])

    def test_tree_with_session_step_predating_adapters_leaves_none_installed(self) -> None:
        host = self.host()
        code, out, err, _, backend = self.run_with_children(host, target_adapters=False)
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(f"wrappers: ok — re-converged {LOWER_PRE}", out)
        self.assert_adapter_files(host, {})
        self.assertEqual(host.links[self.current], self.older_copy)
        self.assert_children(host, self.provision)
        self.assertEqual(backend.rows[-1].detail["wrappers"], "re-converged")

    def test_foreign_documents_are_kept_and_named_without_incomplete_withdrawal(self) -> None:
        for path in (sessionhook.CODEX_REQUIREMENTS, sessionhook.OPENCODE_CONFIG):
            for text in ("fictitious foreign document\n", "\n" + self.adapter_files[path]):
                with self.subTest(path=path, text=text):
                    host = self.host()
                    host.files[path] = text
                    code, out, err, _, backend = self.run_with_children(
                        host, target_adapters=False, kept_adapters={path: text},
                    )
                    self.assertEqual((code, err), (0, ""), out)
                    self.assertIn(f"wrappers: ok — re-converged {LOWER_PRE}; kept {path} (another party owns it)", out)
                    self.assert_adapter_files(host, {path: text})
                    self.assertNotIn(path, host.unlinked)
                    self.assert_children(host, self.provision)
                    self.assertEqual(backend.rows[-1].detail["wrappers"], "re-converged")

    def test_unreadable_document_is_not_confirmed_and_restore_continues(self) -> None:
        for path in (sessionhook.CODEX_REQUIREMENTS, sessionhook.OPENCODE_CONFIG):
            with self.subTest(path=path):
                host = self.host()
                host.read_errors[path] = PermissionError("fictitious unreadable document")
                code, out, err, _, backend = self.run_with_children(host)
                self.assertEqual((code, err), (0, ""), out)
                self.assertIn(f"incomplete withdrawal; cannot confirm withdrawal of {path}", out)
                self.assertIn("fictitious unreadable document", out)
                self.assert_repair(out)
                self.assert_adapter_files(host, {path: self.adapter_files[path]})
                self.assertNotIn(path, host.unlinked)
                self.assert_withdrawn(host)
                self.assert_children(host, ())
                self.assertEqual(backend.rows[-1].detail["wrappers"], "incomplete")

    def test_either_refused_child_withdraws_again_and_restores(self) -> None:
        for index, args in enumerate(self.provision):
            for installed in (False, True):
                with self.subTest(step=args[-1], installed=installed), command_form(installed):
                    host = self.host(failing_child=" ".join(args))
                    code, out, err, _, backend = self.run_with_children(host)
                    self.assertEqual((code, err), (0, ""), out)
                    self.assertIn(f"wrappers: ok — withdrawn ({' '.join(args)} failed (exit 1)", out)
                    self.assert_repair(out)
                    self.assert_withdrawn(host)
                    self.assertEqual([name for name in host.unlinked if name in self.withdrawals], list(self.withdrawals) * 2)
                    self.assertEqual([name for name in host.unlinked if name in self.adapter_paths],
                                     list(self.adapter_paths) * (2 if index == 0 else 1))
                    self.assert_adapter_files(host, {} if index == 0 else self.target_adapter_files)
                    self.assert_children(host, self.provision[:index + 1])
                    self.assertEqual(backend.rows[-1].detail["wrappers"], "withdrawn")

    def test_initial_withdrawal_reads_surviving_links_and_files_and_restores(self) -> None:
        for remaining in (self.current, self.install_wrappers[0], *self.adapter_paths):
            for raises in (False, True):
                with self.subTest(remaining=remaining, raises=raises):
                    host = self.host()
                    def held(path: PathLike, *, missing_ok: bool = False, remaining: str = remaining,
                             raises: bool = raises, host: FakeHost = host) -> None:
                        if os.fspath(path) == remaining:
                            if raises:
                                raise PermissionError("example removal refused")
                            return
                        FakeHost.unlink(host, path, missing_ok=missing_ok)

                    with patch.object(host, "unlink", side_effect=held):
                        code, out, err, _, backend = self.run_with_children(host)
                    self.assertEqual((code, err), (0, ""), out)
                    self.assertIn(f"still in place: {remaining}", out)
                    self.assert_repair(out)
                    self.assertEqual({*self.withdrawals, *self.adapter_paths} &
                                     (host.links.keys() | host.files.keys()), {remaining})
                    self.assert_children(host, ())
                    self.assertEqual(backend.rows[-1].detail["wrappers"], "incomplete")

    def test_incomplete_withdrawal_toward_a_release_without_the_step_names_no_provision(self) -> None:
        host = self.host(carries_wrappers=False)

        def held(path: PathLike, *, missing_ok: bool = False) -> None:
            if os.fspath(path) != self.current:
                FakeHost.unlink(host, path, missing_ok=missing_ok)

        with patch.object(host, "unlink", side_effect=held):
            code, out, err, _, _ = self.run_with_children(host)
        self.assertEqual((code, err), (0, ""), out)
        row, = [line for line in out.splitlines() if line.startswith("wrappers:")]
        self.assertIn(f"still in place: {self.current}", row)
        self.assertIn("no wrapper step to run", row)
        self.assertNotIn("host provision", row)
        self.assert_children(host, ())

    def test_incomplete_withdrawal_reports_both_sets_and_kept_documents(self) -> None:
        host = self.host()
        foreign = sessionhook.OPENCODE_CONFIG
        host.files[foreign] = "fictitious foreign document\n"
        remaining = {self.current, sessionhook.PLUGIN_FILE}
        unlink = host.unlink

        def held(path: PathLike, *, missing_ok: bool = False) -> None:
            if os.fspath(path) not in remaining:
                unlink(path, missing_ok=missing_ok)

        with patch.object(host, "unlink", side_effect=held):
            code, out, err, _, backend = self.run_with_children(host)
        self.assertEqual((code, err), (0, ""), out)
        row, = [line for line in out.splitlines() if line.startswith("wrappers:")]
        for path in remaining:
            self.assertIn(f"still in place: {path}", row)
        self.assertIn(f"kept {foreign} (another party owns it)", row)
        self.assert_repair(out)
        self.assert_children(host, ())
        self.assertEqual(backend.rows[-1].detail["wrappers"], "incomplete")

    def test_last_withdrawal_reads_back_a_link_republished_by_a_refused_child(self) -> None:
        host = self.host(failing_child=" ".join(self.provision[1]))
        unlink = host.unlink

        def held(path: PathLike, *, missing_ok: bool = False) -> None:
            if os.fspath(path) == self.current and host.links.get(self.current) == self.older_copy:
                raise PermissionError("example removal refused")
            unlink(path, missing_ok=missing_ok)

        with patch.object(host, "unlink", side_effect=held):
            code, out, err, _, backend = self.run_with_children(host)
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("dev-wrappers failed (exit 1)", out)
        self.assertIn(f"still in place: {self.current}", out)
        self.assert_repair(out)
        self.assertEqual(host.links[self.current], self.older_copy)
        self.assertFalse(set(self.install_wrappers) & host.files.keys())
        self.assert_adapter_files(host, self.target_adapter_files)
        self.assert_children(host, self.provision)
        self.assertEqual(backend.rows[-1].detail["wrappers"], "incomplete")

    def test_readback_of_absence_wins_over_an_unlink_error(self) -> None:
        host = self.host(carries_wrappers=False)
        unlink = host.unlink

        def removed(path: PathLike, *, missing_ok: bool = False) -> None:
            unlink(path, missing_ok=missing_ok)
            if os.fspath(path) in (*self.withdrawals, *self.adapter_paths):
                raise OSError("example error after removal")

        with patch.object(host, "unlink", side_effect=removed):
            code, out, err, _, backend = self.run_with_children(host)
        self.assertEqual((code, err), (0, ""), out)
        self.assert_withdrawn(host)
        self.assert_adapter_files(host, {})
        self.assertIn("wrappers: ok — withdrawn (the release predates the session wrappers)", out)
        self.assert_children(host, ())
        self.assertEqual(backend.rows[-1].detail["wrappers"], "withdrawn")

    def test_failed_restore_audits_the_wrapper_verdict(self) -> None:
        host = self.host(failing_child=f"restore --from staging --set pre-{HIGHER}")
        code, out, _, _, backend = self.run_with_children(host)
        self.assertEqual(code, 1, out)
        self.assertEqual(host.links[self.current], self.older_copy)
        self.assertEqual(backend.rows[-1].detail["failed_phase"], "restore")
        self.assertEqual(backend.rows[-1].detail["wrappers"], "re-converged")


class RollbackUnitsTests(CommandRunner):
    """The units a newer release left linked are disabled before the older tree applies."""

    def assert_units_refusal(
        self,
        make_host: Callable[[], FakeHost],
        detail: str,
        commands: Sequence[tuple[str, ...]],
        *,
        hand_fix: str = LISTING_FIX,
        failed_disable: str | None = None,
        reset_units: Sequence[str] = (),
    ) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        for installed, prefix in ((False, "sudo python3 -m gideon"), (True, "gideon")):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                host = make_host()
                code, out, err, _, backend = self.run_rollback(host)

                self.assertEqual(code, 1, out + err)
                self.assertEqual(err, "")
                self.assertEqual(
                    rows_of(out), [*ROLLBACK_ROWS[:ROLLBACK_ROWS.index("apply")], "audit-applied", "clear"]
                )
                fix = f"{hand_fix} " if hand_fix else ""
                fix += (
                    "Remove a link that outlives its disable with sudo rm -- <link path>, "
                    "then run sudo systemctl daemon-reload. "
                )
                fix += (
                    f"Clear each of {', '.join(reset_units)} that sudo systemctl --failed lists "
                    "with sudo systemctl reset-failed <unit>. "
                    if reset_units
                    else "Clear each disabled unit that sudo systemctl --failed lists with sudo systemctl reset-failed <unit>. "
                )
                if failed_disable is not None:
                    fix += f"Read sudo journalctl -u {failed_disable} for the failed disable. "
                fix += f"Then re-run {prefix} upgrade --rollback."
                self.assertIn(f"units: refuse — {detail} Fix: {fix}\n", out)
                self.assertEqual(systemd_calls(host), list(commands))
                self.assertNotIn((PYTHON, "-m", "gideon", "apply"), [call[0] for call in host.calls])
                self.assertEqual([row.detail["phase"] for row in backend.rows], ["intent", "failed"])
                self.assertEqual(backend.rows[-1].detail["failed_phase"], "units")

    def test_disables_the_retired_pair_between_restore_and_apply(self) -> None:
        host = rollback_host(
            applied_release=HIGHER.removeprefix("v"),
            restored_applied_record=applied_record(PREVIOUS, KEPT_TIMER, KEPT_SERVICE),
            unit_links=rendered_unit_links(LATER_SERVICE, WANTS_LINK, LATER_TIMER, KEPT_TIMER, KEPT_SERVICE),
        )
        host.files[APPLIED_RECORD] = applied_record(HIGHER.removeprefix("v"), LATER_TIMER, LATER_SERVICE, KEPT_TIMER, KEPT_SERVICE)

        code, out, err, _, _ = self.run_rollback(host)

        self.assertEqual(code, 0, out + err)
        self.assertEqual(rows_of(out), ROLLBACK_ROWS)
        self.assertIn(f"units: ok — disabled {LATER_TIMER}, {LATER_SERVICE}\n", out)
        commands = [call[0] for call in host.calls]
        restore = commands.index((PYTHON, "-m", "gideon", "restore", "--from", "staging", "--set", f"pre-{HIGHER}"))
        apply = commands.index((PYTHON, "-m", "gideon", "apply"))
        self.assertEqual(commands[restore + 1:apply], [
            FIND_UNIT_LINKS, DAEMON_RELOAD, disable(LATER_TIMER), disable(LATER_SERVICE), FIND_UNIT_LINKS,
            reset_failed(LATER_TIMER), reset_failed(LATER_SERVICE),
        ])

    def test_runs_when_rollback_resumes_after_restore(self) -> None:
        host = rollback_host(
            head=FROM_COMMIT,
            render_release=PREVIOUS,
            unit_links=rendered_unit_links(LATER_TIMER),
            failing_child="apply",
        )
        host.files[MARKER] = marker_json(f"pre-{HIGHER}", restored=True)

        with patch.object(gideon, "__version__", PREVIOUS):
            code, out, err, _, backend = self.run_rollback(host)

        self.assertEqual(code, 1, out + err)
        self.assertIn("restore: ok — skipped (already restored by the earlier run)\n", out)
        self.assertIn(f"units: ok — disabled {LATER_TIMER}\n", out)
        self.assertEqual(backend.rows[-1].detail["failed_phase"], "apply")
        commands = [call[0] for call in host.calls]
        self.assertFalse(any(command[:4] == (PYTHON, "-m", "gideon", "restore") for command in commands))
        self.assertEqual(systemd_calls(host), [
            FIND_UNIT_LINKS, DAEMON_RELOAD, disable(LATER_TIMER), FIND_UNIT_LINKS, reset_failed(LATER_TIMER),
        ])
        self.assertLess(commands.index(disable(LATER_TIMER)), commands.index((PYTHON, "-m", "gideon", "apply")))

        host.failing_child = None
        host.calls.clear()
        with patch.object(gideon, "__version__", PREVIOUS):
            code, out, err, _, _ = self.run_rollback(host)
        self.assertEqual(code, 0, out + err)
        self.assertIn("units: ok — no stale unit is linked\n", out)
        self.assertEqual(systemd_calls(host), [FIND_UNIT_LINKS])

    def test_checkout_only_skips_the_link_listing_and_systemctl(self) -> None:
        host = rollback_host(render_release=PREVIOUS, unit_links=rendered_unit_links(LATER_TIMER))

        code, out, err, _, _ = self.run_rollback(host)

        self.assertEqual(code, 0, out + err)
        self.assertIn("units: ok — skipped (the new release never applied)\n", out)
        self.assertEqual(systemd_calls(host), [])

    def test_no_stale_unit_makes_no_systemctl_call(self) -> None:
        host = rollback_host(
            restored_applied_record=applied_record(PREVIOUS, KEPT_TIMER, KEPT_SERVICE),
            unit_links=rendered_unit_links(KEPT_TIMER, KEPT_SERVICE),
        )

        code, out, err, _, _ = self.run_rollback(host)

        self.assertEqual(code, 0, out + err)
        self.assertIn("units: ok — no stale unit is linked\n", out)
        self.assertEqual(systemd_calls(host), [FIND_UNIT_LINKS])

    def test_disable_failure_for_never_loaded_unit_passes_if_its_links_are_gone(self) -> None:
        host = rollback_host(unit_links=rendered_unit_links(WANTS_LINK, LATER_TIMER))
        host.disable_returncodes[LATER_TIMER] = 1
        host.unit_load_states[LATER_TIMER] = "not-found"
        host.disable_removes_links[LATER_TIMER] = True

        code, out, err, _, _ = self.run_rollback(host)

        self.assertEqual(code, 0, out + err)
        self.assertIn(f"units: ok — disabled {LATER_TIMER}\n", out)
        self.assertEqual(systemd_calls(host), [
            FIND_UNIT_LINKS, DAEMON_RELOAD, disable(LATER_TIMER), load_state(LATER_TIMER), FIND_UNIT_LINKS,
            reset_failed(LATER_TIMER),
        ])

    def test_disable_failure_for_loaded_unit_audits_units_and_stops_before_apply(self) -> None:
        def make_host() -> FakeHost:
            host = rollback_host(unit_links=rendered_unit_links(LATER_SERVICE))
            host.disable_returncodes[LATER_SERVICE] = 1
            return host

        self.assert_units_refusal(
            make_host, f"systemctl disable failed for {LATER_SERVICE}: example disable failed",
            [FIND_UNIT_LINKS, DAEMON_RELOAD, disable(LATER_SERVICE), load_state(LATER_SERVICE), FIND_UNIT_LINKS],
            hand_fix=SERVICE_FIX, failed_disable=LATER_SERVICE, reset_units=(LATER_SERVICE,),
        )

    def test_first_disable_failure_names_the_timer_and_the_unattempted_service(self) -> None:
        def make_host() -> FakeHost:
            host = rollback_host(unit_links=rendered_unit_links(WANTS_LINK, LATER_SERVICE, LATER_TIMER))
            host.disable_returncodes[LATER_TIMER] = 1
            return host

        self.assert_units_refusal(
            make_host, f"systemctl disable failed for {LATER_TIMER}: example disable failed",
            [FIND_UNIT_LINKS, DAEMON_RELOAD, disable(LATER_TIMER), load_state(LATER_TIMER), FIND_UNIT_LINKS],
            hand_fix=PAIR_FIX, failed_disable=LATER_TIMER, reset_units=(LATER_TIMER, LATER_SERVICE),
        )

    def test_service_failure_names_the_earlier_never_loaded_timers_surviving_links(self) -> None:
        def make_host() -> FakeHost:
            host = rollback_host(unit_links=rendered_unit_links(WANTS_LINK, LATER_SERVICE, LATER_TIMER))
            host.disable_returncodes.update({LATER_TIMER: 1, LATER_SERVICE: 1})
            host.unit_load_states[LATER_TIMER] = "not-found"
            return host

        self.assert_units_refusal(
            make_host, f"systemctl disable failed for {LATER_SERVICE}: example disable failed",
            [FIND_UNIT_LINKS, DAEMON_RELOAD, disable(LATER_TIMER), load_state(LATER_TIMER),
             disable(LATER_SERVICE), load_state(LATER_SERVICE), FIND_UNIT_LINKS],
            hand_fix=PAIR_FIX, failed_disable=LATER_SERVICE, reset_units=(LATER_TIMER, LATER_SERVICE),
        )

    def test_disable_refusal_with_failed_link_reread_gives_the_scoped_listing(self) -> None:
        def make_host() -> FakeHost:
            host = rollback_host(unit_links=rendered_unit_links(WANTS_LINK, LATER_SERVICE, LATER_TIMER))
            host.disable_returncodes[LATER_TIMER] = 1
            host.find_overrides[2] = OSError("example link reread failed")
            return host

        self.assert_units_refusal(
            make_host, f"systemctl disable failed for {LATER_TIMER}: example disable failed",
            [FIND_UNIT_LINKS, DAEMON_RELOAD, disable(LATER_TIMER), load_state(LATER_TIMER), FIND_UNIT_LINKS],
            failed_disable=LATER_TIMER, reset_units=(LATER_TIMER, LATER_SERVICE),
        )

    def test_readback_refuses_and_names_a_stale_unit_whose_links_survive_disable(self) -> None:
        def make_host() -> FakeHost:
            host = rollback_host(unit_links=rendered_unit_links(WANTS_LINK, LATER_SERVICE, LATER_TIMER))
            host.disable_returncodes[LATER_TIMER] = 1
            host.unit_load_states[LATER_TIMER] = "not-found"
            return host

        self.assert_units_refusal(
            make_host, f"still linked after disable: {LATER_TIMER}",
            [FIND_UNIT_LINKS, DAEMON_RELOAD, disable(LATER_TIMER), load_state(LATER_TIMER),
             disable(LATER_SERVICE), FIND_UNIT_LINKS, FIND_UNIT_LINKS],
            hand_fix=TIMER_FIX, reset_units=(LATER_TIMER, LATER_SERVICE),
        )

    def test_failed_readback_refuses_and_reads_links_again_for_the_fix(self) -> None:
        def make_host() -> FakeHost:
            host = rollback_host(unit_links=rendered_unit_links(WANTS_LINK, LATER_TIMER))
            host.find_overrides[2] = OSError("example readback failed")
            return host

        self.assert_units_refusal(
            make_host, "systemd unit links could not be read: example readback failed",
            [FIND_UNIT_LINKS, DAEMON_RELOAD, disable(LATER_TIMER), FIND_UNIT_LINKS, FIND_UNIT_LINKS],
            hand_fix="", reset_units=(LATER_TIMER,),
        )

    def test_reload_failure_rereads_and_names_the_whole_stale_set(self) -> None:
        def make_host() -> FakeHost:
            host = rollback_host(
                restored_applied_record=applied_record(PREVIOUS, KEPT_TIMER),
                unit_links=rendered_unit_links(WANTS_LINK, LATER_SERVICE, LATER_TIMER, KEPT_TIMER),
            )
            host.reload_returncode = 1
            return host

        self.assert_units_refusal(
            make_host, "systemctl daemon-reload failed: command failed",
            [FIND_UNIT_LINKS, DAEMON_RELOAD, FIND_UNIT_LINKS], hand_fix=PAIR_FIX, reset_units=(LATER_TIMER, LATER_SERVICE),
        )

    def test_unreadable_first_link_listing_refuses_with_the_scoped_listing(self) -> None:
        for outcome, detail in (
            (OSError("example find unavailable"), "systemd unit links could not be read: example find unavailable"),
            (completed(FIND_UNIT_LINKS, returncode=1, stderr="example find denied\n"),
             "systemd unit links could not be read: example find denied"),
            (completed(FIND_UNIT_LINKS, stdout="example output without a tab\n"),
             "systemd unit link listing is malformed"),
        ):
            with self.subTest(detail=detail):
                def make_host(answer: OSError | subprocess.CompletedProcess[str] = outcome) -> FakeHost:
                    host = rollback_host(unit_links=rendered_unit_links(LATER_TIMER))
                    host.find_overrides[1] = answer
                    return host

                self.assert_units_refusal(make_host, detail, [FIND_UNIT_LINKS])

    def test_unreadable_restored_record_refuses_with_the_scoped_listing(self) -> None:
        def make_host() -> FakeHost:
            host = rollback_host(unit_links=rendered_unit_links(LATER_TIMER))
            host.read_errors[APPLIED_RECORD] = OSError("example applied record denied")
            return host

        self.assert_units_refusal(
            make_host,
            f"restored applied manifest is unreadable: render manifest is unreadable: {APPLIED_RECORD} (example applied record denied)",
            [],
        )

    def test_absent_restored_record_disables_every_linked_unit_in_order(self) -> None:
        last_timer, last_service = "example-z.timer", "example-z.service"
        host = rollback_host(
            applied_release=None,
            unit_links=rendered_unit_links(last_service, LATER_SERVICE, last_timer, LATER_TIMER),
        )

        code, out, err, _, _ = self.run_rollback(host)

        self.assertEqual(code, 0, out + err)
        ordered = (LATER_TIMER, last_timer, LATER_SERVICE, last_service)
        self.assertIn(f"units: ok — disabled {', '.join(ordered)}\n", out)
        self.assertEqual(systemd_calls(host), [
            FIND_UNIT_LINKS, DAEMON_RELOAD, *(disable(unit) for unit in ordered), FIND_UNIT_LINKS,
            *(reset_failed(unit) for unit in ordered),
        ])

    def test_ignores_links_outside_the_unit_directory_or_with_another_suffix(self) -> None:
        host = rollback_host(unit_links={
            "example-outside.timer": "/opt/example/systemd/example-outside.timer",
            "example-nested.service": f"{RENDERED}/systemd/nested/example-nested.service",
            "example-other.socket": f"{RENDERED}/systemd/example-other.socket",
            **rendered_unit_links(LATER_TIMER),
        })

        code, out, err, _, _ = self.run_rollback(host)

        self.assertEqual(code, 0, out + err)
        self.assertIn(f"units: ok — disabled {LATER_TIMER}\n", out)
        self.assertEqual(systemd_calls(host), [
            FIND_UNIT_LINKS, DAEMON_RELOAD, disable(LATER_TIMER), FIND_UNIT_LINKS, reset_failed(LATER_TIMER),
        ])

    def test_reset_failed_on_a_unit_that_reads_inactive_passes_unnamed(self) -> None:
        host = rollback_host(unit_links=rendered_unit_links(WANTS_LINK, LATER_SERVICE, LATER_TIMER))
        host.reset_failed_returncodes[LATER_SERVICE] = 1

        code, out, err, _, _ = self.run_rollback(host)

        self.assertEqual(code, 0, out + err)
        self.assertIn(f"units: ok — disabled {LATER_TIMER}, {LATER_SERVICE}\n", out)
        self.assertEqual(systemd_calls(host)[-3:], [
            reset_failed(LATER_TIMER), reset_failed(LATER_SERVICE), active_state(LATER_SERVICE),
        ])

    def test_reset_failed_on_a_not_found_timer_still_failed_is_named_and_the_rollback_goes_on(self) -> None:
        host = rollback_host(unit_links=rendered_unit_links(WANTS_LINK, LATER_TIMER))
        host.reset_failed_returncodes[LATER_TIMER] = 1
        host.unit_load_states[LATER_TIMER] = "not-found"
        host.active_states[LATER_TIMER] = "failed"

        code, out, err, _, backend = self.run_rollback(host)

        self.assertEqual(code, 0, out + err)
        self.assertEqual(rows_of(out), ROLLBACK_ROWS)
        self.assertIn(
            f"units: ok — disabled {LATER_TIMER}; failed state not reset: {LATER_TIMER} (example reset failed)\n",
            out,
        )
        self.assertIn((PYTHON, "-m", "gideon", "apply"), [call[0] for call in host.calls])
        self.assertEqual(backend.rows[-1].detail["phase"], "applied")
