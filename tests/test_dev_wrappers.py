"""Run fixed wrappers with recording tools and throwaway release trees."""

import argparse
import hashlib
import inspect
import itertools
import json
import os
import pwd
import selectors
import shlex
import shutil
import signal
import subprocess
import sys
import textwrap
import unittest
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from acceptancewrap_harness import (
    BOOT,
    SWEEP,
    _AcceptanceFixture,
    _WorktreeFixture,
    wait_for,
)
from conftest import disable_git_auto_maintenance
from test_boxstate import (
    ACCEPTANCE_STARTS,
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
from test_evaluation_set import _case, _write
from test_harnesswrap import FORMS, RELEASE_INSTRUCTION, browser_tree
from test_siblingtree import (
    HARNESS_FORMS,
    PROGRAM_REFUSALS,
    RECORD_INPUT,
    _SiblingFixture,
    release_key,
    signed_tag,
)

from gideon.evaluation import datafile, evalset
from gideon.host import (
    acceptancewrap,
    boxstate,
    harnesswrap,
    logs,
    releasetag,
    report,
    siblingtree,
    sysio,
)
from gideon.host.render import command, stackroots
from gideon.host.render.api import API_MOUNT_TARGET
from gideon.host.render.ci import CI_PROJECT
from gideon.host.render.compose import PROJECT_NAME, container_name
from gideon.host.render.systemd import (
    NIGHTLY_SERVICE_UNIT,
    NightlyServiceArtifact,
    NightlyTimerArtifact,
)
from gideon.host.steps import StepFailure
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
        self.copy = self.root / "tree-example"
        self.caller = self.root / "caller"
        self.caller.mkdir()
        (self.copy / "gideon").mkdir(parents=True)
        (self.copy / "gideon/__init__.py").write_text("")
        (self.copy / "gideon/__main__.py").write_text(
            "import json, os, site, sys\n"
            "print(json.dumps(dict(args=sys.argv[1:], cwd=os.getcwd(), env=dict(os.environ), "
            "stdin=sys.stdin.read(), bytecode=sys.dont_write_bytecode, user_site=site.ENABLE_USER_SITE)))\n"
        )
        for package, entry in (("panel", "packets.py"), ("panel", "intake.py"), ("judgments", "holegrades.py")):
            directory = self.copy / "tools" / package
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "__init__.py").touch()
            shutil.copyfile(self.copy / "gideon/__main__.py", directory / entry)
        (self.copy / "tools/turns").mkdir(parents=True)
        (self.copy / "tools/__init__.py").write_text("")
        (self.copy / "tools/turns/__init__.py").write_text("")
        shutil.copyfile(self.copy / "gideon/__main__.py", self.copy / "tools/turns/__main__.py")
        (self.copy / releasetag.MARKER).write_text("v9875.0.0\n" + "a" * 40 + "\n")
        for item in (self.copy, *self.copy.rglob("*")):
            item.chmod(0o755 if item.is_dir() else 0o644)
        self.current = self.root / "current"
        self.current.symlink_to(self.copy.name)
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
        for name in ("python3", "git"):
            planted_tool = self.caller / name
            planted_tool.write_text(f"#!/bin/sh\nprintf ran > {shlex.quote(str(self.planted))}\n")
            planted_tool.chmod(0o755)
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
        self.scheduled = tuple(wrappers._LISTED_JOBS)
        self.service = next(name for name in services if name not in self.scheduled)
        self.unit_file = units[self.scheduled[0]][0]
        self.valid = {"tables-read": (), "window-show": (), "logs": (self.scheduled[0],), "locks": (),
                      "ci-up": ("--worktree", "/example/.claude/worktrees/example"),
                      "ci-smoke": ("--worktree", "/example/.claude/worktrees/example"), "ci-down": (),
                      "ci-turns": ("--worktree", "/example/.claude/worktrees/example"),
                      "ci-eval-run": ("--worktree", "/example/.claude/worktrees/example", "--slice", "smoke"),
                      "ci-sample-build": ("--worktree", "/example/.claude/worktrees/example", "--promote"), "status": (),
                      "ci-program": ("--worktree", "/example/.claude/worktrees/example", "gideon-api"),
                      "apply": (), "render-diff": (), "host-provision": ("--only", "example-step", "--dry-run", "--list"),
                      "upgrade": ("v9875.4.3-rc.1",),
                      "journal-starts": (), "nightly-rows": (), "containers": (), "rendered": (),
                      "log-counts": (self.service, "--since", COUNT_SINCE),
                      "nightly-stop": ("--until", TIMER_UNTIL.strftime("%Y-%m-%d %H:%M")), "nightly-start": (),
                      "acceptance": ACCEPTANCE_STARTS[0]}
        self.valid.update({verb: form[0] for verb, form in FORMS.items()})
        self.valid["boards"] = ("gideon-overview",)
        self.valid["turns-browser"] = ("--case", "example")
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
        elif spec.grammar in harnesswrap.VERBS:
            self.write_harness(spec, python=str(self.python_tool), uid=os.getuid() if uid == "0" else os.getuid() + 1)
            argv = [sys.executable, "-I", str(self.wrapper), *arguments]
        elif spec.grammar.startswith("ci-") or spec.grammar in {"acceptance", "rendered"}:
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
                                                                     "nightly-stop", "nightly-start", "rendered"} else self.caller),
                 "PYTHONSTARTUP": str(self.caller / "sitecustomize.py"), "PYTHONUSERBASE": str(self.caller),
                 report.GIDEON_SESSION_WRAPPER: "fictitious inherited value"},
            input="fictitious input\n", text=True, capture_output=True, check=False, timeout=5,
        )

    def write_harness(self, spec: wrappers.WrapperSpec, *, uid: int, python: str = sys.executable) -> None:
        source = wrappers.wrapper_text(spec)
        ending = f"raise SystemExit(main({spec.grammar!r}, sys.argv[1:]))\n"
        self.assertTrue(source.endswith(ending))
        self.wrapper.write_text(source.removesuffix(ending) +
            f"raise SystemExit(main({spec.grammar!r}, sys.argv[1:], release_copy=Path({str(self.current)!r}), "
            f"browser_current=Path({str(self.root / 'browser/current')!r}), "
            f"python={python!r}, root={os.getuid()}, geteuid=lambda: {uid}))\n")

    def test_boards_wrapper_runs_the_checked_copy_and_refuses_changed_bytes(self) -> None:
        spec = self.specs["boards"]
        entry = self.copy / harnesswrap.VERBS["boards"].entrypoint
        entry.parent.mkdir(mode=0o755)
        entry.parent.chmod(0o755)
        (entry.parent / "__init__.py").write_text("")
        shutil.copyfile(self.copy / "gideon/__main__.py", entry)
        entry.chmod(0o644)
        directory = browser_tree(self.copy, self.root / "browser/current")
        uid = "gideon-overview"
        result = self.invoke(spec, "--width", "999", uid)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        document = json.loads(result.stdout)
        self.assertEqual(document["args"], ["--images", "--width", "999", uid])
        self.assertEqual(document["stdin"], "")
        self.assertEqual(document["cwd"], str(self.copy))
        self.assertEqual(document["env"], {
            **harnesswrap.CHILD_ENV,
            "PYTHONPATH": str(directory / "packages"),
            "PLAYWRIGHT_BROWSERS_PATH": str(directory / "browsers"),
            "PLAYWRIGHT_NODEJS_PATH": str(harnesswrap.LAUNCHER),
        })
        (directory / "packages/sample.py").write_bytes(b"change")
        result = self.invoke(spec, uid)
        self.assertEqual((result.returncode, result.stdout), (2, ""))
        self.assertIn("--only browser-env", result.stderr)

    def test_turns_browser_wrapper_runs_by_path_with_stdin_and_the_verified_environment(self) -> None:
        directory = browser_tree(self.copy, self.root / "browser/current")
        spec = self.specs["turns-browser"]
        words = ("--case", "one", "--case", "two", "--repeat", "12", "--beside", "--trust-ca")
        result = self.invoke(spec, *words)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        document = json.loads(result.stdout)
        self.assertEqual(document["args"], ["--browser", "--images", *words, "-"])
        self.assertEqual(document["stdin"], "fictitious input\n")
        self.assertEqual(document["cwd"], str(self.copy))
        self.assertEqual(document["env"], {
            **harnesswrap.CHILD_ENV, "PYTHONPATH": str(directory / "packages"),
            "PLAYWRIGHT_BROWSERS_PATH": str(directory / "browsers"),
            "PLAYWRIGHT_NODEJS_PATH": str(harnesswrap.LAUNCHER),
        })
        self.assertFalse(self.planted.exists())
        for flag in ("--out", "--stack", "--answers", "--stream", "--service", "--model",
                     "--concurrent", "--unfiltered", "/example/private"):
            with self.subTest(flag=flag):
                self.assert_refused(spec, self.invoke(spec, flag), "arguments")

    def test_harness_texts_run_from_the_copy(self) -> None:
        for verb, (words, expected, passes) in FORMS.items():
            with self.subTest(verb=verb):
                spec = self.specs[verb]
                self.assertEqual(wrappers.wrapper_text(spec), "#!/usr/bin/python3 -I\n" + wrappers._HEADER
                                 + Path(harnesswrap.__file__).read_text().rstrip()
                                 + f"\nraise SystemExit(main({verb!r}, sys.argv[1:]))\n")
                result = self.invoke(spec, *words)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                document = json.loads(result.stdout)
                self.assertTrue(self.python_log.exists())
                grammar = harnesswrap.VERBS[verb]
                self.assertEqual(spec.passes_stdin, grammar.passes_stdin or bool(grammar.stdin_flags))
                self.assertEqual(document["args"], list(expected[1:]))
                self.assertEqual(document["cwd"], str(self.copy))
                self.assertEqual(document["env"], harnesswrap.CHILD_ENV)
                self.assertEqual(document["stdin"], "fictitious input\n" if passes else "")
                self.assertTrue(document["bytecode"])
                self.assertFalse(document["user_site"])
                self.assertFalse(self.planted.exists())

    def test_grading_wrapper_refuses_a_copy_without_the_grading_module(self) -> None:
        spec = self.specs["judgments-holes"]
        (self.copy / "tools/judgments/holegrades.py").unlink()
        result = self.invoke(spec, *self.valid[spec.grammar])
        self.assert_refused(spec, result, "the whole release copy")
        self.assertIn("host provision --only dev-wrappers", result.stderr)

    def test_home_wrapper_refusals_precede_every_tool(self) -> None:
        for verb in ("eval-cross-judge", "panel-packets", "panel-intake"):
            spec = self.specs[verb]
            words = self.valid[verb]
            cases = [
                *(words[:index] + ("/example/private",) + words[index + 1:] for index in range(len(words) + 1)),
                *(words + (flag, "fictional") for flag in ("--kept", "--out", "--first")),
                (f"{words[0]}={words[1]}", *words[2:]), (*words, *words[:2]), (*words, "fictional"),
            ]
            if verb == "eval-cross-judge":
                cases.extend(("--judge", value) for value in (
                    "owner", "owner/name/extra", "/name", "owner/", "../name", "owner/..",
                ))
            if words[0] == "--run":
                cases.extend(("--run", value) for value in (words[1].upper(), "part/" + words[1], words[1][:-1]))
            for arguments in cases:
                with self.subTest(verb=verb, arguments=arguments):
                    result = self.invoke(spec, *arguments)
                    self.assert_refused(spec, result, "arguments")
                    self.assertEqual(len(result.stderr.splitlines()), 1)

    def test_eval_wrappers_check_the_instruction_by_path(self) -> None:
        spec = self.specs["eval-run"]
        words = ("--slice", "judgments", "--instruction", RELEASE_INSTRUCTION)
        result = self.invoke(spec, *words)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(json.loads(result.stdout)["args"], ["eval", "run", *words])

        sibling = self.specs["ci-eval-run"]
        source = self.valid["ci-eval-run"]
        self.assert_refused(sibling, self.invoke(sibling, *source, "--instruction", RELEASE_INSTRUCTION),
                            "caller has no resolvable non-root sudo account")
        for wrapper, prefix in ((spec, ()), (sibling, source)):
            with self.subTest(wrapper=wrapper.name):
                self.assert_refused(wrapper, self.invoke(wrapper, *prefix, "--instruction", "fictional/path"), "arguments")

    def test_unreadable_harness_text_has_a_provision_fix(self) -> None:
        with patch.object(harnesswrap, "__file__", str(self.root)), self.assertRaises(StepFailure) as raised:
            wrappers.wrapper_text(self.specs["turns"])
        self.assertIn("cannot read the release's harness wrapper source", raised.exception.detail)
        self.assertIn("Restore the harness wrapper source", raised.exception.fix)

    def test_turns_replacement_receives_the_signal_in_the_same_process(self) -> None:
        standin = self.root / "standin"
        standin.write_text(f"#!{sys.executable}\n"
            "import os, signal\n"
            "def stop(signum, frame):\n"
            # os.write, not print: the signal can land while print's flush still
            # holds stdout's writer, which a second print re-enters.
            "    os.write(1, f'stopped {os.getpid()}\\n'.encode())\n"
            "    raise SystemExit(0)\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            "print(f'ready {os.getpid()}', flush=True)\n"
            "signal.pause()\n")
        standin.chmod(0o755)
        self.write_harness(self.specs["turns"], uid=os.getuid(), python=str(standin))
        with subprocess.Popen([sys.executable, "-I", str(self.wrapper)], cwd=self.caller,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) as process:
            try:
                assert process.stdout is not None
                with selectors.DefaultSelector() as ready:
                    ready.register(process.stdout, selectors.EVENT_READ)
                    self.assertTrue(ready.select(timeout=3), "stand-in did not become ready")
                    self.assertEqual(process.stdout.readline().strip(), f"ready {process.pid}")
                process.send_signal(signal.SIGTERM)
                stdout, stderr = process.communicate(timeout=3)
                self.assertEqual((process.returncode, stdout, stderr), (0, f"stopped {process.pid}\n", ""))
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=3)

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
            if spec.command and spec.grammar not in harnesswrap.VERBS:
                with self.subTest(wrapper=spec.name):
                    self.assert_refused(spec, self.invoke(spec, *self.valid[spec.grammar], id_exit=1), "caller is not root")

    def test_missing_copy_refuses_product_wrappers(self) -> None:
        (self.copy / "gideon/__main__.py").unlink()
        for spec in wrappers.WRAPPERS:
            if spec.command and spec.tree == "copy":
                with self.subTest(wrapper=spec.name):
                    result = self.invoke(spec, *self.valid[spec.grammar])
                    self.assert_refused(spec, result, "the whole release copy" if spec.grammar in harnesswrap.VERBS
                                        else "the release copy")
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

    def test_installed_and_harness_texts_name_the_invocation_and_mutators_search_for_it(self) -> None:
        for spec in wrappers.WRAPPERS:
            with self.subTest(wrapper=spec.name):
                text = wrappers.wrapper_text(spec)
                # The acceptance text embeds the sibling program's source whole, so the name appears there,
                # though its own harness child runs without the mark.
                self.assertEqual(report.GIDEON_SESSION_WRAPPER in text, (
                    spec.tree == "install-home" or spec.grammar in harnesswrap.VERBS or spec.grammar.startswith("ci-")
                    or spec.grammar == "acceptance"
                ))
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

    def assert_jobs_cover_timers(self) -> None:
        _, units = logs.source_names()
        timers = {name for name, files in units.items() if any(file.endswith(".timer") for file in files)}
        self.assertSetEqual(set(wrappers._LISTED_JOBS).union(wrappers._COUNTED_JOBS), timers)

    def test_listed_and_counted_jobs_partition_rendered_timers(self) -> None:
        self.assert_jobs_cover_timers()
        self.assertTrue(set(wrappers._LISTED_JOBS).isdisjoint(wrappers._COUNTED_JOBS))
        for name, statement in wrappers._LISTED_JOBS.items():
            self.assertTrue(statement.strip(), name)
        pattern = "|".join(map(shlex.quote, wrappers._LISTED_JOBS))
        self.assertIn(f'case "$1" in {pattern}) ;;', wrappers.wrapper_text(self.specs["logs"]))

    def test_timer_coverage_detects_missing_and_retired_jobs(self) -> None:
        with patch.dict(wrappers._LISTED_JOBS):
            del wrappers._LISTED_JOBS[self.scheduled[0]]
            with self.assertRaises(AssertionError):
                self.assert_jobs_cover_timers()
            spec = self.specs["logs"]
            self.assert_refused(spec, self.invoke(spec, self.scheduled[0]), "arguments")
        with patch.dict(wrappers._LISTED_JOBS, {"fixture-retired": "Counts alone."}), self.assertRaises(AssertionError):
            self.assert_jobs_cover_timers()

    def test_logs_redirects_counted_jobs_before_running_the_copy(self) -> None:
        spec = self.specs["logs"]
        counts = self.specs["log-counts"]
        fix = f"Fix: Run sudo {wrappers.WRAPPER_HOME / counts.name} NAME [NAME ...] --since TIME."
        for job in wrappers._COUNTED_JOBS:
            for arguments in ((job,), (self.scheduled[0], job), (job, self.scheduled[0]),
                              (job, "--since", COUNT_SINCE, "--grep", "fixture-private")):
                with self.subTest(arguments=arguments):
                    result = self.invoke(spec, *arguments)
                    self.assert_refused(spec, result, "a requested job")
                    self.assertEqual(result.stderr, wrappers._COUNTED_REFUSAL + "\n")
                    self.assertTrue(result.stderr.rstrip().endswith(fix))
                    self.assertNotIn(job, result.stderr)
            self.assert_product_call(spec, job, "--since", COUNT_SINCE, "--stack", "ci")

    def test_logs_refuses_invalid_names_and_flags(self) -> None:
        spec = self.specs["logs"]
        name = self.scheduled[0]
        for arguments in ((), (self.service,), ("registry",), ("docker-user",), (self.unit_file,), (name[:-1],), (name + "*",),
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
        with patch.dict(wrappers._LISTED_JOBS, {"example*": "Fixture counts."}):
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
        for grammar in ("ci-up", "ci-smoke", "ci-down", "ci-turns", "ci-eval-run", "ci-sample-build", "ci-program"):
            with self.subTest(grammar=grammar):
                spec = self.specs[grammar]
                verb = spec.grammar.removeprefix("ci-")
                self.assertEqual(spec.command, ())
                self.assertEqual(spec.passes_stdin, verb in {"turns", "eval-run", "program"})
                text = wrappers.wrapper_text(spec)
                self.assertEqual(text, "#!/usr/bin/python3 -I\n" + wrappers._HEADER
                                 + Path(siblingtree.__file__).read_text().rstrip()
                                 + f"\nraise SystemExit(main({verb!r}, sys.argv[1:]))\n")
                self.assert_refused(spec, self.invoke(spec, *self.valid[grammar]), "caller has no resolvable non-root sudo account")
                if grammar != "ci-down":
                    positionals = ("gideon-api",) if verb == "program" else ()
                    self.assert_refused(spec, self.invoke(spec, "--tag", "v9875.1.0", *positionals),
                                        "caller has no resolvable non-root sudo account")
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
        wrapper_runs["gideon-dev-turns"] = ("-m", "tools.turns")
        wrapper_runs["gideon-dev-turns-browser"] = ("-m", "tools.turns", "--browser", "--images")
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
        services, units = logs.source_names()
        options = argparse.Namespace(since=None, grep=None, follow=False)
        prefix = logs._journal_argv((), options)
        job_matches = {}
        for job in wrappers._COUNTED_JOBS:
            groups = [group for unit in units[job] for group in logs._unit_match_groups(unit)]
            job_matches[job] = tuple(logs._journal_argv(groups, options)[len(prefix):])
        facts = {"service_containers": {name: container_name(name) for name in services}, "job_matches": job_matches}
        self.assertEqual(wrappers._boxstate_facts(spec.grammar), facts)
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

    def test_rendered_binds_release_paths_and_ignores_the_caller_environment(self) -> None:
        spec = self.specs["rendered"]
        self.assertEqual(spec.name, "gideon-dev-rendered")
        self.assertEqual((spec.command, spec.passes_stdin), ((), False))
        facts = {
            "rendered_root": command._RENDERED_DIR,
            "units_dir": Path(NightlyServiceArtifact.relative_path).parent.name,
            "manifest_name": command._MANIFEST_NAME,
            "applied_name": command._APPLIED_NAME,
            "sibling_compose": str(Path(stackroots.CI_ROOT) / "compose.yaml"),
            "source_mount_target": API_MOUNT_TARGET,
        }
        self.assertEqual(wrappers.wrapper_text(spec), "#!/usr/bin/python3 -I\n" + wrappers._HEADER
                         + Path(boxstate.__file__).read_text().rstrip()
                         + f"\nraise SystemExit(main({spec.grammar!r}, sys.argv[1:], {facts!r}))\n")
        units = self.root / facts["units_dir"]
        units.mkdir()
        (units / "example.service").write_text("WorkingDirectory=/example/tree/\n")
        with (
            patch.object(command, "_RENDERED_DIR", str(self.root)),
            patch.object(stackroots, "CI_ROOT", str(self.root / "example-ci")),
        ):
            result = self.invoke(spec)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual([json.loads(line) for line in result.stdout.splitlines()], [
            {"units": "listed", "count": 1},
            {"unit": "example.service", "directories": ["/example/tree"], "other": 0},
            {"records": "missing", "rendered_at": None},
            {"sibling": "absent", "sources": [], "other": 0},
        ])
        self.assertFalse(self.planted.exists())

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

    def test_acceptance_text_refuses_before_tools_in_isolation(self) -> None:
        spec = self.specs["acceptance"]
        (self.caller / "yaml.py").write_text(f"from pathlib import Path\nPath({str(self.planted)!r}).touch()\n")
        tag, tree, release = ACCEPTANCE_STARTS
        for words in (tag, tree, (*tree, "--until", "boot"), release):
            with self.subTest(words=words):
                self.assert_refused(spec, self.invoke(spec, *words), "caller has no resolvable non-root sudo account")
        for invalid in ((*tree, "--keep"), (*tree, "--until", "services"), (*tree, "--dry-run"),
                      (*tree, *release), (*release, "--until", "boot"), ("--release", tag[0])):
            with self.subTest(words=invalid):
                self.assert_refused(spec, self.invoke(spec, *invalid), "arguments")
        result = subprocess.run([sys.executable, "-I", str(self.wrapper), "--out", "/example"],
                                cwd=self.caller, env={"PYTHONPATH": str(self.caller), "PATH": str(self.caller)},
                                capture_output=True, text=True, check=False)
        self.assert_refused(spec, result, "arguments")

    def test_marker_name_is_reserved_for_the_copy(self) -> None:
        root = Path(__file__).resolve().parent.parent
        self.assertFalse((root / wrappers.MARKER).exists())
        if (root / ".git").exists():
            result = subprocess.run(["git", "ls-files", "--", wrappers.MARKER], cwd=root,
                                    text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "")


class AcceptanceTextTests(_AcceptanceFixture):
    def test_built_acceptance_text_is_isolated_and_relays_a_signal(self) -> None:
        self.configure(mode="interrupt")
        marker = self.base / "planted"
        planted = f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
        (self.primary / "gideon").mkdir()
        (self.primary / "gideon/__init__.py").write_text(planted)
        (self.primary / "yaml.py").write_text(planted)
        process = self.built_process(self.tag, env={"PATH": str(self.primary), "HOME": str(self.primary),
                                                    "PYTHONPATH": str(self.primary), "SUDO_UID": "hostile", "LANG": "C"})
        run_id = self.run_id()
        wait_for(lambda: BOOT in self.rows(run_id))
        os.kill(process.pid, signal.SIGTERM)
        out, err = process.communicate(timeout=10)
        self.assertEqual((process.returncode, err), (1, ""))
        self.assertIn("fictitious interrupted teardown", out)
        self.assertIn("stopped: VM absent, run directory absent, firewall rule absent", out)
        self.assertEqual((self.base / "interrupts").read_text().splitlines(), [run_id])
        self.assertFalse(marker.exists())
        self.assert_closed()


class WorktreeAcceptanceTextTests(_WorktreeFixture):
    def test_built_worktree_and_release_programs_share_one_held_run(self) -> None:
        planted = self.base / "imported-from-session"
        (self.worktree / "yaml.py").write_text(f"from pathlib import Path\nPath({str(planted)!r}).touch()\n")
        env = {"PATH": str(self.worktree), "HOME": str(self.worktree), "PYTHONPATH": str(self.worktree)}
        with self.foreign_key.with_suffix(".pub").open("rb") as public_key:
            holder = self.built_process(*self.words, "--until", "boot", stdin=public_key, env=env)
        run_id = self.worktree_id()
        wait_for(lambda: acceptancewrap.HOLD_START in self.rows(run_id))
        self.assertTrue(self.lock.read_text().endswith(f"{run_id} held\n"))
        release = self.built_process("--release", run_id, env=env)
        reply, err = release.communicate(timeout=5)
        self.assertEqual((release.returncode, err), (0, ""), reply)
        self.assertEqual(reply.splitlines(), [f"release: asked for {run_id}"])
        out, err = holder.communicate(timeout=10)
        self.assertEqual((holder.returncode, err), (0, ""), out)
        self.assertIn(acceptancewrap.HOLD_END, out)
        self.assertIn(SWEEP, out)
        self.assertIn("released: VM absent, run directory absent, firewall rule absent, "
                      "sink listener absent, directory listener absent", out)
        self.assertEqual((self.base / "interrupts").read_text().splitlines(), [run_id])
        self.assertFalse(self.mark.exists())
        self.assertFalse(planted.exists())
        self.assert_closed()


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class SiblingHarnessWrapper(_SiblingFixture):
    def setUp(self) -> None:
        super().setUp()
        self.tool_log = self.base / "tools-called"
        self.planted = self.base / "planted"
        self.words, = (words for verb, words, _ in HARNESS_FORMS if verb == "turns")
        hostile = f"from pathlib import Path\nPath({str(self.planted)!r}).touch()\n"
        for name in ("json.py", "sitecustomize.py"):
            (self.worktree / name).write_text(hostile)
        entry = self.worktree / "tools/cistack/__main__.py"
        entry.parent.mkdir(parents=True)
        entry.write_text(hostile)
        self.environment = {
            "SUDO_UID": str(self.caller.uid), "PATH": str(self.worktree), "HOME": str(self.worktree),
            "PYTHONPATH": str(self.worktree), "PYTHONUSERBASE": str(self.worktree), "LANG": "C",
        }
        self.bind_wrapper("turns")

    def bind_wrapper(self, verb: str) -> None:
        self.spec, = (spec for spec in wrappers.WRAPPERS if spec.grammar == f"ci-{verb}")
        self.wrapper = self.base / self.spec.name
        self.assertTrue(self.spec.passes_stdin)
        source = wrappers.wrapper_text(self.spec)
        ending = f"raise SystemExit(main({verb!r}, sys.argv[1:]))\n"
        self.assertEqual(source, "#!/usr/bin/python3 -I\n" + wrappers._HEADER
                         + Path(siblingtree.__file__).read_text().rstrip() + "\n" + ending)
        # Supply the temporary tree and recording tools through the program's
        # ordinary seams, keeping the bound verb and the isolated text intact.
        recording = textwrap.dedent(f"""\
            def record(argv, kwargs):
                with Path({str(self.tool_log)!r}).open("a") as stream:
                    stream.write(json.dumps({{"argv": argv, "cwd": str(kwargs.get("cwd"))}}) + "\\n")
            def run_tool(argv, **kwargs):
                record(argv, kwargs)
                if argv[0] == {str(self.docker)!r}:
                    assert argv[1] == "ps", argv
                    return subprocess.CompletedProcess(argv, 0, "", "")
                assert argv[0] == "/usr/bin/git", argv
                if os.getuid() != 0:
                    for name in ("user", "group", "extra_groups"):
                        kwargs.pop(name, None)
                return subprocess.run(argv, **kwargs)
            def launch(argv, **kwargs):
                record(argv, kwargs)
                return subprocess.Popen(argv, **kwargs)
        """)
        account = (self.caller.name, "x", self.caller.uid, self.caller.gid, "", str(self.caller.home), "/bin/sh")
        self.wrapper.write_text(source.removesuffix(ending) + recording +
            f"raise SystemExit(main({verb!r}, sys.argv[1:], release_copy=Path({str(self.release)!r}), "
            f"state_home=Path({str(self.state)!r}), walk_root=Path({str(self.base)!r}), "
            f"compose=Path({str(self.compose)!r}), docker=Path({str(self.docker)!r}), "
            f"python=Path({sys.executable!r}), root=Caller({self.root.uid}, {self.root.gid}, "
            f"{self.root.name!r}, Path({str(self.root.home)!r})), "
            f"getpwuid=lambda uid: pwd.struct_passwd({account!r}), run=run_tool, popen=launch))\n")
        self.wrapper.chmod(0o755)

    def run_wrapper(self, *words: str, data: bytes = b"fictitious input\0\n") -> subprocess.CompletedProcess[bytes]:
        return subprocess.run([str(self.wrapper), *words], cwd=self.worktree, env=self.environment,
                              input=data, capture_output=True, check=False, timeout=5)

    def test_wrapper_by_path_runs_the_installed_harness_over_the_copy(self) -> None:
        self.assert_wrapper_run("turns", self.words)

    def test_eval_run_by_path_forwards_bare_keep(self) -> None:
        self.bind_wrapper("eval-run")
        words, = (words for verb, words, _ in HARNESS_FORMS if verb == "eval-run" and "--keep" in words)
        self.assert_wrapper_run("eval-run", words)

    def test_program_wrapper_by_path_forwards_each_service_and_its_input(self) -> None:
        self.bind_wrapper("program")
        for verb, words, _ in HARNESS_FORMS:
            if verb == "program":
                with self.subTest(service=words[0]):
                    self.assert_wrapper_run(verb, words)

    def assert_wrapper_run(self, verb: str, words: tuple[str, ...]) -> None:
        self.tool_log.unlink(missing_ok=True)
        self.release_entry.write_text(RECORD_INPUT + textwrap.dedent(f"""\
            from pathlib import Path
            copy = Path(sys.argv[3])
            Path({str(self.compose)!r}).write_text(json.dumps({{
                "services": {{"example": {{"volumes": [f"{{copy}}/gideon:/example:ro"]}}}}
            }}))
        """))
        data = b"fictitious input\0\n"
        result = self.run_wrapper("--worktree", str(self.worktree), *words, data=data)
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        copy, = (self.state / siblingtree.TREES_HOME.name / self.worktree.name).iterdir()
        expected = [verb, "--checkout", str(copy), *words, "-"]
        self.assertEqual(json.loads(result.stdout), {
            "argv": expected, "env": harnesswrap.CHILD_ENV, "input": hashlib.sha256(data).hexdigest(),
        })
        calls = [json.loads(line) for line in self.tool_log.read_text().splitlines()]
        launch, = (call for call in calls if call["argv"][0] == sys.executable)
        self.assertEqual(launch, {"argv": [sys.executable, "-B", "-s", "-m", "tools.cistack", *expected],
                                  "cwd": str(self.release)})
        self.assertFalse(self.planted.exists())

    def test_program_wrapper_refusals_precede_every_tool(self) -> None:
        self.bind_wrapper("program")
        for source in (("--worktree", str(self.worktree)), ("--tag", "v9876.0.0")):
            for words in PROGRAM_REFUSALS:
                with self.subTest(source=source[0], words=words):
                    self.assert_sibling_refused(self.run_wrapper(*source, *words), "arguments")
        self.assert_sibling_refused(
            self.run_wrapper("--worktree", str(self.worktree), "postgres", data=b"x" * (datafile.MAX_BYTES + 1)),
            "standard input exceeds the byte bound",
        )

    def test_wrapper_refusals_precede_every_tool(self) -> None:
        source = ("--worktree", str(self.worktree))
        cases = [
            (), ("--worktree",), ("--tag", "fictitious-tag"),
            *(source + (word,) for word in (
                "--keep", "--out", "--beside", "--challenger", "--stack", "--set", "--checkout", "--browser",
                "--no-instruction", "--unfiltered", "--unknown", "example", "--repeat=2", "-",
            )),
            source + ("--case",), source + ("--over", siblingtree.PUSH_TREE_NAME),
            source + ("--service", "--service"), source + ("--model", "general", "--model", "legal"),
            *(source + self.words[:index] + ("/example/private",) + self.words[index:]
              for index in range(len(self.words) + 1)),
        ]
        spec = siblingtree.VERBS["turns"]
        for flag in spec.valued_flags:
            cases.extend(source + (flag, value) for value in ("", "--example-option"))
        for words in cases:
            with self.subTest(words=words):
                result = self.run_wrapper(*words)
                self.assert_sibling_refused(result, "arguments")
        result = self.run_wrapper(*source, *self.words, data=b"x" * (datafile.MAX_BYTES + 1))
        self.assert_sibling_refused(result, "standard input exceeds the byte bound")
        result = self.run_wrapper("--worktree", "relative")
        self.assert_sibling_refused(result, "path must be absolute")

    def assert_sibling_refused(self, result: subprocess.CompletedProcess[bytes], detail: str) -> None:
        error = result.stderr.decode()
        self.assertEqual((result.returncode, result.stdout), (2, b""), error)
        self.assertTrue(error.startswith(f"{self.spec.name}: {detail}"), error)
        self.assertIn(" Fix: ", error)
        self.assertEqual(len(error.splitlines()), 1)
        self.assertFalse(self.tool_log.exists())
        self.assertFalse(self.state.exists())
        self.assertFalse(self.planted.exists())

    def test_stop_at_the_wrapper_reaches_both_group_members(self) -> None:
        grandchild = textwrap.dedent("""\
            import os, signal, time
            def stop(signum, frame):
                print(f"grandchild stopped {signum}", flush=True)
                raise SystemExit(0)
            signal.signal(signal.SIGTERM, stop)
            print(f"ready {os.getpid()} {os.getpgrp()}", flush=True)
            time.sleep(8)
        """)
        self.release_entry.write_text(textwrap.dedent(f"""\
            import signal, subprocess, sys, time
            def stop(signum, frame):
                print(f"child stopped {{signum}}", flush=True)
                raise SystemExit(0)
            signal.signal(signal.SIGTERM, stop)
            subprocess.Popen([sys.executable, "-c", {grandchild!r}])
            time.sleep(8)
        """))
        with subprocess.Popen(
            [str(self.wrapper), "--worktree", str(self.worktree)], cwd=self.worktree, env=self.environment,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as process:
            group = None
            try:
                assert process.stdout is not None
                with selectors.DefaultSelector() as ready:
                    ready.register(process.stdout, selectors.EVENT_READ)
                    self.assertTrue(ready.select(timeout=3), "stand-in group did not become ready")
                    mark, descendant, group_word = process.stdout.readline().split()
                self.assertEqual(mark, "ready")
                group = int(group_word)
                self.assertNotEqual(group, process.pid)
                self.assertEqual(os.getpgid(int(descendant)), group)
                self.assert_locked()
                process.send_signal(signal.SIGTERM)
                stdout, stderr = process.communicate(timeout=3)
                self.assertEqual(process.returncode, 1, stderr)
                self.assertCountEqual(stdout.splitlines(), [
                    f"child stopped {int(signal.SIGTERM)}", f"grandchild stopped {int(signal.SIGTERM)}",
                ])
                self.assertEqual(stderr, f"{self.spec.name}: interrupted. Fix: Retry the wrapper.\n")
                with self.assertRaises(ProcessLookupError):
                    os.killpg(group, 0)
            finally:
                if process.poll() is None:
                    if group is not None:
                        with suppress(ProcessLookupError):
                            os.killpg(group, signal.SIGKILL)
                    process.kill()
                    process.wait(timeout=3)


class OwnerExportHost(sysio.RealHost):
    """Run the real Git and filesystem calls as the temporary tree's owner."""

    def run(self, argv, **kwargs):
        words = list(argv)
        if words[0] == "/bin/sh":
            if words[5:7] == ["sudo", "-u"]:
                assert words[7] == pwd.getpwuid(os.getuid()).pw_name
                del words[5:8]
        elif words[0] == "/usr/bin/chown":
            words[words.index("root:root")] = f"{os.getuid()}:{os.getgid()}"
        elif words[0] == "/usr/bin/find":
            words[words.index("-uid") + 1] = str(os.getuid())
            words[words.index("-gid") + 1] = str(os.getgid())
        if kwargs.get("env") is not None:
            env = {**kwargs["env"], "GIT_CONFIG_GLOBAL": os.devnull}
            disable_git_auto_maintenance(env)
            kwargs["env"] = env
        return super().run(words, **{**kwargs, "timeout": 5})

    def chown(self, path, uid, gid):
        assert (uid, gid) == (0, 0)
        super().chown(path, os.getuid(), os.getgid())


@unittest.skipUnless(shutil.which("git") and shutil.which("ssh-keygen"), "git and ssh-keygen are required")
class WholeTagTests(unittest.TestCase):
    tag = "v9875.1.0"

    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.home = self.root / "copies"
        self.home.mkdir()
        (self.home / "tree-old").mkdir()
        (self.home / "current").symlink_to("tree-old")
        self.key = self.root / "example-key"
        release_key(self.key)
        self.git("init", "-q")
        for path in wrappers._ENTRYPOINTS:
            target = self.checkout / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("fictitious entrypoint\n")
        signers = self.checkout / releasetag.RELEASE_SIGNERS
        signers.parent.mkdir()
        signers.write_text('fictitious-release namespaces="git" ' + self.key.with_suffix(".pub").read_text())
        self.set_path = Path("eval/sets/eval-v9")
        _write(self.checkout / self.set_path, "build-gates/cases.jsonl", _case("extraction-001"))
        _write(self.checkout / self.set_path, "slices/example/cases.ids", "extraction-001")
        (self.checkout / ".gitattributes").write_text(
            "eval/sets/eval-v9/slices/example export-ignore\nexample.txt export-subst\n")
        (self.checkout / "example.txt").write_text("fictitious $Format:%H$\n")

    def git(self, *words: str) -> str:
        env = dict(releasetag.ROOT_GIT_ENV, HOME=str(self.root), GIT_CONFIG_GLOBAL=os.devnull)
        disable_git_auto_maintenance(env)
        result = subprocess.run(["git", "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
                                 *words], cwd=self.checkout, capture_output=True, text=True, check=False, timeout=5,
                                env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def commit(self) -> str:
        self.git("add", "-A")
        self.git("commit", "-qm", "fictitious tree")
        return self.git("rev-parse", "HEAD").strip()

    def export(self, commit: str) -> Path:
        state = wrappers._State(releasetag.CheckoutOwner(pwd.getpwuid(os.getuid()).pw_name, os.getuid()),
                                self.tag, commit, False, self.home / "tree-old", True, (), ())
        with patch.object(wrappers, "INSTALL_HOME", self.checkout), patch.object(wrappers, "SNAPSHOT_HOME", self.home):
            wrappers._export(OwnerExportHost(), state)
        return (self.home / "current").resolve()

    def test_equal_tracked_bytes_and_eval_set(self) -> None:
        commit = self.commit()
        signed_tag(self.git, self.key, self.tag, commit)
        copy = self.export(commit)
        self.assertTrue(copy.name.startswith("tree-"))
        paths = self.git("ls-tree", "-r", "--name-only", "-z", commit).split("\0")[:-1]
        actual = {p.relative_to(copy).as_posix() for p in copy.rglob("*") if p.is_file()}
        self.assertEqual(actual, set(paths) | {releasetag.MARKER})
        for name in paths:
            self.assertEqual((copy / name).read_bytes(), (self.checkout / name).read_bytes())
        self.assertEqual((copy / releasetag.MARKER).read_text(), f"{self.tag}\n{commit}\n")
        before = evalset.load_set(self.checkout / self.set_path)
        after = evalset.load_set(copy / self.set_path)
        self.assertIsNotNone(before.loaded, before.findings)
        self.assertIsNotNone(after.loaded, after.findings)
        assert before.loaded and after.loaded
        self.assertEqual(len(before.loaded.cases_by_id), len(after.loaded.cases_by_id))
        self.assertEqual(before.loaded.digest, after.loaded.digest)
        self.assertFalse(any(self.home.glob(".export-*")))

    def assert_unpublished(self, commit: str) -> None:
        with self.assertRaises(StepFailure) as failure:
            self.export(commit)
        self.assertIn("host provision --only dev-wrappers", failure.exception.fix)
        self.assertEqual(os.readlink(self.home / "current"), "tree-old")
        self.assertFalse(any(self.home.glob(".export-*")))

    def test_unsigned_tag(self) -> None:
        commit = self.commit()
        self.git("tag", "-a", "-m", "fictitious unsigned tag", self.tag)
        self.assert_unpublished(commit)

    def test_lightweight_tag(self) -> None:
        commit = self.commit()
        self.git("tag", self.tag)
        self.assert_unpublished(commit)

    def test_other_key(self) -> None:
        commit = self.commit()
        other = self.root / "foreign-key"
        release_key(other)
        signed_tag(self.git, other, self.tag, commit)
        self.assert_unpublished(commit)

    def test_link(self) -> None:
        (self.checkout / "example-link").symlink_to("example.txt")
        commit = self.commit()
        signed_tag(self.git, self.key, self.tag, commit)
        self.assert_unpublished(commit)

    def test_submodule_entry(self) -> None:
        commit = self.commit()
        self.git("update-index", "--add", "--cacheinfo", f"160000,{commit},example-submodule")
        self.git("commit", "-qm", "fictitious gitlink")
        commit = self.git("rev-parse", "HEAD").strip()
        signed_tag(self.git, self.key, self.tag, commit)
        self.assert_unpublished(commit)

    def test_reserved_marker(self) -> None:
        (self.checkout / releasetag.MARKER).write_text("fictitious marker")
        commit = self.commit()
        signed_tag(self.git, self.key, self.tag, commit)
        self.assert_unpublished(commit)

    def test_control_character(self) -> None:
        (self.checkout / "example\rfile").write_text("fictitious file")
        commit = self.commit()
        signed_tag(self.git, self.key, self.tag, commit)
        self.assert_unpublished(commit)
