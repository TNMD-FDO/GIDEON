"""Exercise the sibling wrappers over throwaway worktrees, pushes and signed tags."""

import ast
import fcntl
import grp
import hashlib
import inspect
import io
import json
import multiprocessing
import os
import pwd
import shutil
import signal
import stat
import subprocess
import sys
import textwrap
import time
import unittest
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout, suppress
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from typing import Any
from unittest.mock import Mock, patch

from conftest import disable_git_auto_maintenance
from test_harnesswrap import BAD_INSTRUCTIONS, RELEASE_INSTRUCTION

from gideon.evaluation import command as evaluation
from gideon.evaluation import datafile, evalset, kepthome, reference
from gideon.evaluation.turns.run import STOP_SWEEP_SECONDS
from gideon.host import courts, releasetag, report, siblingtree, stores, sysio
from gideon.host.render import ARTIFACTS, ci, command
from gideon.host.render.services import declared_sources
from gideon.host.render.systemd import NIGHTLY_SET_SLICES
from gideon.host.render.yamlout import dump
from gideon.host.steps import devwrappers
from gideon.turn.research import INSTRUCTION_IDS, INSTRUCTION_PATTERN, SAMPLING_IDS
from tools.cistack import program
from tools.cistack import run as cistack

ROOT = Path(__file__).resolve().parent.parent
HARNESS_FORMS = (
    ("eval-run", ("--slice", "smoke", "--slice", "judgments", "--kind", "candidate", "--force", "--decision",
                  "--unsigned", "--tuning", "--keep", "--against", "12345678-1234-1234-1234-123456789abc",
                  "--width", "123", "--baseline", "off", "--override", "fictional=1",
                  "--override", "other_fictional=true", "--thinking-budget", "off", "--sampling", SAMPLING_IDS[0],
                  "--generation", "caselaw__corpus-2030-01-02__fictional", "--over", "example-other", "--ranked"), True),
    ("eval-run", ("--slice", "judgments", "--instruction", RELEASE_INSTRUCTION), False),
    ("eval-run", ("--assessed",), True),
    ("eval-run", ("--kind", "smoke"), False),
    ("turns", ("--service", "--model", "legal", "--stream", "--repeat", "2", "--concurrent", "3",
               "--case", "example", "--case", "another-example", "--force", "--dry-run", "--answers",
               "--over", "example-other"), True),
    ("sample-build", ("--lockfile", "corpus-2030-01-02", "--promote", "--over", "example-other"), False),
    *(("program", (service,), True) for service in program.SERVICES),
)
PROGRAM_REFUSALS = (
    (), (ci.RELAY_SERVICE_NAME,), ("qdrant",), ("opensearch",),
    (f"{ci.CI_PROJECT}-gideon-api-1",), ("a" * 64,), ("/example/program.py",), ("--privileged",),
    ("gideon-api", "--over", "example-other"), ("gideon-api", "postgres"),
    ("gideon-api", "gideon-api"), ("gideon-api", "-"),
)
RECORD_INPUT = textwrap.dedent("""\
    import hashlib
    import json
    import os
    import sys
    print(json.dumps({
        "argv": sys.argv[1:], "env": dict(os.environ),
        "input": hashlib.sha256(sys.stdin.buffer.read()).hexdigest(),
    }))
""")


def release_key(key: Path) -> None:
    result = subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
                            capture_output=True, text=True, check=False, timeout=5)
    if result.returncode:
        raise AssertionError(result.stderr)


def signed_tag(git: Callable[..., str], key: Path, tag: str, commit: str) -> None:
    git("-c", "gpg.format=ssh", "-c", f"user.signingkey={key}",
        "tag", "-s", "-m", "fictitious signed release", tag, commit)


class _SiblingFixture(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.base.chmod(0o755)
        self.root = siblingtree.Caller(os.getuid(), os.getgid(), "example-root", self.base)
        account = pwd.getpwnam("nobody") if os.getuid() == 0 else pwd.getpwuid(os.getuid())
        self.caller = siblingtree.Caller(account.pw_uid, account.pw_gid, account.pw_name, self.base)
        self.primary = self.base / "primary checkout"
        self.worktree = self.primary / ".claude/worktrees/example-cycle"
        self.state = self.base / "state"
        self.compose = self.base / "compose.yaml"
        self.docker = self.base / "docker"
        self.release = self.base / "release"
        self.release_entry = self.release / "tools/cistack/__main__.py"
        self.release_entry.parent.mkdir(parents=True)
        self.release_entry.write_text("")
        self.release_program = self.release_entry.with_name("program.py")
        self.release_program.write_text("")
        self.primary.mkdir()
        self.git(self.primary, "init", "-q")
        (self.primary / "example").write_text("fictitious tracked text")
        self.git(self.primary, "add", "example")
        self.git(self.primary, "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
                 "commit", "-qm", "example")
        self.git(self.primary, "worktree", "add", "-qb", "example-cycle", str(self.worktree))
        for directory in (self.primary, self.worktree.parent.parent, self.worktree.parent, self.worktree):
            directory.chmod(0o755)
        for name in siblingtree.FILES:
            (self.worktree / name).write_bytes(b"fictitious lock text\0")
        for name in siblingtree.TREES:
            directory = self.worktree / name
            directory.mkdir(parents=True)
            (directory / "example.txt").write_text("fictitious directory text")
        if os.getuid() == 0:
            for path in (self.primary, *self.primary.rglob("*")):
                os.chown(path, self.caller.uid, self.caller.gid)
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.popen = Mock(side_effect=AssertionError("unexpected harness child"))
        self.git_directories: list[Path] = []
        self.child_code = 0
        self.render_child = True
        self.mounts: list[list[str]] = []
        self.docker_failure: str | None = None

    def write_document(self, copy: Path) -> None:
        self.compose.write_text(dump({"name": ci.CI_PROJECT, "services": {
            "example": {"volumes": [f"{copy}/gideon:/example:ro"]},
        }}))

    def assert_locked(self) -> None:
        with (self.state / siblingtree.LOCK_PATH.name).open("rb") as lock, self.assertRaises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def git(self, cwd: Path, *words: str) -> str:
        env = dict(siblingtree.CHILD_ENV, HOME=str(self.base))
        disable_git_auto_maintenance(env)
        result = subprocess.run(["git", *words], cwd=cwd, env=env,
                                capture_output=True, text=True, check=False, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def record(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((argv, kwargs.copy()))
        if argv[0] == "/usr/bin/git":
            directory = Path(kwargs["cwd"]).resolve()
            self.git_directories.append(directory)
            if directory.is_relative_to(self.state):
                self.assert_locked()
                self.assertNotIn("user", kwargs)
            else:
                self.assertEqual(kwargs["user"], self.caller.uid)
                self.assertEqual(kwargs["group"], self.caller.gid)
                self.assertEqual(kwargs["extra_groups"], ())
                self.assertEqual(kwargs["env"], dict(siblingtree.CHILD_ENV, HOME=str(self.caller.home),
                                                      GIT_CONFIG_NOSYSTEM="1"))
            if argv[1:3] == ["bundle", "create"]:
                self.assert_locked()
                output = kwargs["stdout"]
                details = os.fstat(output.fileno())
                self.assertEqual((details.st_uid, details.st_gid, stat.S_IMODE(details.st_mode)),
                                 (self.root.uid, self.root.gid, 0o600))
                staging = Path(output.name).parent
                self.assertEqual(staging.parent, self.state / siblingtree.STAGING_HOME.name)
                for path in (staging, staging.parent):
                    details = path.stat()
                    self.assertEqual((details.st_uid, details.st_gid, stat.S_IMODE(details.st_mode)),
                                     (self.root.uid, self.root.gid, 0o700))
            if os.getuid() != 0:
                # The identity is recorded above. An unprivileged test cannot call setgroups.
                for name in ("user", "group", "extra_groups"):
                    kwargs.pop(name, None)
            return subprocess.run(argv, **kwargs)
        self.assert_locked()
        if argv[0] == str(self.docker):
            ids = [f"{index + 1:064x}" for index in range(len(self.mounts))]
            if self.docker_failure == "unavailable":
                raise FileNotFoundError("example Docker executable")
            if argv[1] == "ps":
                self.assertEqual(argv[1:], ["ps", "--all", "--quiet", "--no-trunc", "--filter",
                                            f"label=com.docker.compose.project={ci.CI_PROJECT}"])
                return subprocess.CompletedProcess(argv, int(self.docker_failure == "ps"), "\n".join(ids), "")
            self.assertEqual(argv[1:], ["container", "inspect", "--format", "{{json .Mounts}}", *ids])
            rows = "\n".join(json.dumps([{"Source": source} for source in mounts]) for mounts in self.mounts)
            if self.docker_failure == "malformed":
                rows = "fictitious malformed mounts"
            return subprocess.CompletedProcess(argv, int(self.docker_failure == "inspect"), rows, "")
        if argv[5] in {"up", "smoke"} and self.render_child:
            self.write_document(Path(argv[-1]))
        elif argv[5:] == ["down", "--wipe"]:
            self.compose.unlink(missing_ok=True)
        return subprocess.CompletedProcess(argv, self.child_code, "", "")

    def invoke(self, *words: str, verb: str = "up", **overrides: Any) -> tuple[int, str]:
        options: dict[str, Any] = {
            "release_copy": self.release, "state_home": self.state, "getcwd": lambda: str(self.primary),
            "walk_root": self.base, "root": self.root, "environ": {"SUDO_UID": str(self.caller.uid)},
            "compose": self.compose, "docker": self.docker,
            "getpwuid": lambda uid: pwd.struct_passwd(
                (self.caller.name, "x", uid, self.caller.gid, "", str(self.caller.home), "/bin/sh")
            ),
            "run": self.record,
            "popen": self.popen,
        }
        options.update(overrides)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = siblingtree.main(verb, words, **options)
        return code, stderr.getvalue()

    def child_call(self, *, checkout: Path | None = None) -> tuple[list[str], dict[str, Any]]:
        argv, kwargs = next((argv, kwargs) for argv, kwargs in reversed(self.calls) if argv[0] == "/usr/bin/python3")
        self.assertEqual(kwargs, {"cwd": self.release if checkout is None else checkout, "env": siblingtree.CHILD_ENV,
                                  "stdin": subprocess.DEVNULL, "check": False})
        return argv, kwargs

    def converge(self, *, verb: str = "up", **overrides: Any) -> Path:
        self.assertEqual(self.invoke("--worktree", str(self.worktree), verb=verb, **overrides), (self.child_code, ""))
        argv, _ = self.child_call()
        copy = Path(argv[-1])
        self.assertEqual(argv, ["/usr/bin/python3", "-B", "-s", "-m", "tools.cistack", verb, "--checkout", str(copy)])
        self.assertEqual(copy.parent, self.state / siblingtree.TREES_HOME.name / self.worktree.name)
        self.assertRegex(copy.name, r"^[0-9a-f]{64}$")
        return copy

    def refused(
        self, *words: str, problem: str, code: int = 2, git_calls: int | None = None,
        verb: str = "up", **overrides: Any,
    ) -> str:
        status, error = self.invoke(*words, verb=verb, **overrides)
        self.assertEqual(status, code, error)
        self.assertEqual(len(error.splitlines()), 1)
        wrapper = "gideon-ci-smoke" if overrides.get("push_checkout") is not None else f"gideon-dev-ci-{verb}"
        self.assertTrue(error.startswith(f"{wrapper}: "), error)
        self.assertIn(problem, error)
        self.assertIn(" Fix: ", error)
        self.assertTrue(all(argv[0] == "/usr/bin/git" for argv, _ in self.calls))
        self.popen.assert_not_called()
        if git_calls is not None:
            self.assertEqual(len(self.calls), git_calls)
        # Once taken, the lock file survives so another wrapper cannot race a replacement.
        if self.state.exists():
            self.assertLessEqual(set(self.state.iterdir()), {self.state / siblingtree.LOCK_PATH.name})
        self.calls.clear()
        return error

    def assert_harness_forms(self, source: tuple[str, str], *, tag_copy: Path | None = None) -> None:
        for verb, words, passes in HARNESS_FORMS:
            with self.subTest(verb=verb, words=words, source=source[0]), TemporaryFile() as output:
                data = b"x" * datafile.MAX_BYTES if verb == "turns" else b"fictitious input\0\n"
                launches: list[Path] = []
                forwarded = (*words, "-") if passes else words
                expected_env = {
                    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LANG": "C.UTF-8",
                    "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1", "GIDEON_SESSION_WRAPPER": "1",
                }

                def launch(argv, *, verb=verb, forwarded=forwarded, expected_env=expected_env,
                           passes=passes, launches=launches, **kwargs):
                    self.assert_locked()
                    copy = tag_copy or next((self.state / siblingtree.TREES_HOME.name / self.worktree.name).iterdir())
                    self.assertEqual(argv, [sys.executable, "-B", "-s", "-m", "tools.cistack",
                                            verb, "--checkout", str(copy), *forwarded])
                    self.assertEqual(kwargs["cwd"], tag_copy or self.release)
                    self.assertEqual(kwargs["env"], expected_env)
                    self.assertTrue(kwargs["start_new_session"])
                    if passes:
                        info = os.fstat(kwargs["stdin"].fileno())
                        self.assertEqual((info.st_uid, stat.S_IMODE(info.st_mode), info.st_nlink),
                                         (self.root.uid, 0o600, 0))
                    else:
                        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
                    self.write_document(copy)
                    launches.append(copy)
                    return subprocess.Popen(argv, stdout=output, **kwargs)

                source_input = io.BytesIO(data)
                with patch.dict(os.environ, {"PYTHONPATH": "/example/hostile", "PATH": "/example/hostile"}):
                    self.assertEqual(self.invoke(*source, *words, verb=verb, stdin=source_input,
                                                 python=Path(sys.executable), popen=launch), (0, ""))
                self.assertEqual(len(launches), 1)
                output.seek(0)
                record = json.load(output)
                self.assertEqual(record, {"argv": [verb, "--checkout", str(launches[0]), *forwarded],
                                          "env": expected_env,
                                          "input": hashlib.sha256(data if passes else b"").hexdigest()})
                self.assertEqual(source_input.tell(), len(data) if passes else 0)


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class WorktreeTests(_SiblingFixture):
    def test_instruction_refuses_bad_words_and_repetition_before_git(self) -> None:
        source = ("--worktree", str(self.worktree))
        for value in BAD_INSTRUCTIONS:
            with self.subTest(value=value):
                self.refused(*source, "--instruction", value, verb="eval-run", problem="grammar", git_calls=0)
        repeated = ("--instruction", RELEASE_INSTRUCTION) * 2
        self.refused(*source, *repeated, verb="eval-run", problem="grammar", git_calls=0)

    def test_harness_words_refuse_before_opening_the_source(self) -> None:
        with patch.object(siblingtree, "_worktree") as worktree, patch.object(siblingtree, "_primary") as primary:
            for verb in siblingtree.VERBS:
                for bad_source in ((), ("--worktree",), ("--tag", "example"), ("--checkout", str(self.worktree))):
                    self.refused(*bad_source, verb=verb, problem="grammar", git_calls=0)
                positionals = ("gideon-api",) if verb == "program" else ()
                self.refused("--worktree", str(self.worktree), *positionals, verb=verb, problem="caller is not root",
                             git_calls=0, geteuid=lambda: self.root.uid + 1)
                self.refused("--worktree", str(self.worktree), *positionals, verb=verb, problem="sudo account",
                             git_calls=0, environ={})
            for source in (("--worktree", str(self.worktree)), ("--tag", "v9876.0.0")):
                for verb, spec in siblingtree.VERBS.items():
                    if verb != "eval-run":
                        self.refused(*source, "--keep", verb=verb, problem="grammar", git_calls=0)
                    for word in ("--kept", "--out", "--beside", "--challenger", "--stack", "--set", "--checkout",
                                 "--browser", "fictional-positional", "--fictional=value", "-"):
                        self.refused(*source, word, verb=verb, problem="grammar", git_calls=0)
                    for flag in spec.valued_flags:
                        for value in ("", "--fictional-option", "/example/private"):
                            self.refused(*source, flag, value, verb=verb, problem="grammar", git_calls=0)
                        self.refused(*source, flag, verb=verb, problem="grammar", git_calls=0)
                        self.refused(*source, flag + "=fictional", verb=verb, problem="grammar", git_calls=0)
                    for flag in spec.switches | spec.stdin_flags:
                        self.refused(*source, flag, flag, verb=verb, problem="grammar", git_calls=0)
                    for flag in spec.stdin_flags:
                        self.refused(*source, flag, "-", verb=verb, problem="grammar", git_calls=0)
                    for slug in (".", "..", siblingtree.PUSH_TREE_NAME, "example slug"):
                        self.refused(*source, "--over", slug, verb=verb, problem="grammar", git_calls=0)
                for verb, words, _ in HARNESS_FORMS:
                    spec = siblingtree.VERBS[verb]
                    for index in range(len(words) + 1):
                        self.refused(*source, *words[:index], "/example/private", *words[index:],
                                     verb=verb, problem="grammar", git_calls=0)
                    for flag in spec.valued_flags.keys() - spec.repeatable_flags:
                        if flag in words:
                            index = words.index(flag)
                            self.refused(*source, *words, *words[index:index + 2],
                                         verb=verb, problem="grammar", git_calls=0)
                for kind in ("nightly", "weekly-off"):
                    self.refused(*source, "--kind", kind, verb="eval-run", problem="grammar", git_calls=0)
                for flag in ("--unfiltered", "--no-instruction"):
                    self.refused(*source, flag, verb="turns", problem="grammar", git_calls=0)
                self.refused(*source, "--ranked", "--assessed", verb="eval-run", problem="grammar", git_calls=0)
                self.refused(*source, "--lockfile", "fictional", verb="sample-build", problem="grammar", git_calls=0)
            worktree.assert_not_called()
            primary.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_program_refuses_service_words_before_caller_input_or_staging(self) -> None:
        spec = siblingtree.VERBS["program"]
        [pattern] = spec.positionals
        self.assertEqual(set(pattern.pattern.split("|")), set(program.SERVICES))
        with patch.object(siblingtree, "_caller") as caller:
            for source in (("--worktree", str(self.worktree)), ("--tag", "v9876.0.0")):
                for words in PROGRAM_REFUSALS:
                    with self.subTest(source=source[0], words=words):
                        stdin = Mock(spec=io.BytesIO)
                        error = self.refused(*source, *words, verb="program", problem="grammar", git_calls=0, stdin=stdin)
                        for service in program.SERVICES:
                            self.assertIn(service, error)
                        stdin.read.assert_not_called()
            caller.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_harness_input_refused_before_opening_or_staging(self) -> None:
        for source in (("--worktree", str(self.worktree)), ("--tag", "v9876.0.0")):
            for verb, words, passes in HARNESS_FORMS:
                if not passes:
                    continue
                with (
                    self.subTest(source=source[0], verb=verb, words=words),
                    patch.object(siblingtree, "_worktree") as worktree,
                    patch.object(siblingtree, "_primary") as primary,
                ):
                    for extra in (1, 2):
                        oversized = io.BytesIO(b"x" * (datafile.MAX_BYTES + extra))
                        self.refused(*source, *words, verb=verb, problem="byte bound", git_calls=0, stdin=oversized)
                        self.assertEqual(oversized.tell(), datafile.MAX_BYTES + 1)
                    broken = Mock(spec=io.BytesIO)
                    broken.read.side_effect = OSError("fictitious private failure")
                    self.refused(*source, *words, verb=verb, problem="cannot read standard input", git_calls=0,
                                 stdin=broken)
                    worktree.assert_not_called()
                    primary.assert_not_called()
                    self.assertFalse(self.state.exists())

    def test_harness_child_vectors_worktree(self) -> None:
        self.release_entry.write_text(RECORD_INPUT)
        planted = self.worktree / "tools/cistack/__main__.py"
        planted.parent.mkdir(parents=True)
        planted.write_text("raise AssertionError('worktree code ran')\n")
        self.assert_harness_forms(("--worktree", str(self.worktree)))

    def test_program_requires_the_installed_release_to_carry_the_verb(self) -> None:
        self.release_program.unlink()
        planted = self.worktree / "tools/cistack/program.py"
        planted.parent.mkdir(parents=True)
        planted.write_text("raise AssertionError('worktree program ran')\n")
        status, error = self.invoke("--worktree", str(self.worktree), "gideon-api", verb="program",
                                    stdin=io.BytesIO(b"fictitious program"))
        self.assertEqual(status, 1, error)
        self.assertIn("lacks the program verb", error)
        self.assertIn("Fix: Upgrade to a release", error)
        self.assertEqual(len(error.splitlines()), 1)
        self.popen.assert_not_called()
        self.assertTrue(all(argv[0] == "/usr/bin/git" for argv, _ in self.calls))
        copy, = (self.state / siblingtree.TREES_HOME.name / self.worktree.name).iterdir()
        self.assertFalse((copy / "tools/cistack/program.py").exists())

    def test_harness_copy_refusals_start_no_child(self) -> None:
        with patch.object(siblingtree, "_copy_worktree", wraps=siblingtree._copy_worktree) as copy:
            self.refused("--worktree", "relative", verb="turns", stdin=io.BytesIO(b"example"),
                         problem="path", git_calls=0)
            copy.assert_not_called()
        planted = self.worktree / siblingtree.TREES[0] / "planted"
        planted.symlink_to(self.release_entry)
        self.refused("--worktree", str(self.worktree), verb="sample-build", problem=planted.name)
        planted.unlink()
        listed = self.worktree / siblingtree.FILES[0]
        original = listed.stat()
        real_fstat = os.fstat

        def foreign(fd: int) -> os.stat_result:
            details = real_fstat(fd)
            if details.st_ino != original.st_ino:
                return details
            fields = list(details)
            fields[4] = self.caller.uid + 100
            return os.stat_result(fields)

        with patch.object(siblingtree.os, "fstat", side_effect=foreign):
            self.refused("--worktree", str(self.worktree), verb="eval-run", problem=listed.name)

    def test_harness_child_failure_stands_and_unavailable_tool_refuses(self) -> None:
        self.release_entry.write_text("raise SystemExit(7)\n")
        with patch.object(siblingtree, "_prune") as prune:
            self.assertEqual(self.invoke("--worktree", str(self.worktree), verb="sample-build",
                                         python=Path(sys.executable), popen=subprocess.Popen), (7, ""))
            status, error = self.invoke("--worktree", str(self.worktree), verb="sample-build",
                                        python=self.base / "missing-python", popen=subprocess.Popen)
            self.assertEqual(status, 1)
            self.assertIn("cannot run tools.cistack. Fix:", error)
            prune.assert_not_called()

    def test_harness_stop_drains_group_before_releasing_lock(self) -> None:
        for signum, kill in ((signal.SIGTERM, False), (signal.SIGINT, False),
                             (signal.SIGHUP, False), (signal.SIGTERM, True)):
            with self.subTest(signum=signum, kill=kill):
                directory = self.base / f"stop-{signum}-{kill}"
                directory.mkdir()
                self.assert_harness_stop(directory, signum, kill=kill)

    def assert_harness_stop(self, directory: Path, signum: int, *, kill: bool) -> None:
        grandchild = textwrap.dedent(f"""\
            import os, signal, time
            from pathlib import Path
            directory = Path({str(directory)!r})
            def stop(signum, frame):
                with (directory / "grandchild-signals").open("a") as stream:
                    stream.write(str(signum) + "\\n")
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                signal.signal(sig, stop)
            (directory / "grandchild").write_text(str(os.getpid()))
            until = time.monotonic() + 8
            while not (directory / "release").exists() and time.monotonic() < until:
                time.sleep(0.02)
            (directory / "finished").touch()
        """)
        self.release_entry.write_text(textwrap.dedent(f"""\
            import os, signal, subprocess, sys, time
            from pathlib import Path
            directory = Path({str(directory)!r})
            def stop(signum, frame):
                (directory / "child-signal").write_text(str(signum))
                sys.exit(0)
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                signal.signal(sig, stop)
            subprocess.Popen([sys.executable, "-c", {grandchild!r}])
            (directory / "child").write_text(str(os.getpid()))
            time.sleep(8)
        """))

        def call_wrapper() -> None:
            with (
                patch.object(siblingtree, "STOP_SECONDS", 1.5 if kill else 5),
                patch.object(siblingtree, "_prune", side_effect=AssertionError("stopped child pruned")),
            ):
                result = self.invoke("--worktree", str(self.worktree), verb="turns", stdin=io.BytesIO(b"example"),
                                     python=Path(sys.executable), popen=subprocess.Popen)
            (directory / "result").write_text(json.dumps(result))

        def wait_for(predicate: Callable[[], bool]) -> None:
            until = time.monotonic() + 5
            while not predicate():
                self.assertLess(time.monotonic(), until, "timed out waiting for the harness process")
                time.sleep(0.02)

        wrapper = multiprocessing.get_context("fork").Process(target=call_wrapper)
        wrapper.start()
        group = None
        try:
            wait_for(lambda: all((directory / name).exists() and (directory / name).stat().st_size
                                 for name in ("child", "grandchild")))
            group = int((directory / "child").read_text())
            descendant = int((directory / "grandchild").read_text())
            self.assertEqual(os.getpgid(descendant), group)
            self.assert_locked()
            assert wrapper.pid is not None
            os.kill(wrapper.pid, signum)
            wait_for(lambda: (directory / "child-signal").exists() and (directory / "grandchild-signals").exists())
            wait_for(lambda: not Path(f"/proc/{group}").exists())
            self.assert_locked()
            self.assertTrue(wrapper.is_alive())
            self.assertTrue(Path(f"/proc/{descendant}").exists())
            received = signal.SIGTERM if signum == signal.SIGHUP else signum
            self.assertEqual((directory / "child-signal").read_text(), str(int(received)))
            os.kill(wrapper.pid, signal.SIGINT if signum != signal.SIGINT else signal.SIGTERM)
            if not kill:
                time.sleep(0.2)
                self.assert_locked()
                (directory / "release").touch()
            wrapper.join(5)
            self.assertEqual(wrapper.exitcode, 0)
            status, error = json.loads((directory / "result").read_text())
            self.assertEqual(status, 1)
            self.assertEqual(len(error.splitlines()), 1)
            self.assertIn("interrupted. Fix:", error)
            self.assertEqual((directory / "grandchild-signals").read_text().splitlines(), [str(int(received))])
            self.assertEqual((directory / "finished").exists(), not kill)
            with self.assertRaises(ProcessLookupError):
                os.killpg(group, 0)
            self.assertFalse(Path(f"/proc/{descendant}").exists())
            with (self.state / siblingtree.LOCK_PATH.name).open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            if wrapper.is_alive():
                (directory / "release").touch()
                if group is not None:
                    with suppress(ProcessLookupError):
                        os.killpg(group, signal.SIGKILL)
                wrapper.join(3)
                if wrapper.is_alive():
                    wrapper.kill()
                    wrapper.join(3)
            wrapper.close()

    def test_grammar_and_caller_refuse_before_git(self) -> None:
        for words in ((), ("--worktree",), ("--checkout", str(self.worktree)),
                      ("--worktree", str(self.worktree), "--wipe"), ("--tag", "example")):
            self.refused(*words, problem="grammar", git_calls=0)
        for environ in ({}, {"SUDO_UID": "0"}, {"SUDO_UID": "example"}, {"SUDO_UID": "-1"}):
            self.refused("--worktree", str(self.worktree), problem="sudo account", environ=environ, git_calls=0)
        self.refused("--worktree", str(self.worktree), problem="caller is not root",
                     geteuid=lambda: self.root.uid + 1, git_calls=0)

        def unknown(uid: int) -> pwd.struct_passwd:
            raise KeyError(uid)

        self.refused("--worktree", str(self.worktree), problem="sudo account", getpwuid=unknown, git_calls=0)

    def test_smoke_and_down_refuse_words_outside_their_grammar(self) -> None:
        for words in ((), ("--worktree",), ("--worktree", str(self.worktree), "--wipe"), ("--tag", "example")):
            self.refused(*words, verb="smoke", problem="grammar", git_calls=0)
        for words in (("--worktree", str(self.worktree)), ("--wipe", "--wipe"), ("--unknown",), ("--wipe=yes",)):
            self.refused(*words, verb="down", problem="grammar", git_calls=0)
        self.refused("--wipe", verb="down", problem="sudo account", environ={}, git_calls=0)
        self.refused("--worktree", str(self.worktree), verb="smoke", problem="caller is not root",
                     geteuid=lambda: self.root.uid + 1, git_calls=0)

    def test_path_must_be_absolute_normal_registered_and_one_slug_deep(self) -> None:
        unregistered = self.worktree.with_name("unregistered")
        unregistered.mkdir()
        if os.getuid() == 0:
            os.chown(unregistered, self.caller.uid, self.caller.gid)
        for path in ("relative", str(self.worktree) + "/", str(self.worktree) + "/.",
                     str(self.primary), str(self.worktree / "deeper"), str(unregistered)):
            with self.subTest(path=path):
                self.refused("--worktree", path, problem="path" if path != str(unregistered) else "registered")

    def test_reserved_push_slug_refuses_before_git(self) -> None:
        reserved = self.worktree.with_name(siblingtree.PUSH_TREE_NAME)
        self.git(self.primary, "-c", f"safe.directory={self.primary}", "worktree", "move",
                 str(self.worktree), str(reserved))
        self.refused("--worktree", str(reserved), problem="reserved", git_calls=0)

    def test_link_on_path_or_in_place_of_worktree_refuses(self) -> None:
        alias = self.base / "alias"
        alias.symlink_to(self.primary, target_is_directory=True)
        parent_alias = self.base / "parent-alias"
        parent_alias.symlink_to(self.base, target_is_directory=True)
        for prefix in (alias, parent_alias / self.primary.name):
            with self.subTest(prefix=prefix):
                self.refused("--worktree", str(prefix / ".claude/worktrees/example-cycle"),
                             problem="without following links", git_calls=0)
        moved = self.worktree.with_name("moved")
        self.worktree.rename(moved)
        self.worktree.symlink_to(moved, target_is_directory=True)
        self.refused("--worktree", str(self.worktree), problem="without following links", git_calls=0)

    def test_worktree_prefix_must_be_a_repository(self) -> None:
        prefix = self.base / "not-a-repository"
        path = prefix / ".claude/worktrees/example"
        path.mkdir(parents=True)
        for directory in (prefix, path.parent.parent, path.parent, path):
            directory.chmod(0o755)
            if os.getuid() == 0:
                os.chown(directory, self.caller.uid, self.caller.gid)
        self.refused("--worktree", str(path), problem="git could not read", git_calls=1)
        self.assertEqual(self.git_directories, [prefix])

    def test_registered_worktree_beneath_a_prefix_that_is_not_a_repository_refuses(self) -> None:
        prefix = self.primary / "nested-directory"
        path = prefix / ".claude/worktrees/nested-cycle"
        path.parent.mkdir(parents=True)
        self.git(self.primary, "-c", f"safe.directory={self.primary}", "worktree", "add", "--detach", str(path))
        for directory in (prefix, path.parent.parent, path.parent, path):
            directory.chmod(0o755)
            if os.getuid() == 0:
                os.chown(directory, self.caller.uid, self.caller.gid)
        self.refused("--worktree", str(path), problem="prefix", git_calls=1)
        self.assertEqual(self.git_directories, [prefix])

    def test_ancestor_writable_by_another_account_refuses(self) -> None:
        self.worktree.parent.chmod(0o777)
        self.refused("--worktree", str(self.worktree), problem="permissions")

    def test_group_write_passes_only_through_the_callers_private_group(self) -> None:
        for directory in (self.primary, self.worktree.parent, self.worktree):
            directory.chmod(0o775)
            if os.getuid() == 0:
                os.chown(directory, self.caller.uid, self.caller.gid)

        def group(members: list[str]) -> Callable[[int], grp.struct_group]:
            return lambda gid: grp.struct_group(("example-group", "x", gid, members))

        def accounts(*names: str) -> Callable[[], list[pwd.struct_passwd]]:
            return lambda: [pwd.struct_passwd((name, "x", 4000 + index, self.caller.gid, "", "/", "/bin/sh"))
                             for index, name in enumerate(names)]

        for members, names in ((["example-colleague"], (self.caller.name,)),
                               ([], (self.caller.name, "example-colleague"))):
            with self.subTest(members=members, names=names):
                self.refused("--worktree", str(self.worktree), problem="permissions",
                             getgrgid=group(members), getpwall=accounts(*names))
        self.converge(getgrgid=group([]), getpwall=accounts(self.caller.name))

    def test_git_reads_registration_only_as_the_caller_with_an_empty_environment(self) -> None:
        self.converge()
        (argv, kwargs), = (call for call in self.calls if call[0][0] == "/usr/bin/git")
        self.assertEqual(self.git_directories, [self.primary])
        self.assertEqual(argv[1:], ["worktree", "list", "--porcelain", "-z"])
        self.assertEqual(kwargs["env"], dict(siblingtree.CHILD_ENV, HOME=str(self.caller.home),
                                              GIT_CONFIG_NOSYSTEM="1"))
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertTrue(kwargs["capture_output"])
        self.assertEqual(kwargs["user"], self.caller.uid)
        self.assertEqual(kwargs["group"], self.caller.gid)
        self.assertEqual(kwargs["extra_groups"], ())

    def test_git_failure_refuses_even_with_a_path_on_stdout(self) -> None:
        def failed(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            self.calls.append((argv, kwargs))
            listing = f"worktree {self.primary}\0\0worktree {self.worktree}\0\0"
            return subprocess.CompletedProcess(argv, 1, listing, "fictitious diagnostic")

        self.refused("--worktree", str(self.worktree), problem="git could not read", git_calls=1, run=failed)

    def test_foreign_ownership_of_primary_and_worktree_refuses_before_git(self) -> None:
        real_fstat = os.fstat
        for path in (self.primary, self.worktree):
            inode = path.stat().st_ino

            def foreign(fd: int, inode: int = inode) -> os.stat_result:
                details = real_fstat(fd)
                if details.st_ino != inode:
                    return details
                fields = list(details)
                fields[4] = max(self.root.uid, self.caller.uid) + 100
                return os.stat_result(fields)

            with self.subTest(path=path), patch.object(siblingtree.os, "fstat", side_effect=foreign):
                self.refused("--worktree", str(self.worktree), problem="ownership", git_calls=0)
        self.assertEqual(self.git_directories, [])

    def test_root_owned_primary_refuses_before_git(self) -> None:
        root = siblingtree.Caller(0, 0, "root", self.base)
        real_fstat = os.fstat
        inode = self.primary.stat().st_ino

        def owned_by_root(fd: int) -> os.stat_result:
            details = real_fstat(fd)
            if details.st_ino != inode:
                return details
            fields = list(details)
            fields[4] = root.uid
            return os.stat_result(fields)

        with patch.object(siblingtree.os, "fstat", side_effect=owned_by_root):
            self.refused("--worktree", str(self.worktree), problem="primary is not owned",
                         root=root, geteuid=lambda: root.uid, git_calls=0)
        self.assertEqual(self.git_directories, [])

    def test_copy_modes_bytes_digest_and_reuse(self) -> None:
        (self.worktree / "unlisted").symlink_to("/example-unreadable")
        first_tree = self.worktree / siblingtree.TREES[0]
        cache = first_tree / "__pycache__"
        cache.mkdir()
        (cache / "example.pyc").write_bytes(b"cache")
        (first_tree / "example.pyc").write_bytes(b"cache")
        if os.getuid() == 0:
            for path in (cache, *cache.iterdir(), first_tree / "example.pyc"):
                os.chown(path, self.caller.uid, self.caller.gid)
        copy = self.converge(after_check=self.assert_locked)
        self.assertEqual(self.converge(), copy)
        self.assertFalse((copy / "unlisted").exists())
        self.assertFalse((copy / "example").exists())
        self.assertFalse(list(copy.rglob("__pycache__")))
        self.assertFalse(list(copy.rglob("*.pyc")))
        for name in siblingtree.FILES:
            self.assertEqual((copy / name).read_bytes(), (self.worktree / name).read_bytes())
        for name in siblingtree.TREES:
            self.assertEqual((copy / name / "example.txt").read_bytes(), (self.worktree / name / "example.txt").read_bytes())
        for path in (copy, *copy.rglob("*")):
            info = path.stat()
            self.assertEqual((info.st_uid, info.st_gid), (self.root.uid, self.root.gid))
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o755 if path.is_dir() else 0o644)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o755)
        for name in (siblingtree.TREES_HOME.name, siblingtree.TAGS_HOME.name, siblingtree.STAGING_HOME.name):
            self.assertEqual(stat.S_IMODE((self.state / name).stat().st_mode), 0o700)
        self.assertFalse(list((self.state / siblingtree.STAGING_HOME.name).iterdir()))
        (self.worktree / siblingtree.FILES[0]).write_bytes(b"fictitious lock text\1")
        self.assertNotEqual(self.converge(), copy)
        self.assertFalse(copy.exists())

    def test_copy_rejects_links_pipes_missing_entries_and_foreign_files(self) -> None:
        listed = self.worktree / siblingtree.FILES[0]
        original = listed.read_bytes()
        listed.unlink()
        self.refused("--worktree", str(self.worktree), problem=listed.name)
        listed.symlink_to(self.release_entry)
        self.refused("--worktree", str(self.worktree), problem=listed.name)
        listed.unlink()
        listed.write_bytes(original)
        if os.getuid() == 0:
            os.chown(listed, self.caller.uid, self.caller.gid)
        nested = self.worktree / siblingtree.TREES[0] / "planted"
        nested.symlink_to(self.release_entry)
        self.refused("--worktree", str(self.worktree), problem=nested.name)
        nested.unlink()
        os.mkfifo(nested)
        self.refused("--worktree", str(self.worktree), problem=nested.name)
        nested.unlink()
        real_fstat = os.fstat
        inode = listed.stat().st_ino

        def foreign(fd: int) -> os.stat_result:
            details = real_fstat(fd)
            if details.st_ino != inode:
                return details
            fields = list(details)
            fields[4] = self.caller.uid + 100
            return os.stat_result(fields)

        with patch.object(siblingtree.os, "fstat", side_effect=foreign):
            self.refused("--worktree", str(self.worktree), problem=listed.name)

    def test_entry_and_byte_ceilings_and_missing_release(self) -> None:
        self.refused("--worktree", str(self.worktree), problem="entry ceiling", max_entries=1)
        self.refused("--worktree", str(self.worktree), problem="byte ceiling", max_bytes=1)
        self.release_entry.unlink()
        self.refused("--worktree", str(self.worktree), problem="dev-wrappers")

    def test_a_name_outside_the_list_is_refused_before_open(self) -> None:
        copy = siblingtree._Copy(self.base / "unused", caller=self.caller, root=self.root,
                                 max_entries=1, max_bytes=1)
        with patch.object(siblingtree.os, "open") as opened, self.assertRaises(siblingtree.Refusal):
            copy.read(-1, "unlisted")
        opened.assert_not_called()

    def test_interrupted_copy_removes_staging(self) -> None:
        read = siblingtree._Copy.read

        def interrupted(copy: siblingtree._Copy, fd: int, name: str) -> None:
            read(copy, fd, name)
            raise KeyboardInterrupt

        with patch.object(siblingtree._Copy, "read", interrupted):
            self.refused("--worktree", str(self.worktree), problem="interrupted", code=1)

    def test_swap_after_check_uses_the_checked_descriptor(self) -> None:
        target = self.base / "foreign"
        target.mkdir()
        (target / siblingtree.FILES[0]).write_text("fictitious foreign text")
        checked = (self.worktree / siblingtree.FILES[0]).read_bytes()

        def swap() -> None:
            self.worktree.rename(self.worktree.with_name("checked"))
            self.worktree.symlink_to(target, target_is_directory=True)

        copy = self.converge(after_check=swap)
        self.assertEqual((copy / siblingtree.FILES[0]).read_bytes(), checked)

    def test_smoke_and_both_down_forms_run_the_installed_child(self) -> None:
        copy = self.converge(verb="smoke")
        self.assertTrue(copy.is_dir())
        for words in ((), ("--wipe",)):
            with self.subTest(words=words):
                self.calls.clear()
                self.assertEqual(self.invoke(*words, verb="down"), (0, ""))
                argv, _ = self.child_call()
                self.assertEqual(argv, ["/usr/bin/python3", "-B", "-s", "-m", "tools.cistack", "down", *words])
                self.assertFalse(any(argv[0] == "/usr/bin/git" for argv, _ in self.calls))

    def seed_copy(self, home: Path, name: str, revision: str) -> Path:
        parent = self.state / home.name
        copy = parent / name / revision
        copy.mkdir(parents=True)
        for directory, mode in ((self.state, 0o755), (parent, 0o700), (copy.parent, 0o755), (copy, 0o755)):
            directory.chmod(mode)
        (copy / "example.txt").write_text("fictitious tree contents")
        return copy

    def test_child_failure_after_render_keeps_both_copies_without_reading_docker(self) -> None:
        old = self.converge()
        (self.worktree / siblingtree.FILES[0]).write_bytes(b"fictitious changed lock text")
        stale = self.seed_copy(siblingtree.TAGS_HOME, "v9875.0.0", "a" * 40)
        self.calls.clear()
        self.child_code = 17
        new = self.converge()
        self.assertNotEqual(old, new)
        self.assertIn(str(new), self.compose.read_text())
        for copy in (old, new, stale):
            self.assertTrue(copy.is_dir())
        self.assertFalse(any(argv[0] == str(self.docker) for argv, _ in self.calls))

    def test_prune_keeps_the_document_and_every_container_mount_when_they_disagree(self) -> None:
        document = self.seed_copy(siblingtree.TREES_HOME, "example-document", "a" * 64)
        mounted = self.seed_copy(siblingtree.TREES_HOME, "example-mounted", "b" * 64)
        tag = self.seed_copy(siblingtree.TAGS_HOME, "v9875.0.0", "c" * 40)
        stale = self.seed_copy(siblingtree.TREES_HOME, "example-stale", "d" * 64)
        stale_tag = self.seed_copy(siblingtree.TAGS_HOME, "v9875.0.0", "c" * 64)
        self.write_document(document)
        self.mounts = [[str(mounted / "gideon"), "/data/example"], [str(tag / "gideon"), str(document / "gideon")]]
        self.render_child = False  # A smoke that skipped converge leaves the document in place.
        unused = self.converge(verb="smoke")
        for copy in (document, mounted, tag):
            self.assertTrue(copy.is_dir(), copy)
        for copy in (stale, stale_tag, unused):
            self.assertFalse(copy.exists(), copy)
        self.assertFalse(stale.parent.exists())
        docker_calls = [kwargs for argv, kwargs in self.calls if argv[0] == str(self.docker)]
        self.assertEqual(len(docker_calls), 2)
        for kwargs in docker_calls:
            self.assertEqual(kwargs, {"cwd": self.state, "env": siblingtree.CHILD_ENV, "stdin": subprocess.DEVNULL,
                                      "capture_output": True, "text": True, "check": False})

    def test_prune_keeps_a_tag_named_by_the_document_without_containers(self) -> None:
        tag = self.seed_copy(siblingtree.TAGS_HOME, "v9875.0.0", "a" * 40)
        stale = self.seed_copy(siblingtree.TAGS_HOME, "v9875.0.0", "a" * 64)
        tree = self.seed_copy(siblingtree.TREES_HOME, "example-unused", "b" * 64)
        self.write_document(tag)
        self.assertEqual(self.invoke(verb="down"), (0, ""))
        self.assertTrue(tag.is_dir())
        self.assertFalse(stale.exists())
        self.assertFalse(tree.exists())
        self.assertEqual(len([argv for argv, _ in self.calls if argv[0] == str(self.docker)]), 1)

    def test_prune_leaves_the_kept_home_untouched(self) -> None:
        stale = self.seed_copy(siblingtree.TREES_HOME, "example-unused", "b" * 64)
        home = self.state / kepthome.HOME.name
        run = home / "abcdefab-1234-1234-1234-123456789abc"
        files = {
            run / kepthome.ANSWERS: b"fictional answers",
            run / kepthome.SET / "example": b"fictional set",
            run / kepthome.PACKETS / ("a" * 64) / kepthome.MANIFEST: b"fictional manifest",
        }
        for path, data in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o600)
        home.chmod(0o700)
        self.converge()
        self.assertFalse(stale.exists())
        self.assertEqual({path: path.read_bytes() for path in files}, files)

    def test_prune_leaves_the_acceptance_homes_untouched(self) -> None:
        stale = self.seed_copy(siblingtree.TREES_HOME, "example-unused", "b" * 64)
        private = self.state / "acceptance"
        published = self.state / "acceptance-runs"
        files = {private / "repository/example": b"fictitious live repository",
                 private / "lock": b"fictitious held run", published / "example/rows.txt": b"fictitious rows"}
        for path, data in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        private.chmod(0o700)
        published.chmod(0o755)
        (private / "lock").chmod(0o600)
        with (private / "lock").open("rb") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.converge()
        self.assertFalse(stale.exists())
        self.assertEqual({path: path.read_bytes() for path in files}, files)

    def test_prune_absent_document_keeps_mounts_then_removes_all_when_none_remain(self) -> None:
        tree = self.seed_copy(siblingtree.TREES_HOME, "example-mounted", "a" * 64)
        tag = self.seed_copy(siblingtree.TAGS_HOME, "v9875.0.0", "b" * 40)
        self.mounts = [[str(tree / "gideon")]]
        self.assertEqual(self.invoke(verb="down"), (0, ""))
        self.assertTrue(tree.exists())
        self.assertFalse(tag.exists())
        self.mounts = []
        tag = self.seed_copy(siblingtree.TAGS_HOME, "v9875.0.0", "b" * 40)
        self.assertEqual(self.invoke(verb="down"), (0, ""))
        for home in (siblingtree.TREES_HOME, siblingtree.TAGS_HOME):
            self.assertFalse(list((self.state / home.name).iterdir()))
        self.assertFalse(tree.exists())
        self.assertFalse(tag.exists())

    def test_prune_unreadable_document_keeps_every_copy(self) -> None:
        tree = self.seed_copy(siblingtree.TREES_HOME, "example-tree", "a" * 64)
        tag = self.seed_copy(siblingtree.TAGS_HOME, "v9875.0.0", "b" * 40)
        self.compose.mkdir()
        code, error = self.invoke(verb="down")
        self.assertEqual(code, 0, error)
        self.assertIn("gideon-dev-ci-down: kept every copy: cannot read the sibling's rendered document.", error)
        self.assertIn(" Fix: ", error)
        self.assertEqual(len(error.splitlines()), 1)
        self.assertTrue(tree.is_dir())
        self.assertTrue(tag.is_dir())
        self.assertFalse(any(argv[0] == str(self.docker) for argv, _ in self.calls))

    def test_prune_unreadable_daemon_keeps_every_copy(self) -> None:
        tree = self.seed_copy(siblingtree.TREES_HOME, "example-tree", "a" * 64)
        tag = self.seed_copy(siblingtree.TAGS_HOME, "v9875.0.0", "b" * 40)
        self.write_document(tree)
        self.mounts = [[str(tree / "gideon")]]
        for failure in ("unavailable", "ps", "inspect", "malformed"):
            with self.subTest(failure=failure):
                self.calls.clear()
                self.docker_failure = failure
                code, error = self.invoke(verb="down")
                self.assertEqual(code, 0, error)
                self.assertTrue(error.startswith("gideon-dev-ci-down: kept every copy: "), error)
                self.assertIn("Docker", error)
                self.assertIn(" Fix: ", error)
                self.assertEqual(len(error.splitlines()), 1)
                self.assertTrue(tree.is_dir())
                self.assertTrue(tag.is_dir())
                self.assertEqual(len([argv for argv, _ in self.calls if argv[0] == str(self.docker)]),
                                 1 if failure in {"unavailable", "ps"} else 2)

    def test_held_lock_refuses_all_verbs_and_a_later_call_can_take_it(self) -> None:
        self.state.mkdir(mode=0o755)
        self.state.chmod(0o755)
        path = self.state / siblingtree.LOCK_PATH.name
        path.touch(mode=0o600)
        path.chmod(0o600)
        with path.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for verb in ("up", "smoke", "down"):
                words = () if verb == "down" else ("--worktree", str(self.worktree))
                self.refused(*words, verb=verb, problem="Wait for it to finish", code=1,
                             git_calls=0 if verb == "down" else 1)
        self.assertEqual(self.invoke(verb="down"), (0, ""))
        self.assertTrue(path.is_file())


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class PushTests(_SiblingFixture):
    def setUp(self) -> None:
        super().setUp()
        self.checkout = self.base / "runner" / "checkout"
        shutil.copytree(self.worktree, self.checkout, ignore=shutil.ignore_patterns(".git"))
        (self.checkout / "unlisted").write_text("fictitious unlisted text")
        if os.getuid() == 0:
            for path in (self.checkout, *self.checkout.rglob("*")):
                os.chown(path, self.caller.uid, self.caller.gid)

    def test_push_copies_only_named_inputs_and_runs_the_installed_child(self) -> None:
        self.assertFalse((self.checkout / ".git").exists())
        self.assertEqual(self.invoke(verb="smoke", push_checkout=self.checkout, after_check=self.assert_locked), (0, ""))
        argv, _ = self.child_call()
        copy = Path(argv[-1])
        self.assertEqual(argv, ["/usr/bin/python3", "-B", "-s", "-m", "tools.cistack", "smoke", "--checkout", str(copy)])
        self.assertEqual(copy.parent, self.state / siblingtree.TREES_HOME.name / siblingtree.PUSH_TREE_NAME)
        self.assertRegex(copy.name, r"^[0-9a-f]{64}$")
        expected_files = {Path(name) for name in siblingtree.FILES} | {Path(name) / "example.txt" for name in siblingtree.TREES}
        expected_directories = {parent for path in expected_files for parent in path.parents if parent != Path(".")}
        self.assertEqual({path.relative_to(copy) for path in copy.rglob("*")}, expected_files | expected_directories)
        for name in expected_files:
            self.assertEqual((copy / name).read_bytes(), (self.checkout / name).read_bytes())
        self.assertFalse((copy / "unlisted").exists())
        self.assertFalse(any(argv[0] == "/usr/bin/git" for argv, _ in self.calls))

    def test_link_on_checkout_path_refuses(self) -> None:
        alias = self.base / "runner-alias"
        alias.symlink_to(self.checkout.parent, target_is_directory=True)
        error = self.refused(verb="smoke", push_checkout=alias / self.checkout.name,
                             problem="without following links", git_calls=0)
        self.assertIn(siblingtree._PUSH_FIX, error)

    def test_link_as_listed_file_refuses(self) -> None:
        listed = self.checkout / siblingtree.FILES[0]
        listed.unlink()
        listed.symlink_to(self.release_entry)
        self.refused(verb="smoke", push_checkout=self.checkout, problem=listed.name, git_calls=0)

    def test_foreign_entry_and_final_directory_refuse(self) -> None:
        real_fstat = os.fstat
        listed = self.checkout / siblingtree.FILES[0]
        for path, problem in ((listed, listed.name), (self.checkout, "ownership")):
            inode = path.stat().st_ino

            def foreign(fd: int, inode: int = inode) -> os.stat_result:
                details = real_fstat(fd)
                if details.st_ino != inode:
                    return details
                fields = list(details)
                fields[4] = max(self.caller.uid, self.root.uid) + 100
                return os.stat_result(fields)

            with self.subTest(path=path), patch.object(siblingtree.os, "fstat", side_effect=foreign):
                self.refused(verb="smoke", push_checkout=self.checkout, problem=problem, git_calls=0)

    def test_root_owned_final_directory_refuses(self) -> None:
        root = siblingtree.Caller(0, 0, "root", self.base)
        real_fstat = os.fstat
        inode = self.checkout.stat().st_ino

        def owned_by_root(fd: int) -> os.stat_result:
            details = real_fstat(fd)
            if details.st_ino != inode:
                return details
            fields = list(details)
            fields[4] = root.uid
            return os.stat_result(fields)

        with patch.object(siblingtree.os, "fstat", side_effect=owned_by_root):
            error = self.refused(verb="smoke", push_checkout=self.checkout, problem="runner checkout is not owned",
                                 root=root, geteuid=lambda: root.uid, git_calls=0)
        self.assertIn(siblingtree._PUSH_FIX, error)

    def test_swap_after_check_uses_the_checked_descriptor(self) -> None:
        target = self.base / "replacement"
        shutil.copytree(self.checkout, target)
        listed = siblingtree.FILES[0]
        (target / listed).write_text("fictitious replacement text")
        if os.getuid() == 0:
            for path in (target, *target.rglob("*")):
                os.chown(path, self.caller.uid, self.caller.gid)
        checked = (self.checkout / listed).read_bytes()
        replacement_inodes = {path.stat().st_ino for path in (target, *target.rglob("*"))}
        real_open = os.open

        def opened(*args: Any, **kwargs: Any) -> int:
            fd = real_open(*args, **kwargs)
            if os.fstat(fd).st_ino in replacement_inodes:
                os.close(fd)
                self.fail("opened a replacement entry")
            return fd

        def swap() -> None:
            self.assert_locked()
            self.checkout.rename(self.checkout.with_name("checked"))
            target.rename(self.checkout)

        with patch.object(siblingtree.os, "open", side_effect=opened):
            self.assertEqual(self.invoke(verb="smoke", push_checkout=self.checkout, after_check=swap), (0, ""))
        argv, _ = self.child_call()
        self.assertEqual((Path(argv[-1]) / listed).read_bytes(), checked)
        self.assertFalse(any(argv[0] == "/usr/bin/git" for argv, _ in self.calls))

    def test_arguments_and_wrong_verbs_refuse_before_the_caller_is_read(self) -> None:
        for verb, words in (("smoke", ("example",)), ("smoke", ("",)),
                            ("smoke", ("--worktree", str(self.worktree))), ("up", ()), ("down", ())):
            with self.subTest(verb=verb, words=words), patch.object(siblingtree, "_caller") as caller:
                error = self.refused(*words, verb=verb, push_checkout=self.checkout, problem="grammar", git_calls=0)
                self.assertIn(f"{siblingtree.WRAPPER_HOME / 'gideon-ci-smoke'} without arguments", error)
                caller.assert_not_called()

    def test_missing_release_copy_refuses(self) -> None:
        self.release_entry.unlink()
        self.refused(verb="smoke", push_checkout=self.checkout, problem="dev-wrappers", git_calls=0)

    def test_root_and_unresolvable_sudo_accounts_refuse(self) -> None:
        self.refused(verb="smoke", push_checkout=self.checkout, problem="sudo account",
                     environ={"SUDO_UID": "0"}, git_calls=0)

        def unknown(uid: int) -> pwd.struct_passwd:
            raise KeyError(uid)

        self.refused(verb="smoke", push_checkout=self.checkout, problem="sudo account", getpwuid=unknown,
                     git_calls=0)

    def test_held_lock_skips_push_with_stage_rows_and_refuses_worktree(self) -> None:
        stdout = io.StringIO()
        with siblingtree._state_lock(state_home=self.state, root=self.root, walk_root=self.base), redirect_stdout(stdout):
            self.assert_locked()
            self.assertEqual(self.invoke(verb="smoke", push_checkout=self.checkout), (0, ""))
            self.assertEqual(self.calls, [])
            self.assertEqual(set(self.state.iterdir()), {self.state / siblingtree.LOCK_PATH.name})
            self.refused("--worktree", str(self.worktree), verb="smoke", problem="Wait for it to finish",
                         code=1, git_calls=1)
        rows = (
            report.StageResult("preconditions", True, f"{self.checkout} checked; the release copy present", ""),
            report.StageResult("skipped", True, siblingtree._SKIP_DETAIL, ""),
        )
        self.assertEqual(stdout.getvalue(), "\n".join(report.stage_line(row) for row in rows) + "\n")


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class RefusalTests(_SiblingFixture):
    def test_group_write_requires_the_callers_gid(self) -> None:
        directories = (self.primary, self.worktree.parent, self.worktree)
        gid = max(path.stat().st_gid for path in directories) + 100
        self.caller = siblingtree.Caller(self.caller.uid, gid, self.caller.name, self.caller.home)

        def group(gid: int) -> grp.struct_group:
            return grp.struct_group(("example-group", "x", gid, [self.caller.name]))

        def accounts() -> list[pwd.struct_passwd]:
            return [pwd.struct_passwd((self.caller.name, "x", self.caller.uid, self.caller.gid,
                                       "", str(self.caller.home), "/bin/sh"))]

        for directory in directories:
            directory.chmod(0o775)
        self.refused("--worktree", str(self.worktree), problem="unsafe ownership or permissions on the path",
                     git_calls=0, getgrgid=group, getpwall=accounts)
        self.assertFalse(self.state.exists())
        for directory in directories:
            directory.chmod(0o755)
        self.converge(getgrgid=group, getpwall=accounts)

    def test_group_write_refuses_an_unresolvable_group(self) -> None:
        for directory in (self.primary, self.worktree.parent, self.worktree):
            directory.chmod(0o775)
        for exception in (KeyError, OverflowError):
            with self.subTest(exception=exception):
                getgrgid = Mock(side_effect=exception)
                self.refused("--worktree", str(self.worktree), problem="unsafe ownership or permissions on the path",
                             git_calls=0, getgrgid=getgrgid)
                getgrgid.assert_called_once_with(self.caller.gid)
                self.assertFalse(self.state.exists())

    def assert_unsafe_state_directory(self, path: Path) -> None:
        before = path.lstat()
        contents = set(path.iterdir()) if stat.S_ISDIR(before.st_mode) else path.read_bytes()
        lock = self.state / siblingtree.LOCK_PATH.name
        lock_inode = None if path == self.state else lock.stat().st_ino
        self.calls.clear()
        status, error = self.invoke("--worktree", str(self.worktree))
        self.assertEqual(status, 1, error)
        self.assertEqual(len(error.splitlines()), 1)
        self.assertIn(f"unsafe state directory {str(path)!r}.", error)
        self.assertIn(" Fix: ", error)
        self.assertEqual([argv for argv, _ in self.calls],
                         [["/usr/bin/git", "worktree", "list", "--porcelain", "-z"]])
        self.popen.assert_not_called()
        after = path.lstat()
        self.assertEqual((after.st_ino, after.st_mode, after.st_uid, after.st_gid),
                         (before.st_ino, before.st_mode, before.st_uid, before.st_gid))
        if stat.S_ISDIR(before.st_mode):
            self.assertEqual(set(path.iterdir()), contents)
        else:
            self.assertEqual(path.read_bytes(), contents)
        if path == self.state:
            self.assertFalse(lock.exists())
        else:
            self.assertEqual(lock.stat().st_ino, lock_inode)
            self.assertFalse(list((self.state / siblingtree.STAGING_HOME.name).iterdir()))

    def assert_wrong_state_owner_refused(self, path: Path) -> None:
        real_lstat = Path.lstat
        for field in (stat.ST_UID, stat.ST_GID):
            def foreign(entry: Path, field: int = field) -> os.stat_result:
                details = real_lstat(entry)
                if entry != path:
                    return details
                fields = list(details)
                fields[field] += 100
                return os.stat_result(fields)

            with self.subTest(field=field), patch.object(Path, "lstat", foreign):
                self.assert_unsafe_state_directory(path)

    def test_state_home_refuses_wrong_modes(self) -> None:
        self.state.mkdir()
        for mode in (0o700, 0o775):
            with self.subTest(mode=mode):
                self.state.chmod(mode)
                self.assert_unsafe_state_directory(self.state)
                self.assertFalse(list(self.state.iterdir()))

    def test_state_home_refuses_a_regular_file(self) -> None:
        self.state.write_bytes(b"fictitious state file")
        self.state.chmod(0o755)
        self.assert_unsafe_state_directory(self.state)

    def test_state_home_refuses_wrong_owner(self) -> None:
        self.state.mkdir()
        self.state.chmod(0o755)
        self.assert_wrong_state_owner_refused(self.state)
        self.assertFalse(list(self.state.iterdir()))

    def test_reused_copy_refuses_wrong_modes(self) -> None:
        copy = self.converge()
        for mode in (0o700, 0o775):
            with self.subTest(mode=mode):
                copy.chmod(mode)
                self.assert_unsafe_state_directory(copy)

    def test_reused_copy_refuses_a_regular_file(self) -> None:
        copy = self.converge()
        shutil.rmtree(copy)
        copy.write_bytes(b"fictitious replacement file")
        copy.chmod(0o755)
        self.assert_unsafe_state_directory(copy)

    def test_reused_copy_refuses_wrong_owner(self) -> None:
        copy = self.converge()
        self.assert_wrong_state_owner_refused(copy)

    def assert_byte_ceiling(self) -> Path:
        sizes = [(self.worktree / name).stat().st_size for name in siblingtree.FILES]
        sizes.extend(path.stat().st_size for name in siblingtree.TREES
                     for path in (self.worktree / name).rglob("*") if path.is_file())
        total = sum(sizes)
        self.assertLess(max(sizes), total - 1)
        self.refused("--worktree", str(self.worktree), problem="tree exceeds the byte ceiling.",
                     git_calls=1, max_bytes=total - 1)
        return self.converge(max_bytes=total)

    def test_byte_ceiling_across_files(self) -> None:
        self.assert_byte_ceiling()

    def test_byte_ceiling_across_blocks(self) -> None:
        listed = self.worktree / siblingtree.FILES[0]
        listed.write_bytes(b"x" * (3 * 65536))
        copy = self.assert_byte_ceiling()
        self.assertEqual((copy / listed.relative_to(self.worktree)).read_bytes(), listed.read_bytes())

    def test_entry_ceiling_across_listed_inputs(self) -> None:
        total = sum(len(Path(name).parts) for name in (*siblingtree.FILES, *siblingtree.TREES))
        total += sum(1 for name in siblingtree.TREES for _ in (self.worktree / name).rglob("*"))
        self.refused("--worktree", str(self.worktree), problem="tree exceeds the entry ceiling.",
                     git_calls=1, max_entries=total - 1)
        self.converge(max_entries=total)

    def nested_entry_with_decoy(self) -> Path:
        nested = self.worktree / siblingtree.TREES[0] / "example-child" / "example-grandchild" / "nested.txt"
        nested.parent.mkdir(parents=True)
        decoy = self.base / "decoy"
        decoy.mkdir()
        decoy_file = decoy / nested.name
        decoy_file.write_bytes(b"fictitious decoy bytes")
        if os.getuid() == 0:
            for path in (nested.parent.parent, nested.parent, decoy, decoy_file):
                os.chown(path, self.caller.uid, self.caller.gid)
        # A recursive read that loses its descriptor sees only the decoy file.
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(decoy)
        return nested

    def test_nested_tree_copies_through_the_checked_descriptor(self) -> None:
        nested = self.nested_entry_with_decoy()
        nested.write_bytes(b"fictitious nested bytes")
        if os.getuid() == 0:
            os.chown(nested, self.caller.uid, self.caller.gid)
        copy = self.converge()
        source_tree = self.worktree / siblingtree.TREES[0]
        copied_tree = copy / siblingtree.TREES[0]
        self.assertEqual({path.relative_to(copied_tree) for path in copied_tree.rglob("*")},
                         {path.relative_to(source_tree) for path in source_tree.rglob("*")})
        self.assertEqual((copy / nested.relative_to(self.worktree)).read_bytes(), nested.read_bytes())
        for path in (copied_tree, *copied_tree.rglob("*")):
            info = path.stat()
            self.assertEqual((info.st_uid, info.st_gid), (self.root.uid, self.root.gid))
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o755 if path.is_dir() else 0o644)

    def test_nested_tree_refuses_unsafe_entries(self) -> None:
        nested = self.nested_entry_with_decoy()
        problem = f"unsafe tree entry {str(nested.relative_to(self.worktree))!r}."
        nested.symlink_to(self.release_entry)
        if os.getuid() == 0:
            os.chown(nested, self.caller.uid, self.caller.gid, follow_symlinks=False)
        self.refused("--worktree", str(self.worktree), problem=problem, git_calls=1)
        nested.unlink()
        os.mkfifo(nested)
        if os.getuid() == 0:
            os.chown(nested, self.caller.uid, self.caller.gid)
        self.refused("--worktree", str(self.worktree), problem=problem, git_calls=1)
        nested.unlink()
        nested.write_bytes(b"fictitious foreign file bytes")
        if os.getuid() == 0:
            os.chown(nested, self.caller.uid, self.caller.gid)
        real_fstat = os.fstat
        inode = nested.stat().st_ino

        def foreign(fd: int) -> os.stat_result:
            details = real_fstat(fd)
            if details.st_ino != inode:
                return details
            fields = list(details)
            fields[stat.ST_UID] = max(self.caller.uid, self.root.uid) + 100
            return os.stat_result(fields)

        with patch.object(siblingtree.os, "fstat", side_effect=foreign):
            self.refused("--worktree", str(self.worktree), problem=problem, git_calls=1)

    def test_worktree_path_refuses_a_parent_component(self) -> None:
        path = self.worktree.parent / ".." / self.worktree.parent.name / self.worktree.name
        self.refused("--worktree", str(path), problem="path must be absolute and already normal.", git_calls=0)
        self.assertFalse(self.state.exists())

    def test_worktree_path_refuses_forbidden_characters(self) -> None:
        for suffix in ("\n", "\r", "\0"):
            with self.subTest(suffix=suffix):
                self.refused("--worktree", str(self.worktree) + suffix,
                             problem="path must be absolute and already normal.", git_calls=0)
                self.assertFalse(self.state.exists())

    def test_worktree_path_refuses_a_relative_path(self) -> None:
        path = self.worktree.relative_to(self.base)
        self.refused("--worktree", str(path), problem="path must be absolute and already normal.", git_calls=0)
        self.assertFalse(self.state.exists())

    def test_tag_and_push_paths_must_be_absolute_and_normal(self) -> None:
        path = self.primary / ".." / self.primary.name
        with self.subTest(source="tag"):
            self.refused("--tag", "v9875.4.3", getcwd=lambda: str(path),
                         problem="path must be absolute and already normal.", git_calls=0)
            self.assertFalse(self.state.exists())
        with self.subTest(source="push"):
            self.refused(verb="smoke", push_checkout=self.worktree.relative_to(self.base),
                         problem="path must be absolute and already normal.", git_calls=0)
            self.assertFalse(self.state.exists())

    def test_git_launch_failure_refuses_before_staging(self) -> None:
        def failed(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            self.calls.append((argv, kwargs))
            self.assertEqual(argv, ["/usr/bin/git", "worktree", "list", "--porcelain", "-z"])
            raise FileNotFoundError("fictitious git executable")

        self.refused("--worktree", str(self.worktree), problem="cannot run git.", code=1, git_calls=1, run=failed)
        self.assertFalse(self.state.exists())

    def assert_child_launch_failure(self, verb: str, *words: str) -> list[str]:
        def failed(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if argv[0] == "/usr/bin/python3":
                self.calls.append((argv, kwargs))
                self.assert_locked()
                raise FileNotFoundError("fictitious tools.cistack executable")
            return self.record(argv, **kwargs)

        self.calls.clear()
        status, error = self.invoke(*words, verb=verb, run=failed)
        self.assertEqual(status, 1, error)
        self.assertEqual(len(error.splitlines()), 1)
        self.assertIn(f"gideon-dev-ci-{verb}: cannot run tools.cistack.", error)
        self.assertIn(" Fix: ", error)
        self.popen.assert_not_called()
        self.assertFalse(list((self.state / siblingtree.STAGING_HOME.name).iterdir()))
        self.assertTrue((self.state / siblingtree.LOCK_PATH.name).is_file())
        argv, _ = self.child_call()
        return argv

    def assert_published_copy_survives_child_failure(self, verb: str) -> None:
        argv = self.assert_child_launch_failure(verb, "--worktree", str(self.worktree))
        self.assertEqual([called[0] for called, _ in self.calls], ["/usr/bin/git", "/usr/bin/python3"])
        copy = Path(argv[-1])
        self.assertEqual(argv, ["/usr/bin/python3", "-B", "-s", "-m", "tools.cistack", verb, "--checkout", str(copy)])
        self.assertEqual(copy.parent, self.state / siblingtree.TREES_HOME.name / self.worktree.name)
        self.assertEqual(list(copy.parent.iterdir()), [copy])
        for name in siblingtree.FILES:
            self.assertEqual((copy / name).read_bytes(), (self.worktree / name).read_bytes())
        for name in siblingtree.TREES:
            self.assertEqual((copy / name / "example.txt").read_bytes(), (self.worktree / name / "example.txt").read_bytes())
        inode = copy.stat().st_ino
        self.assertEqual(self.converge(verb=verb), copy)
        self.assertEqual(copy.stat().st_ino, inode)

    def test_up_child_launch_failure_keeps_the_copy(self) -> None:
        self.assert_published_copy_survives_child_failure("up")

    def test_smoke_child_launch_failure_keeps_the_copy(self) -> None:
        self.assert_published_copy_survives_child_failure("smoke")

    def test_down_child_launch_failure_keeps_the_earlier_copy(self) -> None:
        copy = self.converge()
        inode = copy.stat().st_ino
        argv = self.assert_child_launch_failure("down")
        self.assertEqual([called for called, _ in self.calls], [argv])
        self.assertEqual(argv, ["/usr/bin/python3", "-B", "-s", "-m", "tools.cistack", "down"])
        self.assertEqual(list(copy.parent.iterdir()), [copy])
        self.assertEqual(copy.stat().st_ino, inode)
        self.assertEqual(self.invoke(verb="down"), (0, ""))
        self.assertEqual(copy.stat().st_ino, inode)


@unittest.skipUnless(shutil.which("git") and shutil.which("ssh-keygen"), "git and ssh-keygen are required")
class _TagFixture(_SiblingFixture):
    tag = "v9875.4.3-rc.1"

    def setUp(self) -> None:
        super().setUp()
        caller_home = self.base / "caller-home"
        caller_home.mkdir()
        self.caller = siblingtree.Caller(self.caller.uid, self.caller.gid, self.caller.name, caller_home)
        if os.getuid() == 0:
            os.chown(caller_home, self.caller.uid, self.caller.gid)
        self.release_key = self.base / "release-key"
        self.foreign_key = self.base / "foreign-key"
        for key in (self.release_key, self.foreign_key):
            release_key(key)
        self.signers = self.release / releasetag.RELEASE_SIGNERS
        self.signers.parent.mkdir()
        self.signers.write_text('fictitious-release namespaces="git" '
                                + self.release_key.with_suffix(".pub").read_text())
        entry = self.primary / "tools/cistack/__main__.py"
        entry.parent.mkdir(parents=True)
        entry.write_text("print('fictitious entrypoint')\n")
        omitted = self.primary / "example archive-ignored.txt"
        omitted.write_text("fictitious tracked file\n")
        (self.primary / ".gitattributes").write_text('"example archive-ignored.txt" export-ignore\n')
        executable = self.primary / "example-executable"
        executable.write_text("fictitious executable text\n")
        executable.chmod(0o755)
        tag_signers = self.primary / releasetag.RELEASE_SIGNERS
        tag_signers.parent.mkdir()
        tag_signers.write_text('fictitious-foreign namespaces="git" '
                               + self.foreign_key.with_suffix(".pub").read_text())
        self.primary_git("add", ".gitattributes", "example archive-ignored.txt", "example-executable",
                         entry.relative_to(self.primary).as_posix(), tag_signers.relative_to(self.primary).as_posix())
        self.primary_git("commit", "-qm", "fictitious release tree")
        self.commit = self.primary_git("rev-parse", "HEAD").strip()
        (self.primary / "untracked-example").write_text("fictitious untracked file\n")
        self.hand_back_primary()

    def primary_git(self, *words: str) -> str:
        # Fixture setup may run as root on a runner; the actual wrapper's Git
        # is always recorded and uses the checked identity.
        return self.git(self.primary, "-c", f"safe.directory={self.primary}",
                        "-c", "user.name=Example Release Maintainer", "-c", "user.email=example@example.invalid", *words)

    def hand_back_primary(self) -> None:
        if os.getuid() == 0:
            for path in (self.primary, *self.primary.rglob("*")):
                os.chown(path, self.caller.uid, self.caller.gid, follow_symlinks=False)

    def sign(self, key: Path) -> None:
        signed_tag(self.primary_git, key, self.tag, self.commit)
        self.hand_back_primary()


class TagTests(_TagFixture):
    def export(self, *, verb: str = "up", **overrides: Any) -> Path:
        self.assertEqual(self.invoke("--tag", self.tag, verb=verb, **overrides), (self.child_code, ""))
        copy = self.state / siblingtree.TAGS_HOME.name / self.tag / self.commit
        argv, _ = self.child_call(checkout=copy)
        self.assertEqual(argv, ["/usr/bin/python3", "-B", "-s", "-m", "tools.cistack", verb, "--checkout", str(copy)])
        return copy

    def test_harness_child_vectors_tag(self) -> None:
        entry = self.primary / "tools/cistack/__main__.py"
        entry.write_text(RECORD_INPUT)
        entry.with_name("program.py").write_text("")
        self.primary_git("add", "tools/cistack/__main__.py", "tools/cistack/program.py")
        self.primary_git("commit", "-qm", "fictitious recording entrypoint")
        self.commit = self.primary_git("rev-parse", "HEAD").strip()
        self.sign(self.release_key)
        copy = self.state / siblingtree.TAGS_HOME.name / self.tag / self.commit
        self.assert_harness_forms(("--tag", self.tag), tag_copy=copy)

    def test_program_requires_the_signed_tag_to_carry_the_verb(self) -> None:
        self.sign(self.release_key)
        status, error = self.invoke("--tag", self.tag, "postgres", verb="program",
                                    stdin=io.BytesIO(b"SELECT 1;\n"))
        self.assertEqual(status, 1, error)
        self.assertIn("lacks the program verb", error)
        self.assertIn("Fix: Use a signed release tag", error)
        self.assertEqual(len(error.splitlines()), 1)
        self.popen.assert_not_called()
        self.assertTrue(all(argv[0] == "/usr/bin/git" for argv, _ in self.calls))
        copy = self.state / siblingtree.TAGS_HOME.name / self.tag / self.commit
        self.assertTrue(copy.is_dir())
        self.assertFalse((copy / "tools/cistack/program.py").exists())

    def test_unsigned_tag_refuses_harness_child(self) -> None:
        self.primary_git("tag", "-a", "-m", "fictitious unsigned release", self.tag, self.commit)
        self.hand_back_primary()
        self.refused("--tag", self.tag, verb="eval-run", problem="no SSH signature")

    def test_signed_tag_exports_the_tracked_paths_and_reuses_the_verified_tree(self) -> None:
        self.sign(self.release_key)
        # Working-tree changes and untracked files are outside the signed commit.
        (self.primary / "example").write_text("fictitious dirty checkout")
        copy = self.export()
        tracked = set(self.primary_git("ls-tree", "-r", "--name-only", "-z", self.commit).split("\0")[:-1])
        published = {path.relative_to(copy).as_posix() for path in copy.rglob("*") if path.is_file()}
        self.assertEqual(published, tracked | {devwrappers.MARKER})
        self.assertEqual((copy / devwrappers.MARKER).read_text(), f"{self.tag}\n{self.commit}\n")
        for name in tracked:
            self.assertEqual((copy / name).read_text(), self.primary_git("show", f"{self.commit}:{name}"))
        ignored = "example archive-ignored.txt"
        self.assertTrue(self.primary_git("check-attr", "export-ignore", "--", ignored).strip().endswith("export-ignore: set"))
        self.assertIn(ignored, published)
        self.assertFalse((copy / ".git").exists())
        self.assertFalse((copy / "untracked-example").exists())
        for path in (copy, *copy.rglob("*")):
            info = path.lstat()
            self.assertFalse(stat.S_ISLNK(info.st_mode))
            self.assertEqual((info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)),
                             (self.root.uid, self.root.gid, 0o755 if path.is_dir() else 0o644))
        for home in (siblingtree.TREES_HOME, siblingtree.TAGS_HOME, siblingtree.STAGING_HOME):
            info = (self.state / home.name).stat()
            self.assertEqual((info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)),
                             (self.root.uid, self.root.gid, 0o700))
        self.assertFalse(list((self.state / siblingtree.STAGING_HOME.name).iterdir()))
        inode = copy.stat().st_ino
        self.calls.clear()
        self.assertEqual(self.export(verb="smoke"), copy)
        self.assertEqual(copy.stat().st_ino, inode)
        self.assertFalse(any("checkout-index" in argv for argv, _ in self.calls))
        self.assertFalse(list((self.state / siblingtree.STAGING_HOME.name).iterdir()))

    def test_only_the_caller_bundles_the_tag_and_root_verifies_with_the_release_words(self) -> None:
        self.sign(self.release_key)
        self.export()
        calls = [(argv, kwargs) for argv, kwargs in self.calls if argv[0] == "/usr/bin/git"]
        self.assertEqual(self.git_directories[0], self.primary)
        self.assertEqual(calls[0][0][1:], ["bundle", "create", "-", f"refs/tags/{self.tag}"])
        self.assertEqual(calls[0][1]["user"], self.caller.uid)
        self.assertEqual(calls[0][1]["group"], self.caller.gid)
        self.assertEqual(calls[0][1]["env"], dict(siblingtree.CHILD_ENV, HOME=str(self.caller.home),
                                                 GIT_CONFIG_NOSYSTEM="1"))
        self.assertEqual(calls[0][1]["stdin"], subprocess.DEVNULL)
        for directory, (_, kwargs) in zip(self.git_directories[1:], calls[1:], strict=True):
            self.assertTrue(directory.is_relative_to(self.state / siblingtree.STAGING_HOME.name))
            self.assertNotIn("user", kwargs)
            env = kwargs["env"].copy()
            if "GIT_INDEX_FILE" in env:
                self.assertTrue(Path(env.pop("GIT_INDEX_FILE")).is_relative_to(self.state / siblingtree.STAGING_HOME.name))
            self.assertEqual(env, dict(siblingtree.CHILD_ENV, HOME=str(self.root.home), GIT_CONFIG_COUNT="1",
                                       GIT_CONFIG_KEY_0="maintenance.auto", GIT_CONFIG_VALUE_0="false"))
        fetch, = (argv for argv, _ in calls if "fetch" in argv)
        self.assertIn("transfer.fsckObjects=true", fetch)
        self.assertIn(f"refs/tags/{self.tag}:refs/tags/{self.tag}", fetch)
        verify, = (argv for argv, _ in calls if "verify-tag" in argv)
        with patch.object(releasetag, "run_git", return_value=subprocess.CompletedProcess([], 0, "", "")) as recording:
            result = releasetag.verify_tag(sysio.RealHost(), self.release, releasetag.CheckoutOwner("root", 0), self.tag)
        self.assertEqual(result.status, "verified")
        self.assertEqual(verify[1:], list(recording.call_args.args[3]))

    def test_tag_resolves_the_repository_from_primary_and_worktree_directories(self) -> None:
        self.sign(self.release_key)
        for directory in (self.primary / "tools", self.worktree, self.worktree / "config"):
            directory.chmod(0o755)
            with self.subTest(directory=directory):
                self.calls.clear()
                self.git_directories.clear()
                copy = self.export(getcwd=lambda directory=directory: str(directory))
                self.assertTrue(copy.is_dir())
                self.assertEqual(self.git_directories[0], directory)
                self.assertTrue(all(path.is_relative_to(self.state / siblingtree.STAGING_HOME.name)
                                    for path in self.git_directories[1:]))
                bundle, = (argv for argv, _ in self.calls if argv[1:3] == ["bundle", "create"])
                self.assertEqual(bundle[1:], ["bundle", "create", "-", f"refs/tags/{self.tag}"])

    def test_unsigned_tag_refuses_then_same_name_signed_is_accepted(self) -> None:
        self.primary_git("tag", "-a", "-m", "fictitious unsigned release", self.tag, self.commit)
        self.hand_back_primary()
        self.refused("--tag", self.tag, problem="signature")
        self.primary_git("tag", "-d", self.tag)
        self.sign(self.release_key)
        self.assertTrue(self.export().is_dir())

    def test_lightweight_tag_refuses(self) -> None:
        self.primary_git("tag", self.tag, self.commit)
        self.hand_back_primary()
        self.refused("--tag", self.tag, problem="annotated tag")

    def test_foreign_key_refuses_even_if_the_tag_trusts_it(self) -> None:
        self.sign(self.foreign_key)
        self.refused("--tag", self.tag, problem="signature", verb="smoke")

    def test_unknown_and_invalid_tag_refuse(self) -> None:
        self.refused("--tag", "v9876.0.0", problem="bundle")
        self.refused("--tag", "v9875.01.0", problem="grammar", git_calls=0)

    def test_a_bundle_past_its_ceiling_refuses_and_leaves_nothing(self) -> None:
        self.sign(self.release_key)
        # The real git runs under the ceiling and fails at its first write past it.
        self.refused("--tag", self.tag, problem="bundle ceiling", max_bundle_bytes=64)
        self.export(max_bundle_bytes=siblingtree.MAX_BUNDLE_BYTES)
        fetches = [kwargs for argv, kwargs in self.calls if "fetch" in argv]
        self.assertTrue(fetches and all("preexec_fn" in kwargs for kwargs in fetches))

    def test_missing_release_signers_refuse(self) -> None:
        self.sign(self.release_key)
        self.signers.unlink()
        self.refused("--tag", self.tag, problem="signers file", git_calls=0)

    def test_an_alias_for_a_signed_tag_refuses(self) -> None:
        self.sign(self.release_key)
        alias = "v9876.0.0"
        self.primary_git("update-ref", f"refs/tags/{alias}", f"refs/tags/{self.tag}")
        self.hand_back_primary()
        self.refused("--tag", alias, problem="tag name")

    def test_foreign_tag_working_directory_refuses_before_git(self) -> None:
        self.sign(self.release_key)
        real_fstat = os.fstat
        for path in (self.primary, self.primary / "tools", self.worktree):
            inode = path.stat().st_ino

            def foreign(fd: int, inode: int = inode) -> os.stat_result:
                details = real_fstat(fd)
                if details.st_ino != inode:
                    return details
                fields = list(details)
                fields[4] = max(self.root.uid, self.caller.uid) + 100
                return os.stat_result(fields)

            with self.subTest(path=path), patch.object(siblingtree.os, "fstat", side_effect=foreign):
                self.refused("--tag", self.tag, problem="ownership", git_calls=0,
                             getcwd=lambda path=path: str(path))
        self.assertEqual(self.git_directories, [])

    def commit_changed_path(self, path: Path) -> None:
        self.primary_git("add", "--", path.relative_to(self.primary).as_posix())
        self.primary_git("commit", "-qm", "fictitious changed release")
        self.commit = self.primary_git("rev-parse", "HEAD").strip()
        self.sign(self.release_key)

    def test_signed_tag_with_link_refuses(self) -> None:
        path = self.primary / "example-link"
        path.symlink_to("example")
        self.commit_changed_path(path)
        self.refused("--tag", self.tag, problem="unsafe entry")

    def test_signed_tag_with_reserved_marker_refuses(self) -> None:
        path = self.primary / devwrappers.MARKER
        path.write_text("fictitious tracked marker")
        self.commit_changed_path(path)
        self.refused("--tag", self.tag, problem="reserved marker")

    def test_signed_tag_without_entrypoint_refuses(self) -> None:
        path = self.primary / "tools/cistack/__main__.py"
        path.unlink()
        self.commit_changed_path(path)
        self.refused("--tag", self.tag, problem="entrypoint")

    def test_reused_tag_tree_must_still_pass_the_ownership_and_marker_checks(self) -> None:
        self.sign(self.release_key)
        copy = self.export()
        file = copy / "example"
        marker = copy / devwrappers.MARKER
        for path, problem in ((file, "ownership or modes"), (marker, "invalid release marker")):
            with self.subTest(path=path):
                original = path.read_bytes()
                if path == file:
                    file.chmod(0o664)
                else:
                    marker.write_text("fictitious incorrect marker")
                self.calls.clear()
                code, error = self.invoke("--tag", self.tag)
                self.assertEqual(code, 2, error)
                self.assertTrue(error.startswith("gideon-dev-ci-up: "), error)
                self.assertIn(problem, error)
                self.assertIn(" Fix: ", error)
                self.assertTrue(all(argv[0] == "/usr/bin/git" for argv, _ in self.calls))
                self.assertFalse(list((self.state / siblingtree.STAGING_HOME.name).iterdir()))
                path.write_bytes(original)
                path.chmod(0o644)

    def refuse_altered_tag_export(self, alter: Callable[[Path], None], *, problem: str) -> Path:
        candidates = []

        def altered(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            result = self.record(argv, **kwargs)
            if argv[0] == "/usr/bin/git" and "checkout-index" in argv:
                self.assertEqual(result.returncode, 0, result.stderr)
                prefix, = (word.removeprefix("--prefix=") for word in argv if word.startswith("--prefix="))
                candidate = Path(prefix)
                self.assertTrue(candidate.is_relative_to(self.state / siblingtree.STAGING_HOME.name))
                alter(candidate)
                candidates.append(candidate)
            return result

        self.sign(self.release_key)
        self.refused("--tag", self.tag, problem=problem, run=altered)
        self.assertEqual(set(self.state.iterdir()), {self.state / siblingtree.LOCK_PATH.name})
        candidate, = candidates
        return candidate

    def create_tag_link_target(self) -> Path:
        target = self.base / "example-link-target"
        target.write_bytes(b"fictitious link target bytes")
        target.chmod(0o600)
        return target

    def test_first_tag_export_refuses_a_link(self) -> None:
        target = self.create_tag_link_target()
        original = target.read_bytes()
        mode = stat.S_IMODE(target.stat().st_mode)

        def alter(tree: Path) -> None:
            link = tree / "example"
            link.unlink()
            link.symlink_to(target)

        with patch.object(siblingtree.os, "chown", wraps=os.chown) as chown:
            candidate = self.refuse_altered_tag_export(alter, problem="tag tree holds an unsafe or untracked entry.")
        self.assertNotIn(candidate / "example", [Path(call.args[0]) for call in chown.call_args_list])
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), mode)
        self.assertEqual(target.read_bytes(), original)

    def test_first_tag_export_refuses_an_untracked_file(self) -> None:
        def alter(tree: Path) -> None:
            path = tree / "example-extra"
            path.write_bytes(b"fictitious untracked bytes")
            path.chmod(0o644)

        self.refuse_altered_tag_export(alter, problem="tag tree holds an unsafe or untracked entry.")

    def test_first_tag_export_refuses_a_missing_file(self) -> None:
        self.refuse_altered_tag_export(lambda tree: (tree / "example").unlink(),
                                      problem="tag tree is missing a tracked entry.")

    def assert_tag_refusal_with_existing_state(self, *, problem: str, code: int = 2, **overrides: Any) -> str:
        lock = self.state / siblingtree.LOCK_PATH.name
        lock_inode = lock.stat().st_ino
        self.calls.clear()
        status, error = self.invoke("--tag", self.tag, **overrides)
        self.assertEqual(status, code, error)
        self.assertEqual(len(error.splitlines()), 1)
        self.assertTrue(error.startswith("gideon-dev-ci-up: "), error)
        self.assertIn(problem, error)
        self.assertIn(" Fix: ", error)
        self.assertTrue(self.calls)
        self.assertTrue(all(argv[0] == "/usr/bin/git" for argv, _ in self.calls))
        self.popen.assert_not_called()
        self.assertFalse(list((self.state / siblingtree.STAGING_HOME.name).iterdir()))
        self.assertEqual(lock.stat().st_ino, lock_inode)
        return error

    def assert_reused_tag_refusal(self, copy: Path, *, problem: str) -> str:
        inode = copy.stat().st_ino
        error = self.assert_tag_refusal_with_existing_state(problem=problem)
        self.assertFalse(any("checkout-index" in argv for argv, _ in self.calls))
        self.assertEqual(copy.stat().st_ino, inode)
        return error

    def test_reused_tag_export_refuses_a_link(self) -> None:
        self.sign(self.release_key)
        copy = self.export()
        target = self.create_tag_link_target()
        original = target.read_bytes()
        mode = stat.S_IMODE(target.stat().st_mode)
        link = copy / "example"
        link.unlink()
        link.symlink_to(target)
        error = self.assert_reused_tag_refusal(copy, problem="tag tree holds an unsafe or untracked entry.")
        self.assertNotIn("tag tree has unsafe ownership or modes.", error)
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.readlink(), target)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), mode)
        self.assertEqual(target.read_bytes(), original)

    def test_reused_tag_export_refuses_an_untracked_file(self) -> None:
        self.sign(self.release_key)
        copy = self.export()
        path = copy / "example-extra"
        data = b"fictitious untracked bytes"
        path.write_bytes(data)
        path.chmod(0o644)
        inode = path.stat().st_ino
        error = self.assert_reused_tag_refusal(copy, problem="tag tree holds an unsafe or untracked entry.")
        self.assertNotIn("tag tree has unsafe ownership or modes.", error)
        self.assertEqual(path.stat().st_ino, inode)
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)

    def test_reused_tag_export_refuses_a_missing_file(self) -> None:
        self.sign(self.release_key)
        copy = self.export()
        path = copy / "example"
        path.unlink()
        self.assert_reused_tag_refusal(copy, problem="tag tree is missing a tracked entry.")
        self.assertNotIn(path, set(copy.iterdir()))

    def test_tag_git_launch_failure_removes_staging(self) -> None:
        self.sign(self.release_key)

        def failed(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if argv[:3] == ["/usr/bin/git", "bundle", "list-heads"]:
                self.calls.append((argv, kwargs))
                self.assert_locked()
                self.assertNotIn("user", kwargs)
                self.assertTrue(Path(kwargs["cwd"]).resolve().is_relative_to(self.state / siblingtree.STAGING_HOME.name))
                raise FileNotFoundError("fictitious git executable")
            return self.record(argv, **kwargs)

        self.refused("--tag", self.tag, problem="cannot run git.", code=1, git_calls=2, run=failed)
        self.assertEqual(set(self.state.iterdir()), {self.state / siblingtree.LOCK_PATH.name})

    def test_tag_repository_creation_failure_removes_staging(self) -> None:
        self.sign(self.release_key)

        def failed(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if argv[:3] == ["/usr/bin/git", "init", "--bare"]:
                self.calls.append((argv, kwargs))
                self.assert_locked()
                return subprocess.CompletedProcess(argv, 1, "", "fictitious repository creation failure")
            return self.record(argv, **kwargs)

        self.refused("--tag", self.tag, problem="cannot create the private tag repository.",
                     code=1, git_calls=3, run=failed)
        self.assertEqual(set(self.state.iterdir()), {self.state / siblingtree.LOCK_PATH.name})

    def fail_tag_tree_write(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[0] == "/usr/bin/git" and "checkout-index" in argv:
            self.calls.append((argv, kwargs))
            self.assert_locked()
            self.assertTrue((self.state / siblingtree.TREES_HOME.name).is_dir())
            self.assertTrue((self.state / siblingtree.TAGS_HOME.name / self.tag).is_dir())
            return subprocess.CompletedProcess(argv, 1, "", "fictitious tag tree write failure")
        return self.record(argv, **kwargs)

    def test_tag_tree_write_failure_removes_made_directories(self) -> None:
        self.sign(self.release_key)
        self.refused("--tag", self.tag, problem="cannot write the release tag's tree.",
                     code=1, run=self.fail_tag_tree_write)
        self.assertEqual(set(self.state.iterdir()), {self.state / siblingtree.LOCK_PATH.name})

    def test_tag_tree_write_failure_removes_only_what_it_made(self) -> None:
        self.sign(self.release_key)
        copy = self.converge()
        trees = self.state / siblingtree.TREES_HOME.name
        tags = self.state / siblingtree.TAGS_HOME.name
        inodes = {path: path.stat().st_ino for path in (trees, tags, copy)}
        self.assertFalse((tags / self.tag).exists())
        self.assert_tag_refusal_with_existing_state(problem="cannot write the release tag's tree.",
                                                    code=1, run=self.fail_tag_tree_write)
        self.assertEqual({path: path.stat().st_ino for path in inodes}, inodes)
        self.assertFalse((tags / self.tag).exists())
        self.assertFalse(list(tags.iterdir()))

    def test_reused_tag_export_refuses_a_non_utf8_marker(self) -> None:
        self.sign(self.release_key)
        copy = self.export()
        marker = copy / siblingtree.MARKER
        data = b"fictitious marker\xff"
        marker.write_bytes(data)
        marker.chmod(0o644)
        self.assert_reused_tag_refusal(copy, problem="the tag tree has an invalid release marker.")
        self.assertEqual(marker.read_bytes(), data)
        self.assertEqual(stat.S_IMODE(marker.stat().st_mode), 0o644)


class BoundaryTests(unittest.TestCase):
    def test_harness_bounds_match_the_readers(self) -> None:
        self.assertEqual(siblingtree.MAX_STDIN_BYTES, datafile.MAX_BYTES)
        self.assertGreater(siblingtree.STOP_SECONDS, STOP_SWEEP_SECONDS)

    def test_instruction_grammar_matches_the_registry(self) -> None:
        pattern = siblingtree.VERBS["eval-run"].valued_flags["--instruction"]
        self.assertEqual(pattern.pattern, INSTRUCTION_PATTERN.pattern)
        for version in INSTRUCTION_IDS:
            self.assertIsNotNone(pattern.fullmatch(version))

    def test_tag_grammar_matches_the_release_tag_parser(self) -> None:
        for word in ("v0.0.0", "v9875.4.3-rc.1", "v1.2.3-0", "v1.2.3-001a",
                     "v1.2.3-rc-2.10", "v01.2.3", "v1.02.3", "v1.2.03", "v1.2.3-01",
                     "v1.2.3-rc.00", "v1.2.3+", "v1.2.3+build", "v1.2.3-",
                     "v1.2.3-rc..1", "1.2.3", "v1.2", "v1.2.3/other", "v1.2.3\n", "--tag", ""):
            with self.subTest(word=word):
                try:
                    releasetag.version_parts(word, require_tag=True)
                except ValueError:
                    accepted = False
                else:
                    accepted = True
                self.assertEqual(siblingtree.TAG_RE.fullmatch(word) is not None, accepted)

    def test_named_list_covers_the_readers(self) -> None:
        declared = {
            Path("compose") / path for artifact in ARTIFACTS for path in artifact.template_paths
        }
        declared.update(Path(path) for artifact in ARTIFACTS for path in artifact.source_paths)
        declared.update(Path(path) for paths in declared_sources().values() for path in paths)
        declared.update((evalset.SET_ROOT, reference.REFERENCE_ROOT, NIGHTLY_SET_SLICES,
                         courts.default_courts_path().relative_to(ROOT)))
        # These readers spell their fixed checkout-relative paths in their function bodies.
        readers: tuple[Callable[..., Any], ...] = (
            cistack._preconditions, cistack._secrets_stage, command.load_render_inputs,
            stores._migration_files, evaluation.run_eval,
        )
        for reader in readers:
            for node in ast.walk(ast.parse(inspect.getsource(reader))):
                if not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)
                        and ast.unparse(node.left) in {"ci_stack.checkout", "root", "checkout"}):
                    continue
                right = node.right
                value: object = None
                if isinstance(right, ast.Constant):
                    value = right.value
                elif isinstance(right, ast.Name):
                    value = reader.__globals__.get(right.id)
                elif isinstance(right, ast.Attribute) and isinstance(right.value, ast.Name):
                    value = getattr(reader.__globals__.get(right.value.id), right.attr, None)
                if isinstance(value, (str, Path)):
                    declared.add(Path(value))
        for path in declared:
            with self.subTest(path=path):
                self.assertTrue(path.as_posix() in siblingtree.FILES or any(
                    path.is_relative_to(tree) for tree in siblingtree.TREES
                ), f"{path} is outside the copy's named list")
                self.assertTrue((ROOT / path).exists(), path)
        self.assertEqual(siblingtree.CI_PROJECT, ci.CI_PROJECT)
        self.assertEqual(siblingtree.WRAPPER_HOME, devwrappers.WRAPPER_HOME)
        self.assertEqual(siblingtree.RELEASE_COPY, devwrappers.SNAPSHOT_HOME / "current")
        self.assertEqual(siblingtree.RELEASE_SIGNERS, releasetag.RELEASE_SIGNERS)
        self.assertEqual(siblingtree.MARKER, releasetag.MARKER)
        self.assertEqual(devwrappers.MARKER, releasetag.MARKER)
        self.assertEqual(siblingtree.CI_COMPOSE, Path(cistack.CI_ROOT) / "compose.yaml")

    def test_standalone_module_imports_only_the_standard_library(self) -> None:
        tree = ast.parse(Path(siblingtree.__file__).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for name in node.names:
                    self.assertIn(name.name.split(".")[0], sys.stdlib_module_names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                self.assertIn((node.module or "").split(".")[0], sys.stdlib_module_names)
