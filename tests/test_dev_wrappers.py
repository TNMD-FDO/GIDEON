"""Run fixed wrappers with recording tools and throwaway release trees."""

import inspect
import itertools
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_boxstate import (
    CONTAINER_ID,
    COUNT_SINCE,
    MINUTE,
    NIGHT_START,
    REPOSITORY_DIGEST,
    TIMER_NOW,
    TIMER_UNTIL,
    UTC_ZONE,
    TimerMachine,
    TimerUnit,
    inspect_document,
    night_unit,
    priority_journal,
    sudo_start,
)
from test_upgrade import git

from gideon.host import boxstate, logs, releasetag, report, siblingtree, sysio
from gideon.host.render.ci import CI_PROJECT
from gideon.host.render.compose import PROJECT_NAME, container_name
from gideon.host.render.systemd import NIGHTLY_SERVICE_UNIT, NightlyTimerArtifact
from gideon.host.steps import devwrappers as wrappers
from gideon.host.steps.command import COMMAND_PATH, command_text


def lock_argv(path: Path, uid: str = "0", *arguments: str) -> list[str]:
    # Run the generated text in an isolated interpreter with only the uid supplied by the test.
    return [sys.executable, "-I", "-c",
            "import os, runpy, sys; os.geteuid = lambda uid=int(sys.argv[1]): uid; "
            "sys.argv = sys.argv[2:]; runpy.run_path(sys.argv[0], run_name='__main__')",
            uid, str(path), *arguments]


def timer_argv(path: Path, uid: str, verb: str, timer: str, lock: Path, record: Path, *arguments: str) -> list[str]:
    # The isolated launcher supplies only the recording child, a private lock, zone, and clock.
    program = (
        "import datetime as clock, json, os, runpy, subprocess, sys\n"
        "from collections.abc import Sequence\n"
        "from dataclasses import dataclass\n"
        "from datetime import UTC, datetime, timedelta, tzinfo\n"
        "from pathlib import Path\n"
        "from types import SimpleNamespace\n"
        f"TIMER_NOW = datetime.fromisoformat({TIMER_NOW.isoformat()!r})\n"
        f"boxstate = SimpleNamespace(CHILD_TIMEOUT={boxstate.CHILD_TIMEOUT!r}, _RETURN_DESCRIPTION={boxstate._RETURN_DESCRIPTION!r})\n"
        + inspect.getsource(TimerUnit) + "\n" + inspect.getsource(TimerMachine) + "\n"
        f"machine = TimerMachine({timer!r})\n"
        f"if {verb!r} == 'nightly-start':\n"
        "    machine.stop_time(TIMER_NOW - timedelta(hours=1))\n"
        f"    machine.standing({boxstate.NIGHTLY_REARM_TIMER!r}, datetime.fromisoformat({TIMER_UNTIL.isoformat()!r}))\n"
        "class FixedDatetime(datetime):\n"
        "    @classmethod\n"
        "    def now(cls, tz=None):\n"
        "        return TIMER_NOW.astimezone(tz) if tz is not None else TIMER_NOW.replace(tzinfo=None)\n"
        "clock.datetime = FixedDatetime\n"
        "real_open = os.open\n"
        "def open_lock(path, *args, **kwargs):\n"
        f"    if os.fspath(path) == {str(boxstate.NIGHTLY_LOCK)!r}: path = {str(lock)!r}\n"
        "    return real_open(path, *args, **kwargs)\n"
        "os.open = open_lock\n"
        "real_path_open = Path.open\n"
        "def open_path(path, *args, **kwargs):\n"
        f"    if path == Path('/etc/localtime'): path = Path({str(UTC_ZONE)!r})\n"
        "    return real_path_open(path, *args, **kwargs)\n"
        "Path.open = open_path\n"
        "def run(argv, **kwargs):\n"
        f"    with open({str(record)!r}, 'a', encoding='utf-8') as stream:\n"
        "        stream.write(json.dumps(list(argv)) + '\\n')\n"
        "    return machine(argv, **kwargs)\n"
        "subprocess.run = run\n"
        "os.geteuid = lambda uid=int(sys.argv[1]): uid\n"
        "sys.argv = sys.argv[2:]\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n"
    )
    return [sys.executable, "-I", "-c", program, uid, str(path), *arguments]


class WrapperTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.copy = self.root / "release copy"
        self.caller = self.root / "caller"
        self.caller.mkdir()
        (self.copy / "gideon").mkdir(parents=True)
        (self.copy / "gideon/__init__.py").write_text("")
        (self.copy / "gideon/__main__.py").write_text(
            "import json, os, site, sys\n"
            "print(json.dumps(dict(args=sys.argv[1:], cwd=os.getcwd(), env=dict(os.environ), "
            "stdin=sys.stdin.read(), bytecode=sys.dont_write_bytecode, user_site=site.ENABLE_USER_SITE)))\n"
        )
        self.install_home = self.root / "install home"
        shutil.copytree(self.copy, self.install_home)
        self.guard_file = self.install_home / "gideon/host/report.py"
        self.guard_file.parent.mkdir()
        shutil.copyfile(report.__file__, self.guard_file)
        self.planted = self.caller / "planted"
        (self.caller / "gideon").mkdir()
        planted_code = f"from pathlib import Path\nPath({str(self.planted)!r}).write_text('ran')\n"
        (self.caller / "gideon/__init__.py").write_text(planted_code)
        (self.caller / "sitecustomize.py").write_text(planted_code)
        (self.caller / "json").mkdir()
        (self.caller / "json/__init__.py").write_text(planted_code)
        self.pythonpath = self.root / "pythonpath"
        self.pythonpath.mkdir()
        (self.pythonpath / "json.py").write_text(planted_code)
        (self.pythonpath / "sitecustomize.py").write_text(planted_code)
        self.env_log = self.root / "env-called"
        self.python_log = self.root / "python-called"
        self.id_tool = self.root / "id"
        self.env_tool = self.tool("env", f"touch {shlex.quote(str(self.env_log))}\nexec /usr/bin/env \"$@\"\n")
        self.python_tool = self.tool("python", f"touch {shlex.quote(str(self.python_log))}\n"
                                     f"unset PWD\nexec {shlex.quote(sys.executable)} \"$@\"\n")
        self.wrapper = self.root / "wrapper"
        self.specs: dict[str, wrappers.WrapperSpec] = {spec.grammar: spec for spec in wrappers.WRAPPERS}
        services, units = logs.source_names()
        self.scheduled = tuple(name for name, files in units.items() if any(file.endswith(".timer") for file in files))
        self.service = next(name for name in services if name not in self.scheduled)
        self.unit_file = units[self.scheduled[0]][0]
        self.valid = {"tables-read": (), "window-show": (), "logs": (self.scheduled[0],), "locks": (),
                      "ci-up": ("--worktree", "/example/.claude/worktrees/example"),
                      "ci-smoke": ("--worktree", "/example/.claude/worktrees/example"), "ci-down": (), "status": (),
                      "apply": (), "render-diff": (), "host-provision": ("--only", "example-step", "--dry-run", "--list"),
                      "upgrade": ("v9875.4.3-rc.1",),
                      "journal-starts": (), "nightly-rows": (), "containers": (),
                      "log-counts": (self.service, "--since", COUNT_SINCE),
                      "nightly-stop": ("--until", TIMER_UNTIL.strftime("%Y-%m-%d %H:%M")), "nightly-start": ()}
        self.lock_paths = tuple(str(self.root / f"example-{index}.lock") for index in range(len(wrappers.LOCK_PATHS)))
        self.journal_log = self.root / "journal-called"
        self.systemctl_log = self.root / "systemctl-called"
        self.docker_log = self.root / "docker-called"
        self.timer_log = self.root / "nightly-called"
        self.timer_lock = self.root / "nightly.lock"
        journal_line = sudo_start(str(wrappers.WRAPPER_HOME / self.specs["ci-smoke"].name))
        night = "\n".join(json.dumps({"_PID": "731", "MESSAGE": message}) for message in (
            "suite: ok — 1 of 1: fixture-night, run fixture-night-id", "verdict pass",
        ))
        self.journal_tool = self.tool("journalctl", f"printf '%s\\n' \"$@\" > {shlex.quote(str(self.journal_log))}\n"
                                      f"if [ \"$1\" = --unit ]; then printf '%s\\n' {shlex.quote(night)};\n"
                                      f"elif [ \"$1\" = --no-pager ]; then printf '%s' {shlex.quote(priority_journal('6', '3', '4', '6'))};\n"
                                      f"else printf '%s\\n' {shlex.quote(journal_line)}; fi\n")
        self.systemctl_tool = self.tool("systemctl", f"printf '%s\\n' \"$@\" > {shlex.quote(str(self.systemctl_log))}\n"
                                        f"printf '%s' {shlex.quote(night_unit(NIGHT_START, 'inactive'))}\n")
        document = json.dumps([inspect_document("fixture-container")])
        self.docker_tool = self.tool("docker", f"printf '%s\\n' \"$@\" >> {shlex.quote(str(self.docker_log))}\n"
                                     f"if [ \"$1\" = ps ]; then printf '%s\\n' {shlex.quote(CONTAINER_ID)};\n"
                                     f"elif [ \"$1\" = container ]; then printf '%s\\n' {shlex.quote(document)};\n"
                                     "else exit 1; fi\n")

    def tool(self, name: str, body: str) -> Path:
        path = self.root / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
        return path

    def invoke(self, spec: wrappers.WrapperSpec, *arguments: str, uid: str = "0", id_exit: int = 0,
               grep_tool: Path = Path("/usr/bin/grep")) -> subprocess.CompletedProcess[str]:
        for marker in (self.env_log, self.python_log, self.planted, self.journal_log, self.systemctl_log, self.docker_log, self.timer_log):
            marker.unlink(missing_ok=True)
        if spec.grammar == "locks":
            self.wrapper.write_text(wrappers.locks_text(spec, paths=self.lock_paths))
            argv = lock_argv(self.wrapper, uid, *arguments)
        elif spec.grammar in {"ci-up", "ci-smoke", "ci-down"}:
            self.wrapper.write_text(wrappers.wrapper_text(spec))
            argv = lock_argv(self.wrapper, uid, *arguments)
        elif spec.grammar in {"nightly-stop", "nightly-start"}:
            self.wrapper.write_text(wrappers.wrapper_text(spec))
            argv = timer_argv(self.wrapper, uid, spec.grammar, Path(NightlyTimerArtifact.relative_path).name,
                              self.timer_lock, self.timer_log, *arguments)
        elif spec.grammar in {"journal-starts", "nightly-rows", "containers", "log-counts"}:
            self.wrapper.write_text(wrappers.wrapper_text(spec))
            # Supply the effective uid and substitute the fixed executables.
            argv = [sys.executable, "-I", "-c", (
                "import os, runpy, subprocess, sys\n"
                "os.geteuid = lambda uid=int(sys.argv[1]): uid\n"
                "tools = dict(zip(('/usr/bin/journalctl', '/usr/bin/systemctl', '/usr/bin/docker'), sys.argv[2:5], strict=True))\n"
                "sys.argv = sys.argv[5:]\n"
                "real_run = subprocess.run\n"
                "def run(argv, **kwargs):\n"
                "    assert argv[0] in tools, argv[0]\n"
                "    return real_run((tools[argv[0]], *argv[1:]), **kwargs)\n"
                "subprocess.run = run\n"
                "runpy.run_path(sys.argv[0], run_name='__main__')\n"
            ), uid, str(self.journal_tool), str(self.systemctl_tool), str(self.docker_tool), str(self.wrapper), *arguments]
        else:
            self.tool("id", f"printf '%s\\n' {shlex.quote(uid)}\nexit {id_exit}\n")
            with patch.object(wrappers, "INSTALL_HOME", self.install_home):
                self.wrapper.write_text(wrappers.wrapper_text(
                    spec, copy=self.copy, id_tool=self.id_tool, env_tool=self.env_tool, python=self.python_tool,
                    grep_tool=grep_tool,
                ))
            argv = ["/bin/sh", str(self.wrapper), *arguments]
        return subprocess.run(
            argv, cwd=self.caller,
            env={"PATH": str(self.caller), "HOME": str(self.caller), "LANG": "C",
                 "PYTHONPATH": str(self.pythonpath if spec.grammar in {"journal-starts", "nightly-rows", "containers", "log-counts",
                                                                     "nightly-stop", "nightly-start"} else self.caller),
                 "PYTHONSTARTUP": str(self.caller / "sitecustomize.py"), "PYTHONUSERBASE": str(self.caller),
                 report.GIDEON_SESSION_WRAPPER: "fictitious inherited value"},
            input="fictitious input\n", text=True, capture_output=True, check=False,
        )

    def assert_refused(self, spec: wrappers.WrapperSpec, result: subprocess.CompletedProcess[str], problem: str) -> None:
        self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
        self.assertTrue(result.stderr.startswith(f"{spec.name}: {problem}"), result.stderr)
        self.assertIn(" Fix: ", result.stderr)
        self.assertFalse(self.env_log.exists())
        self.assertFalse(self.python_log.exists())
        self.assertFalse(self.planted.exists())
        self.assertFalse(self.journal_log.exists())
        self.assertFalse(self.systemctl_log.exists())
        self.assertFalse(self.docker_log.exists())
        self.assertFalse(self.timer_log.exists())

    def test_each_wrapper_refuses_unknown_extra_path_and_inline_words(self) -> None:
        for spec in wrappers.WRAPPERS:
            for word in ("--unknown", "example-extra", "/tmp/example-path", "-c"):
                with self.subTest(wrapper=spec.name, word=word):
                    self.assert_refused(spec, self.invoke(spec, *self.valid[spec.grammar], word), "arguments")

    def test_each_wrapper_refuses_non_root_before_the_command(self) -> None:
        for spec in wrappers.WRAPPERS:
            with self.subTest(wrapper=spec.name):
                result = self.invoke(spec, *self.valid[spec.grammar], uid="12345")
                self.assert_refused(spec, result, "caller is not root")
                self.assertIn(f"sudo {wrappers.WRAPPER_HOME / spec.name}", result.stderr)

    def test_failed_identity_tool_refuses_even_if_it_prints_zero(self) -> None:
        for spec in wrappers.WRAPPERS:
            if spec.command:
                with self.subTest(wrapper=spec.name):
                    self.assert_refused(spec, self.invoke(spec, *self.valid[spec.grammar], id_exit=1), "caller is not root")

    def test_missing_copy_refuses_product_wrappers(self) -> None:
        (self.copy / "gideon/__main__.py").unlink()
        for spec in wrappers.WRAPPERS:
            if spec.command and spec.tree == "copy":
                with self.subTest(wrapper=spec.name):
                    result = self.invoke(spec, *self.valid[spec.grammar])
                    self.assert_refused(spec, result, "the release copy")
                    self.assertIn("host provision --only dev-wrappers", result.stderr)

    def test_missing_install_home_refuses_with_the_checkout_fix(self) -> None:
        shutil.rmtree(self.install_home)
        for spec in wrappers.WRAPPERS:
            if spec.tree == "install-home":
                with self.subTest(wrapper=spec.name):
                    result = self.invoke(spec, *self.valid[spec.grammar])
                    self.assert_refused(spec, result, f"{self.install_home} holds no GIDEON checkout")
                    self.assertIn(result.stderr.split(" Fix: ", 1)[1].strip(), command_text(self.install_home))

    def assert_product_call(self, spec: wrappers.WrapperSpec, *arguments: str, home: Path | None = None) -> None:
        result = self.invoke(spec, *arguments)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["args"], [*spec.command, *arguments])
        self.assertEqual(payload["cwd"], str(self.copy if home is None else home))
        self.assertEqual(payload["stdin"], "fictitious input\n" if spec.passes_stdin else "")
        self.assertTrue(payload["bytecode"])
        self.assertFalse(payload["user_site"])
        environment = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LANG": "C.UTF-8",
                       "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"}
        if home is not None:
            environment[report.GIDEON_SESSION_WRAPPER] = "1"
        self.assertEqual(payload["env"], environment)
        self.assertTrue(self.env_log.exists())
        self.assertTrue(self.python_log.exists())
        self.assertFalse(self.planted.exists())

    def test_install_home_wrappers_run_the_install_home_with_empty_environment(self) -> None:
        (self.copy / "gideon/__main__.py").unlink()
        for grammar in ("status", "apply", "render-diff", "host-provision", "upgrade"):
            spec = self.specs[grammar]
            with self.subTest(wrapper=spec.name):
                self.assertEqual(spec.tree, "install-home")
                self.assertFalse(spec.passes_stdin)
                self.assert_product_call(spec, *self.valid[grammar], home=self.install_home)
                text = self.wrapper.read_text()
                self.assertNotIn(str(self.copy), text)
                self.assertNotIn(str(COMMAND_PATH), text)
                installed = wrappers.wrapper_text(spec)
                self.assertIn(str(wrappers.INSTALL_HOME / "gideon/__main__.py"), installed)
                self.assertNotIn(str(wrappers.SNAPSHOT_HOME), installed)
                self.assertNotIn(str(COMMAND_PATH), installed)

    def test_only_the_install_home_texts_name_the_invocation_and_the_three_mutators_search_for_it(self) -> None:
        for spec in wrappers.WRAPPERS:
            with self.subTest(wrapper=spec.name):
                text = wrappers.wrapper_text(spec)
                self.assertEqual(report.GIDEON_SESSION_WRAPPER in text, spec.tree == "install-home")
                guarded = spec.grammar in {"apply", "host-provision", "upgrade"}
                self.assertEqual(spec.requires_session_guard, guarded)
                searches = [line for line in text.splitlines() if " -F -q -- " in line]
                if guarded:
                    line, = searches
                    words = shlex.split(line)
                    offset = words.index("-F")
                    self.assertEqual(words[offset:offset + 5], [
                        "-F", "-q", "--", report.GIDEON_SESSION_WRAPPER,
                        str(wrappers.INSTALL_HOME / "gideon/host/report.py"),
                    ])
                    self.assertLess(text.index("\ncd "), text.index(line))
                    self.assertLess(text.index(line), text.index("\nexec "))
                else:
                    self.assertEqual(searches, [])

    def test_mutators_refuse_a_tree_without_the_guard_and_reads_still_run(self) -> None:
        for state in ("older", "missing", "unreadable"):
            with self.subTest(state=state):
                if state == "older":
                    self.guard_file.write_text("# fictitious report from an older release\n")
                elif state == "missing":
                    self.guard_file.unlink()
                else:
                    self.guard_file.write_text(Path(report.__file__).read_text())
                    self.guard_file.chmod(0o000)
                    if os.access(self.guard_file, os.R_OK):
                        # A root test runner can read mode 000. A directory is still not a report file.
                        self.guard_file.unlink()
                        self.guard_file.mkdir()
                try:
                    for grammar in ("apply", "host-provision", "upgrade"):
                        spec = self.specs[grammar]
                        with self.subTest(wrapper=spec.name):
                            result = self.invoke(spec, *self.valid[grammar])
                            self.assert_refused(spec, result, "cannot confirm the print-once secret guard")
                            self.assertIn("The box administrator must run", result.stderr)
                            self.assertIn(report.command(shlex.join(spec.command), force_installed=True), result.stderr)
                            self.assert_refused(spec, self.invoke(spec, *self.valid[grammar], "--unknown"), "arguments")
                    for grammar in ("status", "render-diff"):
                        with self.subTest(wrapper=grammar):
                            self.assert_product_call(self.specs[grammar], home=self.install_home)
                finally:
                    if state == "unreadable" and self.guard_file.is_file():
                        self.guard_file.chmod(0o644)

    def test_search_tool_failure_refuses_before_the_product(self) -> None:
        spec = self.specs["apply"]
        for grep in (self.root / "missing-grep", self.tool("failed-grep", "exit 2\n")):
            with self.subTest(grep=grep.name):
                self.assert_refused(spec, self.invoke(spec, grep_tool=grep), "cannot confirm the print-once secret guard")

    def test_install_home_wrappers_refuse_empty_words_and_administrator_flags(self) -> None:
        for spec in wrappers.WRAPPERS:
            if spec.tree == "install-home":
                for arguments in (("",), ("--unknown",), ("/tmp/example-path",), ("--list", "--list"),
                                  ("--no-gpu",), ("--build-box",), ("--acknowledge-disruption",),
                                  ("--acknowledge-breaking",), ("--rollback",)):
                    with self.subTest(wrapper=spec.name, arguments=arguments):
                        self.assert_refused(spec, self.invoke(spec, *arguments), "arguments")

    def test_render_diff_has_a_fixed_diff_flag(self) -> None:
        spec = self.specs["render-diff"]
        self.assertEqual(spec.command, ("render", "--diff"))
        self.assert_refused(spec, self.invoke(spec, "--diff"), "arguments")

    def test_host_provision_accepts_each_option_once_in_any_order(self) -> None:
        spec = self.specs["host-provision"]
        options = (("--only", "example-step-9"), ("--dry-run",), ("--list",))
        for length in range(len(options) + 1):
            for order in itertools.permutations(options, length):
                arguments = tuple(word for option in order for word in option)
                with self.subTest(arguments=arguments):
                    self.assert_product_call(spec, *arguments, home=self.install_home)
        for step in ("9", "example--step-"):
            with self.subTest(step=step):
                self.assert_product_call(spec, "--only", step, home=self.install_home)

    def test_host_provision_refuses_invalid_steps_and_repeated_options(self) -> None:
        spec = self.specs["host-provision"]
        for step in ("", "-example", "--dry-run", "Example", "example_step", "example.step", "example/path",
                     "/tmp/example", "example step", "example\nstep", "example*", "é"):
            with self.subTest(step=step):
                self.assert_refused(spec, self.invoke(spec, "--only", step), "arguments")
        for arguments in (("--only",), ("--only=example",), ("--only", "one", "--only", "two"),
                          ("--dry-run", "--dry-run"), ("--list", "--list"), ("--list", "")):
            with self.subTest(arguments=arguments):
                self.assert_refused(spec, self.invoke(spec, *arguments), "arguments")

    def test_upgrade_tag_grammar_matches_the_release_tag_parser(self) -> None:
        spec = self.specs["upgrade"]
        for tag in ("v0.0.0", "v9875.4.3-rc.1", "v1.2.3-0", "v1.2.3-001a", "v1.2.3-rc-2.10",
                    "v1.2.3--", "v1.2.3-RC.0.z-1", "v01.2.3", "v1.02.3", "v1.2.03", "v1.2.3-01",
                    "v1.2.3-rc.00", "v1.2.3+", "v1.2.3+build", "v1.2.3-rc.1+build", "v1.2.3-",
                    "v1.2.3-rc..1", "v1.2.3-.rc", "v1.2.3-rc.", "1.2.3", "V1.2.3", "v1.2", "v1.2.3.4",
                    "v1..3", "v.2.3", "v1.2.", "v1.2.3/other", "v1.2.3\n", " v1.2.3", "v1.2.3 ",
                    "v1.2.3-rc 1", "v1.2.3-é", "v1.2.3-rc_1", "--rollback", "/tmp/example-tag", ""):
            with self.subTest(tag=tag):
                try:
                    releasetag.version_parts(tag, require_tag=True)
                except ValueError:
                    self.assert_refused(spec, self.invoke(spec, tag), "arguments")
                else:
                    self.assert_product_call(spec, tag, home=self.install_home)

    def test_upgrade_requires_exactly_one_tag(self) -> None:
        spec = self.specs["upgrade"]
        tag, = self.valid["upgrade"]
        for arguments in ((), (tag, tag), (tag, "--rollback"), (tag, "")):
            with self.subTest(arguments=arguments):
                self.assert_refused(spec, self.invoke(spec, *arguments), "arguments")

    def test_permitted_forms_run_the_copy_with_the_specs_stdin_rule_and_empty_environment(self) -> None:
        special = "example spaces 'quotes' * [glob] $dollar\nnewline"
        cases = {
            "tables-read": ((), ("--set", f"name={special}", "--set", "other=")),
            "window-show": ((), ("--note",)),
            "logs": ((self.scheduled[0],), (*self.scheduled, "--grep", special, "--since", "example time")),
        }
        for grammar, forms in cases.items():
            spec = self.specs[grammar]
            for arguments in forms:
                with self.subTest(wrapper=spec.name, arguments=arguments):
                    self.assert_product_call(spec, *arguments)

    def test_tables_read_requires_separate_set_pairs(self) -> None:
        spec = self.specs["tables-read"]
        for arguments in (("--set",), ("--set", "missing-equals"), ("--set", "-name=value"),
                          ("--set=name=value",), ("--set", "name=value", "--set"), ("--set", "")):
            with self.subTest(arguments=arguments):
                self.assert_refused(spec, self.invoke(spec, *arguments), "arguments")

    def test_window_show_refuses_repeated_note(self) -> None:
        spec = self.specs["window-show"]
        self.assert_refused(spec, self.invoke(spec, "--note", "--note"), "arguments")

    def test_logs_refuses_invalid_names_and_flags(self) -> None:
        spec = self.specs["logs"]
        name = self.scheduled[0]
        for arguments in ((), (self.service,), ("registry",), ("docker-user",), (self.unit_file,),
                          (name, "--follow"), (name, "--stack", "drill"), (name, "--stack=ci"),
                          (name, "--stack=ci", "example"), ("--since", "example", name),
                          (name, "--since"), (name, "--grep", ""), (name, "--grep", "-example"),
                          (name, "--since", "one", "--since", "two"), (name, "--grep", "one", "--grep", "two"),
                          (name, "--stack", "ci", "--stack", "ci"), (name, "--since", "one", "example"),
                          ("/tmp/example", "--stack", "ci"), ("", "--stack", "ci")):
            with self.subTest(arguments=arguments):
                self.assert_refused(spec, self.invoke(spec, *arguments), "arguments")

    def test_logs_accepts_sibling_names_and_all_flag_orders_without_rewriting_words(self) -> None:
        spec = self.specs["logs"]
        special = "name with 'quotes' * $sign\nnewline"
        options = (("--stack", "ci"), ("--since", "example time"), ("--grep", special))
        for order in itertools.permutations(options):
            with self.subTest(order=order):
                arguments = (special, "another-example", *(word for pair in order for word in pair))
                self.assert_product_call(spec, *arguments)

    def test_logs_reads_scheduled_names_when_built_and_quotes_case_patterns(self) -> None:
        spec = self.specs["logs"]
        with patch.object(logs, "source_names", return_value=((), {"example*": ("example.timer",)})):
            self.assert_product_call(spec, "example*")
            self.assert_refused(spec, self.invoke(spec, "example-other"), "arguments")

    def test_locks_is_independent_of_copy_stdin_and_hostile_environment(self) -> None:
        spec = self.specs["locks"]
        (self.copy / "gideon/__main__.py").unlink()
        result = self.invoke(spec)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual([json.loads(line) for line in result.stdout.splitlines()],
                         [{"path": path, "missing": True} for path in self.lock_paths])
        self.assertFalse(self.planted.exists())
        self.assertTrue(wrappers.wrapper_text(spec).startswith("#!/usr/bin/python3 -I\n"))

    def test_unreadable_lock_refuses_without_partial_output_or_traceback(self) -> None:
        spec = self.specs["locks"]
        Path(self.lock_paths[0]).write_text("example record")
        Path(self.lock_paths[1]).mkdir()
        result = self.invoke(spec)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertIn(f"{spec.name}: cannot read {self.lock_paths[1]}. Fix: ", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_each_sibling_wrapper_is_bound_to_the_standalone_program(self) -> None:
        for grammar in ("ci-up", "ci-smoke", "ci-down"):
            with self.subTest(grammar=grammar):
                spec = self.specs[grammar]
                verb = spec.grammar.removeprefix("ci-")
                self.assertEqual(spec.command, ())
                text = wrappers.wrapper_text(spec)
                self.assertEqual(text, "#!/usr/bin/python3 -I\n" + wrappers._HEADER
                                 + Path(siblingtree.__file__).read_text().rstrip()
                                 + f"\nraise SystemExit(main({verb!r}, sys.argv[1:]))\n")
                self.assert_refused(spec, self.invoke(spec, *self.valid[grammar]), "caller has no resolvable non-root sudo account")
                if grammar in {"ci-up", "ci-smoke"}:
                    self.assert_refused(spec, self.invoke(spec, "--tag", "v9875.1.0"), "caller has no resolvable non-root sudo account")
                    self.assert_refused(spec, self.invoke(spec, "--tag", "v9875.01.0"), "arguments")
                self.assert_refused(spec, self.invoke(spec, "--checkout", "/example"), "arguments")
                result = subprocess.run([sys.executable, "-I", str(self.wrapper), "--unknown"],
                                        cwd=self.caller, text=True, capture_output=True, check=False)
                self.assert_refused(spec, result, "arguments")
        spec = self.specs["ci-down"]
        self.assert_refused(spec, self.invoke(spec, "--wipe"), "caller has no resolvable non-root sudo account")
        unbound = subprocess.run([sys.executable, "-I", siblingtree.__file__, *self.valid["ci-up"]],
                                 cwd=self.caller, capture_output=True, text=True, check=False)
        self.assertEqual((unbound.returncode, unbound.stdout), (2, ""), unbound.stderr)

    def test_journal_starts_uses_release_facts_and_ignores_the_caller_environment(self) -> None:
        spec = self.specs["journal-starts"]
        wrapper_runs = {
            item.name: ("-m", "gideon", *item.command) if item.command
            else ("-m", "tools.cistack", item.grammar.removeprefix("ci-"))
            for item in wrappers.WRAPPERS if item.command or item.grammar.startswith("ci-")
        }
        facts = {"wrapper_runs": wrapper_runs}
        text = wrappers.wrapper_text(spec)
        self.assertEqual(text, "#!/usr/bin/python3 -I\n" + wrappers._HEADER
                         + Path(boxstate.__file__).read_text().rstrip()
                         + f"\nraise SystemExit(main({spec.grammar!r}, sys.argv[1:], {facts!r}))\n")
        result = self.invoke(spec)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual([json.loads(line) for line in result.stdout.splitlines()], [
            {"name": "cistack smoke", "minute": MINUTE, "closed": False},
        ])
        self.assertEqual(self.journal_log.read_text().splitlines(), ["--since", boxstate.JOURNAL_SINCE, "-o", "short-iso", "-q"])
        self.assertFalse(self.planted.exists())
        self.assertFalse(self.env_log.exists())
        self.assertFalse(self.python_log.exists())

    def test_nightly_rows_uses_the_service_fact_and_isolated_program(self) -> None:
        spec = self.specs["nightly-rows"]
        facts = {"nightly_service": NIGHTLY_SERVICE_UNIT}
        self.assertEqual(wrappers.wrapper_text(spec), "#!/usr/bin/python3 -I\n" + wrappers._HEADER
                         + Path(boxstate.__file__).read_text().rstrip()
                         + f"\nraise SystemExit(main({spec.grammar!r}, sys.argv[1:], {facts!r}))\n")
        result = self.invoke(spec)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual([json.loads(line) for line in result.stdout.splitlines()], [
            {"start": NIGHT_START, "state": "inactive", "status": "ok"},
            {"position": "1 of 1", "name": "fixture-night", "run_id": "fixture-night-id",
             "verdict": boxstate.VERDICTS["verdict pass"], "repeats": None, "skipped": False, "running": False},
            {"outside": dict.fromkeys(boxstate.VERDICTS, 0)},
        ])
        self.assertEqual(self.systemctl_log.read_text().splitlines(), [
            "show", f"--property={boxstate.NIGHTLY_START},{boxstate.NIGHTLY_STATE}", NIGHTLY_SERVICE_UNIT,
        ])
        self.assertEqual(self.journal_log.read_text().splitlines(), [
            "--unit", NIGHTLY_SERVICE_UNIT, "--since", NIGHT_START, "--output=json", "--no-pager", "--quiet",
        ])
        self.assertFalse(self.planted.exists())
        self.assertFalse(self.env_log.exists())
        self.assertFalse(self.python_log.exists())

    def test_containers_uses_the_project_facts_and_isolated_program(self) -> None:
        spec = self.specs["containers"]
        facts = {"production_project": PROJECT_NAME, "ci_project": CI_PROJECT}
        self.assertEqual(wrappers.wrapper_text(spec), "#!/usr/bin/python3 -I\n" + wrappers._HEADER
                         + Path(boxstate.__file__).read_text().rstrip()
                         + f"\nraise SystemExit(main({spec.grammar!r}, sys.argv[1:], {facts!r}))\n")
        for arguments, project in (((), PROJECT_NAME), (("--stack", "ci"), CI_PROJECT)):
            with self.subTest(project=project):
                result = self.invoke(spec, *arguments)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertEqual([json.loads(line) for line in result.stdout.splitlines()], [
                    {"name": "fixture-container", "state": "running", "health": "healthy", "restarts": 2,
                     "image_digest": REPOSITORY_DIGEST,
                     "mounts": [{"type": "bind", "source": "/example/source", "destination": "/example/destination", "writable": False},
                                {"type": "tmpfs", "source": "", "destination": "/example/cache", "writable": True}]},
                ])
                self.assertEqual(self.docker_log.read_text().splitlines(), [
                    "ps", "--all", "--quiet", "--no-trunc", "--filter", f"label=com.docker.compose.project={project}",
                    "container", "inspect", CONTAINER_ID,
                ])
                self.assertNotIn("fixture-private-", result.stdout)
                self.assertFalse(self.planted.exists())
                self.assertFalse(self.journal_log.exists())
                self.assertFalse(self.systemctl_log.exists())

    def test_log_counts_uses_production_service_facts_and_isolated_program(self) -> None:
        spec = self.specs["log-counts"]
        services, _ = logs.source_names()
        facts = {"service_containers": {name: container_name(name) for name in services}}
        self.assertEqual(wrappers.wrapper_text(spec), "#!/usr/bin/python3 -I\n" + wrappers._HEADER
                         + Path(boxstate.__file__).read_text().rstrip()
                         + f"\nraise SystemExit(main({spec.grammar!r}, sys.argv[1:], {facts!r}))\n")
        result = self.invoke(spec, self.service, "--since", COUNT_SINCE)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual([json.loads(line) for line in result.stdout.splitlines()], [
            {"service": self.service, "lines": 4, "stdout": 2, "stderr": 1, "4": 1},
        ])
        self.assertEqual(self.journal_log.read_text().splitlines(), [
            "--no-pager", "--quiet", "--output=cat", "--output-fields=PRIORITY", "--since", COUNT_SINCE,
            f"CONTAINER_NAME={container_name(self.service)}",
        ])
        self.assertFalse(self.planted.exists())
        self.assertFalse(self.systemctl_log.exists())
        self.assertFalse(self.docker_log.exists())

    def test_nightly_timer_wrappers_use_the_timer_fact_and_isolated_program(self) -> None:
        timer = Path(NightlyTimerArtifact.relative_path).name
        facts = {"nightly_timer": timer}
        until = TIMER_UNTIL.strftime("%Y-%m-%d %H:%M")
        for verb, expected in (
            ("nightly-stop", {"action": "stopped", "state": "inactive", "next_elapse": None, "return": until}),
            ("nightly-start", {"action": "started and cancelled return", "state": "active",
                               "next_elapse": (TIMER_NOW + timedelta(hours=12)).strftime("%Y-%m-%d %H:%M"), "return": None}),
        ):
            with self.subTest(verb=verb):
                spec = self.specs[verb]
                self.assertEqual(wrappers.wrapper_text(spec), "#!/usr/bin/python3 -I\n" + wrappers._HEADER
                                 + Path(boxstate.__file__).read_text().rstrip()
                                 + f"\nraise SystemExit(main({spec.grammar!r}, sys.argv[1:], {facts!r}))\n")
                result = self.invoke(spec, *self.valid[verb])
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertEqual([json.loads(line) for line in result.stdout.splitlines()], [expected])
                calls = [json.loads(line) for line in self.timer_log.read_text().splitlines()]
                changes = [argv for argv in calls if argv[1] != "show"]
                if verb == "nightly-stop":
                    self.assertEqual([argv[0] for argv in changes], ["/usr/bin/systemd-run", "/usr/bin/systemctl"])
                    self.assertEqual(changes[0][-3:], ["/usr/bin/systemctl", "start", timer])
                    self.assertEqual(changes[1], ["/usr/bin/systemctl", "stop", timer])
                else:
                    self.assertEqual(changes, [["/usr/bin/systemctl", "start", timer], ["/usr/bin/systemctl", "stop", boxstate.NIGHTLY_REARM_TIMER]])
                self.assertFalse(self.planted.exists())

    def test_wrapper_text_is_independent_of_invoking_command_form(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        report.set_installed_form(False)
        texts = [wrappers.wrapper_text(spec) for spec in wrappers.WRAPPERS]
        report.set_installed_form(True)
        self.assertEqual([wrappers.wrapper_text(spec) for spec in wrappers.WRAPPERS], texts)

    def test_marker_name_is_reserved_for_the_copy(self) -> None:
        root = Path(__file__).resolve().parent.parent
        self.assertFalse((root / wrappers.MARKER).exists())
        if (root / ".git").exists():
            result = subprocess.run(["git", "ls-files", "--", wrappers.MARKER], cwd=root,
                                    text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "")


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class ArchiveCommitTests(unittest.TestCase):
    def test_archive_exports_the_read_commit_into_a_private_file(self) -> None:
        with TemporaryDirectory() as temp, patch.dict(os.environ, {
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        }):
            root = Path(temp)
            checkout = root / "example checkout"
            checkout.mkdir()
            git(checkout, "init", "-q")
            payload = checkout / "example.txt"
            payload.write_text("first commit\n")
            git(checkout, "add", "example.txt")
            identity = ("-c", "user.name=Example", "-c", "user.email=example@example.invalid")
            git(checkout, *identity, "commit", "-qm", "first")
            commit = git(checkout, "rev-parse", "HEAD")
            payload.write_text("second commit\n")
            git(checkout, *identity, "commit", "-qam", "second")
            staging = root / "staging"
            staging.mkdir(mode=0o700)
            archive = staging / "archive $(example) 'quoted'.tar"
            with self.assertRaises(ValueError):
                releasetag.archive_commit(sysio.RealHost(), checkout, releasetag.CheckoutOwner("root", 0),
                                          "v9875.1.0", archive)
            self.assertFalse(archive.exists())
            result = releasetag.archive_commit(sysio.RealHost(), checkout, releasetag.CheckoutOwner("root", 0), commit, archive)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
            with tarfile.open(archive) as exported:
                member = exported.extractfile("example.txt")
                assert member is not None
                self.assertEqual(member.read(), b"first commit\n")
