"""The runner daemon's findings and convergence over the host seam."""

import json
import os
import stat
import subprocess
import unittest
from collections.abc import Callable, Mapping
from typing import Any
from unittest.mock import patch

from test_host_steps import FakeHost, context, directory_stat

from gideon.host.steps import CheckResult, Disposition, PasswdEntry, StepFailure
from gideon.host.steps import runnerdaemon as daemon
from gideon.host.sysio import Command, PathLike

ACCOUNT = PasswdEntry(987, 986, "/home/gh-runner", "/usr/sbin/nologin")
RUNTIME = f"/run/user/{ACCOUNT.uid}"
ENDPOINT = f"unix://{RUNTIME}/docker.sock"
LINGER = "/var/lib/systemd/linger/gh-runner"
DAEMON_FILE = f"{ACCOUNT.home}/.config/docker/daemon.json"
UNIT_FILE = f"{ACCOUNT.home}/.config/systemd/user/docker.service"
DAEMON_TEXT = json.dumps({"data-root": daemon.STORE_DIRECTORY}, indent=2) + "\n"
UNIT_TEXT = daemon.DOCKER_UNIT
PACKAGES = {"uidmap", "docker-ce-rootless-extras"}
USER = ("runuser", "-u", "gh-runner", "--")
MANAGER = ("systemctl", "--user", "--machine=gh-runner@.host")
START = (*MANAGER, "--no-block", "start", "docker.service")
RESTART = (*MANAGER, "--no-block", "restart", "docker.service")
RELOAD = (*MANAGER, "daemon-reload")
ENABLE = (*MANAGER, "enable", "docker.service")
INFO = (*USER, "docker", f"--context={daemon.CONTEXT_NAME}", "info", "--format", "{{json .}}")
DIRECTORIES = (".config", ".config/docker", ".config/systemd", ".config/systemd/user")
PARTS = ["packages", "subordinate-range", "linger", "store", *DIRECTORIES, "daemon-file", "user-unit", "context", "answer", "restart-owed"]


def good_info() -> dict[str, Any]:
    return {
        "SecurityOptions": ["name=seccomp,profile=builtin", "name=rootless"],
        "DockerRootDir": daemon.STORE_DIRECTORY,
        "Driver": "overlayfs",
        "CgroupDriver": "systemd",
        "RegistryConfig": {"InsecureRegistryCIDRs": ["127.0.0.0/8", "::1/128"]},
    }


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class DaemonHost(FakeHost):
    """Simulate user-owned files, systemd jobs, and Docker context state."""

    def __init__(self, *, fresh: bool = False) -> None:
        super().__init__(files={
            "/etc/subuid": "fictitious-a:200000:65536\n",
            "/etc/subgid": "fictitious-b:300000:65536\n",
        })
        self.packages = set() if fresh else set(PACKAGES)
        self.home_files = {} if fresh else {DAEMON_FILE: DAEMON_TEXT, UNIT_FILE: UNIT_TEXT}
        self.home_metadata = dict.fromkeys(self.home_files, (ACCOUNT.uid, ACCOUNT.gid, stat.S_IFREG | 0o600, 1))
        if not fresh:
            self.home_metadata.update(dict.fromkeys(
                (f"{ACCOUNT.home}/{path}" for path in DIRECTORIES),
                (ACCOUNT.uid, ACCOUNT.gid, stat.S_IFDIR | 0o700, 1),
            ))
        self.linger = not fresh
        self.runtime = not fresh
        self.enabled = not fresh
        self.active = not fresh
        self.pid = 0 if fresh else 41
        self.started = 2
        self.reload = False
        self.reload_sticks = False
        self.endpoint = None if fresh else ENDPOINT
        self.current = "default"
        self.info = good_info()
        self.info_exit = 0
        self.info_stall = False
        self.info_after_restart: dict[str, Any] | None = None
        self.clock = Clock()
        self.show_delay = 0
        self.activating_once = False
        self.show_stall = False
        self.request_time = 0.0
        self.request_stall = False
        self.pending = False
        self.runtime_delay = 0
        self.refuse_command: tuple[str, ...] | None = None
        self.mutations: list[tuple[str, ...]] = []
        self.events: list[tuple[str, ...]] = []
        self.timeouts: list[tuple[tuple[str, ...], float | None]] = []
        if not fresh:
            for path in ("/etc/subuid", "/etc/subgid"):
                self.files[path] += f"{ACCOUNT.uid}:400000:65536\n"
            self.stats[daemon.STORE_DIRECTORY] = directory_stat(0o755, ACCOUNT.uid, ACCOUNT.gid)

    def exists(self, path: PathLike) -> bool:
        key = os.fspath(path)
        self._root_path(key)
        if key == LINGER:
            return self.linger
        if key == RUNTIME:
            if self.linger and self.runtime_delay:
                self.runtime_delay -= 1
            elif self.linger:
                self.runtime = True
            return self.runtime
        return super().exists(path)

    @staticmethod
    def _root_path(path: PathLike) -> None:
        assert not os.fspath(path).startswith(ACCOUNT.home), f"root touched {path}"

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        self._root_path(path)
        return super().read_text(path, encoding=encoding)

    def write_text(self, path: PathLike, text: str, *, encoding: str = "utf-8", mode: int = 0o644) -> None:
        self._root_path(path)
        raise AssertionError("host file writes must be through the intended commands")

    def stat(self, path: PathLike) -> os.stat_result:
        self._root_path(path)
        raise AssertionError("the store must be read with lstat")

    def lstat(self, path: PathLike) -> os.stat_result:
        self._root_path(path)
        assert path == daemon.STORE_DIRECTORY
        self.events.append(("lstat", os.fspath(path)))
        return super().stat(path)

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        self._root_path(path)
        assert path == daemon.STORE_DIRECTORY
        self.mutations.append(("mkdir", os.fspath(path)))
        self.stats[os.fspath(path)] = directory_stat(mode)

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        self._root_path(path)
        assert path == daemon.STORE_DIRECTORY
        self.mutations.append(("chown", os.fspath(path)))
        previous = self.stats[os.fspath(path)]
        assert stat.S_ISDIR(previous.st_mode)
        self.stats[os.fspath(path)] = directory_stat(stat.S_IMODE(previous.st_mode), uid, gid)

    def run(
        self, argv: Command, *, check: bool = False, input: str | None = None,
        cwd: PathLike | None = None, env: Mapping[str, str] | None = None,
        timeout: float | None = None, passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(argv)
        self.runs.append((command, cwd, env))
        self.timeouts.append((command, timeout))
        self.events.append(command)
        if command == self.refuse_command:
            code, output = 127, ""
        elif command[:len(USER)] == USER:
            assert env is not None and env["XDG_RUNTIME_DIR"] == RUNTIME
            assert "DOCKER_HOST" not in env and "DOCKER_CONTEXT" not in env
            if command == INFO and self.info_stall:
                assert timeout is not None
                self.clock.sleep(timeout)
                raise subprocess.TimeoutExpired(command, timeout)
            code, output = self.user_command(command[len(USER):], input)
        elif command[:len(MANAGER)] == MANAGER:
            code, output = self.manager_command(command, timeout)
        else:
            for word in command:
                self._root_path(word)
            code, output = self.root_command(command)
        if check and code:
            raise subprocess.CalledProcessError(code, command, output)
        return subprocess.CompletedProcess(command, code, output, "")

    def root_command(self, command: tuple[str, ...]) -> tuple[int, str]:
        match command:
            case ("dpkg-query", "-W", _, package):
                return (0, "install ok installed fictitious-version\n") if package in self.packages else (1, "")
            case ("apt-get", "update") | ("apt-get", "-s", "install", "-y", *_):
                self.mutations.append(command)
            case ("apt-get", "install", "-y", *packages):
                assert not (self.packages & set(packages))
                self.packages.update(packages)
                self.mutations.append(command)
            case ("usermod", *args, "gh-runner"):
                for flag, value in zip(args[::2], args[1::2], strict=True):
                    path = {"--add-subuids": "/etc/subuid", "--add-subgids": "/etc/subgid"}[flag]
                    first, last = map(int, value.split("-"))
                    self.files[path] = self.files.get(path, "") + f"gh-runner:{first}:{last - first + 1}\n"
                self.mutations.append(command)
            case ("loginctl", "enable-linger", "gh-runner"):
                self.linger = True
                self.mutations.append(command)
            case _:
                raise AssertionError(f"unexpected root command: {command}")
        return 0, ""

    def user_command(self, command: tuple[str, ...], input: str | None) -> tuple[int, str]:
        match command:
            case ("test", "-e", path):
                return (0 if path in self.home_metadata and not stat.S_ISLNK(self.home_metadata[path][2]) else 1), ""
            case ("test", "-L", path):
                return (0 if path in self.home_metadata and stat.S_ISLNK(self.home_metadata[path][2]) else 1), ""
            case ("stat", "--format=%u %g %f %y", "--", path):
                uid, gid, mode, second = self.home_metadata[path]
                return 0, f"{uid} {gid} {mode:x} 2026-01-01 00:00:{second:02d}.000000000 +0000\n"
            case ("cat", "--", path):
                return 0, self.home_files[path]
            case ("install", "-d", "-m", "0700", path):
                assert path not in self.home_metadata
                self.home_metadata[path] = (ACCOUNT.uid, ACCOUNT.gid, stat.S_IFDIR | 0o700, self.started + 1)
                self.mutations.append((*USER, *command))
            case ("chmod", "0700", "--", path):
                uid, gid, mode, second = self.home_metadata[path]
                assert stat.S_ISDIR(mode) and (uid, gid) == (ACCOUNT.uid, ACCOUNT.gid)
                self.home_metadata[path] = (uid, gid, stat.S_IFDIR | 0o700, second)
                self.mutations.append((*USER, *command))
            case ("/usr/bin/python3", "-I", "-c", program, path):
                assert input is not None and program == daemon.WRITER_PROGRAM
                mode = 0o600
                self.home_files[path] = input
                self.home_metadata[path] = (ACCOUNT.uid, ACCOUNT.gid, stat.S_IFREG | mode, self.started + 1)
                if path == UNIT_FILE:
                    self.reload = True
                self.mutations.append((*USER, *command))
            case ("docker", "--context=default", "context", "ls", "--format", "{{.Name}}"):
                return 0, "default\n" + (f"{daemon.CONTEXT_NAME}\n" if self.endpoint is not None else "")
            case ("docker", "--context=default", "context", "inspect", name, "--format", "{{.Endpoints.docker.Host}}"):
                assert name == daemon.CONTEXT_NAME and self.endpoint is not None
                return 0, self.endpoint + "\n"
            case ("docker", "context", "show"):
                return 0, self.current + "\n"
            case ("docker", "--context=default", "context", ("create" | "update") as verb, name, "--docker", endpoint):
                assert name == daemon.CONTEXT_NAME
                assert (verb == "create") == (self.endpoint is None)
                self.endpoint = endpoint.removeprefix("host=")
                self.mutations.append((*USER, *command))
            case ("docker", "--context=default", "context", "use", "default"):
                self.current = "default"
                self.mutations.append((*USER, *command))
            case ("docker", _, "info", "--format", "{{json .}}"):
                assert (*USER, *command) == INFO
                assert self.active and self.pid and self.endpoint == ENDPOINT
                return self.info_exit, json.dumps(self.info)
            case _:
                raise AssertionError(f"unexpected user command: {command}")
        return 0, ""

    def manager_command(self, command: tuple[str, ...], timeout: float | None) -> tuple[int, str]:
        assert self.runtime
        if command[len(MANAGER)] == "show":
            if self.pending:
                if self.show_stall:
                    assert timeout is not None
                    self.clock.sleep(timeout)
                    raise subprocess.TimeoutExpired(command, timeout)
                if self.show_delay:
                    self.show_delay -= 1
                else:
                    self.pending = False
                    self.pid += 1
                    self.started += 3
                    self.active = not self.activating_once
                    if self.info_after_restart is not None:
                        self.info = self.info_after_restart
                        self.info_exit = 0
                        self.info_stall = False
            elif self.activating_once and not self.active and self.pid:
                self.active = True
                self.activating_once = False
            self.events.append(("unit-state", str(self.pid), str(self.active)))
            return 0, (
                f"LoadState={'loaded' if UNIT_FILE in self.home_files else 'not-found'}\n"
                f"ActiveState={'active' if self.active else 'inactive'}\nMainPID={self.pid}\n"
                f"UnitFileState={'enabled' if self.enabled else 'disabled'}\n"
                f"NeedDaemonReload={'yes' if self.reload else 'no'}\n"
                f"ExecMainStartTimestamp=Thu 2026-01-01 00:00:{self.started:02d}.000000 UTC\n"
            )
        self.mutations.append(command)
        if command == RELOAD:
            self.reload = self.reload_sticks
        elif command == ENABLE:
            self.enabled = True
        elif command in (START, RESTART):
            assert timeout is not None and timeout > 0
            assert (command == RESTART) == bool(self.pid)
            if self.request_stall:
                self.clock.sleep(timeout)
                raise subprocess.TimeoutExpired(command, timeout)
            self.clock.sleep(self.request_time)
            self.pending = True
        else:
            raise AssertionError(f"unexpected systemctl command: {command}")
        return 0, ""


class SubordinateRangeReader(unittest.TestCase):
    def test_absent_file_is_empty(self) -> None:
        for path in daemon.SUBID_FILES:
            with self.subTest(path=path):
                self.assertEqual(daemon.read_subordinate_ranges(FakeHost(), path), [])

    def test_keeps_every_owner_and_returns_inclusive_endpoints_in_file_order(self) -> None:
        path = daemon.SUBID_FILES[0]
        host = FakeHost(files={path: "invented-one:700000:3\n\n8123:600000:1\ninvented-two:900000:9\n"})
        self.assertEqual(daemon.read_subordinate_ranges(host, path), [
            daemon.SubordinateRange("invented-one", 700000, 700002),
            daemon.SubordinateRange("8123", 600000, 600000),
            daemon.SubordinateRange("invented-two", 900000, 900008),
        ])

    def test_invalid_record_after_a_valid_one_refuses_the_whole_file(self) -> None:
        path = daemon.SUBID_FILES[1]
        for line in ("missing", "a:b:4", ":42:1", "a:-1:2", "a:100:0", "a:4294967294:2", "a:2:3:4"):
            with self.subTest(line=line):
                host = FakeHost(files={path: f"invented-one:700000:3\n{line}\n"})
                with self.assertRaisesRegex(ValueError, f"invalid subordinate range in {path}"):
                    daemon.read_subordinate_ranges(host, path)

    def test_unreadable_file_reports_its_path(self) -> None:
        path = daemon.SUBID_FILES[0]
        host = FakeHost()
        with (
            patch.object(host, "read_text", side_effect=PermissionError("fictitious denial")),
            self.assertRaisesRegex(ValueError, f"cannot read {path}"),
        ):
            daemon.read_subordinate_ranges(host, path)


class RunnerDaemonTests(unittest.TestCase):
    def readings(self, host: DaemonHost, busy: Callable[[], bool | CheckResult] = lambda: False) -> dict[str, CheckResult]:
        return dict(daemon.check(context(host), ACCOUNT, busy))

    def converge(self, host: DaemonHost, busy: Callable[[], bool | CheckResult] = lambda: False) -> None:
        daemon.converge(context(host), ACCOUNT, busy, clock=host.clock, sleep=host.clock.sleep)

    def assert_converged(self, host: DaemonHost) -> None:
        findings = self.readings(host)
        self.assertEqual(list(findings), PARTS)
        self.assertTrue(all(result.disposition == Disposition.CONVERGED for result in findings.values()), findings)

    def assert_finding(self, host: DaemonHost, part: str, disposition: Disposition = Disposition.DRIFT, *, busy: bool = False) -> CheckResult:
        finding = self.readings(host, lambda: busy)[part]
        self.assertEqual(finding.disposition, disposition, finding)
        self.assertTrue(finding.fix)
        return finding

    def test_fresh_daemon_converges_each_absent_part_without_asking_about_jobs(self) -> None:
        host = DaemonHost(fresh=True)
        host.runtime_delay = 3
        findings = self.readings(host)
        self.assertEqual(list(findings), PARTS)
        for part in PARTS[:-1]:
            self.assertEqual(findings[part].disposition, Disposition.DRIFT, part)
            self.assertTrue(findings[part].fix, part)
        self.assertEqual(findings["restart-owed"].disposition, Disposition.CONVERGED)
        self.assertEqual(host.mutations, [])

        def no_job_read() -> bool:
            self.fail("first start must not ask whether a job runs")

        original_lines = dict(host.files)
        self.converge(host, no_job_read)
        self.assert_converged(host)
        self.assertEqual(host.home_files, {DAEMON_FILE: DAEMON_TEXT, UNIT_FILE: UNIT_TEXT})
        self.assertEqual(stat.S_IMODE(host.stats[daemon.STORE_DIRECTORY].st_mode), 0o700)
        expected_start = max(int(line.split(":")[1]) + int(line.split(":")[2]) for line in original_lines.values())
        for path, original in original_lines.items():
            self.assertEqual(host.files[path], original + f"gh-runner:{expected_start}:65536\n")
        rehearsal = next(call for call in host.mutations if call[:3] == ("apt-get", "-s", "install"))
        install = next(call for call in host.mutations if call[:2] == ("apt-get", "install"))
        self.assertEqual(set(install[3:]), PACKAGES)
        self.assertLess(host.mutations.index(rehearsal), host.mutations.index(install))
        self.assertIn(START, host.mutations)
        self.assertIn(RELOAD, host.mutations)
        self.assertNotIn(RESTART, host.mutations)
        self.assertEqual(host.current, "default")
        self.assertGreater(host.clock.now, 0)

    def test_converged_run_has_no_writes_or_restart(self) -> None:
        host = DaemonHost()
        self.assert_converged(host)
        self.converge(host, lambda: self.fail("converged daemon does not need a job read"))
        self.assertEqual(host.mutations, [])

    def test_only_absent_package_installed_and_store_owner_repaired(self) -> None:
        host = DaemonHost()
        host.packages.remove("uidmap")
        host.stats[daemon.STORE_DIRECTORY] = directory_stat(0o755)
        self.assert_finding(host, "packages")
        self.assert_finding(host, "store")
        self.converge(host)
        self.assert_converged(host)
        self.assertIn(("apt-get", "install", "-y", "uidmap"), host.mutations)
        self.assertNotIn(RESTART, host.mutations)
        self.assertEqual(stat.S_IMODE(host.stats[daemon.STORE_DIRECTORY].st_mode), 0o755)

    def test_short_or_overlapping_subordinate_range_is_unfixable_without_writes(self) -> None:
        for text in ("gh-runner:400000:12\n", "gh-runner:300001:65536\n"):
            with self.subTest(text=text):
                host = DaemonHost()
                host.files["/etc/subuid"] = text
                reading = self.assert_finding(host, "subordinate-range", Disposition.UNFIXABLE)
                self.assertIn("/etc/subuid", reading.fix)
                self.assertIn("/etc/subgid", reading.fix)
                with self.assertRaises(StepFailure):
                    self.converge(host)
                self.assertEqual(host.mutations, [])

    def test_missing_only_one_range_preserves_existing_lines(self) -> None:
        host = DaemonHost()
        host.files["/etc/subgid"] = "fictitious-b:300000:65536\n"
        original_uid = host.files["/etc/subuid"]
        self.assert_finding(host, "subordinate-range")
        self.converge(host)
        self.assert_converged(host)
        self.assertEqual(host.files["/etc/subuid"], original_uid)
        self.assertEqual(host.files["/etc/subgid"], "fictitious-b:300000:65536\ngh-runner:465536:65536\n")

    def test_store_link_and_regular_file_refused(self) -> None:
        for kind in (stat.S_IFLNK, stat.S_IFREG):
            with self.subTest(kind=kind):
                host = DaemonHost()
                host.stats[daemon.STORE_DIRECTORY] = os.stat_result((kind | 0o700, 0, 0, 1, ACCOUNT.uid, ACCOUNT.gid, 0, 0, 0, 0))
                self.assert_finding(host, "store", Disposition.UNFIXABLE)
                with self.assertRaises(StepFailure):
                    self.converge(host)
                self.assertEqual(host.mutations, [])

    def test_home_directories_are_checked_and_repaired_as_account(self) -> None:
        for relative in DIRECTORIES:
            with self.subTest(relative=relative):
                host = DaemonHost()
                path = f"{ACCOUNT.home}/{relative}"
                host.home_metadata[path] = (ACCOUNT.uid, ACCOUNT.gid, stat.S_IFDIR | 0o755, 1)
                self.assert_finding(host, relative)
                self.converge(host)
                self.assert_converged(host)
                self.assertEqual(host.mutations, [(*USER, "chmod", "0700", "--", path)])

    def test_foreign_home_directories_and_links_refuse_before_writes(self) -> None:
        for relative in DIRECTORIES:
            for uid, gid, kind in ((0, 0, stat.S_IFDIR), (ACCOUNT.uid, ACCOUNT.gid, stat.S_IFLNK), (ACCOUNT.uid, ACCOUNT.gid, stat.S_IFREG)):
                with self.subTest(relative=relative, kind=kind, uid=uid):
                    host = DaemonHost()
                    path = f"{ACCOUNT.home}/{relative}"
                    host.home_metadata[path] = (uid, gid, kind | 0o700, 1)
                    self.assert_finding(host, relative, Disposition.UNFIXABLE)
                    with self.assertRaises(StepFailure):
                        self.converge(host)
                    self.assertEqual(host.mutations, [])
                    self.assertFalse(any(cmd[-1].startswith(path + "/") for cmd, _, _ in host.runs if cmd[:len(USER)] == USER))

    def test_files_compared_whole_and_repaired_as_account(self) -> None:
        for path, extra, part in ((DAEMON_FILE, json.dumps({**json.loads(DAEMON_TEXT), "insecure-registries": []}, indent=2) + "\n", "daemon-file"), (UNIT_FILE, UNIT_TEXT + "# fictitious extra\n", "user-unit")):
            with self.subTest(path=path):
                host = DaemonHost()
                host.home_files[path] = extra
                self.assert_finding(host, part)
                self.converge(host)
                self.assert_converged(host)
                self.assertEqual(host.home_files, {DAEMON_FILE: DAEMON_TEXT, UNIT_FILE: UNIT_TEXT})
                self.assertEqual(host.mutations.count(RESTART), 1)
                self.assertEqual(RELOAD in host.mutations, path == UNIT_FILE)
                if path == UNIT_FILE:
                    self.assertLess(host.mutations.index(RELOAD), host.mutations.index(RESTART))

    def test_file_mode_and_owner_drift_are_repaired(self) -> None:
        host = DaemonHost()
        host.home_metadata[DAEMON_FILE] = (ACCOUNT.uid, ACCOUNT.gid, stat.S_IFREG | 0o644, 1)
        host.home_metadata[UNIT_FILE] = (0, 0, stat.S_IFREG | 0o600, 1)
        self.assert_finding(host, "daemon-file")
        self.assert_finding(host, "user-unit")
        self.converge(host)
        self.assert_converged(host)
        self.assertIn(RELOAD, host.mutations)
        self.assertEqual(host.mutations.count(RESTART), 1)

    def test_context_endpoint_and_current_context_corrected(self) -> None:
        host = DaemonHost()
        host.endpoint = "unix:///fictitious/docker.sock"
        host.current = daemon.CONTEXT_NAME
        self.assert_finding(host, "context")
        self.converge(host)
        self.assert_converged(host)
        self.assertEqual(host.endpoint, ENDPOINT)
        self.assertEqual(host.current, "default")
        self.assertIn((*USER, "docker", "--context=default", "context", "use", "default"), host.mutations)

    def test_current_context_alone_reset_without_restart(self) -> None:
        host = DaemonHost()
        host.current = daemon.CONTEXT_NAME
        self.assert_finding(host, "context")
        self.converge(host)
        self.assert_converged(host)
        self.assertNotIn(RESTART, host.mutations)

    def test_disabled_unit_enabled_without_restart(self) -> None:
        host = DaemonHost()
        host.enabled = False
        self.assert_finding(host, "user-unit")
        self.converge(host)
        self.assert_converged(host)
        self.assertEqual(host.mutations, [ENABLE])

    def test_each_wrong_info_field_one_restart_then_failure_naming_field(self) -> None:
        for field, value in (("SecurityOptions", []), ("SecurityOptions", None), ("DockerRootDir", "/fictitious/store"), ("Driver", "native"), ("CgroupDriver", "cgroupfs"), ("RegistryConfig", {"InsecureRegistryCIDRs": []}), ("RegistryConfig", None)):
            with self.subTest(field=field):
                host = DaemonHost()
                host.info[field] = value
                self.assertIn(field, self.assert_finding(host, "answer").detail)
                with self.assertRaises(StepFailure) as failure:
                    self.converge(host)
                self.assertIn(field, failure.exception.detail)
                self.assertIn("journalctl --user", failure.exception.fix)
                self.assertEqual(host.mutations, [RESTART])

    def test_nonanswer_restarted_once_and_reread(self) -> None:
        host = DaemonHost()
        host.info_exit = 1  # Even plausible stdout from a failed command is a failed reading.
        host.info_after_restart = good_info()
        self.assert_finding(host, "answer")
        self.converge(host)
        self.assert_converged(host)
        self.assertEqual(host.mutations, [RESTART])

    def test_info_timeout_is_drift_and_one_restart_can_repair_it(self) -> None:
        host = DaemonHost()
        host.info_stall = True
        host.info_after_restart = good_info()
        self.assert_finding(host, "answer")
        self.converge(host)
        self.assert_converged(host)
        self.assertEqual(host.mutations, [RESTART])

    def test_runtime_wait_is_bounded(self) -> None:
        host = DaemonHost(fresh=True)
        host.runtime_delay = 1000
        with self.assertRaises(StepFailure) as failure:
            self.converge(host)
        self.assertIn("deadline", failure.exception.detail)
        self.assertNotIn(START, host.mutations)
        self.assertNotIn(RESTART, host.mutations)
        self.assertGreater(host.clock.now, 0)

    def test_busy_restart_refused_before_writes_and_idle_retry(self) -> None:
        for path, part in ((DAEMON_FILE, "daemon-file"), (UNIT_FILE, "user-unit")):
            with self.subTest(path=path):
                host = DaemonHost()
                host.home_files[path] = "fictitious drift\n"
                reading = self.assert_finding(host, part, Disposition.PENDING_INPUT, busy=True)
                self.assertIn("Wait for the running job", reading.fix)
                with self.assertRaises(StepFailure) as failure:
                    self.converge(host, lambda: True)
                self.assertEqual(failure.exception.fix, reading.fix)
                self.assertEqual(host.mutations, [])
                self.assertTrue(host.active)
                self.assertEqual(host.home_files[path], "fictitious drift\n")
                self.converge(host)
                self.assert_converged(host)
                self.assertEqual(host.mutations.count(RESTART), 1)

    def test_interrupted_write_or_reload_detected_even_with_correct_info(self) -> None:
        for path, reload in ((DAEMON_FILE, False), (UNIT_FILE, True), (UNIT_FILE, False), (None, True)):
            with self.subTest(path=path, reload=reload):
                host = DaemonHost()
                host.reload = reload
                if path:
                    host.home_metadata[path] = (ACCOUNT.uid, ACCOUNT.gid, stat.S_IFREG | 0o600, 3)
                finding = self.assert_finding(host, "restart-owed")
                self.assertIn("has not restarted since its files changed", finding.detail)
                self.assert_finding(host, "restart-owed", Disposition.PENDING_INPUT, busy=True)
                with self.assertRaises(StepFailure):
                    self.converge(host, lambda: True)
                self.assertEqual(host.mutations, [])
                self.assertEqual(host.pid, 41)
                self.converge(host)
                self.assertEqual(host.mutations, [RELOAD, RESTART] if reload else [RESTART])
                self.assert_converged(host)
                self.assertFalse(host.reload)

    def test_reload_report_must_clear(self) -> None:
        host = DaemonHost()
        host.reload = host.reload_sticks = True
        with self.assertRaises(StepFailure) as failure:
            self.converge(host)
        self.assertIn("daemon-reload", failure.exception.detail)
        self.assertEqual(host.mutations, [RELOAD, RESTART])

    def test_busy_wrong_answer_refused_without_restart(self) -> None:
        host = DaemonHost()
        host.info["Driver"] = "native"
        self.assert_finding(host, "answer", Disposition.PENDING_INPUT, busy=True)
        with self.assertRaises(StepFailure):
            self.converge(host, lambda: True)
        self.assertEqual(host.mutations, [])

    def test_start_and_restart_wait_for_new_active_process_before_reading_info(self) -> None:
        for fresh in (True, False):
            with self.subTest(fresh=fresh):
                host = DaemonHost(fresh=fresh)
                host.show_delay = 2
                if not fresh:
                    host.reload = True
                old_pid = host.pid
                self.converge(host)
                request = START if fresh else RESTART
                after_request = host.events[host.events.index(request) + 1:]
                first_info = after_request.index(INFO)
                observed = [event for event in after_request[:first_info] if event[0] == "unit-state"]
                self.assertEqual(observed, [("unit-state", str(old_pid), str(not fresh))] * 2 + [("unit-state", str(host.pid), "True")])
                self.assertNotEqual(host.pid, old_pid)
                self.assert_converged(host)

    def test_new_pid_that_is_not_yet_active_is_not_probed(self) -> None:
        host = DaemonHost()
        host.reload = True
        host.activating_once = True
        self.converge(host)
        after_request = host.events[host.events.index(RESTART) + 1:]
        inactive = after_request.index(("unit-state", str(host.pid), "False"))
        active = after_request.index(("unit-state", str(host.pid), "True"))
        self.assertLess(inactive, active)
        self.assertLess(active, after_request.index(INFO))

    def test_one_deadline_bounds_request_and_wait(self) -> None:
        for stall_request, stall_wait in ((True, False), (False, True), (False, False)):
            with self.subTest(stall_request=stall_request, stall_wait=stall_wait):
                host = DaemonHost()
                host.reload = True
                host.request_stall = stall_request
                host.show_stall = stall_wait
                host.show_delay = 1000
                host.request_time = 3.0
                with self.assertRaises(StepFailure) as failure:
                    self.converge(host)
                self.assertIn("docker.service", failure.exception.detail)
                self.assertIn("deadline", failure.exception.detail)
                self.assertEqual(host.mutations.count(RESTART), 1)
                index = next(i for i, (cmd, _) in enumerate(host.timeouts) if cmd == RESTART)
                budget = host.timeouts[index][1]
                self.assertEqual(host.clock.now, budget)
                after_request = host.timeouts[index + 1:]
                self.assertNotIn(INFO, [cmd for cmd, _ in after_request])
                if not stall_request:
                    assert budget is not None
                    self.assertEqual(after_request[0][1], budget - host.request_time)

    def test_cutover_wait_uses_callers_deadline_and_old_pid(self) -> None:
        host = DaemonHost()
        host.pending = True
        host.show_delay = 2
        daemon.wait_for_daemon(context(host), ACCOUNT, host.pid, deadline=3, clock=host.clock, sleep=host.clock.sleep)
        self.assertEqual(host.clock.now, 2)
        self.assertEqual(host.mutations, [])
        self.assertEqual(host.events[-1], INFO)

    def test_missing_tool_refuses_without_mutation(self) -> None:
        host = DaemonHost()
        host.refuse_command = INFO
        result = self.readings(host)["runner-daemon"]
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertIn("127", result.detail)
        with self.assertRaises(StepFailure):
            self.converge(host)
        self.assertEqual(host.mutations, [])
