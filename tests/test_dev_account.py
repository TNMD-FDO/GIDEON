"""Contracts for the development sessions account and its filesystem wall."""

import errno
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from unittest import mock

from test_host_steps import FakeHost, context, directory_stat, file_stat

from gideon.host import report, sessionhook
from gideon.host.steps import (
    Disposition,
    PasswdEntry,
    StepFailure,
    devaccount,
    disk,
    site_dirs,
)
from gideon.host.steps.runnerdaemon import SUBID_FILES
from gideon.host.sysio import Command, PathLike

ACCOUNT = sessionhook.SESSIONS_ACCOUNT
HOME = devaccount.HOME
UID = 1001  # Fictitious account and group ids for these host records.
GID = UID
SUBUID, SUBGID = SUBID_FILES
ROOTS = (disk.DATA_MOUNT, site_dirs.ETC_GIDEON)
LINGER = f"/var/lib/systemd/linger/{ACCOUNT}"
ACL_TOOLS = {"getfacl", "setfacl"}
ACL_BASE = {"user:": "rwx", "group:": "r-x", "other:": "r-x"}
GROUPS = {"example-observers": 2000, "example-maintainers": 2001}


def acl_read(root: Path) -> tuple[str, ...]:
    return ("getfacl", "--numeric", "--absolute-names", "--omit-header", "--no-effective", str(root))


def acl_write(root: Path, uid: int = UID) -> tuple[str, ...]:
    return ("setfacl", "--no-mask", "--modify", f"user:{uid}:---", str(root))


def traversal(root: Path, uid: int = UID, gid: int = GID) -> tuple[str, ...]:
    return ("setpriv", "--reuid", str(uid), "--regid", str(gid), "--init-groups",
            "/usr/bin/python3", "-I", "-c", devaccount._TRAVERSAL_PROBE, str(root))


def useradd(uid: int) -> tuple[str, ...]:
    return ("useradd", "--uid", str(uid), "--gid", str(uid), "--home-dir", str(HOME),
            "--create-home", "--key", f"HOME_MODE={devaccount.HOME_MODE:04o}", "--shell", devaccount.SHELL, ACCOUNT)


class AccountHost(FakeHost):
    """In-memory account records, live processes, files, and ACL effects."""

    def __init__(self, *, present: bool = True) -> None:
        super().__init__(stats={str(root): directory_stat(0o755) for root in ROOTS})
        self.users = {"example-owner": PasswdEntry(1000, 1100, "/home/example-owner", "/bin/bash")}
        self.groups: dict[str, tuple[int, set[str]]] = {"example-owner": (1100, set())}
        self.password = "L"
        self.tools = set(ACL_TOOLS)
        self.acls = {str(root): dict(ACL_BASE) for root in ROOTS}
        self.pids: list[str] = []
        self.read_errors: dict[str, OSError] = {}
        self.allocations: dict[str, str] = {}
        self.links: dict[str, str] = {}
        self.replies: dict[tuple[str, ...], subprocess.CompletedProcess[str]] = {}
        if present:
            self.users[ACCOUNT] = PasswdEntry(UID, GID, str(HOME), devaccount.SHELL)
            self.groups[ACCOUNT] = (GID, set())
            self.stats[str(HOME)] = directory_stat(devaccount.HOME_MODE, UID, GID)
            self.files[LINGER] = ""
            for entries in self.acls.values():
                entries.update({f"user:{UID}": "---", "mask:": entries["group:"]})

    def add_group(self, name: str) -> None:
        self.groups[name] = (GROUPS[name], {ACCOUNT})

    def process(self, pid: str, *, uids: tuple[int, ...] = (UID,) * 4, gids: tuple[int, ...] = (GID,) * 4,
                groups: tuple[int, ...] = (), cgroup: str = f"/user.slice/user-{UID}.slice/session-example.scope") -> None:
        self.pids.append(pid)
        self.files[f"/proc/{pid}/status"] = "\n".join(
            f"{label}:\t" + "\t".join(map(str, ids)) for label, ids in (("Uid", uids), ("Gid", gids), ("Groups", groups))
        )
        self.files[f"/proc/{pid}/cgroup"] = f"0::{cgroup}\n"

    def listdir(self, path: PathLike) -> list[str]:
        self.calls.append(("listdir", os.fspath(path)))
        assert os.fspath(path) == "/proc"
        return list(self.pids)

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        if str(path) in self.read_errors:
            self.calls.append(("read_text", str(path)))
            raise self.read_errors[str(path)]
        return super().read_text(path, encoding=encoding)

    def stat(self, path: PathLike) -> os.stat_result:
        return super().stat(self.links.get(str(path), str(path)))

    def lstat(self, path: PathLike) -> os.stat_result:
        return super().stat(path)

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        super().mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)
        self.stats.setdefault(str(path), directory_stat(mode))

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        super().chown(path, uid, gid)
        self.stats[str(path)] = directory_stat(stat.S_IMODE(self.stats[str(path)].st_mode), uid, gid)

    def chmod(self, path: PathLike, mode: int) -> None:
        super().chmod(path, mode)
        old = self.stats[str(path)]
        self.stats[str(path)] = directory_stat(mode, old.st_uid, old.st_gid)

    def run(
        self, argv: Command, *, check: bool = False, input: str | None = None,
        cwd: PathLike | None = None, env: Mapping[str, str] | None = None,
        timeout: float | None = None, passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(argv)
        result = self.replies.get(command)
        if result is None:
            result = self.respond(command)
        self.commands[command] = result
        return super().run(argv, check=check, input=input, cwd=cwd, env=env, timeout=timeout, passthrough=passthrough)

    def respond(self, command: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        code, output = 0, ""
        match command:
            case ("which", tool):
                code = int(tool not in self.tools)
            case ("getent", "passwd"):
                output = "\n".join(
                    f"{name}:x:{user.uid}:{user.gid}::{user.home}:{user.shell}" for name, user in self.users.items()
                )
            case ("getent", "group"):
                output = "\n".join(f"{name}:x:{gid}:{','.join(sorted(members))}" for name, (gid, members) in self.groups.items())
            case ("passwd", "--status", name):
                assert name in self.users
                output = f"{name} {self.password} 2099-01-01 0 99999 7 -1\n"
            case ("dpkg-query", "-W", "-f=${Status} ${Version}\\n", "acl"):
                if self.tools == ACL_TOOLS:
                    output = "install ok installed 1000.0.0\n"
                else:
                    code = 1
            case ("apt-get", "update") | ("apt-get", "-s", "install", "-y", "acl"):
                pass
            case ("apt-get", "install", "-y", "acl"):
                self.tools.update(ACL_TOOLS)
            case ("groupadd", "--gid", gid_text, name):
                self.groups[name] = (int(gid_text), set())
            case ("useradd", "--uid", uid_text, "--gid", gid_text, "--home-dir", home,
                  "--create-home", "--key", mode, "--shell", shell, name):
                self.users[name] = PasswdEntry(int(uid_text), int(gid_text), home, shell)
                self.stats[home] = directory_stat(int(mode.split("=")[1], 8), int(uid_text), int(gid_text))
                self.password = "L"
                for path, allocation in self.allocations.items():
                    self.files[path] = self.files.get(path, "") + allocation
            case ("usermod", *options, name):
                owners = (name, str(self.users[name].uid))
                for flag, bounds in zip(options[::2], options[1::2], strict=True):
                    path = {"--del-subuids": SUBUID, "--del-subgids": SUBGID}[flag]
                    first, last = map(int, bounds.split("-"))
                    removed = {f"{owner}:{first}:{last - first + 1}" for owner in owners}
                    self.files[path] = "".join(
                        line for line in self.files[path].splitlines(keepends=True) if line.strip() not in removed
                    )
            case ("passwd", "--lock", name):
                assert name in self.users
                self.password = "L"
            case ("gpasswd", "--delete", name, group):
                self.groups[group][1].remove(name)
            case ("loginctl", "enable-linger", name):
                self.files[f"/var/lib/systemd/linger/{name}"] = ""
            case ("getfacl", "--numeric", "--absolute-names", "--omit-header", "--no-effective", root):
                output = "\n".join(f"{entry}:{permissions}" for entry, permissions in self.acls[root].items())
            case ("setfacl", "--no-mask", "--modify", entry, root):
                key, permissions = entry.rsplit(":", 1)
                self.acls[root][key] = permissions
                self.acls[root].setdefault("mask:", self.acls[root]["group:"])
            case ("setpriv", "--reuid", uid_text, "--regid", gid_text, "--init-groups", "/usr/bin/python3", "-I", "-c", _, root):
                assert (int(uid_text), int(gid_text)) == (self.users[ACCOUNT].uid, self.users[ACCOUNT].gid)
                entries = self.acls[root]
                code = 0 if "x" in entries.get(f"user:{uid_text}", entries["other:"]) else errno.EACCES
            case _:
                raise AssertionError(f"Unexpected command: {command}")
        return subprocess.CompletedProcess(list(command), code, output, "")

    def commands_run(self) -> list[tuple[str, ...]]:
        return [command for command, _, _ in self.runs]

    def mutations(self) -> list[tuple[str, object]]:
        changes = []
        for kind, args in self.calls:
            if kind == "run":
                assert isinstance(args, tuple)
                command = args[0]
                if command[0] not in {"which", "getent", "dpkg-query", "getfacl", "setpriv"} and command[:2] not in {
                    ("passwd", "--status"), ("apt-get", "-s"),
                }:
                    changes.append((kind, command))
            elif kind in {"mkdir", "chmod", "chown", "write_text", "unlink"}:
                changes.append((kind, args))
        return changes

    def fail(self, command: tuple[str, ...], code: int = 127) -> None:
        self.replies[command] = subprocess.CompletedProcess(list(command), code, "", "fictitious failure")


def fresh_host() -> AccountHost:
    host = AccountHost(present=False)
    host.tools.clear()
    for group in GROUPS:
        host.add_group(group)
    return host


class DevAccount(unittest.TestCase):
    def setUp(self) -> None:
        self.step = devaccount.DevAccountStep()

    def assert_drift_and_repair(self, host: AccountHost, detail: str) -> None:
        inputs = context(host)
        result = self.step.check(inputs)
        self.assertEqual(result.disposition, Disposition.DRIFT, result)
        self.assertIn(detail, result.detail)
        self.assertIn("host provision --only dev-account", result.fix)
        self.assertEqual(host.mutations(), [])
        self.assertIsNotNone(self.step.apply(inputs))
        self.assertEqual(self.step.check(inputs).disposition, Disposition.CONVERGED)

    def assert_unfixable(self, host: AccountHost, detail: str, fix: str = "host provision --only dev-account") -> None:
        inputs = context(host)
        before = host.mutations()
        result = self.step.check(inputs)
        self.assertEqual(result.disposition, Disposition.UNFIXABLE, result)
        self.assertIn(detail, result.detail)
        self.assertIn(fix, result.fix)
        self.assertIn("host provision --only dev-account", result.fix)
        with self.assertRaises(StepFailure) as failure:
            self.step.apply(inputs)
        self.assertIn(detail, failure.exception.detail)
        self.assertIn(fix, failure.exception.fix)
        self.assertIn("host provision --only dev-account", failure.exception.fix)
        self.assertEqual(host.mutations(), before)

    def test_release_constants_follow_their_owners(self) -> None:
        self.assertEqual(devaccount.SESSIONS_ACCOUNT, sessionhook.SESSIONS_ACCOUNT)
        self.assertEqual(devaccount.WALLED_ROOTS, (disk.DATA_MOUNT, site_dirs.ETC_GIDEON))
        self.assertEqual(HOME, Path("/home") / ACCOUNT)
        self.assertEqual(devaccount.HOME_MODE, 0o750)
        self.assertEqual(devaccount.SHELL, "/bin/bash")
        self.assertTrue(self.step.build_box_only)
        self.assertEqual(self.step.requires, ("session-hook", "disk-layout", "secrets-dirs"))

    def test_absent_account_is_created(self) -> None:
        host = AccountHost(present=False)
        self.assert_drift_and_repair(host, f"{ACCOUNT} is missing")
        self.assertEqual(host.users[ACCOUNT], PasswdEntry(UID, GID, str(HOME), devaccount.SHELL))
        self.assertEqual(host.groups[ACCOUNT], (GID, set()))
        self.assertEqual(host.stats[str(HOME)], directory_stat(0o750, UID, GID))
        self.assertEqual(host.password, "L")

    def test_wrong_account_record_is_unfixable(self) -> None:
        for changes, detail in (
            ({"uid": 999}, "system uid"),
            ({"home": "/home/example-other"}, "must have home"),
            ({"shell": "/bin/sh"}, "shell"),
            ({"gid": 1100}, "primary group"),
        ):
            with self.subTest(changes=changes):
                host = AccountHost()
                host.users[ACCOUNT] = replace(host.users[ACCOUNT], **changes)
                self.assert_unfixable(host, detail)

    def test_uid_shared_with_another_account_is_unfixable(self) -> None:
        host = AccountHost()
        host.users["example-other"] = PasswdEntry(UID, 1100, "/home/example-other", "/bin/sh")
        self.assert_unfixable(host, "belongs to another account")

    def test_group_without_account_is_unfixable(self) -> None:
        host = AccountHost(present=False)
        host.groups[ACCOUNT] = (GID, set())
        self.assert_unfixable(host, "exists without its account", "groupdel")

    def test_unlocked_password_is_locked(self) -> None:
        for status in ("P", "NP"):
            with self.subTest(status=status):
                host = AccountHost()
                host.password = status
                self.assert_drift_and_repair(host, "password is not locked")
                self.assertEqual(host.password, "L")

    def test_foreign_groups_are_removed(self) -> None:
        for names in (("example-observers",), tuple(GROUPS)):
            with self.subTest(names=names):
                host = AccountHost()
                for name in names:
                    host.add_group(name)
                self.assert_drift_and_repair(host, "belongs to other groups")
                self.assertEqual([name for name, (_, members) in host.groups.items() if ACCOUNT in members], [])
                self.assertEqual(host.groups[ACCOUNT], (GID, set()))

    def test_wide_home_is_tightened(self) -> None:
        for mode in (0o755, 0o770, 0o2750):
            with self.subTest(mode=mode):
                host = AccountHost()
                host.stats[str(HOME)] = directory_stat(mode, UID, GID)
                self.assert_drift_and_repair(host, str(HOME))
                self.assertEqual(stat.S_IMODE(host.stats[str(HOME)].st_mode), 0o750)

    def test_narrower_home_converges(self) -> None:
        host = AccountHost()
        host.stats[str(HOME)] = directory_stat(0o700, UID, GID)
        inputs = context(host)
        self.assertEqual(self.step.check(inputs).disposition, Disposition.CONVERGED)
        self.assertIsNone(self.step.apply(inputs))
        self.assertEqual(host.mutations(), [])

    def test_wrong_home_owner_is_repaired(self) -> None:
        for uid, gid in ((0, GID), (UID, 0)):
            with self.subTest(uid=uid, gid=gid):
                host = AccountHost()
                host.stats[str(HOME)] = directory_stat(0o750, uid, gid)
                self.assert_drift_and_repair(host, str(HOME))
                self.assertEqual(host.stats[str(HOME)], directory_stat(0o750, UID, GID))

    def test_missing_home_is_created(self) -> None:
        host = AccountHost()
        del host.stats[str(HOME)]
        self.assert_drift_and_repair(host, str(HOME))
        self.assertEqual(host.stats[str(HOME)], directory_stat(0o750, UID, GID))

    def test_symbolic_link_home_is_unfixable(self) -> None:
        host = AccountHost()
        host.links[str(HOME)] = str(ROOTS[0])
        host.stats[str(HOME)] = os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 1, UID, GID, 0, 0, 0, 0))
        self.assert_unfixable(host, str(HOME))

    def test_a_range_keyed_by_the_uid_is_a_persons_to_delete(self) -> None:
        for path in SUBID_FILES:
            with self.subTest(path=path):
                host = AccountHost()
                host.files[path] = f"{ACCOUNT}:700000:3\n{UID}:720000:1\n"
                self.assert_unfixable(host, f"uid {UID}", f"Delete each line beginning {UID}: from {path}")
                # Its ids still mapped by a live process: idle first, delete after.
                host.process("42", uids=(1100, 1100, 720000, 1100))
                self.assert_unfixable(host, "subordinate range", f"sudo loginctl disable-linger {ACCOUNT}")
                self.assertNotIn("Delete each line", self.step.check(context(host)).fix)

    def test_subordinate_ranges_by_name_are_removed_only_for_this_account(self) -> None:
        for path, flag in ((SUBUID, "--del-subuids"), (SUBGID, "--del-subgids")):
            for owner in (ACCOUNT,):  # by name alone; the uid-keyed line is a person's
                with self.subTest(path=path, owner=owner):
                    host = AccountHost()
                    other = f"{ACCOUNT}-example:800000:4\n{UID}0:810000:9\n"
                    host.files[path] = other + f"{owner}:700000:3\n{owner}:720000:1\n"
                    inputs = context(host)
                    drift = self.step.check(inputs)
                    self.assertEqual(drift.disposition, Disposition.DRIFT)
                    self.assertIn(path, drift.detail)
                    self.assertEqual(host.mutations(), [])
                    announcement = self.step.apply(inputs)
                    self.assertEqual(host.mutations(), [
                        ("run", ("usermod", flag, "700000-700002", flag, "720000-720000", ACCOUNT)),
                    ])
                    self.assertEqual(host.files[path], other)
                    self.assertIn("Removed subordinate ranges", str(announcement))
                    self.assertIn("holds no subordinate range", str(announcement))
                    result = self.step.check(inputs)
                    self.assertEqual(result.disposition, Disposition.CONVERGED)
                    self.assertIn("holds no subordinate range", result.detail)
                    before = host.mutations()
                    self.assertIsNone(self.step.apply(inputs))
                    self.assertEqual(host.mutations(), before)

    def test_other_accounts_ranges_do_not_block_a_running_session_or_change_on_apply(self) -> None:
        host = AccountHost()
        host.process("41")
        for path in SUBID_FILES:
            host.files[path] = "fictitious-other:710000:8\n"
        self.assertEqual(self.step.check(context(host)).disposition, Disposition.CONVERGED)
        self.assertIsNone(self.step.apply(context(host)))
        self.assertEqual(host.mutations(), [])

    def test_busy_account_or_live_subordinate_id_refuses_before_any_write(self) -> None:
        for path in SUBID_FILES:
            for process in ("session", "manager", "uid", "gid", "supplementary", "outside slice"):
                with self.subTest(path=path, process=process):
                    host = AccountHost()
                    host.files[path] = f"{ACCOUNT}:710000:4\n"
                    host.tools.clear()
                    if process == "manager":
                        host.process("42", cgroup=f"/user.slice/user-{UID}.slice/user@{UID}.service/init.scope")
                    elif process == "session":
                        host.process("42")
                    elif process == "outside slice":
                        host.process("42", cgroup="/system.slice/fictitious.service")
                    else:
                        host.process(
                            "42",
                            uids=(1100, 1100, 710000 if process == "uid" else 1100, 1100),
                            gids=(1100, 710003 if process == "gid" else 1100, 1100, 1100),
                            groups=(710002,) if process == "supplementary" else (),
                        )
                    disable = f"sudo loginctl disable-linger {ACCOUNT}"
                    terminate = f"sudo loginctl terminate-user {ACCOUNT}"
                    retry = report.command("host provision --only dev-account")
                    self.assert_unfixable(host, "subordinate range", disable)
                    fix = self.step.check(context(host)).fix
                    self.assertLess(fix.index(disable), fix.index(terminate))
                    self.assertLess(fix.index(terminate), fix.index(retry))

    def test_bad_subordinate_file_refuses_before_account_creation(self) -> None:
        for path in SUBID_FILES:
            for denied in (True, False):
                with self.subTest(path=path, denied=denied):
                    host = fresh_host()
                    if denied:
                        host.read_errors[path] = PermissionError("fictitious denial")
                    else:
                        host.files[path] = "fictitious-other:bad:3\n"
                    self.assert_unfixable(host, path, path)

    def test_remove_after_groups_and_read_both_files_back_before_lingering(self) -> None:
        host = AccountHost()
        group = "example-observers"
        host.add_group(group)
        del host.files[LINGER]
        host.files[SUBUID] = f"{ACCOUNT}:710000:5\n"
        host.files[SUBGID] = f"{ACCOUNT}:720000:7\n"
        observed = mock.Mock(wraps=host)
        self.step.apply(context(observed))
        observed.assert_has_calls([
            mock.call.run(["gpasswd", "--delete", ACCOUNT, group]),
            mock.call.run(["usermod", "--del-subuids", "710000-710004", "--del-subgids", "720000-720006", ACCOUNT]),
            mock.call.read_text(SUBUID),
            mock.call.read_text(SUBGID),
            mock.call.run(["loginctl", "enable-linger", ACCOUNT]),
        ])

    def test_creation_reads_useradd_allocations_and_removes_before_lingering(self) -> None:
        host = AccountHost(present=False)
        host.allocations = {SUBUID: f"{ACCOUNT}:710000:3\n", SUBGID: f"{ACCOUNT}:720000:2\n"}
        observed = mock.Mock(wraps=host)
        self.step.apply(context(observed))
        observed.assert_has_calls([
            mock.call.run(list(useradd(UID))),
            mock.call.read_text(SUBUID),
            mock.call.read_text(SUBGID),
        ])
        removal = mock.call.run(["usermod", "--del-subuids", "710000-710002", "--del-subgids", "720000-720001", ACCOUNT])
        linger = mock.call.run(["loginctl", "enable-linger", ACCOUNT])
        self.assertLess(observed.mock_calls.index(mock.call.run(list(useradd(UID)))), observed.mock_calls.index(removal))
        self.assertLess(observed.mock_calls.index(removal), observed.mock_calls.index(linger))
        self.assertEqual(self.step.check(context(host)).disposition, Disposition.CONVERGED)
        before = host.mutations()
        self.assertIsNone(self.step.apply(context(host)))
        self.assertEqual(host.mutations(), before)

    def test_failed_removal_or_surviving_range_stops_before_lingering(self) -> None:
        for code in (0, 8):
            with self.subTest(code=code):
                host = AccountHost()
                del host.files[LINGER]
                host.files[SUBGID] = f"{ACCOUNT}:710000:3\n"
                removal = ("usermod", "--del-subgids", "710000-710002", ACCOUNT)
                host.fail(removal, code)
                with self.assertRaises(StepFailure) as failed:
                    self.step.apply(context(host))
                self.assertIn("usermod" if code else SUBGID, failed.exception.detail)
                self.assertIn("host provision --only dev-account", failed.exception.fix)
                self.assertEqual(host.mutations(), [("run", removal)])
                self.assertNotIn(LINGER, host.files)

    def test_lingering_is_enabled(self) -> None:
        host = AccountHost()
        del host.files[LINGER]
        self.assert_drift_and_repair(host, "lingering is not enabled")
        self.assertIn(LINGER, host.files)

    def test_missing_acl_tools_are_installed(self) -> None:
        for missing in ({"getfacl"}, {"setfacl"}, ACL_TOOLS):
            with self.subTest(missing=missing):
                host = AccountHost()
                host.tools.difference_update(missing)
                self.assert_drift_and_repair(host, "ACL tools missing")
                self.assertEqual(host.tools, ACL_TOOLS)
                self.assertIn(("apt-get", "install", "-y", "acl"), host.commands_run())

    def test_acl_reads_wait_for_account_and_tools(self) -> None:
        for host in (AccountHost(present=False), fresh_host(), AccountHost()):
            with self.subTest(account=ACCOUNT in host.users, tools=host.tools):
                if ACCOUNT in host.users:
                    host.tools.clear()
                self.assertEqual(self.step.check(context(host)).disposition, Disposition.DRIFT)
                self.assertFalse(any(command[0] in {"getfacl", "setpriv"} for command in host.commands_run()))

    def test_nondirectory_root_is_unfixable(self) -> None:
        for root in ROOTS:
            with self.subTest(root=root):
                host = AccountHost()
                host.stats[str(root)] = file_stat(0o644)
                self.assert_unfixable(host, str(root))

    def test_live_group_no_longer_in_database_is_unfixable(self) -> None:
        foreign_gid = GROUPS["example-observers"]
        for field in range(5):
            with self.subTest(field=field):
                host = AccountHost()
                gids = tuple(foreign_gid if index == field else GID for index in range(4))
                host.process("41", gids=gids, groups=(foreign_gid,) if field == 4 else ())
                self.assert_unfixable(host, str(foreign_gid), f"loginctl terminate-user {ACCOUNT}")

    def test_live_group_still_in_database_is_membership_drift_until_removed(self) -> None:
        host = AccountHost()
        group = "example-observers"
        host.add_group(group)
        host.process("41", groups=(GROUPS[group],))
        inputs = context(host)
        result = self.step.check(inputs)
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn(group, result.detail)
        self.assertEqual(host.calls.count(("listdir", "/proc")), 1)
        self.step.apply(inputs)
        self.assertNotIn(ACCOUNT, host.groups[group][1])
        self.assert_unfixable(host, str(GROUPS[group]), f"loginctl terminate-user {ACCOUNT}")
        host.pids.remove("41")
        self.assertEqual(self.step.check(inputs).disposition, Disposition.CONVERGED)

    def test_process_outside_its_user_slice_is_unfixable_for_every_uid_field(self) -> None:
        for field in range(4):
            for location in ("/system.slice/example.service", f"/user.slice/user-{UID}0.slice/example.scope"):
                with self.subTest(field=field, location=location):
                    host = AccountHost()
                    host.process("41", uids=tuple(UID if index == field else 1100 for index in range(4)), cgroup=location)
                    self.assert_unfixable(host, "outside its user slice", "another unused uid")

    def test_vanishing_process_is_skipped(self) -> None:
        for filename in ("status", "cgroup"):
            for error in (FileNotFoundError("gone"), ProcessLookupError("gone")):
                with self.subTest(filename=filename, error=type(error)):
                    host = AccountHost()
                    host.process("41", groups=(GROUPS["example-observers"],))
                    host.read_errors[f"/proc/41/{filename}"] = error
                    self.assertEqual(self.step.check(context(host)).disposition, Disposition.CONVERGED)
                    self.assertEqual(host.calls.count(("listdir", "/proc")), 1)

    def test_unreadable_process_is_unfixable(self) -> None:
        for filename in ("status", "cgroup"):
            with self.subTest(filename=filename):
                host = AccountHost()
                host.process("41")
                host.read_errors[f"/proc/41/{filename}"] = PermissionError("fictitious denied read")
                self.assert_unfixable(host, "process 41", "/proc")

    def test_missing_entry_is_drift_even_when_traversal_would_succeed(self) -> None:
        for root in ROOTS:
            with self.subTest(root=root):
                host = AccountHost()
                del host.acls[str(root)][f"user:{UID}"]
                inputs = context(host)
                self.assertEqual(host.run(traversal(root)).returncode, 0)
                host.runs.clear()
                result = self.step.check(inputs)
                self.assertEqual(result.disposition, Disposition.DRIFT, result)
                self.assertIn(str(root), result.detail)
                self.assertNotIn(traversal(root), host.commands_run())
                host.runs.clear()
                self.step.apply(inputs)
                commands = host.commands_run()
                self.assertLess(commands.index(acl_write(root)), commands.index(traversal(root)))
                self.assertEqual(host.acls[str(root)][f"user:{UID}"], "---")
                self.assertEqual(self.step.check(inputs).disposition, Disposition.CONVERGED)

    def test_entry_granting_any_permission_is_drift(self) -> None:
        for permissions in ("r--", "-w-", "--x", "rw-", "r-x", "-wx", "rwx"):
            with self.subTest(permissions=permissions):
                host = AccountHost()
                host.acls[str(ROOTS[0])][f"user:{UID}"] = permissions
                self.assert_drift_and_repair(host, str(ROOTS[0]))
                self.assertEqual(host.acls[str(ROOTS[0])][f"user:{UID}"], "---")

    def test_successful_traversal_with_correct_entry_is_unfixable(self) -> None:
        for root in ROOTS:
            with self.subTest(root=root):
                host = AccountHost()
                host.replies[traversal(root)] = subprocess.CompletedProcess(list(traversal(root)), 0, "", "")
                self.assert_unfixable(host, str(root), "overriding the ACL")

    @unittest.skipIf(os.geteuid() == 0, "root enters every directory")
    def test_probe_reads_only_a_permission_error_as_refused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            closed = Path(directory) / "closed"
            closed.mkdir(mode=0o000)
            for root, code in ((Path(directory), 0), (closed, errno.EACCES), (Path(directory) / "absent", 1)):
                with self.subTest(root=root.name):
                    result = subprocess.run(
                        [sys.executable, "-I", "-c", devaccount._TRAVERSAL_PROBE, str(root)],
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(result.returncode, code, result.stderr)

    def test_probe_failure_in_check_is_unfixable(self) -> None:
        for code in (1, 2, 126, 127, -9):
            with self.subTest(code=code):
                host = AccountHost()
                host.fail(traversal(ROOTS[0]), code)
                self.assert_unfixable(host, f"exited {code}", "traversal probe")

    def test_probe_failure_after_entry_write_raises(self) -> None:
        for code in (0, 1, 2, 126, 127, -9):
            with self.subTest(code=code):
                host = AccountHost()
                root = ROOTS[0]
                del host.acls[str(root)][f"user:{UID}"]
                host.fail(traversal(root), code)
                inputs = context(host)
                self.assertEqual(self.step.check(inputs).disposition, Disposition.DRIFT)
                with self.assertRaises(StepFailure) as failure:
                    self.step.apply(inputs)
                self.assertIn(str(root), failure.exception.detail)
                self.assertIn("host provision --only dev-account", failure.exception.fix)
                commands = host.commands_run()
                self.assertLess(commands.index(acl_write(root)), commands.index(traversal(root)))

    def test_acl_write_keeps_other_entries_and_existing_mask(self) -> None:
        host = AccountHost()
        host.acls[str(ROOTS[0])] = ACL_BASE | {"user:4242": "rwx", "group:4243": "rw-", "mask:": "r--"}
        host.acls[str(ROOTS[1])] = dict(ACL_BASE)
        before = {root: dict(entries) for root, entries in host.acls.items()}
        self.step.apply(context(host))
        self.assertEqual(host.mutations(), [("run", acl_write(root)) for root in ROOTS])
        for root in ROOTS:
            with self.subTest(root=root):
                entries = before[str(root)]
                expected = entries | {f"user:{UID}": "---", "mask:": entries.get("mask:", entries["group:"])}
                self.assertEqual(host.acls[str(root)], expected)
                self.assertIn(acl_read(root), host.commands_run())
        self.assertEqual(self.step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_apply_mutates_in_order(self) -> None:
        host = fresh_host()
        self.step.apply(context(host))
        self.assertEqual(host.mutations(), [
            ("run", ("apt-get", "update")),
            ("run", ("apt-get", "install", "-y", "acl")),
            ("run", ("groupadd", "--gid", str(GID), ACCOUNT)),
            ("run", useradd(UID)),
            ("run", ("passwd", "--lock", ACCOUNT)),
            *[("run", ("gpasswd", "--delete", ACCOUNT, group)) for group in sorted(GROUPS)],
            ("mkdir", (str(HOME), 0o750, False, True)),
            ("chown", (str(HOME), UID, GID)),
            ("chmod", (str(HOME), 0o750)),
            ("run", ("loginctl", "enable-linger", ACCOUNT)),
            *[("run", acl_write(root)) for root in ROOTS],
        ])
        self.assertEqual(self.step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_unfixable_findings_precede_drift_and_all_mutation(self) -> None:
        host = AccountHost()
        host.tools.clear()
        host.password = "P"
        host.stats[str(ROOTS[1])] = file_stat(0o644)
        self.assert_unfixable(host, str(ROOTS[1]))
        host = AccountHost()
        host.password = "P"
        host.add_group("example-observers")
        del host.acls[str(ROOTS[0])][f"user:{UID}"]
        host.replies[traversal(ROOTS[1])] = subprocess.CompletedProcess(list(traversal(ROOTS[1])), 0, "", "")
        self.assert_unfixable(host, str(ROOTS[1]))

    def test_failed_apply_child_raises_with_fix(self) -> None:
        for command in (
            ("apt-get", "update"),
            ("apt-get", "-s", "install", "-y", "acl"),
            ("apt-get", "install", "-y", "acl"),
            ("groupadd", "--gid", str(GID), ACCOUNT),
            useradd(UID),
            ("passwd", "--lock", ACCOUNT),
            ("gpasswd", "--delete", ACCOUNT, sorted(GROUPS)[0]),
            ("loginctl", "enable-linger", ACCOUNT),
            *(acl_write(root) for root in ROOTS),
        ):
            with self.subTest(command=command):
                host = fresh_host()
                host.fail(command)
                with self.assertRaises(StepFailure) as failure:
                    self.step.apply(context(host))
                self.assertIn(command[0], failure.exception.detail)
                self.assertIn("host provision --only dev-account", failure.exception.fix)
                self.assertEqual(host.commands_run().count(command), 1)

    def test_failed_read_child_refuses_before_writes(self) -> None:
        for command in (
            ("which", "getfacl"), ("which", "setfacl"), ("getent", "passwd"), ("getent", "group"),
            ("passwd", "--status", ACCOUNT), *(acl_read(root) for root in ROOTS),
        ):
            with self.subTest(command=command):
                host = AccountHost()
                host.fail(command)
                self.assert_unfixable(host, command[0])

    def test_second_apply_makes_no_mutating_calls(self) -> None:
        host = fresh_host()
        inputs = context(host)
        self.step.apply(inputs)
        self.assertEqual(self.step.check(inputs).disposition, Disposition.CONVERGED)
        before = host.mutations()
        self.assertIsNone(self.step.apply(inputs))
        self.assertEqual(host.mutations(), before)

    def test_announcement_names_both_roots_and_removed_groups(self) -> None:
        host = fresh_host()
        announcement = self.step.apply(context(host))
        self.assertIsNotNone(announcement)
        assert announcement is not None
        for word in (ACCOUNT, *(str(root) for root in ROOTS), *GROUPS):
            self.assertIn(word, announcement)
        self.assertIn("Running sessions keep those groups until they end", announcement)
        self.assertIn("set up its development seat", announcement)

    def test_uid_is_lowest_clear_of_records_and_all_live_uid_and_gid_fields(self) -> None:
        host = AccountHost(present=False)
        host.groups["example-reserved"] = (1001, set())
        host.process("41", uids=(1002, 1003, 1004, 1005), gids=(1006, 1007, 1008, 1009), groups=(1010,))
        inputs = context(host)
        self.step.apply(inputs)
        user = host.users[ACCOUNT]
        self.assertEqual((user.uid, user.gid), (1011, 1011))
        self.assertEqual(host.groups[ACCOUNT], (1011, set()))
        self.assertEqual(self.step.check(inputs).disposition, Disposition.CONVERGED)
