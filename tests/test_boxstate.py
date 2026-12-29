"""The standalone box-state wrapper's bounded reads, refused before any tool runs."""

import ast
import fcntl
import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, call, patch

from gideon.host import boxstate, logs, siblingtree
from gideon.host.render.ci import CI_PROJECT, CI_STACK
from gideon.host.render.compose import PROJECT_NAME, container_name
from gideon.host.render.systemd import NIGHTLY_SERVICE_UNIT, NightlyTimerArtifact
from gideon.host.steps import devwrappers

MINUTE = "2030-01-02T03:04"
LATER = "2030-01-02T03:05"
NIGHT_START = "2099-07-02 01:00:00 UTC"
CONTAINER_ID = "a" * 64
REPOSITORY_DIGEST = "sha256:" + "b" * 64
CONFIGURATION_ID = "sha256:" + "c" * 64
COUNT_SINCE = "2099-07-02 01:00:00"
TIMER_NOW = datetime(2099, 7, 2, 1, tzinfo=UTC)
TIMER_UNTIL = TIMER_NOW + timedelta(hours=6)
UTC_ZONE = Path("/usr/share/zoneinfo/UTC")


def sudo_start(command: str, *, minute: str = MINUTE, tag: str = "731") -> str:
    return f"{minute}:00+00:00 host sudo[{tag}]: fictitious-user : PWD=/example ; USER=root ; COMMAND={command}"


def sudo_close(*, minute: str = LATER, tag: str = "731") -> str:
    return f"{minute}:00+00:00 host sudo[{tag}]: pam_unix(sudo:session): session closed for user fictitious-user"


# These wrapper starts drive a VM. Neither reader should report them as a live product run.
ACCEPTANCE_STARTS = (
    ("v9875.4.3-rc.1",),
    ("--worktree", str(Path("/example") / siblingtree.WORKTREES / "example-cycle"), "--ref", "example-1"),
    ("--release", "example-cycle-worktree-20300102T030405Z"),
)


def journal_cases() -> Iterator[tuple[str, str, list[dict[str, str | bool]]]]:
    """Fabricated journals shared with the lister's two-form contract."""

    for name, shape in boxstate.RUN_SHAPES.items():
        for flags in ((), ("-B",), boxstate.WRAPPER_PYTHON_FLAGS):
            command = " ".join(("/usr/bin/python3", *flags, *shape, "fictitious-argument"))
            yield command, sudo_start(command), [{"name": name, "minute": MINUTE, "closed": False}]
    for script, name in boxstate.SCRIPT_RUNS.items():
        for shell in ("", *sorted(boxstate.SHELLS)):
            command = f"{shell} /example/{script}".strip()
            yield command, sudo_start(command), [{"name": name, "minute": MINUTE, "closed": False}]

    for verb, expected_shape in (("ci-smoke", "cistack smoke"), ("ci-turns", "cistack turns"), ("ci-eval-run", "cistack eval-run"),
                        ("ci-sample-build", "cistack sample-build"), ("ci-program", None),
                        ("engine-verify", "engine verify"), ("eval-run", "eval run"),
                        ("eval-pair", None), ("eval-reference", None), ("turns", "turns"),
                        ("turns-browser", "turns"), ("boards", None)):
        spec, = (item for item in devwrappers.WRAPPERS if item.grammar == verb)
        command = str(devwrappers.WRAPPER_HOME / spec.name)
        yield command, sudo_start(command), [] if expected_shape is None else [{"name": expected_shape, "minute": MINUTE, "closed": False}]
    acceptance = next(spec for spec in devwrappers.WRAPPERS if spec.grammar == "acceptance")
    path = str(devwrappers.WRAPPER_HOME / acceptance.name)
    for words in ACCEPTANCE_STARTS:
        for prefix in ((), ("/usr/bin/python3", "-I")):
            command = " ".join((*prefix, path, *words))
            yield command, sudo_start(command), []

    name = "engine verify"
    vector = " ".join(("python3", *boxstate.RUN_SHAPES[name]))
    yield "closed, duplicate open, reused tag", "\n".join((
        sudo_start(vector), sudo_start(vector, tag="732"), sudo_close(),
        sudo_start(vector, minute=LATER), sudo_start(vector, tag="733"),
    )), [
        {"name": name, "minute": MINUTE, "closed": True},
        {"name": name, "minute": MINUTE, "closed": False},
        {"name": name, "minute": LATER, "closed": False},
        {"name": name, "minute": MINUTE, "closed": False},
    ]
    yield "close before start and another tag", "\n".join((
        sudo_close(minute=MINUTE), sudo_start(vector), sudo_close(tag="732"),
    )), [{"name": name, "minute": MINUTE, "closed": False}]
    yield "tag without a pid", "\n".join((sudo_start(vector), sudo_close())).replace("sudo[731]:", "sudo:"), [
        {"name": name, "minute": MINUTE, "closed": False},
    ]
    for command in (
        f"/usr/bin/printf %s {vector}", f"'{vector}'", f"/bin/sh -c '{vector}'",
        f"/bin/sh -c 'true; {vector}'", f"python3 -c '{vector}'", f"python3 -x {' '.join(boxstate.RUN_SHAPES[name])}",
        *(str(Path("/example") / spec.name) for spec in devwrappers.WRAPPERS
          if spec.grammar in {"ci-smoke", "ci-turns", "ci-eval-run", "ci-sample-build", "ci-program"}),
        str(devwrappers.WRAPPER_HOME / next(spec.name for spec in devwrappers.WRAPPERS if spec.grammar == "journal-starts")),
    ):
        yield command, sudo_start(command), []
    yield "different journal fields", "\n".join((
        sudo_start(vector).replace("; COMMAND=", "; NOTE=COMMAND="),
        sudo_start(vector).replace("sudo[731]:", "example[731]:"),
        sudo_start(vector).replace(MINUTE, "invalid-minute"),
    )), []
    yield "empty journal", "", []


def run_boxstate(
    verb: str, words: Sequence[str], facts: boxstate.Facts, *,
    run: Callable[..., subprocess.CompletedProcess[str]], uid: int = 0,
) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = boxstate.main(verb, words, facts, run=run, geteuid=lambda: uid)
    return code, stdout.getvalue(), stderr.getvalue()


def night_unit(start: str, state: str) -> str:
    return f"{boxstate.NIGHTLY_START}={start}\n{boxstate.NIGHTLY_STATE}={state}\n"


def night_journal() -> str:
    """A fabricated night with each kind of suite and a separate challenger."""

    return "\n".join(json.dumps({"_PID": pid, "MESSAGE": message}) for pid, message in (
        ("731", "suite: ok — 1 of 10: fixture-missing-run"),
        ("731", "suite: ok — 2 of 10: fixture-pass, run fixture-run-pass"),
        ("731", "case: fixture-private-case-sentinel"),
        ("731", "verdict pass"),
        ("731", "suite: ok — 3 of 10: fixture-red, run fixture-run-red"),
        ("731", "verdict FAIL"),
        ("731", "suite: ok — 4 of 10: fixture-partial, fixture-arm, run fixture-run-partial"),
        ("731", "run: ok — 2 of 7 repeats completed; fixture-private-repeat-sentinel"),
        ("731", "verdict FAIL"),
        ("731", "suite: ok — 5 of 10: fixture-quiet, run fixture-run-quiet"),
        ("731", "preconditions: refuse — outside the quiet window: fixture-private-window-sentinel"),
        ("731", "suite: refuse — 6 of 10: fixture-deadline, fixture-arm did not start before the deadline fixture-private-time"),
        ("731", "suite: ok — 7 of 10: fixture-name carries a fixture-private-sentence, run fixture-run-sentence"),
        ("731", "suite: ok — fixture-private-unmatched-label"),
        ("731", "suite: ok — 9 of 10: fixture-interrupted, run fixture-run-interrupted"),
        ("732", "run: ok — 3 of 3 repeats completed; fixture-private-challenger"),
        ("732", "verdict pass"),
        ("732", "verdict FAIL"),
        ("731", "suite: ok — 10 of 10: fixture-running, run fixture-run-running"),
    ))


def night_reply(text: str, *, start: str = NIGHT_START, state: str = "activating") -> tuple[int, str, str]:
    child = Mock(side_effect=[
        subprocess.CompletedProcess((), 0, stdout=night_unit(start, state), stderr=""),
        subprocess.CompletedProcess((), 0, stdout=text, stderr=""),
    ])
    return run_boxstate("nightly-rows", (), devwrappers._boxstate_facts("nightly-rows"), run=child)


class JournalStarts(TestCase):
    def setUp(self) -> None:
        self.facts = devwrappers._boxstate_facts("journal-starts")
        self.child = Mock(return_value=subprocess.CompletedProcess((), 0, stdout="", stderr=""))
        self.spec, = (spec for spec in devwrappers.WRAPPERS if spec.grammar == "journal-starts")

    def test_refusals_precede_the_child(self) -> None:
        for verb, words, uid, prefix, problem in (
            ("", (), 0, "boxstate", "no supported verb"),
            (self.spec.grammar, (), 12345, self.spec.name, "caller is not root"),
            (self.spec.grammar, ("example",), 0, self.spec.name, "arguments"),
            (self.spec.grammar, ("/example/path",), 0, self.spec.name, "arguments"),
            (self.spec.grammar, ("--since", "example"), 0, self.spec.name, "arguments"),
            (self.spec.grammar, ("",), 0, self.spec.name, "arguments"),
        ):
            with self.subTest(verb=verb, words=words, uid=uid):
                code, stdout, stderr = run_boxstate(verb, words, self.facts, run=self.child, uid=uid)
                self.assertEqual((code, stdout), (2, ""))
                self.assertTrue(stderr.startswith(f"{prefix}: {problem}"), stderr)
                self.assertEqual(len(stderr.splitlines()), 1)
                self.assertIn(f"Fix: Run sudo {devwrappers.WRAPPER_HOME / self.spec.name}.", stderr)
                self.child.assert_not_called()

    def test_unbound_module_refuses_when_run_by_path(self) -> None:
        result = subprocess.run((sys.executable, "-I", boxstate.__file__), capture_output=True, text=True, check=False)
        self.assertEqual((result.returncode, result.stdout), (2, ""))
        self.assertIn("boxstate: no supported verb", result.stderr)
        self.assertIn(" Fix: ", result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1)

    def test_journal_child_is_bounded_and_has_no_caller_environment_or_input(self) -> None:
        self.assertEqual(run_boxstate(self.spec.grammar, (), self.facts, run=self.child), (0, "", ""))
        self.child.assert_called_once_with(
            ("/usr/bin/journalctl", "--since", boxstate.JOURNAL_SINCE, "-o", "short-iso", "-q"),
            cwd="/", env={}, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", check=False, timeout=boxstate.CHILD_TIMEOUT,
        )

    def test_every_start_prints_only_its_name_minute_and_closed(self) -> None:
        for label, text, rows in journal_cases():
            with self.subTest(label=label):
                self.child.return_value = subprocess.CompletedProcess((), 0, stdout=text, stderr="fictitious-child-detail")
                code, stdout, stderr = run_boxstate(self.spec.grammar, (), self.facts, run=self.child)
                self.assertEqual((code, stderr), (0, ""))
                self.assertEqual([json.loads(line) for line in stdout.splitlines()], rows)

    def test_failed_tool_refuses_without_printing_its_output(self) -> None:
        for child in (
            Mock(return_value=subprocess.CompletedProcess((), 1, stdout="fictitious journal", stderr="fictitious error")),
            Mock(side_effect=FileNotFoundError("fictitious tool")),
            Mock(side_effect=subprocess.TimeoutExpired("fictitious tool", boxstate.CHILD_TIMEOUT)),
        ):
            with self.subTest(child=child):
                code, stdout, stderr = run_boxstate(self.spec.grammar, (), self.facts, run=child)
                self.assertEqual((code, stdout), (1, ""))
                self.assertTrue(stderr.startswith(f"{self.spec.name}: "), stderr)
                self.assertIn("journalctl", stderr)
                self.assertIn(" Fix: ", stderr)
                self.assertNotIn("fictitious", stderr)
                self.assertEqual(len(stderr.splitlines()), 1)
                self.assertEqual(child.call_count, 1)


class NightlyRows(TestCase):
    def setUp(self) -> None:
        self.spec, = (spec for spec in devwrappers.WRAPPERS if spec.grammar == "nightly-rows")
        self.facts = devwrappers._boxstate_facts(self.spec.grammar)

    def test_refusals_precede_either_child(self) -> None:
        child = Mock(side_effect=AssertionError("unexpected tool"))
        for words, uid, problem in (((), 12345, "caller is not root"), (("example",), 0, "arguments"),
                                    (("/example/path",), 0, "arguments"), (("--since", "example"), 0, "arguments")):
            with self.subTest(words=words, uid=uid):
                code, stdout, stderr = run_boxstate(self.spec.grammar, words, self.facts, run=child, uid=uid)
                self.assertEqual((code, stdout), (2, ""))
                self.assertTrue(stderr.startswith(f"{self.spec.name}: {problem}"), stderr)
                self.assertIn(f"Fix: Run sudo {devwrappers.WRAPPER_HOME / self.spec.name}.", stderr)
                self.assertEqual(len(stderr.splitlines()), 1)
                child.assert_not_called()

    def test_children_read_the_service_start_and_its_entries_in_order(self) -> None:
        child = Mock(side_effect=[
            subprocess.CompletedProcess((), 0, stdout=night_unit(NIGHT_START, "inactive"), stderr=""),
            subprocess.CompletedProcess((), 0, stdout="", stderr=""),
        ])
        code, stdout, stderr = run_boxstate(self.spec.grammar, (), self.facts, run=child)
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual([json.loads(line) for line in stdout.splitlines()], [
            {"start": NIGHT_START, "state": "inactive", "status": "no suite line"},
            {"outside": dict.fromkeys(boxstate.VERDICTS, 0)},
        ])
        options = {"cwd": "/", "env": {}, "stdin": subprocess.DEVNULL, "capture_output": True, "text": True,
                   "encoding": "utf-8", "check": False, "timeout": boxstate.CHILD_TIMEOUT}
        self.assertEqual(child.call_args_list, [
            call(("/usr/bin/systemctl", "show", f"--property={boxstate.NIGHTLY_START},{boxstate.NIGHTLY_STATE}",
                  NIGHTLY_SERVICE_UNIT), **options),
            call(("/usr/bin/journalctl", "--unit", NIGHTLY_SERVICE_UNIT, "--since", NIGHT_START,
                  "--output=json", "--no-pager", "--quiet"), **options),
        ])

    def test_nightly_folds_suites_and_keeps_only_checked_fields(self) -> None:
        code, stdout, stderr = night_reply(night_journal())
        self.assertEqual((code, stderr), (0, ""))
        head, *suites, tail = [json.loads(line) for line in stdout.splitlines()]
        self.assertEqual(head, {"start": NIGHT_START, "state": "activating", "status": "ok"})

        def suite(position: int, name: str, run_id: str | None, *, verdict: str | None = None,
                  repeats: list[str] | None = None, skipped: bool = False, running: bool = False) -> dict[str, object]:
            return {"position": f"{position} of 10", "name": name, "run_id": run_id, "verdict": verdict,
                    "repeats": repeats, "skipped": skipped, "running": running}

        self.assertEqual(suites, [
            {"unreadable": True, "position": "1 of 10", "name": "fixture-missing-run"},
            suite(2, "fixture-pass", "fixture-run-pass", verdict=boxstate.VERDICTS["verdict pass"]),
            suite(3, "fixture-red", "fixture-run-red", verdict=boxstate.VERDICTS["verdict FAIL"]),
            suite(4, "fixture-partial", "fixture-run-partial", verdict=boxstate.VERDICTS["verdict FAIL"], repeats=["2", "7"]),
            suite(5, "fixture-quiet", "fixture-run-quiet", skipped=True),
            suite(6, "fixture-deadline", None, skipped=True),
            {"unreadable": True, "position": "7 of 10", "name": "fixture-name"},
            {"unreadable": True},
            suite(9, "fixture-interrupted", "fixture-run-interrupted"),
            suite(10, "fixture-running", "fixture-run-running", running=True),
        ])
        self.assertEqual(tail, {"outside": dict.fromkeys(boxstate.VERDICTS, 1)})
        self.assertNotIn("fixture-private-", stdout + stderr)
        self.assertNotIn("_PID", stdout)
        self.assertNotIn("MESSAGE", stdout)

    def test_oversized_fields_cannot_reach_suite_rows(self) -> None:
        oversized = "x" * (boxstate.SUITE_FIELD_LIMIT + 1)
        text = "\n".join(json.dumps({"_PID": "731", "MESSAGE": message}) for message in (
            f"suite: ok — 1 of 2: {oversized}, run fixture-id",
            f"suite: ok — 2 of 2: fixture-name, run {oversized}",
        ))
        code, stdout, stderr = night_reply(text)
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual([json.loads(line) for line in stdout.splitlines()][1:-1], [
            {"unreadable": True}, {"unreadable": True, "position": "2 of 2", "name": "fixture-name"},
        ])
        self.assertNotIn(oversized, stdout)

    def test_unknown_start_or_state_uses_only_the_unit_read(self) -> None:
        for unit, head in (
            (night_unit("fixture invalid timestamp", "inactive"), {"start": None, "state": "inactive", "status": "start unknown"}),
            (night_unit(NIGHT_START, "fixture invalid state"), {"start": None, "state": None, "status": "journal unreadable"}),
            ("", {"start": None, "state": None, "status": "journal unreadable"}),
        ):
            with self.subTest(unit=unit):
                child = Mock(return_value=subprocess.CompletedProcess((), 0, stdout=unit, stderr=""))
                code, stdout, stderr = run_boxstate(self.spec.grammar, (), self.facts, run=child)
                self.assertEqual((code, stderr), (0, ""))
                self.assertEqual([json.loads(line) for line in stdout.splitlines()], [head, {"outside": dict.fromkeys(boxstate.VERDICTS, 0)}])
                self.assertEqual(child.call_count, 1)

    def test_malformed_entries_make_the_whole_night_unreadable(self) -> None:
        for malformed in ("fixture invalid JSON", "[]", json.dumps({"MESSAGE": "verdict pass", "_PID": "fixture invalid pid"})):
            with self.subTest(malformed=malformed):
                code, stdout, stderr = night_reply(night_journal() + "\n" + malformed)
                self.assertEqual((code, stderr), (0, ""))
                self.assertEqual([json.loads(line) for line in stdout.splitlines()], [
                    {"start": NIGHT_START, "state": "activating", "status": "journal unreadable"},
                    {"outside": dict.fromkeys(boxstate.VERDICTS, 0)},
                ])

    def test_failed_child_refuses_without_partial_rows_or_child_detail(self) -> None:
        unit = subprocess.CompletedProcess((), 0, stdout=night_unit(NIGHT_START, "inactive"), stderr="")
        failure = subprocess.CompletedProcess((), 1, stdout="fixture private result", stderr="fixture private error")
        for replies in ((failure,), (unit, failure)):
            with self.subTest(replies=len(replies)):
                child = Mock(side_effect=replies)
                code, stdout, stderr = run_boxstate(self.spec.grammar, (), self.facts, run=child)
                self.assertEqual((code, stdout), (1, ""))
                self.assertTrue(stderr.startswith(f"{self.spec.name}: "), stderr)
                self.assertIn(" Fix: ", stderr)
                self.assertNotIn("fixture private", stderr)
                self.assertEqual(child.call_count, len(replies))


def inspect_document(name: str, *, reference: str = f"example.invalid/fixture-image@{REPOSITORY_DIGEST}") -> dict[str, object]:
    """A fabricated inspect document with distinct repository and configuration digests."""

    return {
        "Id": CONTAINER_ID, "Name": "/" + name, "Image": CONFIGURATION_ID,
        "State": {"Status": "running", "Health": {"Status": "healthy", "Log": ["fixture-private-health"]}},
        "RestartCount": 2,
        "Config": {"Image": reference, "Env": ["fixture-private-env"], "Cmd": ["fixture-private-command"],
                   "Entrypoint": ["fixture-private-entrypoint"], "Labels": {"fixture-private-label": "fixture-private-value"}},
        "Args": ["fixture-private-argument"], "Path": "fixture-private-path",
        "Mounts": [
            {"Type": "bind", "Source": "/example/source", "Destination": "/example/destination", "RW": False,
             "Propagation": "fixture-private-propagation"},
            {"Type": "tmpfs", "Source": "", "Destination": "/example/cache", "RW": True},
        ],
    }


def priority_journal(*priorities: str) -> str:
    return "".join(f"{priority}\n" for priority in priorities)


class Containers(TestCase):
    def setUp(self) -> None:
        self.spec, = (spec for spec in devwrappers.WRAPPERS if spec.grammar == "containers")
        self.facts = devwrappers._boxstate_facts(self.spec.grammar)

    def test_refusals_precede_any_child(self) -> None:
        child = Mock(side_effect=AssertionError("unexpected tool"))
        for words, uid in (
            ((), 12345), (("/example/path",), 0), (("/example/path", "ci"), 0), (("--stack", "/example/path"), 0),
            (("--stack", "drill"), 0), (("--stack", ""), 0), (("--stack",), 0), (("--stack", "ci", "--stack", "ci"), 0),
            (("--stack", "production"), 0), (("--stack=ci",), 0), (("--stack", "ci", "--follow"), 0),
        ):
            with self.subTest(words=words, uid=uid):
                code, stdout, stderr = run_boxstate(self.spec.grammar, words, self.facts, run=child, uid=uid)
                self.assertEqual((code, stdout), (2, ""))
                self.assertIn(f"Fix: Run sudo {devwrappers.WRAPPER_HOME / self.spec.name}", stderr)
                self.assertEqual(len(stderr.splitlines()), 1)
                child.assert_not_called()

    def test_each_project_reads_only_its_label_and_projects_inspect_fields(self) -> None:
        second_id = "d" * 64
        service = logs.source_names()[0][0]
        for words, project in (((), PROJECT_NAME), (("--stack", "ci"), CI_PROJECT)):
            with self.subTest(project=project):
                name = container_name(service, project=project)
                second = inspect_document("fixture-exited", reference="example.invalid/fixture-image:example")
                second.update({"Id": second_id, "State": {"Status": "exited"}, "RestartCount": 0, "Mounts": []})
                child = Mock(side_effect=[
                    subprocess.CompletedProcess((), 0, stdout=f"{CONTAINER_ID}\n{second_id}\n", stderr=""),
                    subprocess.CompletedProcess((), 0, stdout=json.dumps([inspect_document(name), second]), stderr=""),
                ])
                code, stdout, stderr = run_boxstate(self.spec.grammar, words, self.facts, run=child)
                self.assertEqual((code, stderr), (0, ""))
                self.assertEqual([json.loads(line) for line in stdout.splitlines()], [
                    {"name": name, "state": "running", "health": "healthy", "restarts": 2, "image_digest": REPOSITORY_DIGEST,
                     "mounts": [{"type": "bind", "source": "/example/source", "destination": "/example/destination", "writable": False},
                                {"type": "tmpfs", "source": "", "destination": "/example/cache", "writable": True}]},
                    {"name": "fixture-exited", "state": "exited", "health": None, "restarts": 0, "image_digest": None, "mounts": []},
                ])
                self.assertNotIn("fixture-private-", stdout + stderr)
                self.assertNotIn(CONFIGURATION_ID, stdout + stderr)
                options = {"cwd": "/", "env": {}, "stdin": subprocess.DEVNULL, "capture_output": True, "text": True,
                           "encoding": "utf-8", "check": False, "timeout": boxstate.CHILD_TIMEOUT}
                self.assertEqual(child.call_args_list, [
                    call(("/usr/bin/docker", "ps", "--all", "--quiet", "--no-trunc", "--filter",
                          f"label=com.docker.compose.project={project}"), **options),
                    call(("/usr/bin/docker", "container", "inspect", CONTAINER_ID, second_id), **options),
                ])

    def test_empty_project_does_not_inspect_anything(self) -> None:
        child = Mock(return_value=subprocess.CompletedProcess((), 0, stdout="", stderr=""))
        self.assertEqual(run_boxstate(self.spec.grammar, (), self.facts, run=child), (0, "", ""))
        self.assertEqual(child.call_count, 1)

    def test_unreadable_listing_cannot_supply_an_inspect_argument(self) -> None:
        for value in ("--help", "/example/path", CONTAINER_ID[:-1]):
            with self.subTest(value=value):
                child = Mock(return_value=subprocess.CompletedProcess((), 0, stdout=value, stderr=""))
                code, stdout, stderr = run_boxstate(self.spec.grammar, (), self.facts, run=child)
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn(" Fix: ", stderr)
                self.assertNotIn(value, stderr)
                self.assertEqual(child.call_count, 1)

    def test_malformed_or_failed_inspect_is_a_refusal_without_rows(self) -> None:
        valid = inspect_document("fixture-container")
        for value in (
            "fixture-private-document", "[]", json.dumps([{**valid, "Name": "/fixture-private sentence"}]),
            json.dumps([{**valid, "State": {"Status": "fixture-private-state"}}]),
            json.dumps([{**valid, "State": {"Status": "running", "Health": {"Status": "fixture-private-health"}}}]),
            json.dumps([{**valid, "Mounts": [{"Type": "bind", "Source": "/example", "Destination": "/example", "RW": 1}]}]),
        ):
            with self.subTest(value=value):
                child = Mock(side_effect=[subprocess.CompletedProcess((), 0, stdout=CONTAINER_ID, stderr=""),
                                          subprocess.CompletedProcess((), 0, stdout=value, stderr="")])
                code, stdout, stderr = run_boxstate(self.spec.grammar, (), self.facts, run=child)
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn(" Fix: ", stderr)
                self.assertNotIn("fixture-private-", stderr)
                self.assertEqual(child.call_count, 2)
        child = Mock(side_effect=[subprocess.CompletedProcess((), 0, stdout=CONTAINER_ID, stderr=""),
                                  subprocess.CompletedProcess((), 1, stdout=json.dumps([valid]), stderr="fixture-private-error")])
        code, stdout, stderr = run_boxstate(self.spec.grammar, (), self.facts, run=child)
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn(" Fix: ", stderr)
        self.assertNotIn("fixture-private-", stderr)
        self.assertEqual(child.call_count, 2)


class LogCounts(TestCase):
    def setUp(self) -> None:
        self.spec, = (spec for spec in devwrappers.WRAPPERS if spec.grammar == "log-counts")
        self.facts = devwrappers._boxstate_facts(self.spec.grammar)
        self.services, _ = logs.source_names()
        self.service = self.services[0]

    def test_invalid_words_and_flags_refuse_before_any_child(self) -> None:
        valid = (self.service, self.services[1], "--since", COUNT_SINCE)
        child = Mock(side_effect=AssertionError("unexpected tool"))
        for words in (
            (), (self.service,), (self.service, "--since"), (self.service, "--since", ""), (self.service, "--since", " "),
            ("--since", COUNT_SINCE), (self.service, "--since", "--follow"), (self.service, "--since", " -example"),
            (self.service, "--since", "example; example"), (self.service, "--since", "example\nexample"),
            (self.service, "--since", COUNT_SINCE, "--since", COUNT_SINCE),
            ("", "--since", COUNT_SINCE),
            *((*valid[:index], "/example/path", *valid[index + 1:]) for index in range(len(valid))),
            *((self.service, *flags, "--since", COUNT_SINCE) for flags in (
                ("--grep", "fixture"), ("--follow",), ("--output", "json"), ("--stack", "drill"),
            )),
        ):
            with self.subTest(words=words):
                code, stdout, stderr = run_boxstate(self.spec.grammar, words, self.facts, run=child)
                self.assertEqual((code, stdout), (2, ""))
                self.assertIn(f"Fix: Run sudo {devwrappers.WRAPPER_HOME / self.spec.name}", stderr)
                self.assertEqual(len(stderr.splitlines()), 1)
                child.assert_not_called()

    def test_unlisted_names_refuse_and_name_the_text_wrapper(self) -> None:
        child = Mock(side_effect=AssertionError("unexpected tool"))
        scheduled = next(iter(devwrappers._LISTED_JOBS))
        sibling = next(name for name in logs.source_names(CI_STACK)[0] if name not in self.services)
        logs_wrapper, = (spec for spec in devwrappers.WRAPPERS if spec.grammar == "logs")
        for name in (scheduled, sibling, container_name(self.service, project=CI_PROJECT), "fixture-cotenant",
                     self.service[:-1], self.service + "\n"):
            with self.subTest(name=name):
                code, stdout, stderr = run_boxstate(self.spec.grammar, (self.service, name, "--since", COUNT_SINCE), self.facts, run=child)
                self.assertEqual((code, stdout), (2, ""))
                self.assertIn(f"sudo {devwrappers.WRAPPER_HOME / logs_wrapper.name}", stderr)
                self.assertIn("neither a production service nor a counted job", stderr)
                self.assertNotIn(name, stderr)
                self.assertEqual(len(stderr.splitlines()), 1)
                child.assert_not_called()
        code, stdout, stderr = run_boxstate(self.spec.grammar, (self.service, "--since", COUNT_SINCE), self.facts, run=child, uid=12345)
        self.assertEqual((code, stdout), (2, ""))
        self.assertIn("caller is not root", stderr)
        child.assert_not_called()

    def test_counts_request_only_priority_for_each_production_container(self) -> None:
        names = self.services[:2]
        child = Mock(side_effect=[subprocess.CompletedProcess((), 0, stdout=priority_journal("6", "3", "6", "4", "0", "4"), stderr=""),
                                  subprocess.CompletedProcess((), 0, stdout="", stderr="")])
        code, stdout, stderr = run_boxstate(self.spec.grammar, (*names, "--since", COUNT_SINCE), self.facts, run=child)
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual([json.loads(line) for line in stdout.splitlines()], [
            {"service": names[0], "lines": 6, "stdout": 2, "stderr": 1, "4": 2, "0": 1},
            {"service": names[1], "lines": 0, "stdout": 0, "stderr": 0},
        ])
        self.assertEqual(child.call_args_list, [
            call(("/usr/bin/journalctl", "--no-pager", "--quiet", "--output=cat", "--output-fields=PRIORITY",
                  "--since", COUNT_SINCE, f"CONTAINER_NAME={container_name(name)}"), cwd="/", env={}, stdin=subprocess.DEVNULL,
                 capture_output=True, text=True, encoding="utf-8", check=False, timeout=boxstate.CHILD_TIMEOUT)
            for name in names
        ])

    def test_jobs_use_fixed_priority_matches_and_keep_levels_beside_service_streams(self) -> None:
        jobs = devwrappers._COUNTED_JOBS
        names = (jobs[0], self.service, *jobs[1:], jobs[0])
        child = Mock(return_value=subprocess.CompletedProcess((), 0, stdout=priority_journal("6", "5", "6", "3"), stderr=""))
        code, stdout, stderr = run_boxstate(self.spec.grammar, (*names, "--since", COUNT_SINCE), self.facts, run=child)
        self.assertEqual((code, stderr), (0, ""))
        rows = [json.loads(line) for line in stdout.splitlines()]
        self.assertEqual(len(rows), len(names) - 1)
        self.assertEqual(child.call_count, len(rows))
        for name, row, invocation in zip(names[:-1], rows, child.call_args_list, strict=True):
            with self.subTest(name=name):
                if name == self.service:
                    self.assertEqual(row, {"service": name, "lines": 4, "stdout": 2, "stderr": 1, "5": 1})
                    continue
                self.assertEqual(row, {"job": name, "lines": 4, "6": 2, "5": 1, "3": 1})
                self.assertEqual(invocation.args[0], (
                    "/usr/bin/journalctl", "--no-pager", "--quiet", "--output=cat", "--output-fields=PRIORITY",
                    "--since", COUNT_SINCE, *self.facts["job_matches"][name],
                ))

    def test_failed_or_malformed_second_read_prints_no_partial_counts(self) -> None:
        first = subprocess.CompletedProcess((), 0, stdout=priority_journal("6"), stderr="")
        for failure in (subprocess.CompletedProcess((), 1, stdout=priority_journal("3"), stderr="fixture-private-error"),
                        subprocess.CompletedProcess((), 0, stdout="fixture-private-entry", stderr=""),
                        subprocess.CompletedProcess((), 0, stdout=priority_journal("fixture-private-priority"), stderr=""),
                        subprocess.CompletedProcess((), 0, stdout="6\nfixture-private-message\n", stderr="")):
            for second in (self.services[1], *devwrappers._COUNTED_JOBS):
                with self.subTest(failure=failure, second=second):
                    child = Mock(side_effect=[first, failure])
                    words = (self.service, second, "--since", COUNT_SINCE)
                    code, stdout, stderr = run_boxstate(self.spec.grammar, words, self.facts, run=child)
                    self.assertEqual((code, stdout), (1, ""))
                    self.assertIn(" Fix: ", stderr)
                    self.assertNotIn("fixture-private-", stderr)
                    self.assertEqual(child.call_count, 2)


@dataclass(slots=True)
class TimerUnit:
    state: str
    stopped: datetime | None = None
    next_elapse: datetime | None = None


class TimerMachine:
    """Recording systemd stand-in with transient names that can linger loaded."""

    def __init__(self, timer: str, now: datetime = TIMER_NOW, zone: tzinfo = UTC):
        self.timer = timer
        self.now = now
        self.zone = zone
        self.units: dict[str, TimerUnit] = {timer: TimerUnit("active", next_elapse=now + timedelta(hours=12))}
        self.calls: list[tuple[str, ...]] = []
        self.changes: list[tuple[str, ...]] = []
        self.retain: set[str] = set()
        self.fail_at: int | None = None
        self.interrupt_after: int | None = None
        self.fail_after_change = False
        self.confirm_start = True
        self.expire_on_stop = False

    def stop_time(self, stopped: datetime) -> None:
        self.units[self.timer] = TimerUnit("inactive", stopped=stopped)

    def standing(self, name: str, until: datetime) -> None:
        self.units[name] = TimerUnit("active", next_elapse=until)
        self.units[name.removesuffix(".timer") + ".service"] = TimerUnit("inactive")

    def armed(self) -> set[str]:
        return {name for name, unit in self.units.items() if name != self.timer and unit.state == "active"
                and unit.next_elapse is not None and unit.next_elapse > self.now}

    def text(self, name: str) -> str:
        def stamp(instant: datetime | None) -> str:
            return instant.astimezone(self.zone).strftime("%a %Y-%m-%d %H:%M:%S %Z") if instant is not None else "n/a"

        unit = self.units.get(name)
        if unit is None:
            return "LoadState=not-found\nActiveState=inactive\nInactiveEnterTimestamp=\nNextElapseUSecRealtime=n/a\n"
        return (f"LoadState=loaded\nActiveState={unit.state}\nInactiveEnterTimestamp={stamp(unit.stopped)}\n"
                f"NextElapseUSecRealtime={stamp(unit.next_elapse)}\n")

    def __call__(self, arguments: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        argv = tuple(arguments)
        self.calls.append(argv)
        assert kwargs == {"cwd": "/", "env": {}, "stdin": subprocess.DEVNULL, "capture_output": True, "text": True,
                          "encoding": "utf-8", "check": False, "timeout": boxstate.CHILD_TIMEOUT}, kwargs
        if argv[0] == "/usr/bin/systemctl" and argv[1] == "show":
            return subprocess.CompletedProcess(argv, 0, stdout=self.text(argv[-1]), stderr="")
        change: tuple[str, ...]
        if argv[0] == "/usr/bin/systemd-run":
            name = next(word.removeprefix("--unit=") for word in argv if word.startswith("--unit=")) + ".timer"
            change = ("arm", name)
        elif argv[0] == "/usr/bin/systemctl":
            change = argv[1:]
        else:
            raise AssertionError(argv)
        self.changes.append(change)
        failed = len(self.changes) == self.fail_at
        if failed and not self.fail_after_change:
            return subprocess.CompletedProcess(argv, 1, stdout="fixture-private-output", stderr="fixture-private-error")
        if change[0] == "arm":
            assert argv[-3:] == ("/usr/bin/systemctl", "start", self.timer)
            assert "--description=" + boxstate._RETURN_DESCRIPTION in argv
            assert "--timer-property=AccuracySec=1us" in argv
            name = change[1]
            assert name not in self.units and name.removesuffix(".timer") + ".service" not in self.units, self.units
            local = next(word.removeprefix("--on-calendar=") for word in argv if word.startswith("--on-calendar="))
            instant = datetime.fromisoformat(local).replace(tzinfo=self.zone).astimezone(UTC)
            assert instant > self.now
            self.standing(name, instant)
        elif change == ("stop", self.timer):
            self.stop_time(self.now)
            if self.expire_on_stop:
                for name in tuple(self.armed()):
                    self.units.pop(name)
                    self.units.pop(name.removesuffix(".timer") + ".service")
        elif change == ("start", self.timer):
            if self.confirm_start:
                self.units[self.timer] = TimerUnit("active", next_elapse=self.now + timedelta(hours=12))
        elif change[0] in {"stop", "reset-failed"}:
            assert self.timer not in change
            unloaded = False
            for name in change[1:]:
                if name not in self.units:
                    # systemd refuses an unloaded unit after acting on the others.
                    unloaded = True
                elif change[0] == "stop" and name in self.retain:
                    self.units[name] = TimerUnit("failed")
                else:
                    self.units.pop(name)
                    self.retain.discard(name)
                    # A stopped transient timer takes its idle service with it.
                    service = name.removesuffix(".timer") + ".service"
                    if service in self.units and service not in self.retain:
                        self.units.pop(service)
            if unloaded:
                return subprocess.CompletedProcess(argv, 5, stdout="fixture-private-output", stderr="fixture-private-error")
        else:
            raise AssertionError(change)
        if len(self.changes) == self.interrupt_after:
            raise SystemExit(137)
        return subprocess.CompletedProcess(argv, int(failed), stdout="fixture-private-output", stderr="fixture-private-error")


class NightlyTimer(TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.lock = Path(temporary.name) / "nightly.lock"
        self.timer = Path(NightlyTimerArtifact.relative_path).name
        self.rearm = boxstate.NIGHTLY_REARM_TIMER
        self.bridge = boxstate.NIGHTLY_BRIDGE_TIMER
        self.facts = devwrappers._boxstate_facts("nightly-stop")
        self.machine = TimerMachine(self.timer)
        self.until = TIMER_UNTIL.strftime("%Y-%m-%d %H:%M")

    def invoke(self, verb: str, words: Sequence[str], *, zone: Path = UTC_ZONE,
               uid: int = 0) -> tuple[int, str, str]:
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = boxstate.main(verb, words, self.facts, run=self.machine, geteuid=lambda: uid,
                                 lock_path=self.lock, localtime=zone, now=lambda: self.machine.now)
        return code, stdout.getvalue(), stderr.getvalue()

    def stop(self, until: str | None = None) -> tuple[int, str, str]:
        return self.invoke("nightly-stop", ("--until", until if until is not None else self.until))

    def assert_refusal(self, result: tuple[int, str, str], code: int) -> str:
        actual, stdout, stderr = result
        self.assertEqual((actual, stdout), (code, ""), stderr)
        self.assertIn(" Fix: ", stderr)
        self.assertEqual(len(stderr.splitlines()), 1)
        self.assertNotIn("fixture-private-", stderr)
        return stderr

    def assert_row(self, result: tuple[int, str, str], action: str, state: str, *, returning: str | None = None) -> None:
        code, stdout, stderr = result
        self.assertEqual((code, stderr), (0, ""))
        next_elapse = self.machine.units[self.timer].next_elapse
        self.assertEqual([json.loads(line) for line in stdout.splitlines()], [
            {"action": action, "state": state, "next_elapse": next_elapse.strftime("%Y-%m-%d %H:%M") if next_elapse else None,
             "return": returning},
        ])

    def test_invalid_arguments_and_caller_refuse_before_any_child(self) -> None:
        for words in ((), ("--until",), ("--until", ""), ("--until", "fixture malformed"), ("--until", "--help"),
                      ("--until", "2099-13-02 01:00"), ("--until", "2099-07-02 01:00:00"), ("/example/path", self.until),
                      ("--until", "/example/path"), ("--until", self.until, "--until", self.until)):
            with self.subTest(words=words):
                self.assert_refusal(self.invoke("nightly-stop", words), 2)
                self.assertEqual(self.machine.calls, [])
        for verb, words in (("nightly-start", ("/example/path",)), ("nightly-start", ("--until", self.until))):
            self.assert_refusal(self.invoke(verb, words), 2)
        for verb, words in (("nightly-start", ()), ("nightly-stop", ("--until", self.until))):
            self.assert_refusal(self.invoke(verb, words, uid=12345), 2)
        self.assertEqual(self.machine.calls, [])

    def test_past_and_over_cap_stop_refuse_before_any_change(self) -> None:
        self.assert_refusal(self.stop((TIMER_NOW - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M")), 2)
        self.assertEqual(self.machine.calls, [])
        # A return inside the lead could elapse between its arming and the timer's stop.
        inside_lead = TIMER_NOW.replace(second=0) + boxstate.RETURN_LEAD - timedelta(minutes=1)
        self.assertIn("in the future", self.assert_refusal(self.stop(inside_lead.strftime("%Y-%m-%d %H:%M")), 2))
        self.assertEqual(self.machine.calls, [])
        past_cap = TIMER_NOW + timedelta(hours=boxstate.STOP_CAP_HOURS, minutes=1)
        self.assert_refusal(self.stop(past_cap.strftime("%Y-%m-%d %H:%M")), 2)
        self.assertEqual(self.machine.changes, [])

    def test_second_stop_cap_runs_from_the_first_stop(self) -> None:
        stopped = TIMER_NOW - timedelta(hours=boxstate.STOP_CAP_HOURS - 1)
        self.machine.stop_time(stopped)
        self.machine.standing(self.rearm, TIMER_NOW + timedelta(minutes=30))
        past_cap = stopped + timedelta(hours=boxstate.STOP_CAP_HOURS, minutes=1)
        self.assert_refusal(self.stop(past_cap.strftime("%Y-%m-%d %H:%M")), 2)
        self.assertEqual(self.machine.changes, [])
        self.assertEqual(self.machine.armed(), {self.rearm})

    def test_clock_changes_refuse_with_the_minute_an_hour_later(self) -> None:
        path = Path("/usr/share/zoneinfo/America/Chicago")
        for word, later in (("2030-11-03 01:30", "2030-11-03 02:30"), ("2030-03-10 02:30", "2030-03-10 03:30")):
            with self.subTest(word=word):
                stderr = self.assert_refusal(self.invoke("nightly-stop", ("--until", word), zone=path), 2)
                self.assertIn(f'--until "{later}"', stderr)
                self.assertEqual(self.machine.calls, [])

    def test_absent_timer_refuses_before_any_change(self) -> None:
        self.machine.units.pop(self.timer)
        self.assert_refusal(self.stop(), 1)
        self.assert_refusal(self.invoke("nightly-start", ()), 1)
        self.assertEqual(self.machine.changes, [])

    def test_first_stop_arms_then_stops_and_accepts_the_cap(self) -> None:
        until = (TIMER_NOW + timedelta(hours=boxstate.STOP_CAP_HOURS)).strftime("%Y-%m-%d %H:%M")
        self.assert_row(self.stop(until), "stopped", "inactive", returning=until)
        self.assertEqual(self.machine.changes, [("arm", self.rearm), ("stop", self.timer)])
        self.assertEqual(self.machine.armed(), {self.rearm})

    def test_return_that_came_too_near_while_armed_stops_nothing(self) -> None:
        until = TIMER_NOW.replace(second=0) + timedelta(minutes=10)

        def slow(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            result = self.machine(arguments, **options)
            if self.machine.changes and self.machine.changes[-1] == ("arm", self.rearm):
                # The arming took almost all of the lead.
                self.machine.now = until - timedelta(seconds=30)
            return result

        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = boxstate.main("nightly-stop", ("--until", until.strftime("%Y-%m-%d %H:%M")), self.facts, run=slow,
                                 geteuid=lambda: 0, lock_path=self.lock, localtime=UTC_ZONE, now=lambda: self.machine.now)
        self.assert_refusal((code, stdout.getvalue(), stderr.getvalue()), 1)
        self.assertEqual(self.machine.units[self.timer].state, "active")
        self.assertEqual(self.machine.armed(), set())

    def test_failed_first_arm_stops_nothing(self) -> None:
        self.machine.fail_at = 1
        self.assert_refusal(self.stop(), 1)
        self.assertEqual(self.machine.changes, [("arm", self.rearm)])
        self.assertEqual(self.machine.units[self.timer].state, "active")
        self.assertEqual(self.machine.armed(), set())

    def test_failed_first_stop_cancels_the_return_if_the_timer_is_active(self) -> None:
        self.machine.fail_at = 2
        self.assert_refusal(self.stop(), 1)
        self.assertEqual(self.machine.changes, [("arm", self.rearm), ("stop", self.timer), ("stop", self.rearm)])
        self.assertEqual(self.machine.units[self.timer].state, "active")
        self.assertEqual(self.machine.armed(), set())

    def test_failed_stop_that_already_stopped_the_timer_keeps_its_return(self) -> None:
        self.machine.fail_at = 2
        self.machine.fail_after_change = True
        self.assert_refusal(self.stop(), 1)
        self.assertEqual(self.machine.units[self.timer].state, "inactive")
        self.assertEqual(self.machine.armed(), {self.rearm})

    def prepare_replacement(self) -> None:
        self.machine = TimerMachine(self.timer)
        self.machine.stop_time(TIMER_NOW - timedelta(hours=1))
        self.machine.standing(self.rearm, TIMER_NOW + timedelta(hours=3))

    def replacement_steps(self) -> list[tuple[str, ...]]:
        return [("arm", self.bridge), ("stop", self.rearm), ("arm", self.rearm), ("stop", self.bridge)]

    def test_second_stop_replaces_the_return_through_the_bridge(self) -> None:
        self.prepare_replacement()
        self.assert_row(self.stop(), "replaced return", "inactive", returning=self.until)
        self.assertEqual(self.machine.changes, self.replacement_steps())
        self.assertEqual(self.machine.armed(), {self.rearm})

    def test_every_failed_replacement_step_leaves_a_return_standing(self) -> None:
        for step in range(1, 5):
            for after in (False, True):
                with self.subTest(step=step, after=after):
                    self.prepare_replacement()
                    self.machine.fail_at = step
                    self.machine.fail_after_change = after
                    if after and self.replacement_steps()[step - 1][0] == "stop":
                        # The call failed, but the unit it named is gone, so the clear is done.
                        self.assert_row(self.stop(), "replaced return", "inactive", returning=self.until)
                        self.assertEqual(self.machine.changes, self.replacement_steps())
                    else:
                        self.assert_refusal(self.stop(), 1)
                        self.assertEqual(self.machine.changes, self.replacement_steps()[:step])
                    self.assertEqual(self.machine.units[self.timer].state, "inactive")
                    self.assertTrue(self.machine.armed())

    def test_every_interrupted_replacement_step_leaves_a_return_standing(self) -> None:
        for step in range(1, 5):
            with self.subTest(step=step):
                self.prepare_replacement()
                self.machine.interrupt_after = step
                with self.assertRaises(SystemExit):
                    self.stop()
                self.assertEqual(self.machine.changes, self.replacement_steps()[:step])
                self.assertEqual(self.machine.units[self.timer].state, "inactive")
                self.assertTrue(self.machine.armed())

    def test_stop_with_only_a_bridge_arms_the_return_before_clearing_the_bridge(self) -> None:
        self.machine.stop_time(TIMER_NOW - timedelta(hours=1))
        self.machine.standing(self.bridge, TIMER_NOW + timedelta(hours=3))
        self.assert_row(self.stop(), "replaced return", "inactive", returning=self.until)
        self.assertEqual(self.machine.changes, [("arm", self.rearm), ("stop", self.bridge)])
        self.assertEqual(self.machine.armed(), {self.rearm})

    def test_stop_with_both_returns_clears_the_leftover_bridge_before_replacing(self) -> None:
        self.prepare_replacement()
        self.machine.standing(self.bridge, TIMER_NOW + timedelta(hours=2))
        self.assert_row(self.stop(), "replaced return", "inactive", returning=self.until)
        self.assertEqual(self.machine.changes, [self.replacement_steps()[-1], *self.replacement_steps()])
        self.assertEqual(self.machine.armed(), {self.rearm})

    def test_arming_clears_an_elapsed_transient_name_and_resets_failed(self) -> None:
        service = self.rearm.removesuffix(".timer") + ".service"
        self.machine.units[self.rearm] = TimerUnit("active")
        self.machine.units[service] = TimerUnit("failed")
        self.machine.retain.update((self.rearm, service))
        self.assert_row(self.stop(), "stopped", "inactive", returning=self.until)
        self.assertEqual(self.machine.changes, [("stop", self.rearm), ("reset-failed", self.rearm), ("stop", service),
                                               ("reset-failed", service), ("arm", self.rearm), ("stop", self.timer)])

    def test_active_timer_with_return_refuses_before_changes(self) -> None:
        self.machine.standing(self.rearm, TIMER_NOW + timedelta(hours=3))
        stderr = self.assert_refusal(self.stop(), 1)
        self.assertIn("gideon-dev-nightly-start", stderr)
        self.assertEqual(self.machine.changes, [])

    def test_return_that_elapsed_during_first_stop_restores_the_timer(self) -> None:
        self.machine.expire_on_stop = True
        stderr = self.assert_refusal(self.stop(), 1)
        self.assertIn("return elapsed", stderr)
        self.assertEqual(self.machine.changes, [("arm", self.rearm), ("stop", self.timer), ("start", self.timer)])
        self.assertEqual(self.machine.units[self.timer].state, "active")

    def test_stopped_timer_without_a_return_is_armed_without_stopping_again(self) -> None:
        self.machine.stop_time(TIMER_NOW - timedelta(hours=1))
        self.assert_row(self.stop(), "armed return", "inactive", returning=self.until)
        self.assertEqual(self.machine.changes, [("arm", self.rearm)])

    def test_stopped_timer_with_a_firing_return_refuses_before_clearing_it(self) -> None:
        self.machine.stop_time(TIMER_NOW - timedelta(hours=1))
        self.machine.units[self.rearm.removesuffix(".timer") + ".service"] = TimerUnit("activating")
        stderr = self.assert_refusal(self.stop(), 1)
        self.assertIn("return is firing", stderr)
        self.assertEqual(self.machine.changes, [])

    def test_start_confirms_active_then_clears_return_and_bridge(self) -> None:
        self.prepare_replacement()
        self.machine.standing(self.bridge, TIMER_NOW + timedelta(hours=3))
        self.assert_row(self.invoke("nightly-start", ()), "started and cancelled return", "active")
        self.assertEqual(self.machine.changes, [("start", self.timer), self.replacement_steps()[1], self.replacement_steps()[-1]])
        self.assertEqual(self.machine.armed(), set())

    def test_start_with_only_a_bridge_starts_before_clearing_it(self) -> None:
        self.machine.stop_time(TIMER_NOW - timedelta(hours=1))
        self.machine.standing(self.bridge, TIMER_NOW + timedelta(hours=3))
        self.assert_row(self.invoke("nightly-start", ()), "started and cancelled return", "active")
        self.assertEqual(self.machine.changes, [("start", self.timer), self.replacement_steps()[-1]])
        self.assertEqual(self.machine.armed(), set())

    def test_failed_or_unconfirmed_start_leaves_the_return_standing(self) -> None:
        for failure in (True, False):
            with self.subTest(failure=failure):
                self.prepare_replacement()
                if failure:
                    self.machine.fail_at = 1
                else:
                    self.machine.confirm_start = False
                self.assert_refusal(self.invoke("nightly-start", ()), 1)
                self.assertEqual(self.machine.changes, [("start", self.timer)])
                self.assertEqual(self.machine.armed(), {self.rearm})

    def test_start_on_an_active_timer_with_no_return_changes_nothing(self) -> None:
        self.assert_row(self.invoke("nightly-start", ()), "already active", "active")
        self.assertEqual(self.machine.changes, [])

    def test_second_caller_refuses_at_the_lock(self) -> None:
        fd = os.open(self.lock, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for verb, words in (("nightly-stop", ("--until", self.until)), ("nightly-start", ())):
                with self.subTest(verb=verb):
                    stderr = self.assert_refusal(self.invoke(verb, words), 1)
                    self.assertIn("Wait for it to finish", stderr)
                    self.assertEqual(self.machine.calls, [])
        finally:
            os.close(fd)


class RenderedUnits(TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "example-render"
        self.units = self.root / "example-units"
        self.units.mkdir(parents=True)
        self.manifest = self.root / "example-manifest"
        self.applied = self.root / "example-applied"
        self.compose = Path(temporary.name) / "example-ci" / "compose.yaml"
        self.target = "/example/target"
        self.facts: boxstate.Facts = {
            "rendered_root": str(self.root), "units_dir": self.units.name,
            "manifest_name": self.manifest.name, "applied_name": self.applied.name,
            "sibling_compose": str(self.compose), "source_mount_target": self.target,
        }
        self.missing = {"records": "missing", "rendered_at": None}
        self.absent = {"sibling": "absent", "sources": [], "other": 0}

    def invoke(self, *words: str, uid: int = 0) -> tuple[int, str, str]:
        run = Mock()
        result = run_boxstate("rendered", words, self.facts, run=run, uid=uid)
        run.assert_not_called()
        return result

    def rows(self) -> list[dict[str, object]]:
        code, stdout, stderr = self.invoke()
        self.assertEqual((code, stderr), (0, ""))
        return [json.loads(line) for line in stdout.splitlines()]

    def refused(self, *words: str, uid: int = 0, status: int = 1) -> None:
        code, stdout, stderr = self.invoke(*words, uid=uid)
        self.assertEqual((code, stdout), (status, ""))
        self.assertEqual(len(stderr.splitlines()), 1)
        self.assertIn("gideon-dev-rendered:", stderr)
        self.assertIn(" Fix: ", stderr)
        self.assertNotIn("MARKED", stderr)

    def test_arguments_and_non_root_refused_before_open(self) -> None:
        with patch.object(os, "open") as opened:
            for word in ("/example/path", "--example", "--help", ""):
                with self.subTest(word=word):
                    self.refused(word, status=2)
            self.refused(uid=12345, status=2)
            opened.assert_not_called()

    def test_order_and_only_checked_directories_in_line_order(self) -> None:
        (self.units / "z.service").write_text("Environment=MARKED\n")
        (self.units / "a.service").write_text(
            "ExecStart=/MARKED/program\nWorkingDirectory=/example/a+b-2._///\n"
            "# WorkingDirectory=/MARKED\nWorkingDirectory=/example/second\n"
        )
        (self.units / "example.timer").write_text("WorkingDirectory=/MARKED\n")
        self.assertEqual(self.rows(), [
            {"units": "listed", "count": 2},
            {"unit": "a.service", "directories": ["/example/a+b-2._", "/example/second"], "other": 0},
            {"unit": "z.service", "directories": [], "other": 0},
            self.missing, self.absent,
        ])

    def test_each_other_value_is_counted_without_disclosure(self) -> None:
        for value in ("MARKED", "/MARKED/..", "/./MARKED", "/MARKED path", "--MARKED",
                      "/MARKED --flag", "a MARKED sentence.", "", "/", "/MARKED//tree",
                      "/MARKED" + "x" * boxstate.PATH_LIMIT):
            with self.subTest(value=value):
                (self.units / "example.service").write_text(f"WorkingDirectory={value}\n")
                self.assertEqual(self.rows(), [
                    {"units": "listed", "count": 1},
                    {"unit": "example.service", "directories": [], "other": 1},
                    self.missing, self.absent,
                ])

    def test_only_missing_directories_are_absent(self) -> None:
        self.assertEqual(self.rows(), [{"units": "listed", "count": 0}, self.missing, self.absent])
        with patch.object(os, "scandir", side_effect=PermissionError):
            self.refused()
        self.units.rmdir()
        self.assertEqual(self.rows(), [{"units": "absent", "count": 0}, self.missing, self.absent])
        self.units.symlink_to(self.root)
        self.refused()
        self.units.unlink()
        self.root.rmdir()
        self.assertEqual(self.rows(), [{"units": "absent", "count": 0}, self.missing, self.absent])
        self.root.touch()
        self.refused()

    def test_link_and_non_regular_unit_refused(self) -> None:
        target = self.root / "target"
        target.write_text("WorkingDirectory=/MARKED\n")
        unit = self.units / "example.service"
        unit.symlink_to(target)
        self.refused()
        unit.unlink()
        unit.mkdir()
        self.refused()

    def test_bad_names_refuse_the_whole_listing(self) -> None:
        (self.units / "a.service").touch()
        for name in ("MARKED name.service", "MARKED\n.service", "A MARKED sentence.service", ".service", "--MARKED.service"):
            with self.subTest(name=name):
                unit = self.units / name
                unit.touch()
                self.refused()
                unit.unlink()

    def test_size_and_count_at_and_past_the_bounds(self) -> None:
        unit = self.units / "example.service"
        unit.write_bytes(b"x" * boxstate.UNIT_BYTES)
        for index in range(boxstate.UNIT_LIMIT - 1):
            (self.units / f"example-{index}.service").touch()
        self.assertEqual(len(self.rows()), boxstate.UNIT_LIMIT + 3)
        unit.write_bytes(b"x" * (boxstate.UNIT_BYTES + 1))
        self.refused()
        unit.write_bytes(b"")
        (self.units / "extra.service").touch()
        self.refused()

    def test_comparison_uses_whole_bytes_and_only_the_manifest_time(self) -> None:
        self.manifest.write_bytes(b"MARKED\xff\r\n")
        self.assertEqual(self.rows()[-2], self.missing)
        self.applied.write_bytes(self.manifest.read_bytes())
        os.utime(self.manifest, (123456789.75, 123456789.75))
        stamp = self.manifest.stat().st_mtime_ns // 1_000_000_000
        self.assertEqual(self.rows(), [
            {"units": "listed", "count": 0}, {"records": "agree", "rendered_at": stamp}, self.absent,
        ])
        self.applied.write_bytes(b"MARKED\xff\n")
        self.assertEqual(self.rows()[-2], {"records": "differ", "rendered_at": stamp})
        self.manifest.unlink()
        self.assertEqual(self.rows()[-2], self.missing)

    def test_either_unsafe_record_refuses_even_if_its_peer_is_missing(self) -> None:
        target = self.root / "target"
        target.write_text("MARKED")
        for record in (self.manifest, self.applied):
            with self.subTest(record=record.name):
                record.symlink_to(target)
                self.refused()
                record.unlink()
                record.write_bytes(b"x" * boxstate.RECORD_BYTES)
                self.assertEqual(self.rows()[-2], self.missing)
                record.write_bytes(b"x" * (boxstate.RECORD_BYTES + 1))
                self.refused()
                record.unlink()
                record.mkdir()
                self.refused()
                record.rmdir()

    def test_only_source_mounts_reach_the_sorted_sibling_row(self) -> None:
        self.compose.parent.mkdir()
        self.compose.write_text(
            "environment:\n  - MARKED=value\n  OTHER: MARKED\nvolumes:\n"
            f"  - /example/z:{self.target}:ro\n"
            f"  - '/example/a+1:{self.target}'\n"
            f"  - /example/z///:{self.target}\n"
            f"  - /MARKED:{self.target}/longer:ro\n"
            "  - /MARKED/relay:/example/relay:ro\n"
            f"  - /MARKED space:{self.target}:ro\n"
            f"  - /MARKED/../tree:{self.target}\n"
        )
        self.assertEqual(self.rows()[-1], {
            "sibling": "listed", "sources": ["/example/a+1", "/example/z"], "other": 2,
        })

    def test_only_missing_compose_or_parent_is_absent(self) -> None:
        self.assertEqual(self.rows()[-1], self.absent)
        self.compose.parent.touch()
        self.refused()
        self.compose.parent.unlink()
        self.compose.parent.mkdir()
        self.assertEqual(self.rows()[-1], self.absent)
        self.manifest.write_text("MARKED")
        self.compose.symlink_to(self.manifest)
        self.refused()
        self.compose.unlink()
        self.compose.write_bytes(b"x" * boxstate.COMPOSE_BYTES)
        self.assertEqual(self.rows()[-1], {"sibling": "listed", "sources": [], "other": 0})
        self.compose.write_bytes(b"x" * (boxstate.COMPOSE_BYTES + 1))
        self.refused()


class ImportBoundary(TestCase):
    def test_boxstate_imports_only_the_standard_library(self) -> None:
        path = Path(boxstate.__file__)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                names = [node.module or ""]
            else:
                continue
            for name in names:
                self.assertIn(name.partition(".")[0], sys.stdlib_module_names, f"{path}:{node.lineno}")
