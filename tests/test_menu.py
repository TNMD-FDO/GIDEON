"""Terminal menu sessions over scripted input and child output."""

import argparse
import contextlib
import fcntl
import io
import os
import pty
import re
import shlex
import struct
import sys
import termios
import time
import unittest
from collections.abc import Callable, Iterator, Mapping
from functools import partial
from itertools import chain, repeat
from pathlib import Path
from types import SimpleNamespace
from typing import TextIO
from unittest.mock import Mock, patch

import test_index_level
import test_index_record
import test_models_lock
import test_restore
from forms_harness import COMMAND_PREFIXES
from test_host_steps import FakeHost
from test_index_record import RENDERED
from test_style import (
    BlockedRead,
    FakeTerminal,
    Screen,
    assert_safe_screen,
    sgr_codes,
    strip_sgr,
)

import gideon
from gideon.cli import build_parser, main
from gideon.host import (
    agentsession,
    apply,
    backupset,
    logs,
    menu,
    menuscreen,
    models,
    report,
    restore,
    startscreen,
    style,
    sysio,
    unitstate,
)
from gideon.host.index import level, record
from gideon.host.render.qdrant import QDRANT_SERVICE_NAME
from gideon.host.sysio import Command, CommandStream, PathLike, RealHost, TerminalEvent
from gideon.improvement import review

ROOT = Path("/fictitious-menu-tree")
ENTRIES = tuple(entry for situation in startscreen.SITUATIONS for entry in situation.entries)


def entry_number(path: str) -> int:
    return next(number for number, entry in enumerate(ENTRIES, 1) if entry.path == path)


def next_step_lines(*paths: str, installed: bool = True) -> tuple[str, ...]:
    with patch.object(report, "_installed_form", installed):
        return tuple(f"{report.next_step(path)}\n" for path in paths)


class FlushedOutput(io.StringIO):
    """Record the text visible to the operator after a flush."""

    visible = ""

    def flush(self) -> None:
        self.visible = self.getvalue()
        super().flush()


class ScriptedHost(FakeHost):
    """Record launches and yield each event after the preceding one can be flushed."""

    def __init__(
        self, lines: tuple[str | KeyboardInterrupt, ...], code: int, error: OSError | None,
        *, ancestor: str, attached_lines: tuple[str, ...], terminal_events: tuple[TerminalEvent | KeyboardInterrupt, ...] = (),
    ) -> None:
        super().__init__(files={
            "/proc/101/stat": "101 (fictitious-shell) S 100 0 0\n",
            "/proc/100/stat": f"100 ({ancestor}) S 1 0 0\n",
            "/proc/1/stat": "1 (fictitious-init) S 0 0 0\n",
        })
        self.lines = lines
        self.terminal_events = terminal_events
        self.attached_lines = attached_lines
        self.code = code
        self.error = error
        self.output = FlushedOutput()
        self.terminal_output = io.StringIO()
        self.visible_lines: list[str] = []
        self.launches: list[tuple[tuple[str, ...], Path, dict[str, str] | None]] = []
        self.terminal_windows: list[tuple[int, int]] = []
        self.attached_launches: list[tuple[tuple[str, ...], Path, dict[str, str] | None]] = []
        self.closed_streams: list[int | None] = []

    def run_attached(self, argv: Command, *, cwd: PathLike, env: Mapping[str, str] | None = None) -> int:
        self.attached_launches.append((tuple(argv), Path(cwd), dict(env) if env is not None else None))
        if self.error is not None:
            raise self.error
        self.terminal_output.writelines(self.attached_lines)
        return self.code

    def stream_merged(
        self, argv: Command, *, cwd: PathLike, env: Mapping[str, str] | None = None,
    ) -> contextlib.AbstractContextManager[CommandStream[str]]:
        return self._stream(argv, self.lines, cwd=cwd, env=env)

    def stream_terminal(
        self, argv: Command, *, cwd: PathLike, window: Callable[[], tuple[int, int]],
        env: Mapping[str, str] | None = None,
    ) -> contextlib.AbstractContextManager[CommandStream[TerminalEvent]]:
        self.terminal_windows.append(window())
        return self._stream(argv, self.terminal_events, cwd=cwd, env=env)

    @contextlib.contextmanager
    def _stream[Event](
        self, argv: Command, script: tuple[Event | KeyboardInterrupt, ...], *,
        cwd: PathLike, env: Mapping[str, str] | None,
    ) -> Iterator[CommandStream[Event]]:
        self.launches.append((tuple(argv), Path(cwd), dict(env) if env is not None else None))
        if self.error is not None:
            raise self.error

        first_run = len(self.launches) == 1
        events = iter(script if first_run else ())
        visible_end = len(self.output.visible)

        def read_event() -> Event:
            nonlocal visible_end
            if len(self.output.visible) > visible_end:
                self.visible_lines.append(self.output.visible[visible_end:])
                visible_end = len(self.output.visible)
            event = next(events)
            if isinstance(event, KeyboardInterrupt):
                raise event
            return event

        stream = CommandStream(iter(read_event, None), lambda: (self.code if first_run else 0, ""))
        try:
            yield stream
        finally:
            self.closed_streams.append(stream.returncode)


class CommandBounds(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = build_parser()

    def bound_words(self, sentence: str) -> tuple[tuple[str, ...], ...]:
        return tuple(run[:menu.command_bound(run, self.parser)] for run in report.command_runs(sentence))

    def test_models_candidate_is_read_from_the_running_trees_lock(self) -> None:
        known = test_models_lock.CANDIDATE.replace("alternate-embed", "alternate")
        lock_path = ROOT / "models.lock"
        with (
            patch.object(menu.tree, "tree_root", return_value=ROOT),
            patch.object(models.RealHost, "read_text", return_value=test_models_lock.VALID + known) as read,
        ):
            self.assertEqual(self.bound_words("Run gideon models pull."), (("models", "pull"),))
            self.assertEqual(self.bound_words("Run gideon models pull <candidate>."), (("models", "pull", "<candidate>"),))
            read.assert_not_called()
            self.assertEqual(
                self.bound_words("Run gideon models pull to restore the pinned snapshot, then retry."),
                (("models", "pull"),),
            )
            self.assertEqual(
                self.bound_words("Run gideon models pull alternate to restore the pinned snapshot."),
                (("models", "pull", "alternate"),),
            )
            read.return_value = test_models_lock.VALID
            self.assertEqual(
                self.bound_words("Run gideon models pull alternate to restore the pinned snapshot."),
                (("models", "pull"),),
            )
            for response in ("[unfinished", FileNotFoundError("fixture lock is missing")):
                with self.subTest(response=response):
                    read.side_effect = [response]
                    self.assertEqual(
                        self.bound_words("Run gideon models pull alternate to restore the pinned snapshot."),
                        (("models", "pull", "alternate"),),
                    )
            self.assertEqual(read.call_count, 5)
            for call in read.call_args_list:
                self.assertEqual(call.args, (lock_path,))

    def test_index_report_does_not_take_the_sentence_as_a_generation(self) -> None:
        for prose in ("to list them", "and read the result", "lists the current generations"):
            with self.subTest(prose=prose):
                self.assertEqual(self.bound_words(f"Run gideon index report {prose}."), (("index", "report"),))
        name = test_index_record.NAME
        self.assertEqual(self.bound_words(f"Run gideon index report {name} again."), (("index", "report", name),))
        overlong = name + "x" * 255
        self.assertEqual(self.bound_words(f"Run gideon index report {overlong}."), (("index", "report"),))

    def test_index_record_fix_keeps_the_named_and_bare_reports_whole(self) -> None:
        name = test_index_record.NAME
        problem = record.demote_generation(
            test_index_record.FakeHost(), RENDERED, name,
            lexical_short=False, dense_short=False, command_path="index report",
        )
        self.assertIsInstance(problem, report.Problem)
        assert isinstance(problem, report.Problem)
        self.assertEqual(self.bound_words(problem.fix), (("index", "report", name), ("index", "report")))

    def test_upgrade_keeps_tags_and_placeholders_and_leaves_prose(self) -> None:
        for tag in ("v9999.0.0-fixture", "<tag>"):
            with self.subTest(tag=tag):
                self.assertEqual(self.bound_words(f"Run gideon upgrade {tag} again."), (("upgrade", tag),))
        for invalid in ("again", "9999.0.0-fixture"):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.bound_words(f"Run gideon upgrade {invalid}."), (("upgrade",),))

    def test_logs_keep_two_known_sources_but_leave_the_prose(self) -> None:
        first, second = logs.source_names()[0][:2]
        self.assertEqual(
            self.bound_words(f"Run gideon logs {first} {second} to read more."),
            (("logs", first, second),),
        )

    def test_required_positional_keeps_a_bare_word(self) -> None:
        self.assertEqual(
            self.bound_words("Run gideon corpus install fixturelabel to stage it."),
            (("corpus", "install", "fixturelabel"),),
        )
        self.assertEqual(menu.command_bound(("fixture-command",), self.parser), 0)
        self.assertEqual(menu.command_bound((), self.parser), 0)

    def test_display_bound_keeps_registered_paths_when_arguments_do_not_parse(self) -> None:
        for words, bound, displayed in (
            (("corpus", "install"), 0, 2),
            (("index",), 0, 1),
            (("fixture-command", "apply"), 0, 0),
            (("index", "report", test_index_record.NAME, "again"), 3, 3),
        ):
            with self.subTest(words=words):
                self.assertEqual(menu.command_bound(words, self.parser), bound)
                self.assertEqual(menu.display_command_bound(words, self.parser), displayed)

    def test_silent_parse_leaves_streams_alone_for_errors_help_and_version(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        parse_args = self.parser.parse_args

        def observe(argv: tuple[str, ...]) -> argparse.Namespace:
            self.assertIs(sys.stdout, stdout)
            self.assertIs(sys.stderr, stderr)
            return parse_args(argv)

        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            with patch.object(self.parser, "parse_args", side_effect=observe):
                for args in (("index", "build"), ("index", "report", "--help"), ("--help",), ("--version",)):
                    with self.subTest(args=args):
                        self.assertIsNone(self.parser.parse_silently(args))
                        self.assertIs(sys.stdout, stdout)
                        self.assertIs(sys.stderr, stderr)
                        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))
            self.parser.print_help()
            self.assertIn("usage:", stdout.getvalue())


class Menu(unittest.TestCase):
    def session(
        self, keys: str | io.StringIO, *, installed: bool = True, uid: int = 0,
        no_bytecode: bool = False, lines: tuple[str | KeyboardInterrupt, ...] = (), code: int = 0,
        error: OSError | None = None, ancestor: str = "fictitious-terminal", attached_lines: tuple[str, ...] = (),
    ) -> tuple[str, ScriptedHost, dict[str, str]]:
        host = ScriptedHost(lines, code, error, ancestor=ancestor, attached_lines=attached_lines)
        stdin = io.StringIO(keys) if isinstance(keys, str) else keys
        environment = {"FIXTURE_MARKER": "fictitious menu child"}
        if installed:
            environment[report.GIDEON_INSTALLED_COMMAND] = "/fictitious/bin/gideon"
        interpreter = SimpleNamespace(executable=sys.executable, flags=SimpleNamespace(dont_write_bytecode=no_bytecode))
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(report, "_installed_form", installed),
            patch.object(menu, "sys", interpreter),
            patch.object(agentsession.os, "getppid", return_value=101),
            patch.object(stdin, "isatty", return_value=True),
        ):
            status = menu.run_menu(build_parser(), stdin=stdin, stdout=host.output, host=host, tree_root=ROOT, uid=uid)
        self.assertEqual(status, 0)
        self.assertEqual(host.terminal_windows, [])
        return host.output.getvalue(), host, environment

    def test_menu_numbers_the_screen_in_order_and_keeps_its_guidance(self) -> None:
        transcript, host, _ = self.session("q\n")
        screen, prompt, _ = transcript.partition("\nChoose a command by number")
        self.assertTrue(prompt)
        numbers = [int(number) for number in re.findall(r"(?m)^  (\d+)\. ", screen)]
        self.assertEqual(numbers, list(range(1, len(ENTRIES) + 1)))
        self.assertEqual(re.sub(r"(?m)^  \d+\. ", "  ", screen), startscreen.start_screen(ROOT))
        self.assertEqual(host.launches, [])

    def test_each_entry_reaches_its_command_with_the_answer_in_place(self) -> None:
        services, units = logs.source_names()
        log_names = (*services, *units)
        answers = {
            ("logs", "<service>"): (f"{len(log_names)}\n", (log_names[-1],)),
            (review.COMMAND_PATH, "--reviewer <role-id>"): ("CSA-17\n", ("--reviewer", "CSA-17")),
            ("eval candidates", "--out <dir>"): ("/fictitious/packet folder\n", ("--out", "/fictitious/packet folder")),
            ("restore", "--from staging|target"): ("2\n", ("--from", "target")),
            ("upgrade", "<tag>"): ("v9.9.9-fixture\n", ("v9.9.9-fixture",)),
        }
        for number, entry in enumerate(ENTRIES, 1):
            with self.subTest(path=entry.path, hint=entry.hint):
                answer, value_args = answers.get((entry.path, entry.hint), ("", ()))
                argv = (*entry.path.split(), *entry.fixed_args, *value_args)
                confirmation = "" if entry.guard is None else entry.guard.word
                transcript, host, env = self.session(f"{number}\n{answer}{confirmation}\nq\n")
                expected = [((sys.executable, "-u", "-m", "gideon", *argv), ROOT, env)]
                if entry.path == review.COMMAND_PATH:
                    self.assertEqual(host.attached_launches, expected)
                    self.assertEqual(host.launches, [])
                else:
                    self.assertEqual(host.launches, expected)
                    self.assertEqual(host.attached_launches, [])
                self.assertIn(f"$ gideon {shlex.join(argv)}\n", transcript)
                if entry.path == "upgrade":
                    self.assertIn("\nexit code 0\nRun gideon to start the menu again.\n", transcript)
                else:
                    self.assertIn("\nexit code 0\nWhere to start:", transcript)
                if entry.path == "logs":
                    self.assertIn("\n".join(f"  {i}. {name}" for i, name in enumerate(log_names, 1)), transcript)
                if entry.path == "restore":
                    self.assertIn("  1. staging\n  2. target\n", transcript)

    def test_confirm_line_and_child_use_the_run_form_and_interpreter_flags(self) -> None:
        for installed, uid, no_bytecode, prefix, sudo in (
            (True, 0, False, "gideon", ()),
            (True, 1000, False, "gideon", ()),
            (False, 0, False, "sudo python3 -m gideon", ()),
            (False, 1000, True, "sudo python3 -m gideon", ("sudo",)),
        ):
            with self.subTest(installed=installed, uid=uid):
                transcript, host, env = self.session(
                    f"{entry_number('status')}\n\nq\n", installed=installed, uid=uid, no_bytecode=no_bytecode,
                    lines=("fixture first line\n", "fixture last line"), code=23,
                )
                flags = ("-u", "-B") if no_bytecode else ("-u",)
                self.assertEqual(host.launches, [((*sudo, sys.executable, *flags, "-m", "gideon", "status"), ROOT, env)])
                self.assertIn(f"$ {prefix} status\nEnter to run · o for options · b to go back: ", transcript)
                self.assertEqual(host.visible_lines, ["fixture first line\n", "fixture last line\n"])
                self.assertIn("fixture first line\nfixture last line\n\nexit code 23\nWhere to start:", transcript)

    def test_usage_error_returns_to_the_value_and_only_the_corrected_argv_runs(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            build_parser().parse_args(["eval", "candidates", "--out", "--fixture-invalid"])
        transcript, host, env = self.session(
            f"{entry_number('eval candidates')}\n--fixture-invalid\n/fictitious/packet\n\nq\n",
        )
        self.assertIn(err.getvalue(), transcript)
        self.assertEqual(transcript.count("Enter dir"), 2)
        self.assertEqual(transcript.count("$ "), 1)
        argv = (sys.executable, "-u", "-m", "gideon", "eval", "candidates", "--out", "/fictitious/packet")
        self.assertEqual(host.launches, [(argv, ROOT, env)])

    def test_help_prints_the_parser_help_and_returns_to_the_menu(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            help_text = build_parser().format_help()
        transcript, host, _ = self.session("?\nq\n")
        self.assertIn(f"{help_text}Where to start:", transcript)
        self.assertEqual(transcript.count("Choose a command by number (? for help, q to quit): "), 2)
        self.assertEqual(host.launches, [])

    def test_options_print_command_help_and_append_quoted_arguments_for_confirmation(self) -> None:
        help_output = io.StringIO()
        with (
            patch.dict(os.environ, {}, clear=True),
            contextlib.redirect_stdout(help_output),
            self.assertRaises(SystemExit) as help_exit,
        ):
            build_parser().parse_args(["logs", "--help"])
        self.assertEqual(help_exit.exception.code, 0)
        service = logs.source_names()[0][0]
        pattern = "fixture two words $HOME ; literal"
        keys = f"{entry_number('logs')}\n1\no\n--grep '{pattern}'\no\n--follow\n\nq\n"
        transcript, host, env = self.session(keys)
        self.assertIn(help_output.getvalue(), transcript)
        confirm = "Enter to run · o for options · b to go back: "
        self.assertIn(f"$ gideon logs {service}\n{confirm}", transcript)
        self.assertIn(f"$ gideon logs {service} --grep '{pattern}'\n{confirm}", transcript)
        self.assertIn(f"$ gideon logs {service} --grep '{pattern}' --follow\n{confirm}", transcript)
        argv = (sys.executable, "-u", "-m", "gideon", "logs", service, "--grep", pattern, "--follow")
        self.assertEqual(host.launches, [(argv, ROOT, env)])

    def test_quotes_and_usage_errors_reask_options_without_appending_them(self) -> None:
        err = io.StringIO()
        service = logs.source_names()[0][0]
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            build_parser().parse_args(["logs", service, "--fixture-invalid"])
        transcript, host, env = self.session(
            f"{entry_number('logs')}\n1\no\n--grep 'unfinished\n--fixture-invalid\n--follow\n\nq\n",
        )
        self.assertIn("No closing quotation", transcript)
        self.assertIn(err.getvalue(), transcript)
        self.assertEqual(transcript.count("Enter options"), 3)
        self.assertEqual(transcript.count("$ "), 2)
        argv = (sys.executable, "-u", "-m", "gideon", "logs", service, "--follow")
        self.assertEqual(host.launches, [(argv, ROOT, env)])

    def test_back_from_options_returns_to_confirmation(self) -> None:
        transcript, host, _ = self.session(f"{entry_number('status')}\no\nb\nb\nq\n")
        self.assertEqual(transcript.count("$ gideon status\n"), 2)
        self.assertEqual(transcript.count("Where to start:"), 2)
        self.assertEqual(host.launches, [])

    def test_an_option_shaped_positional_value_stays_a_value(self) -> None:
        transcript, host, env = self.session(f"{entry_number('upgrade')}\n--rollback\nupgrade\nq\n")
        argv = (sys.executable, "-u", "-m", "gideon", "upgrade", "--", "--rollback")
        self.assertEqual(host.launches, [(argv, ROOT, env)])
        self.assertIn("$ gideon upgrade -- --rollback\nType upgrade to run", transcript)

    def test_each_guard_displays_its_reference_and_requires_its_exact_word(self) -> None:
        values = {"restore": ("1\n", ("--from", "staging")), "upgrade": ("v9.9.9-fixture\n", ("v9.9.9-fixture",))}
        guards = [(number, entry, entry.guard) for number, entry in enumerate(ENTRIES, 1) if entry.guard is not None]
        self.assertEqual([guard.word for _, _, guard in guards], ["restore", "upgrade", "rollback"])
        for number, entry, guard in guards:
            value, value_args = values.get(guard.word, ("", ()))
            argv = (*entry.path.split(), *entry.fixed_args, *value_args)
            for answer in (guard.word, "", "fictitious-word", guard.word.upper(), "q"):
                with self.subTest(guard=guard.word, answer=answer):
                    transcript, host, env = self.session(f"{number}\n{value}{answer}\nq\n")
                    self.assertIn(
                        f"{guard.sentence}\n{guard.runbook}\n$ gideon {shlex.join(argv)}\nType {guard.word} to run",
                        transcript,
                    )
                    if answer == guard.word:
                        self.assertEqual(host.launches, [((sys.executable, "-u", "-m", "gideon", *argv), ROOT, env)])
                        self.assertNotIn("Nothing ran.", transcript)
                    else:
                        self.assertEqual(host.launches, [])
                        self.assertIn("Nothing ran.\nWhere to start:", transcript)
                        self.assertNotIn("Fix:", transcript)

    def test_rollback_option_changes_the_guard_even_when_abbreviated(self) -> None:
        for option in ("--rollback", "--roll"):
            for answer in ("upgrade", "rollback"):
                with self.subTest(option=option, answer=answer):
                    transcript, host, env = self.session(
                        f"{entry_number('upgrade')}\nv9.9.9-fixture\no\n{option}\n{answer}\nq\n",
                    )
                    self.assertIn("$ gideon upgrade v9.9.9-fixture\nType upgrade to run", transcript)
                    self.assertIn(f"$ gideon upgrade v9.9.9-fixture {option}\nType rollback to run", transcript)
                    if answer == "rollback":
                        argv = (sys.executable, "-u", "-m", "gideon", "upgrade", "v9.9.9-fixture", option)
                        self.assertEqual(host.launches, [(argv, ROOT, env)])
                    else:
                        self.assertEqual(host.launches, [])
                        self.assertIn("Nothing ran.\nWhere to start:", transcript)

    def test_back_from_a_guard_returns_to_the_menu_without_launching(self) -> None:
        transcript, host, _ = self.session(f"{entry_number('restore')}\n1\nb\nq\n")
        self.assertEqual(host.launches, [])
        self.assertEqual(transcript.count("Where to start:"), 2)
        self.assertNotIn("Nothing ran.", transcript)

    def test_invalid_input_reasks_and_back_from_a_value_or_confirmation_never_launches(self) -> None:
        transcript, host, _ = self.session(
            f"0\n{entry_number('logs')}\n0\nb\n{entry_number('eval candidates')}\n\nb\n"
            f"{entry_number('status')}\nlater\nb\nq\n",
        )
        self.assertIn("Enter a number from the list, ? for help, or q to quit.", transcript)
        self.assertIn("Enter a number from the list, b to go back, or q to quit.", transcript)
        self.assertIn("Enter dir, b to go back, or q to quit.", transcript)
        self.assertIn("Press Enter to run, o for options, b to go back, or q to quit.", transcript)
        self.assertEqual(transcript.count("Where to start:"), 4)
        self.assertEqual(host.launches, [])

    def test_quit_eof_and_interrupt_at_each_prompt_end_the_session(self) -> None:
        for keys in ("", f"{entry_number('logs')}\n", f"{entry_number('status')}\n", f"{entry_number('status')}\no\n"):
            for ending in ("q", "eof", "interrupt"):
                stdin = io.StringIO(f"{keys}q\n" if ending == "q" else keys)
                with self.subTest(keys=keys, ending=ending), contextlib.ExitStack() as contexts:
                    if ending == "interrupt":
                        contexts.enter_context(patch.object(
                            stdin, "readline", side_effect=[*keys.splitlines(keepends=True), KeyboardInterrupt],
                        ))
                    _transcript, host, _ = self.session(stdin)
                    self.assertEqual(host.launches, [])

    def test_launch_failure_shows_its_exit_code_and_returns_to_the_menu(self) -> None:
        for code, error, expected in ((127, None, 127), (0, PermissionError(), 126)):
            with self.subTest(expected=expected):
                transcript, host, _ = self.session(f"{entry_number('status')}\n\nq\n", code=code, error=error)
                self.assertEqual("could not be started" in transcript, error is not None)
                self.assertNotIn("Fix:", transcript)
                self.assertIn(f"\nexit code {expected}\nWhere to start:", transcript)
                self.assertEqual(len(host.launches), 1)

    def test_review_inherits_the_terminal_and_returns_without_offering_a_next_step(self) -> None:
        child_line, = next_step_lines("status", installed=False)
        transcript, host, env = self.session(
            f"{entry_number(review.COMMAND_PATH)}\nCSA-17\n\nq\n",
            installed=False, uid=1000, no_bytecode=True, code=23, attached_lines=(child_line,),
        )
        argv = ("sudo", sys.executable, "-u", "-B", "-m", "gideon", *review.COMMAND_PATH.split(), "--reviewer", "CSA-17")
        self.assertEqual(host.attached_launches, [(argv, ROOT, env)])
        self.assertEqual(host.launches, [])
        self.assertEqual(host.terminal_output.getvalue(), child_line)
        self.assertNotIn(child_line, transcript)
        self.assertNotIn("Choose a next step", transcript)
        self.assertIn("\nexit code 23\nWhere to start:", transcript)

    def test_review_chosen_as_a_next_step_is_also_attached(self) -> None:
        path = f"{review.COMMAND_PATH} --reviewer <role-id>"
        transcript, host, env = self.session(
            f"{entry_number('proposals')}\n\n1\nTRAD-attorney-2\n\nq\n", lines=next_step_lines(path),
        )
        prefix = (sys.executable, "-u", "-m", "gideon")
        argv = (*prefix, *review.COMMAND_PATH.split(), "--reviewer", "TRAD-attorney-2")
        self.assertEqual(host.launches, [((*prefix, "proposals"), ROOT, env)])
        self.assertEqual(host.attached_launches, [(argv, ROOT, env)])
        self.assertIn(f"  1. gideon {path}\n", transcript)
        self.assertEqual(transcript.count("Choose a next step"), 1)
        self.assertIn("\nexit code 0\nWhere to start:", transcript)

    def test_review_refuses_inside_an_agent_session_with_its_own_terminal(self) -> None:
        for harness in sorted(agentsession.HARNESS_NAMES):
            with self.subTest(harness=harness), patch.object(FlushedOutput, "isatty", return_value=True):
                transcript, host, _ = self.session(
                    f"{entry_number(review.COMMAND_PATH)}\nCSA-17\n\nq\n", ancestor=harness,
                )
                self.assertEqual(host.launches, [])
                self.assertEqual(host.attached_launches, [])
                self.assertIn(("read_text", "/proc/100/stat"), host.calls)
                self.assertIn("This command runs at a terminal outside any agent session.\nWhere to start:", transcript)
                self.assertNotIn("exit code", transcript)

    def test_attached_launch_failure_reports_126_and_returns_to_the_menu(self) -> None:
        transcript, host, _ = self.session(
            f"{entry_number(review.COMMAND_PATH)}\nCSA-17\n\nq\n", error=PermissionError("fictitious launch failure"),
        )
        self.assertEqual(host.launches, [])
        self.assertEqual(len(host.attached_launches), 1)
        self.assertNotIn("fictitious launch failure", transcript)
        self.assertNotIn("Choose a next step", transcript)
        self.assertIn("The command could not be started.\n\nexit code 126\nWhere to start:", transcript)

    def test_status_offers_every_fix_in_order_and_can_open_a_numbered_step(self) -> None:
        first = "Run gideon alerts test, then retry."
        second = "Run gideon backup run, then gideon status."
        text = "Read the fictitious runbook."
        transcript, host, env = self.session(
            f"{entry_number('status')}\n\n2\n\nq\n", code=2,
            lines=(
                f"Fixture alert. Fix: {first}\n",
                *next_step_lines("proposals"),
                f"Another alert. Fix: {second}\n",
                "An unrelated line.\n",
                f"Fix: {text}\n",
            ),
        )
        self.assertIn(
            f"\nexit code 2\n  1. gideon alerts test — {first}\n"
            f"  2. gideon backup run — {second}\n  3. gideon status — {second}\n{text}\n",
            transcript,
        )
        self.assertIn("$ gideon backup run\nEnter to run", transcript)
        self.assertNotIn("  4. ", transcript.partition("\nexit code 2\n")[2].split("Choose a next step")[0])
        self.assertEqual(host.launches, [
            ((sys.executable, "-u", "-m", "gideon", "status"), ROOT, env),
            ((sys.executable, "-u", "-m", "gideon", "backup", "run"), ROOT, env),
        ])

    def test_success_offers_every_next_step_in_order_as_a_command(self) -> None:
        first, second = next_step_lines("backup run", "status", installed=False)
        transcript, host, _ = self.session(
            f"{entry_number('proposals')}\n\nq\n", installed=False,
            lines=(first, "Fix: Run gideon alerts test.\n", second, "Unrelated final output.\n"),
        )
        self.assertIn(
            "\nexit code 0\n  1. sudo python3 -m gideon backup run\n  2. sudo python3 -m gideon status\n"
            "Choose a next step by number",
            transcript,
        )
        self.assertEqual(len(host.launches), 1)

    def test_success_without_next_steps_offers_the_last_fix(self) -> None:
        final = "Run python3 -m gideon status, then retry."
        transcript, host, _ = self.session(
            f"{entry_number('proposals')}\n\nq\n", installed=False,
            lines=("Fix: Run gideon alerts test.\n", f"Fixture ending. Fix: {final}\n"),
        )
        self.assertIn(f"\nexit code 0\n  1. sudo python3 -m gideon status — {final}\nChoose a next step", transcript)
        self.assertEqual(len(host.launches), 1)

    def test_failure_offers_the_last_fix_even_with_next_steps(self) -> None:
        first, second = next_step_lines("backup run", "apply")
        final = "Run gideon status, then retry."
        transcript, host, _ = self.session(
            f"{entry_number('proposals')}\n\nq\n", code=23,
            lines=("Fix: Run gideon alerts test.\n", first, f"Fixture refusal. Fix: {final}\n", second),
        )
        self.assertIn(f"\nexit code 23\n  1. gideon status — {final}\nChoose a next step", transcript)
        self.assertEqual(len(host.launches), 1)

    def test_a_next_step_label_inside_child_output_is_not_offered(self) -> None:
        step_line, = next_step_lines("status")
        line = f"Fixture progress. {step_line}"
        transcript, host, _ = self.session(f"{entry_number('proposals')}\n\nq\n", lines=(line,))
        self.assertIn(f"{line}\nexit code 0\nWhere to start:", transcript)
        self.assertEqual(len(host.launches), 1)

    def test_a_next_step_the_parser_cannot_bind_is_printed_as_text(self) -> None:
        for path in (
            "backup run --fictitious-option", "backup run fictitious-extra",
            "backup run, then retry", "restore",
            f"logs --stack ci {next(unit for unit in logs.source_names()[1] if unit not in logs.source_names('ci')[0])}",
        ):
            with self.subTest(path=path):
                transcript, host, _ = self.session(
                    f"{entry_number('proposals')}\n\nq\n", lines=next_step_lines(path),
                )
                self.assertIn(f"\nexit code 0\ngideon {path}\nPress Enter for the menu or q to quit:", transcript)
                self.assertNotRegex(transcript.partition("\nexit code 0\n")[2], r"(?m)^  \d+\.")
                self.assertEqual(len(host.launches), 1)

    def test_restore_offers_each_printed_next_step_and_opens_the_selected_command(self) -> None:
        row = test_index_level.generation("live")
        stores = test_index_level.FakeHost([row])
        stores.counts[QDRANT_SERVICE_NAME][row.gen_id] = None
        leveled = level.level_all(stores, RENDERED, recovered=(), command_path="restore")
        assert isinstance(leveled, level.LevelReport), leveled

        manifest = test_restore.manifest()
        selected = backupset.SetRef(manifest.label, backupset.set_dir(manifest.label), manifest.finished, True, manifest)
        build = f"index build {row.collection} --lockfile {row.corpus_lockfile}"
        paths = ("host provision", "apply", build, f"index promote {row.gen_id}", "backup run --full")
        for installed, prefix in COMMAND_PREFIXES.items():
            with self.subTest(installed=installed):
                with patch.object(report, "_installed_form", installed):
                    stage, lines = restore._next_stage(
                        test_restore.make_host(manifest_value=manifest), selected,
                        build_box=False, has_gideon_ids=False, closing_lines=(),
                        level_commands=level.next_commands(leveled),
                    )
                transcript, host, _ = self.session(
                    f"{entry_number('restore')}\n1\nrestore\n3\nq\n", installed=installed,
                    lines=tuple(f"{line}\n" for line in (report.stage_line(stage), *lines)),
                )
                choices = "".join(f"  {number}. {prefix} {path}\n" for number, path in enumerate(paths, 1))
                self.assertIn(f"\nexit code 0\n{choices}Choose a next step by number", transcript)
                self.assertIn(f"$ {prefix} {build}\nEnter to run", transcript)
                self.assertEqual(len(host.launches), 1)
                self.assertEqual(host.launches[0][0][-3:], ("restore", "--from", "staging"))

    def test_restore_next_step_keeps_its_selector_and_requires_the_guard_word(self) -> None:
        sentence = "Run gideon restore --from staging --set <label>, then retry."
        for confirmation in ("restore", ""):
            with self.subTest(confirmation=confirmation):
                transcript, host, env = self.session(
                    f"{entry_number('status')}\n\n1\nfictitious-set\n{confirmation}\nq\n",
                    lines=(f"Fixture alert. Fix: {sentence}\n",),
                )
                self.assertIn(f"  1. gideon restore --from staging --set <label> — {sentence}\n", transcript)
                confirm = "$ gideon restore --from staging --set fictitious-set\nType restore to run"
                self.assertIn(confirm, transcript)
                self.assertLess(transcript.index("Enter <label>"), transcript.index(confirm))
                if confirmation:
                    argv = (sys.executable, "-u", "-m", "gideon", "restore", "--from", "staging", "--set", "fictitious-set")
                    self.assertEqual(host.launches[1:], [(argv, ROOT, env)])
                else:
                    self.assertEqual(len(host.launches), 1)
                    self.assertIn("Nothing ran.\nWhere to start:", transcript)

    def test_next_step_prompts_once_for_the_whole_angle_bracket_span(self) -> None:
        path = "eval pair --run fixture-tested --against <run id>"
        transcript, host, env = self.session(
            f"{entry_number('proposals')}\n\n1\nfixture comparand\n\nq\n",
            lines=next_step_lines(path),
        )
        self.assertIn(f"  1. gideon {path}\n", transcript)
        self.assertEqual(transcript.count("Enter <run id>"), 1)
        self.assertIn("$ gideon eval pair --run fixture-tested --against 'fixture comparand'\n", transcript)
        argv = (sys.executable, "-u", "-m", "gideon", "eval", "pair", "--run", "fixture-tested", "--against", "fixture comparand")
        self.assertEqual(host.launches[1:], [(argv, ROOT, env)])

    def test_completed_step_is_parsed_again_before_confirmation(self) -> None:
        transcript, host, env = self.session(
            f"{entry_number('proposals')}\n\n1\n--fixture-invalid\nfixture-comparand\n\nq\n",
            lines=("Fix: Run gideon eval pair --run fixture-tested --against <run id>.\n",),
        )
        self.assertIn("argument --against: expected one argument", transcript)
        self.assertEqual(transcript.count("Enter <run id>"), 2)
        self.assertEqual(transcript.count("$ gideon eval pair"), 1)
        argv = (sys.executable, "-u", "-m", "gideon", "eval", "pair", "--run", "fixture-tested", "--against", "fixture-comparand")
        self.assertEqual(host.launches[1:], [(argv, ROOT, env)])

    def test_a_quoted_value_in_a_step_reaches_the_child_whole(self) -> None:
        at = "2026-09-02 10:30:00+00"
        sentence = f"Run gideon {shlex.join(['restore', '--from', 'staging', '--at', at])}, then retry."
        transcript, host, env = self.session(
            f"{entry_number('status')}\n\n1\nrestore\nq\n", lines=(f"Fix: {sentence}\n",),
        )
        self.assertIn(f"  1. gideon restore --from staging --at '{at}' — {sentence}\n", transcript)
        argv = (sys.executable, "-u", "-m", "gideon", "restore", "--from", "staging", "--at", at)
        self.assertEqual(host.launches[1:], [(argv, ROOT, env)])

    def test_two_commands_joined_by_or_are_two_numbered_steps(self) -> None:
        sentence = "Run gideon backup run --full or gideon users reconcile --now, then retry."
        transcript, host, env = self.session(
            f"{entry_number('status')}\n\n2\n\nq\n", lines=(f"Fix: {sentence}\n",),
        )
        self.assertIn(f"  1. gideon backup run --full — {sentence}\n", transcript)
        self.assertIn(f"  2. gideon users reconcile --now — {sentence}\n", transcript)
        argv = (sys.executable, "-u", "-m", "gideon", "users", "reconcile", "--now")
        self.assertEqual(host.launches[1:], [(argv, ROOT, env)])

    def test_a_sentence_with_a_cut_selector_stays_unnumbered(self) -> None:
        sentences = (
            "Run gideon restore --from staging later --archive-end.",
            "Run gideon status using <description>.",
            "Run gideon status, then gideon restore --from staging later --set <label>.",
        )
        transcript, host, _ = self.session(
            f"{entry_number('status')}\n\n\nq\n", lines=tuple(f"Fix: {sentence}\n" for sentence in sentences),
        )
        text = "\n".join(sentences)
        self.assertIn(f"\nexit code 0\n{text}\nPress Enter for the menu or q to quit:", transcript)
        steps = transcript.partition("\nexit code 0\n")[2].partition("Where to start:")[0]
        self.assertNotRegex(steps, r"(?m)^  \d+\.")
        self.assertNotIn("usage:", steps)
        self.assertEqual(len(host.launches), 1)

    def test_logs_name_bounds_the_step_and_a_missing_name_uses_the_menu_value(self) -> None:
        services, units = logs.source_names()
        service = services[0]
        choice = len(services) + len(units)
        selected = (*services, *units)[choice - 1]
        named = f"Run gideon logs {service} for more detail."
        unnamed = "Run gideon logs for more detail."
        transcript, host, env = self.session(
            f"{entry_number('status')}\n\n2\n{choice}\n\nq\n",
            lines=(f"Fix: {named}\n", f"Fix: {unnamed}\n"),
        )
        self.assertIn(f"  1. gideon logs {service} — {named}\n", transcript)
        self.assertIn(f"  2. gideon logs <service> — {unnamed}\n", transcript)
        self.assertIn(f"  {choice}. {selected}\nChoose service by number", transcript)
        self.assertEqual(host.launches[1:], [((sys.executable, "-u", "-m", "gideon", "logs", selected), ROOT, env)])

    def test_logs_fix_offers_and_launches_a_marked_full_unit_name(self) -> None:
        plain = "gideon-fictitious-old.timer"
        escaped = r"gideon-fictitious\x2dold.service"
        for name, command in ((plain, f"gideon logs {plain}"), (escaped, f"gideon logs '{escaped}'")):
            with self.subTest(name=name):
                sentence = f"Run {command} for more detail."
                transcript, host, env = self.session(
                    f"{entry_number('status')}\n\n1\n\nq\n", lines=(f"Fix: {sentence}\n",),
                )
                self.assertIn(f"  1. {command} — {sentence}\nChoose a next step", transcript)
                self.assertIn(f"$ {command}\nEnter to run", transcript)
                argv = (sys.executable, "-u", "-m", "gideon", "logs", name)
                self.assertEqual(host.launches[1:], [(argv, ROOT, env)])

    def test_logs_fix_with_an_unmarked_full_unit_name_uses_the_picker(self) -> None:
        service = logs.source_names()[0][0]
        sentence = "Run gideon logs fictitious-other.service for more detail."
        transcript, host, env = self.session(
            f"{entry_number('status')}\n\n1\n1\n\nq\n", lines=(f"Fix: {sentence}\n",),
        )
        self.assertIn(f"  1. gideon logs <service> — {sentence}\nChoose a next step", transcript)
        self.assertIn(f"  1. {service}\n", transcript)
        self.assertIn("Choose service by number", transcript)
        argv = (sys.executable, "-u", "-m", "gideon", "logs", service)
        self.assertEqual(host.launches[1:], [(argv, ROOT, env)])

    def test_logs_fix_with_a_marked_full_unit_name_and_stack_stays_unnumbered(self) -> None:
        sentence = "Run gideon logs gideon-fictitious-old.timer --stack ci for more detail."
        transcript, host, env = self.session(
            f"{entry_number('status')}\n\nq\n", lines=(f"Fix: {sentence}\n",),
        )
        self.assertIn(f"\nexit code 0\n{sentence}\nPress Enter for the menu or q to quit:", transcript)
        steps = transcript.partition("\nexit code 0\n")[2].partition("Where to start:")[0]
        self.assertNotRegex(steps, r"(?m)^  \d+\.")
        argv = (sys.executable, "-u", "-m", "gideon", "status")
        self.assertEqual(host.launches, [(argv, ROOT, env)])
        self.assertEqual(host.attached_launches, [])

    def test_logs_offers_a_step_from_its_refusal_but_not_from_journal_rows(self) -> None:
        service = logs.source_names()[0][0]
        keys = f"{entry_number('logs')}\n1\n\nq\n"
        journal = f"2097-03-04 05:06:07+00:00 {service} fixture message. Fix: Run gideon backup run.\n"
        fix = "Run gideon status, then retry."
        refusal = report.refusal("logs", "fictitious journal refusal.", fix) + "\n"
        output = (journal, *next_step_lines("apply"))
        for lines, code in ((output, 0), ((refusal, *output), 1)):
            with self.subTest(code=code):
                transcript, host, env = self.session(keys, lines=lines, code=code)
                self.assertIn(journal, transcript)
                self.assertEqual(host.launches, [((sys.executable, "-u", "-m", "gideon", "logs", service), ROOT, env)])
                _, exit_line, after_run = transcript.partition(f"\nexit code {code}\n")
                self.assertTrue(exit_line)
                if code == 0:
                    self.assertTrue(after_run.startswith("Where to start:\n"))
                    self.assertNotIn("Choose a next step", after_run)
                else:
                    self.assertIn(refusal, transcript)
                    self.assertTrue(after_run.startswith(f"  1. gideon status — {fix}\nChoose a next step"))
                    self.assertNotIn("backup run", after_run)

    def test_upgrade_prints_text_steps_and_ends_the_session_after_success_or_failure(self) -> None:
        for number, entry in enumerate(ENTRIES, 1):
            if entry.path != "upgrade":
                continue
            guard = entry.guard
            assert guard is not None
            value = "v9.9.9-fixture\n" if entry.value is not None else ""
            for installed, bare in COMMAND_PREFIXES.items():
                next_steps = next_step_lines("apply", "backup run --full", installed=installed)
                fix = f"Run {bare} status, then read the fictitious report."
                lines = (*next_steps, f"Fix: {fix}\n")
                for code, expected in ((0, f"{bare} apply\n{bare} backup run --full"), (23, fix)):
                    with self.subTest(hint=entry.hint, installed=installed, code=code):
                        transcript, host, _ = self.session(
                            f"{number}\n{value}{guard.word}\n{entry_number('status')}\n\n",
                            installed=installed, code=code, lines=lines,
                        )
                        self.assertTrue(transcript.endswith(
                            f"\nexit code {code}\n{expected}\nRun {bare} to start the menu again.\n"
                        ))
                        self.assertEqual(len(host.launches), 1)
                        self.assertEqual(transcript.count("Where to start:"), 1)

    def test_first_child_interrupt_keeps_reading_through_the_actual_exit(self) -> None:
        transcript, host, _ = self.session(
            f"{entry_number('status')}\n\nq\n", code=23,
            lines=("Fixture before interrupt.\n", KeyboardInterrupt(), "Fixture after interrupt.\n"),
        )
        self.assertIn("Fixture before interrupt.\nFixture after interrupt.\n\nexit code 23\n", transcript)
        self.assertEqual(host.closed_streams, [23])

    def test_second_child_interrupt_exits_the_stream_context_before_exhaustion(self) -> None:
        fix = "Run gideon status, then retry."
        transcript, host, _ = self.session(
            f"{entry_number('proposals')}\n\nq\n",
            lines=(
                KeyboardInterrupt(), *next_step_lines("apply"), f"Fix: {fix}\n",
                "Fixture child still running.\n", KeyboardInterrupt(), "Fixture unread line.\n",
            ),
        )
        self.assertIn(
            f"Fixture child still running.\n\nexit code 130\n  1. gideon status — {fix}\nChoose a next step",
            transcript,
        )
        self.assertNotIn("Fixture unread line.", transcript)
        self.assertEqual(host.closed_streams, [None])

    def test_an_interrupt_while_a_child_line_prints_is_the_child_own(self) -> None:
        write = FlushedOutput.write
        interrupted: list[str] = []

        def interrupt_once(output: FlushedOutput, text: str) -> int:
            if text == "Fixture interrupted while printed.\n" and not interrupted:
                interrupted.append(text)
                raise KeyboardInterrupt
            return write(output, text)

        with patch.object(FlushedOutput, "write", interrupt_once):
            transcript, host, _ = self.session(
                f"{entry_number('status')}\n\nq\n", code=23,
                lines=("Fixture interrupted while printed.\n", "Fixture after interrupt.\n"),
            )
        self.assertEqual(interrupted, ["Fixture interrupted while printed.\n"])
        self.assertIn("Fixture after interrupt.\n\nexit code 23\nWhere to start:", transcript)
        self.assertEqual(host.closed_streams, [23])


def wait_for_keys(terminal: int, count: int) -> None:
    """Wait until *count* typed keys have reached a pseudo-terminal.

    The kernel hands a key over on a worker of its own, so one typed just before a flush can
    arrive after it. An unfinished line is countable only outside canonical mode.
    """

    mode = termios.tcgetattr(terminal)
    countable = termios.tcgetattr(terminal)
    countable[3] &= ~termios.ICANON
    termios.tcsetattr(terminal, termios.TCSANOW, countable)
    deadline = time.monotonic() + 30
    while struct.unpack("i", fcntl.ioctl(terminal, termios.FIONREAD, bytes(4)))[0] < count:
        if time.monotonic() > deadline:
            raise AssertionError(f"{count} typed keys never reached the terminal")
        time.sleep(0.001)
    termios.tcsetattr(terminal, termios.TCSANOW, mode)


class StyledMenu(unittest.TestCase):
    hostname = "fictitious-host"

    def session(
        self, keys: str = "q\n", *, windows: tuple[tuple[int, int], ...] = ((80, 24),),
        read: menu.AttentionRead | None = None, stdin: TextIO | None = None, stdout: io.StringIO | None = None,
        term: str = "xterm", colour: bool = True, hostname_readable: bool = True,
        lines: tuple[str, ...] = (), terminal_events: tuple[TerminalEvent | KeyboardInterrupt, ...] = (),
        code: int = 0, error: OSError | None = None, installed: bool = True, uid: int = 0,
    ) -> tuple[str, ScriptedHost]:
        host = ScriptedHost(lines, code, error, ancestor="fictitious-shell", attached_lines=(), terminal_events=terminal_events)
        if hostname_readable:
            host.files["/proc/sys/kernel/hostname"] = self.hostname + "\n"
        if stdout is None:
            stdout = FakeTerminal()
        environment = {"TERM": term}
        if installed:
            environment[report.GIDEON_INSTALLED_COMMAND] = "/fictitious/bin/gideon"
        if not colour:
            environment["NO_COLOR"] = "1"
        sizes = chain((style.Window(*size) for size in windows), repeat(style.Window(*windows[-1])))
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(report, "_installed_form", installed),
            patch.object(style, "terminal_window", side_effect=sizes),
        ):
            status = menu.run_menu(
                build_parser(), stdin=io.StringIO(keys) if stdin is None else stdin, stdout=stdout, host=host, tree_root=ROOT, uid=uid,
                read_attention=read,
            )
        self.assertEqual(status, 0)
        return stdout.getvalue(), host

    def test_verdicts_and_failed_read_reach_the_prompt(self) -> None:
        status = entry_number("status")
        for read, verdict in (
            (None, f"? box status: could not check · choose {status} to see why"),
            (Mock(side_effect=OSError("fictitious failure")), f"? box status: could not check · choose {status} to see why"),
            (Mock(return_value=0), "√ nothing needs attention"),
            (Mock(return_value=1), f"× 1 needs attention · choose {status} to read it"),
            (Mock(return_value=2), f"× 2 need attention · choose {status} to read them"),
        ):
            with self.subTest(verdict=verdict, supplied=read is not None):
                raw, _ = self.session(read=read)
                self.assertEqual(Screen(raw).lines[-2:], [verdict, menuscreen.PROMPT])
                assert_safe_screen(self, raw, live=True)
                if read is not None:
                    read.assert_called_once_with()
                else:
                    self.assertFalse(Screen(raw).frames)

    def test_a_read_past_the_limit_reaches_the_prompt(self) -> None:
        read = BlockedRead()
        self.addCleanup(read.finish)
        with patch.object(menu, "_STATUS_WAIT_LIMIT", 0.02):
            raw, _ = self.session(read=read)
        self.assertTrue(read.started.wait(2))
        self.assertFalse(read.release.is_set())
        screen = Screen(raw)
        self.assertIn("could not check", screen.lines[-2])
        self.assertEqual(screen.lines[-1], menuscreen.PROMPT)
        assert_safe_screen(self, raw, live=True)

    def test_interrupt_while_waiting_erases_the_spinner_and_ends_the_session(self) -> None:
        read = BlockedRead()
        self.addCleanup(read.finish)
        stdout = FakeTerminal()
        write = stdout.write

        def interrupt(text: str) -> int:
            count = write(text)
            if menu._STATUS_WAIT_LABEL in text:
                raise KeyboardInterrupt
            return count

        with patch.object(stdout, "write", side_effect=interrupt):
            raw, host = self.session(read=read, stdout=stdout)
        self.assertEqual(host.launches, [])
        self.assertNotIn(menuscreen.PROMPT, raw)
        screen = Screen(raw)
        self.assertTrue(any(menu._STATUS_WAIT_LABEL in frame for frame in screen.frames))
        self.assertEqual((screen.lines[-1], screen.partial), ("", ""))
        self.assertTrue(raw.endswith("\r\x1b[K\n"))
        assert_safe_screen(self, raw, live=True)

    def test_keys_typed_during_the_wait_are_neither_shown_nor_answered(self) -> None:
        number = entry_number("status")
        for typed in (f"{number}", f"{number}\n", f"{number}\n\n{number}"):
            with self.subTest(typed=typed):
                controller, terminal = pty.openpty()
                self.addCleanup(os.close, controller)
                before = termios.tcgetattr(terminal)
                stdout = FakeTerminal()
                write = stdout.write

                def type_early(
                    controller: int = controller, terminal: int = terminal, typed: str = typed,
                ) -> int:
                    os.write(controller, typed.encode())
                    wait_for_keys(terminal, len(typed))
                    return 0

                def answer(
                    text: str, controller: int = controller, write: Callable[[str], int] = write,
                ) -> int:
                    if text == menuscreen.PROMPT:
                        os.write(controller, b"q\n")
                    return write(text)

                with (
                    os.fdopen(terminal, encoding="utf-8") as stdin,
                    patch.object(stdout, "write", side_effect=answer),
                ):
                    raw, host = self.session(read=type_early, stdin=stdin, stdout=stdout)
                    self.assertEqual(termios.tcgetattr(terminal), before)
                    self.assertEqual(os.read(controller, 64), b"q\r\n")
                self.assertEqual(host.launches, [])
                self.assertEqual(Screen(raw).lines[-1], menuscreen.PROMPT)
                self.assertEqual(raw.count(menuscreen.PROMPT), 1)
                assert_safe_screen(self, raw, live=True)

    def test_read_runs_again_each_time_the_menu_opens(self) -> None:
        read = Mock(side_effect=[0, 2])
        raw, host = self.session(f"{entry_number('status')}\nb\nq\n", read=read)
        visible = "\n".join(Screen(raw).lines)
        self.assertEqual(read.call_count, 2)
        self.assertLess(visible.index("nothing needs attention"), visible.index("2 need attention"))
        self.assertEqual(visible.count(menuscreen.PROMPT), 2)
        self.assertEqual(host.launches, [])
        assert_safe_screen(self, raw, live=True)

    def test_resize_between_openings_switches_from_two_columns_to_purposes(self) -> None:
        raw, _ = self.session(f"{entry_number('status')}\nb\nq\n", windows=((120, 30), (120, 30), (120, 45)))
        first, second, _ = strip_sgr(raw).split(menuscreen.PROMPT)
        top_left, top_right = startscreen.SITUATIONS[0].heading, startscreen.SITUATIONS[3].heading
        self.assertTrue(any(line.startswith(top_left) and line.endswith(top_right) for line in first.splitlines()))
        self.assertIn(build_parser().command_help("status"), second)
        self.assertIn(top_right, second.splitlines())
        assert_safe_screen(self, raw)

    def test_no_color_keeps_emphasis_and_removes_foreground_codes(self) -> None:
        raw, _ = self.session(
            f"{entry_number('status')}\nb\nq\n", windows=((120, 45),), colour=False, read=lambda: 1,
        )
        self.assertIn(style.BOLD, sgr_codes(raw))
        self.assertTrue(set(sgr_codes(raw)) <= {0, style.BOLD, style.DIM})
        assert_safe_screen(self, raw, live=True)

    def test_ineligible_terminal_or_composing_fault_uses_the_plain_opening(self) -> None:
        expected, _ = self.session(stdout=io.StringIO())
        read = Mock()
        original = style.can_encode

        def without_prompt(stream: io.StringIO, text: str) -> bool:
            return "›" not in text and original(stream, text)

        raw, _ = self.session(term="dumb", read=read)
        self.assertEqual(raw, expected)
        with patch.object(style, "can_encode", side_effect=without_prompt):
            self.assertTrue(style.can_style(FakeTerminal(), {"TERM": "xterm"}))
            raw, _ = self.session(read=read)
        self.assertEqual(raw, expected)
        with patch.object(menuscreen, "compose", side_effect=RuntimeError("fictitious composing fault")):
            raw, _ = self.session(read=read)
        self.assertEqual(raw, expected)
        read.assert_not_called()
        assert_safe_screen(self, raw)

    def test_one_line_header_omits_an_unreadable_hostname(self) -> None:
        for readable in (True, False):
            with self.subTest(readable=readable):
                raw, _ = self.session(hostname_readable=readable)
                suffix = f" · {self.hostname}" if readable else ""
                self.assertEqual(strip_sgr(raw).splitlines()[1], f"GIDEON {gideon.__version__}{suffix}")
                assert_safe_screen(self, raw)

    def test_confirmation_panels_keep_the_run_form_and_guard_details(self) -> None:
        for args, prefix, guard in self.confirm_commands():
            with self.subTest(args=args):
                raw, host = self.session(prefix + "b\nq\n", windows=((80, 24),))
                panel = re.search(r"┌[^┐]*┐\n(?:│[^\n]*\n)+└[^┘]*┘\n› ", strip_sgr(raw))
                self.assertIsNotNone(panel)
                assert panel is not None
                self.assertIn(f"$ gideon {shlex.join(args)}", panel[0].splitlines()[0])
                self.assertEqual(host.launches, [])
                if guard is None:
                    self.assertIn("Enter run · o options · b back · q quit", panel[0])
                    self.assertIn(style.CYAN, sgr_codes(raw))
                else:
                    body = " ".join(line.strip(" │") for line in panel[0].splitlines()[1:-2])
                    self.assertIn(guard.sentence, body)
                    self.assertIn(guard.runbook, panel[0])
                    self.assertIn(f"type {guard.word} to run · o options · b back", panel[0])
                    self.assertNotIn("q quit", panel[0])
                    self.assertIn(style.YELLOW, sgr_codes(raw))
                assert_safe_screen(self, raw, plain="" if guard is None else guard.runbook)

    def confirm_commands(self) -> Iterator[tuple[list[str], str, startscreen.Guard | None]]:
        for number, entry in enumerate(ENTRIES, 1):
            if entry.path not in {"status", "restore", "upgrade"}:
                continue
            args = [*entry.path.split(), *entry.fixed_args]
            prefix = f"{number}\n"
            if entry.path == "restore":
                assert entry.value is not None and isinstance(entry.value.choices, tuple)
                args.extend(("--from", entry.value.choices[0]))
                prefix += "1\n"
            if entry.path == "upgrade" and not entry.fixed_args:
                args.append("v9999.0.0-fixture")
                prefix += args[-1] + "\n"
            yield args, prefix, entry.guard

    def test_confirmation_keys_have_the_same_effect_in_both_forms(self) -> None:
        for args, prefix, guard in self.confirm_commands():
            word = "" if guard is None else guard.word
            for keys, launches, message in (
                (f"{word}\n", 1, ""),
                ("b\n", 0, ""),
                (f"o\nb\n{word}\n", 1, "Enter options"),
                ("q\n", 0, "" if guard is None else "Nothing ran."),
                (f"fictitious-retry\n{word}\n" if guard is None else "fictitious-retry\n",
                 1 if guard is None else 0,
                 "Press Enter to run, o for options, b to go back, or q to quit." if guard is None else "Nothing ran."),
            ):
                with self.subTest(args=args, keys=keys):
                    answers = prefix + keys + "q\n"
                    plain, plain_host = self.session(answers, stdout=io.StringIO())
                    styled, styled_host = self.session(answers)
                    self.assertEqual(styled_host.launches, plain_host.launches)
                    self.assertEqual(len(styled_host.launches), launches)
                    self.assertEqual(styled_host.terminal_windows, [style.Window(80, 24)] * launches)
                    self.assertEqual(plain_host.terminal_windows, [])
                    if launches:
                        self.assertEqual(styled_host.launches[0][0][-len(args):], tuple(args))
                    if message:
                        self.assertIn(message, plain)
                        self.assertIn(message, styled)
                    assert_safe_screen(self, styled, plain=plain)

    def test_styled_apply_offers_the_same_steps_with_a_refusal_panel_and_live_erases(self) -> None:
        stage = apply.STAGES[0]
        detail = "The fictitious apply precondition failed."
        fix = "Run gideon status to inspect the fictitious setup, then read the fictitious runbook before retrying."
        window = style.Window(64, 24)
        keys = f"{entry_number('apply')}\n\nq\n"

        def print_apply(code: int, _args: argparse.Namespace) -> int:
            report.start_stage(stage)
            if code:
                report.print_stage(report.StageResult(stage, False, detail, fix))
            else:
                report.print_stage(report.StageResult(stage, True, "The fictitious apply passed.", ""))
                print(report.next_step("status"))
            return code

        for code, expected in ((1, f"  1. gideon status — {fix}\n"), (0, "  1. gideon status\n")):
            with (
                self.subTest(code=code),
                patch.dict(os.environ, {"TERM": "xterm", report.GIDEON_INSTALLED_COMMAND: "/fictitious/bin/gideon"}, clear=True),
                patch.object(report, "_installed_form", True),
                patch.object(apply, "run_apply", side_effect=partial(print_apply, code)),
                patch.object(unitstate, "clear_failed", return_value=0),
                patch("os.get_terminal_size", return_value=os.terminal_size(window)),
            ):
                plain = io.StringIO()
                with contextlib.redirect_stdout(plain), contextlib.redirect_stderr(plain):
                    self.assertEqual(main(["--plain", "apply"]), code)

                stdout, stderr = FakeTerminal(), FakeTerminal(102)
                reader, writer = os.pipe()
                with os.fdopen(reader, encoding="utf-8") as copy:
                    try:
                        with (
                            patch.dict(os.environ, {sysio._PLAIN_COPY_FD: str(writer)}),
                            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
                        ):
                            self.assertEqual(main(["apply"]), code)
                    finally:
                        with contextlib.suppress(OSError):
                            os.close(writer)
                    lines = tuple(copy.read().splitlines(keepends=True))
                self.assertEqual("".join(lines), plain.getvalue())

                screen = stdout.getvalue()
                first, erase, rest = screen.partition("\r\x1b[K")
                self.assertTrue(erase, screen)
                self.assertIn(f"exit {code}", strip_sgr(screen))
                if code:
                    visible = Screen(screen)
                    self.assertIn(detail, " ".join(line.strip("│ ") for line in visible.lines))
                    self.assertNotIn(fix, strip_sgr(screen))
                events: list[TerminalEvent] = [("screen", first + erase)]
                events.extend(("plain", line) for line in lines)
                events.append(("screen", rest))

                merged, merged_host = self.session(keys, stdout=io.StringIO(), lines=lines, code=code)
                styled, styled_host = self.session(keys, windows=(window,), terminal_events=tuple(events), code=code)
                self.assertEqual(styled_host.launches, merged_host.launches)
                self.assertEqual(merged_host.terminal_windows, [])
                self.assertEqual(styled_host.terminal_windows, [window])
                self.assertIn(screen, styled)
                self.assertNotIn(plain.getvalue(), styled)
                exit_line = f"\nexit code {code}\n"
                merged_offer = merged.partition(exit_line)[2]
                self.assertIn(expected, merged_offer)
                self.assertEqual(styled.partition(exit_line)[2], merged_offer)

    def test_sudo_and_dumb_terminal_runs_use_merged_output(self) -> None:
        keys = f"{entry_number('status')}\n\nq\n"
        line = "Fictitious merged output.\n"
        for term, installed, uid, sudo in (("xterm", False, 1234, True), ("dumb", True, 0, False)):
            with self.subTest(term=term, sudo=sudo):
                raw, host = self.session(keys, term=term, installed=installed, uid=uid, lines=(line,), code=23)
                self.assertIn(f"{line}\nexit code 23\n", raw)
                self.assertEqual(host.terminal_windows, [])
                [(argv, cwd, _)] = host.launches
                self.assertEqual(cwd, ROOT)
                self.assertEqual(argv[0], "sudo" if sudo else sys.executable)
                self.assertEqual(argv[-3:], ("-m", "gideon", "status"))

    def test_review_stays_attached_on_a_styled_menu(self) -> None:
        with patch.object(agentsession.os, "getppid", return_value=101):
            raw, host = self.session(f"{entry_number(review.COMMAND_PATH)}\nCSA-17\n\nq\n", code=23)
        tail =("-m", "gideon", *review.COMMAND_PATH.split(), "--reviewer", "CSA-17")
        self.assertEqual([launch[0][-len(tail):] for launch in host.attached_launches], [tail])
        self.assertEqual(host.launches, [])
        self.assertEqual(host.terminal_windows, [])
        self.assertIn("\nexit code 23\n", raw)

    def test_styled_run_reads_past_the_first_interrupt_and_stops_at_the_second(self) -> None:
        keys = f"{entry_number('status')}\n\nq\n"
        script: tuple[TerminalEvent | KeyboardInterrupt, ...] = (
            ("screen", "Fictitious before the interrupt.\n"),
            KeyboardInterrupt(),
            ("screen", "Fictitious after the first interrupt.\n"),
        )
        for second in (False, True):
            with self.subTest(second=second):
                events = script
                if second:
                    events += (KeyboardInterrupt(), ("screen", "Fictitious unread output.\n"))
                raw, host = self.session(keys, terminal_events=events, code=23)
                expected_code = 130 if second else 23
                self.assertIn(f"Fictitious after the first interrupt.\n\nexit code {expected_code}\n", raw)
                self.assertIn("Fictitious before the interrupt.\n", raw)
                self.assertNotIn("Fictitious unread output.", raw)
                self.assertEqual(host.terminal_windows, [(80, 24)])
                self.assertEqual(host.closed_streams, [None if second else 23])

    def test_styled_run_finishes_an_unterminated_screen_line_before_the_exit_code(self) -> None:
        keys = f"{entry_number('status')}\n\nq\n"
        events: tuple[TerminalEvent, ...] = (
            ("screen", "Fictitious un"), ("screen", "finished line"), ("plain", "Fictitious offer input.\n"),
        )
        raw, host = self.session(keys, terminal_events=events)
        self.assertIn("Fictitious unfinished line\n\nexit code 0\n", raw)
        self.assertNotIn("Fictitious offer input.", raw)
        self.assertEqual(host.closed_streams, [0])

    def test_styled_run_reports_the_exit_code_for_each_start_failure(self) -> None:
        keys = f"{entry_number('status')}\n\nq\n"
        missing = "fictitious-missing-command: command not found\n"
        events: tuple[TerminalEvent, ...] = (("screen", missing), ("plain", missing))
        raw, host = self.session(keys, terminal_events=events, code=127)
        self.assertEqual(raw.count(missing), 1)
        self.assertIn(f"{missing}\nexit code 127\n", raw)
        self.assertEqual(host.terminal_windows, [(80, 24)])
        self.assertEqual(host.closed_streams, [127])

        raw, host = self.session(keys, error=PermissionError("fictitious start failure"))
        self.assertIn("The command could not be started.\n\nexit code 126\n", raw)
        self.assertNotIn("fictitious start failure", raw)
        self.assertEqual(host.terminal_windows, [(80, 24)])
        self.assertEqual(host.closed_streams, [])

    def test_real_terminal_child_offers_whole_status_fixes_and_only_the_logs_refusal(self) -> None:
        child = """
import os
import signal
import sys
from functools import partial

from gideon.cli import build_parser
from gideon.host import menu, style, sysio

signal.alarm(5)
command, *lines = sys.argv[1:]
with (
    sysio.plain_copy(os.environ) as copier,
    style.styled_output(
        plain=False, environment=os.environ, foreign_stdout=command == 'logs',
        bound=partial(menu.display_command_bound, parser=build_parser()), copier=copier,
    ),
):
    for index, line in enumerate(lines):
        print(line, file=sys.stdout if command == 'logs' and index == 0 else sys.stderr)
raise SystemExit(23)
"""
        checkout = Path(__file__).resolve().parent.parent
        width = 58
        first = "Run gideon alerts test to check the fictitious receiver settings before you retry the alert."
        second = "Run gideon backup run to make a fictitious backup before you replace the example settings."
        logs_fix = "Run gideon status to check the fictitious journal before you retry this example log request."
        cases = (
            ("status", "", (f"Fix: {first}", f"Fix: {second}"),
             f"  1. gideon alerts test — {first}\n  2. gideon backup run — {second}\n"),
            ("logs", "1\n", ("Fictitious journal row. Fix: Run gideon apply.",
                              report.refusal("logs", "The fictitious journal refused the request.", logs_fix)),
             f"  1. gideon status — {logs_fix}\n"),
        )

        def launch(
            command: str, lines: tuple[str, ...], _argv: Command, *,
            cwd: PathLike, window: Callable[[], tuple[int, int]], env: Mapping[str, str] | None = None,
        ) -> contextlib.AbstractContextManager[CommandStream[TerminalEvent]]:
            self.assertEqual(cwd, ROOT)
            return RealHost().stream_terminal(
                [sys.executable, "-u", "-B", "-c", child, command, *lines], cwd=checkout, env=env, window=window,
            )

        for command, selection, lines, expected in cases:
            with self.subTest(command=command):
                keys = f"{entry_number(command)}\n{selection}\nq\n"
                merged, _ = self.session(keys, stdout=io.StringIO(), lines=tuple(f"{line}\n" for line in lines), code=23)
                with patch.object(ScriptedHost, "stream_terminal", side_effect=partial(launch, command, lines)) as terminal:
                    styled, _ = self.session(keys, windows=((width, 24),))
                terminal.assert_called_once()
                exit_line = "\nexit code 23\n"
                self.assertIn(expected, merged.partition(exit_line)[2])
                self.assertEqual(styled.partition(exit_line)[2], merged.partition(exit_line)[2])
                display = strip_sgr(styled.partition(exit_line)[0].rpartition("› ")[2])
                self.assertIn("  Fix:", display)
                self.assertNotIn(logs_fix if command == "logs" else first, display)
                self.assertLessEqual(max(map(len, display.splitlines())), width)

    def test_title_fits_at_the_boundary_and_falls_back_one_column_below(self) -> None:
        columns = 60
        title_width, _ = style.panel_text_widths(columns)
        source = logs.source_names()[0][0]
        base = f"$ gideon logs {shlex.quote(source)}"
        for extra in (0, 1):
            pattern = "x" * (title_width - len(base + " --grep ") + extra)
            title = f"{base} --grep {pattern}"
            keys = f"{entry_number('logs')}\n1\no\n--grep {pattern}\nb\nq\n"
            with self.subTest(extra=extra):
                plain, _ = self.session(keys, stdout=io.StringIO())
                raw, _ = self.session(keys, windows=((columns, 24),))
                visible = strip_sgr(raw)
                if extra:
                    self.assertIn(plain[plain.index(title):].split("Where to start:", 1)[0], visible)
                else:
                    self.assertIn(f" {title} ", visible)
                    self.assertTrue(any(title in line for line in visible.splitlines() if line.startswith("┌") or "┌" in line))
                assert_safe_screen(self, raw)

    def test_confirmation_fallback_keeps_the_plain_lines(self) -> None:
        status = f"{entry_number('status')}\nb\nq\n"
        logs_input = f"{entry_number('logs')}\n1\no\n--grep "
        rollback_args, rollback_prefix, guard = next(row for row in self.confirm_commands() if "--rollback" in row[0])
        rollback_title = f"$ gideon {shlex.join(rollback_args)}"
        rollback_width = next(width for width in range(20, 100) if style.panel_text_widths(width)[0] == len(rollback_title))
        assert guard is not None
        self.assertGreater(len(guard.runbook.split()[0]), style.panel_text_widths(rollback_width)[1])
        for keys, width, pattern, drawing_fault in (
            (status, 19, "$ gideon status", False),
            (status, 80, "$ gideon status", True),
            (rollback_prefix + "b\nq\n", rollback_width, guard.sentence, False),
            (logs_input + "x" * 160 + "\nb\nq\n", 120, "--grep " + "x" * 160, False),
            (logs_input + "×\nb\nq\n", 80, "--grep '×'", False),
        ):
            with self.subTest(width=width, pattern=pattern, drawing_fault=drawing_fault):
                plain, _ = self.session(keys, stdout=io.StringIO())
                draw = patch.object(style, "draw_panel", side_effect=RuntimeError("fixture drawing fault"))
                with draw if drawing_fault else contextlib.nullcontext():
                    raw, host = self.session(keys, windows=((width, 24),))
                self.assertEqual(host.launches, [])
                end = plain[plain.index(pattern):].split("Where to start:", 1)[0]
                self.assertIn(end, strip_sgr(raw))
                assert_safe_screen(self, raw, plain=plain)
