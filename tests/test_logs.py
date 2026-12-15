"""Journal reads and refusals through the streaming host seam."""

import argparse
import io
import json
import shlex
import unittest
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from datetime import timedelta, timezone
from pathlib import PurePosixPath
from unittest.mock import patch

from forms_harness import COMMAND_PREFIXES, PLAIN_COMMAND_PREFIXES
from test_nogpu import FakeHost as MarkerHost

from gideon.cli import build_parser
from gideon.host import logs, nogpu, report
from gideon.host.render import ARTIFACTS
from gideon.host.render.ci import (
    CI_PROJECT,
    CI_STACK,
    PRODUCTION_STACK,
    ci_service_names,
)
from gideon.host.render.compose import PROJECT_NAME
from gideon.host.render.drill import DRILL_PROJECT, drill_service_names
from gideon.host.render.services import all_service_names
from gideon.host.render.stackroots import DRILL_STACK
from gideon.host.render.systemd import BackupServiceArtifact, BackupTimerArtifact
from gideon.host.steps.network import DOCKER_USER_UNIT
from gideon.host.steps.services import REGISTRY_UNIT
from gideon.host.sysio import Command, CommandStream, CompletedText

JOURNAL = ("journalctl", "--no-pager", "--quiet", "--output=json", "--all")
FIRST_SERVICE, SECOND_SERVICE = all_service_names()[:2]
UNIT_SERVICE = PurePosixPath(BackupServiceArtifact.relative_path).name
UNIT_TIMER = PurePosixPath(BackupTimerArtifact.relative_path).name
UNIT = PurePosixPath(UNIT_SERVICE).stem.removeprefix("gideon-")
ZONE = timezone(-timedelta(hours=3, minutes=30))
TIMESTAMP = "1234567"
DISPLAY_TIME = "1969-12-31T20:30:01.234-03:30"
SINCE = "-fixture-time"
PATTERN = "-fixture-pattern"
ENTRY = "Fictitious journal message"
NO_MATCH = "No log lines matched.\n"
FULL_NAME_CHOICE = ", or a GIDEON unit's full file name ending .service or .timer"


def container(name: str, project: str = PROJECT_NAME) -> str:
    return f"{project}-{name}-1"


def service_match(name: str, project: str = PROJECT_NAME) -> str:
    return f"CONTAINER_NAME={container(name, project)}"


def unit_matches(unit_file: str) -> tuple[str, ...]:
    return (
        f"_SYSTEMD_UNIT={unit_file}", "+",
        f"UNIT={unit_file}", "_SYSTEMD_CGROUP=/init.scope", "+",
        f"OBJECT_SYSTEMD_UNIT={unit_file}", "_UID=0", "+",
        f"COREDUMP_UNIT={unit_file}", f"MESSAGE_ID={logs._COREDUMP_MESSAGE_ID}",
    )


UNIT_MATCHES = (*unit_matches(UNIT_SERVICE), "+", *unit_matches(UNIT_TIMER))
SERVICE_ARGV = (*JOURNAL, service_match(FIRST_SERVICE))


def journal_line(message: object, **fields: object) -> str:
    return json.dumps({"__REALTIME_TIMESTAMP": TIMESTAMP, "MESSAGE": message, **fields}) + "\n"


def displayed(name: str, *messages: str) -> str:
    return "".join(f"{DISPLAY_TIME} {name}: {message}\n" for message in messages)


@dataclass(frozen=True)
class Reply:
    lines: Iterable[str] = ()
    returncode: int = 0
    stderr: str = ""


type Script = Mapping[tuple[str, ...], Reply | OSError]


class FakeStreamingHost(MarkerHost):
    def __init__(self, script: Script | None = None, *, uid: int = 0, build_box: bool = False) -> None:
        super().__init__(files={str(nogpu.BUILD_BOX_PATH): "fictitious marker"} if build_box else {})
        self.script = dict(script or {})
        self.uid = uid
        self.streamed: list[tuple[str, ...]] = []
        self.closed: list[tuple[str, ...]] = []

    def geteuid(self) -> int:
        return self.uid

    def run(self, argv: Command, **_kwargs: object) -> CompletedText:
        raise AssertionError(f"Unexpected non-streaming command: {argv!r}")

    @contextmanager
    def stream(self, argv: Command) -> Iterator[CommandStream]:
        key = tuple(argv)
        self.streamed.append(key)
        if key not in self.script:
            raise AssertionError(f"Unexpected journal argv: {key!r}")
        reply = self.script[key]
        if isinstance(reply, OSError):
            raise reply
        try:
            yield CommandStream(iter(reply.lines), lambda: (reply.returncode, reply.stderr))
        finally:
            self.closed.append(key)


def arguments(*argv: str) -> argparse.Namespace:
    return build_parser().parse_args(["logs", *argv])


def invoke(host: FakeStreamingHost, args: argparse.Namespace) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        status = logs.run_logs(args, host=host, zone=ZONE)
    return status, out.getvalue(), err.getvalue()


class JournalRead(unittest.TestCase):
    def test_exact_argv_for_one_or_several_names_and_duplicate_sources(self) -> None:
        for names, matches in (
            ((FIRST_SERVICE,), (service_match(FIRST_SERVICE),)),
            ((SECOND_SERVICE, FIRST_SERVICE, SECOND_SERVICE),
             (service_match(SECOND_SERVICE), "+", service_match(FIRST_SERVICE))),
            ((UNIT,), UNIT_MATCHES),
            ((FIRST_SERVICE, UNIT, UNIT), (service_match(FIRST_SERVICE), "+", *UNIT_MATCHES)),
        ):
            with self.subTest(names=names):
                argv = (*JOURNAL, *matches)
                host = FakeStreamingHost({argv: Reply()})
                self.assertEqual(invoke(host, arguments(*names)), (0, NO_MATCH, ""))
                self.assertEqual(host.streamed, [argv])
                self.assertEqual(host.closed, [argv])

    def test_full_names_select_one_unit_file_and_label_each_match_as_typed(self) -> None:
        fictitious = r"gideon-fictitious-old\x2djob.service"
        units = logs.source_names()[1]
        self.assertNotIn(fictitious, {unit for files in units.values() for unit in files})
        for unit in (fictitious, *(unit for files in units.values() for unit in files)):
            with self.subTest(unit=unit):
                rows = (
                    journal_line("unit output", _SYSTEMD_UNIT=unit),
                    journal_line("manager output", UNIT=unit, _SYSTEMD_CGROUP="/init.scope"),
                    journal_line("daemon output", OBJECT_SYSTEMD_UNIT=unit, _UID="0"),
                    journal_line("core dump output", COREDUMP_UNIT=unit, MESSAGE_ID=logs._COREDUMP_MESSAGE_ID),
                )
                argv = (*JOURNAL, *unit_matches(unit))
                host = FakeStreamingHost({argv: Reply(rows)})
                self.assertTrue(logs.marked_unit_name(unit))
                self.assertEqual(
                    invoke(host, arguments(unit)),
                    (0, displayed(unit, "unit output", "manager output", "daemon output", "core dump output"), ""),
                )
                self.assertEqual(host.streamed, [argv])
                self.assertEqual(host.calls, [])

    def test_full_and_short_names_label_a_shared_match_with_the_first_name(self) -> None:
        timer_matches = unit_matches(UNIT_TIMER)
        line = journal_line(ENTRY, _SYSTEMD_UNIT=UNIT_TIMER)
        for names, matches in (
            ((UNIT_TIMER, UNIT), (*timer_matches, "+", *UNIT_MATCHES)),
            ((UNIT, UNIT_TIMER), (*UNIT_MATCHES, "+", *timer_matches)),
        ):
            with self.subTest(names=names):
                argv = (*JOURNAL, *matches)
                host = FakeStreamingHost({argv: Reply((line,))})
                self.assertEqual(invoke(host, arguments(*names)), (0, displayed(names[0], ENTRY), ""))
                self.assertEqual(host.streamed, [argv])

    def test_individual_flags_and_all_flags_preserve_values_and_match_order(self) -> None:
        for options, expected in (
            ((f"--since={SINCE}",), (f"--since={SINCE}",)),
            ((f"--grep={PATTERN}",), (f"--grep={PATTERN}",)),
            (("--follow",), ("--follow",)),
            (("--follow", f"--grep={PATTERN}", f"--since={SINCE}"),
             (f"--since={SINCE}", f"--grep={PATTERN}", "--follow")),
        ):
            with self.subTest(options=options):
                argv = (*JOURNAL, *expected, service_match(FIRST_SERVICE))
                host = FakeStreamingHost({argv: Reply()})
                self.assertEqual(
                    invoke(host, arguments(FIRST_SERVICE, *options)),
                    (0, "" if "--follow" in options else NO_MATCH, ""),
                )
                self.assertEqual(host.streamed, [argv])

    def test_stack_projects_with_all_flags_and_only_ci_checks_the_marker(self) -> None:
        for stack, project, names, build_box in (
            (CI_STACK, CI_PROJECT, ci_service_names(), True),
            (DRILL_STACK, DRILL_PROJECT, drill_service_names(), False),
        ):
            name = names[-1]
            for flags, expected in (
                ((), ()),
                (("--follow", f"--since={SINCE}", f"--grep={PATTERN}"),
                 (f"--since={SINCE}", f"--grep={PATTERN}", "--follow")),
            ):
                with self.subTest(stack=stack, flags=flags):
                    argv = (*JOURNAL, *expected, service_match(name, project))
                    lines = (journal_line(ENTRY, CONTAINER_NAME=container(name, project)),)
                    host = FakeStreamingHost({argv: Reply(lines)}, build_box=build_box)
                    self.assertEqual(invoke(host, arguments(name, "--stack", stack, *flags)),
                                     (0, displayed(name, ENTRY), ""))
                    self.assertEqual(host.streamed, [argv])
                    probes = [("exists", str(path)) for path in (nogpu.BUILD_BOX_PATH, nogpu.NO_GPU_PATH)]
                    self.assertEqual(host.calls, probes if build_box else [])

    def test_message_shapes_and_controls_with_a_fixed_offset(self) -> None:
        for raw, expected in (
            (ENTRY, (ENTRY,)),
            (list(b"caf\xc3\xa9\xff"), ("café\ufffd",)),
            (None, ("",)),
            ("first\n\nlast\n", ("first", "", "last")),
            ("tab\t\x1b[31m\r\x00\x85", ("tab\t\\x1b[31m\\r\\x00\\x85",)),
        ):
            with self.subTest(message=raw):
                line = journal_line(raw, CONTAINER_NAME=container(FIRST_SERVICE))
                host = FakeStreamingHost({SERVICE_ARGV: Reply((line,))})
                self.assertEqual(invoke(host, arguments(FIRST_SERVICE)),
                                 (0, displayed(FIRST_SERVICE, *expected), ""))

    def test_mixed_labels_follow_journal_order_and_use_all_unit_fields(self) -> None:
        first = container(FIRST_SERVICE)
        rows = (
            (UNIT, "unit output", {"_SYSTEMD_UNIT": UNIT_SERVICE}),
            (FIRST_SERVICE, "container output", {"CONTAINER_NAME": first, "_SYSTEMD_UNIT": UNIT_SERVICE}),
            (UNIT, "manager output", {"UNIT": UNIT_TIMER, "_SYSTEMD_CGROUP": "/init.scope"}),
            (UNIT, "daemon output", {"OBJECT_SYSTEMD_UNIT": UNIT_SERVICE, "_UID": "0"}),
            (FIRST_SERVICE, "another container entry", {"CONTAINER_NAME": ["fictitious-container", first]}),
            (UNIT, "core dump output", {"COREDUMP_UNIT": UNIT_SERVICE, "MESSAGE_ID": logs._COREDUMP_MESSAGE_ID}),
        )
        argv = (*JOURNAL, *UNIT_MATCHES, "+", service_match(FIRST_SERVICE))
        host = FakeStreamingHost({argv: Reply(tuple(journal_line(text, **fields) for _, text, fields in rows))})
        output = "".join(displayed(name, text) for name, text, _ in rows)
        self.assertEqual(invoke(host, arguments(UNIT, FIRST_SERVICE)), (0, output, ""))

    def test_empty_grep_exit_one_is_a_success_with_or_without_follow(self) -> None:
        for follow in (False, True):
            with self.subTest(follow=follow):
                options = (f"--grep={PATTERN}", "--follow") if follow else (f"--grep={PATTERN}",)
                argv = (*JOURNAL, *options, service_match(FIRST_SERVICE))
                host = FakeStreamingHost({argv: Reply(returncode=1)})
                self.assertEqual(invoke(host, arguments(FIRST_SERVICE, *options)),
                                 (0, "" if follow else NO_MATCH, ""))

    def test_follow_flushes_each_displayed_line(self) -> None:
        argv = (*JOURNAL, "--follow", service_match(FIRST_SERVICE))
        host = FakeStreamingHost({argv: Reply((journal_line("first\nlast", CONTAINER_NAME=container(FIRST_SERVICE)),))})
        out = io.StringIO()
        with redirect_stdout(out), patch.object(out, "flush", wraps=out.flush) as flush:
            status = logs.run_logs(arguments(FIRST_SERVICE, "--follow"), host=host, zone=ZONE)
        self.assertEqual(status, 0)
        self.assertEqual(out.getvalue(), displayed(FIRST_SERVICE, "first", "last"))
        self.assertEqual(flush.call_count, 2)

    def test_interrupt_closes_the_stream_and_uses_the_follow_exit_status(self) -> None:
        def interrupted() -> Iterator[str]:
            yield journal_line(ENTRY, CONTAINER_NAME=container(FIRST_SERVICE))
            raise KeyboardInterrupt

        for follow in (False, True):
            with self.subTest(follow=follow):
                flags = ("--follow",) if follow else ()
                argv = (*JOURNAL, *flags, service_match(FIRST_SERVICE))
                host = FakeStreamingHost({argv: Reply(interrupted())})
                self.assertEqual(invoke(host, arguments(FIRST_SERVICE, *flags)),
                                 (0 if follow else 1, displayed(FIRST_SERVICE, ENTRY), ""))
                self.assertEqual(host.closed, [argv])

    def test_closed_output_pipe_closes_the_stream_and_exits_quietly(self) -> None:
        line = journal_line(ENTRY, CONTAINER_NAME=container(FIRST_SERVICE))
        host = FakeStreamingHost({SERVICE_ARGV: Reply((line,))})
        out, err = io.StringIO(), io.StringIO()
        with (
            redirect_stdout(out), redirect_stderr(err),
            patch.object(out, "write", side_effect=BrokenPipeError),
        ):
            status = logs.run_logs(arguments(FIRST_SERVICE), host=host, zone=ZONE)
        self.assertEqual((status, err.getvalue()), (0, ""))
        self.assertTrue(out.closed)
        self.assertEqual(host.closed, [SERVICE_ARGV])


class Refusals(unittest.TestCase):
    def assert_refusal(
        self, args: argparse.Namespace, problem: str, fix: str, *,
        script: Script | None = None, hidden: tuple[str, ...] = (), uid: int = 0,
        calls: tuple[tuple[str, object], ...] = (),
    ) -> None:
        for installed, prefix in COMMAND_PREFIXES.items():
            with self.subTest(installed=installed):
                host = FakeStreamingHost(script, uid=uid)
                with patch.object(report, "_installed_form", not installed):
                    report.set_installed_form(installed)
                    status, out, err = invoke(host, args)
                self.assertEqual((status, out), (1, ""))
                detail, separator, correction = err.removesuffix("\n").partition(" Fix: ")
                self.assertEqual((detail, separator), (f"gideon logs: {problem}", " Fix: "))
                expected_fix = fix.format(command=f"{prefix} logs", plain=f"{PLAIN_COMMAND_PREFIXES[installed]} logs")
                self.assertEqual(correction, expected_fix)
                for private in hidden:
                    self.assertNotIn(private, err)
                self.assertEqual(host.streamed, list(host.script))
                self.assertEqual(host.calls, list(calls))

    def test_root_and_names_refuse_before_probing_the_box_or_starting_the_child(self) -> None:
        self.assert_refusal(arguments(FIRST_SERVICE, "--stack", CI_STACK), "root is required.",
                            "Run {plain} as root, for example with sudo.", uid=1000)
        args = arguments(FIRST_SERVICE)
        args.names = []
        self.assert_refusal(args, "at least one source name is required.", "Run {command} with a source name.")

        missing = "fictitious-journal-source"
        for stack, services in (
            (PRODUCTION_STACK, all_service_names()), (CI_STACK, ci_service_names()),
            (DRILL_STACK, drill_service_names()),
        ):
            with self.subTest(stack=stack):
                options = () if stack == PRODUCTION_STACK else ("--stack", stack)
                names = (*services, *logs.source_names()[1]) if not options else services
                stack_flag = f" --stack {stack}" if options else ""
                full_name = "" if options else FULL_NAME_CHOICE
                fix = "Run {command}" + stack_flag + f" with one of these names: {', '.join(names)}{full_name}."
                self.assert_refusal(
                    arguments(services[0], missing, *options),
                    f"the source name is unknown for the {stack} stack.",
                    fix,
                    hidden=(missing,),
                )

    def test_unmarked_full_name_and_glob_refuse_without_echoing_the_name(self) -> None:
        services, units = logs.source_names()
        names = ", ".join((*services, *units))
        for name in ("fictitious-other.service", "gideon-fictitious-*.timer"):
            with self.subTest(name=name):
                self.assert_refusal(
                    arguments(name),
                    f"the source name is unknown for the {PRODUCTION_STACK} stack.",
                    "Run {command}" + f" with one of these names: {names}{FULL_NAME_CHOICE}.",
                    hidden=(name,),
                )

    def test_unit_under_either_stack_and_ci_off_build_box_have_distinct_fixes(self) -> None:
        # A stack service beside the unit: the fix splits the read, never dropping --stack from the service.
        for stack, services in ((CI_STACK, ci_service_names()), (DRILL_STACK, drill_service_names())):
            with self.subTest(stack=stack):
                self.assert_refusal(
                    arguments(services[0], UNIT, "--stack", stack),
                    f"{UNIT} is one of the box's units, which --stack does not read.",
                    "Read it with {command}" + f" {UNIT}, without --stack, and the {stack} stack's services "
                    "in a read of their own.",
                )
        name = ci_service_names()[-1]
        self.assert_refusal(
            arguments(name, "--stack", CI_STACK), "the CI stack is available on the build box alone.",
            "Run the same {command}" + f" --stack {CI_STACK} read on the build box.",
            calls=(("exists", str(nogpu.BUILD_BOX_PATH)),),
        )

    def test_full_unit_name_under_either_stack_has_a_shell_safe_box_unit_fix(self) -> None:
        name = r"gideon-fictitious\x2djob.service"
        for stack in (CI_STACK, DRILL_STACK):
            for installed, prefix in COMMAND_PREFIXES.items():
                with self.subTest(stack=stack, installed=installed):
                    host = FakeStreamingHost()
                    with patch.object(report, "_installed_form", installed):
                        status, out, err = invoke(host, arguments(name, "--stack", stack))
                    self.assertEqual((status, out), (1, ""))
                    detail, separator, fix = err.removesuffix("\n").partition(" Fix: Read it with ")
                    self.assertEqual(
                        detail, f"gideon logs: {name} is one of the box's units, which --stack does not read.",
                    )
                    self.assertTrue(separator)
                    command, _, rest = fix.partition(", ")
                    self.assertEqual(shlex.split(command), [*shlex.split(prefix), "logs", name])
                    self.assertEqual(rest, f"without --stack, and the {stack} stack's services in a read of their own.")
                    self.assertEqual(host.streamed, [])
                    self.assertEqual(host.calls, [])

    def test_child_failure_fixes_keep_diagnostics_and_user_values_private(self) -> None:
        for options, outcome, problem, fix, hidden in (
            ((f"--since={SINCE}",), Reply(returncode=1, stderr=f"Failed to parse timestamp: {SINCE}"),
             "the journal could not read the --since time.",
             'Run {command} with a time like "2 hours ago" or "2026-12-08 14:00".', (SINCE,)),
            ((f"--grep={PATTERN}",), Reply(returncode=1, stderr=f"Bad pattern: {PATTERN}"),
             "the journal could not read the --grep pattern.",
             "Run {command} with a valid regular expression for --grep.", (PATTERN,)),
            ((), Reply(returncode=127, stderr="journalctl: command not found"),
             "journalctl is missing.", "Install systemd's journalctl, then retry.", ()),
            ((), Reply(returncode=37, stderr="Fictitious reader diagnostic"),
             "the journal reader failed (exit 37).", "Check that the system journal is readable, then retry.", ()),
            ((), Reply(returncode=1), "the journal reader failed (exit 1).",
             "Check that the system journal is readable, then retry.", ()),
            ((), OSError("Fictitious spawn diagnostic"), "the journal reader could not run.",
             "Check that journalctl is installed and executable, then retry.", ("Fictitious spawn diagnostic",)),
        ):
            with self.subTest(problem=problem):
                if isinstance(outcome, Reply) and outcome.stderr:
                    hidden = (*hidden, outcome.stderr)
                argv = (*JOURNAL, *options, service_match(FIRST_SERVICE))
                self.assert_refusal(arguments(FIRST_SERVICE, *options), problem, fix,
                                    script={argv: outcome}, hidden=hidden)

    def test_unreadable_entries_are_refused_without_leaking_message_text(self) -> None:
        for raw in (
            ENTRY + "\n",
            json.dumps([ENTRY]) + "\n",
            json.dumps({"MESSAGE": ENTRY, "CONTAINER_NAME": container(FIRST_SERVICE)}) + "\n",
            journal_line(ENTRY, CONTAINER_NAME="fictitious-unmatched-container"),
        ):
            with self.subTest(raw=raw):
                self.assert_refusal(
                    arguments(FIRST_SERVICE), "the journal reader returned an unreadable entry.",
                    "Report this refusal with the output of journalctl --version.",
                    script={SERVICE_ARGV: Reply((raw,))}, hidden=(ENTRY,),
                )


class SourceNames(unittest.TestCase):
    def test_marked_unit_name_checks_prefix_suffix_alphabet_and_length(self) -> None:
        def name_of_length(length: int) -> str:
            stem, suffix = "gideon-fictitious-", ".service"
            return stem + "x" * (length - len(stem) - len(suffix)) + suffix

        cases = (
            ("gideon-fictitious.service", True),
            ("gideonFictitious.timer", True),
            ("fictitious-gideon.service", False),
            ("gideon-fictitious", False),
            ("gideon-fictitious.socket", False),
            ("gideon-fictitious.SERVICE", False),
            (name_of_length(255), True),
            (name_of_length(256), False),
            *((f"gideon-fictitious{char}.service", True) for char in "Az09:-_.\\@"),
            *((f"gideon-fictitious{char}.timer", False) for char in "é*?[] /\n"),
        )
        for name, expected in cases:
            with self.subTest(name=name):
                self.assertIs(logs.marked_unit_name(name), expected)

    def test_units_come_from_artifacts_and_provision_and_do_not_overlap_services(self) -> None:
        expected: dict[str, list[str]] = {}
        paths = [PurePosixPath(artifact.relative_path) for artifact in ARTIFACTS]
        unit_paths = [path for path in paths if path.parent == PurePosixPath("systemd")]
        for path in (*unit_paths, REGISTRY_UNIT, DOCKER_USER_UNIT):
            expected.setdefault(path.stem.removeprefix("gideon-"), []).append(path.name)

        _, units = logs.source_names()
        self.assertEqual(list(units.items()), [(name, tuple(files)) for name, files in expected.items()])
        self.assertEqual(units[UNIT], (UNIT_SERVICE, UNIT_TIMER))
        for name, files in expected.items():
            for unit_file in files:
                with self.subTest(unit_file=unit_file):
                    self.assertEqual(logs.unit_source_name(unit_file), name)
        self.assertIsNone(logs.unit_source_name("gideon-fictitious-old-unit.service"))
        for stack, names in (
            (PRODUCTION_STACK, all_service_names()), (CI_STACK, ci_service_names()),
            (DRILL_STACK, drill_service_names()),
        ):
            with self.subTest(stack=stack):
                services, stack_units = logs.source_names(stack)
                self.assertEqual(services, names)
                self.assertTrue(set(services).isdisjoint(units))
                self.assertEqual(stack_units, units if stack == PRODUCTION_STACK else {})
