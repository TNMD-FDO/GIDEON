"""Terminal menu sessions over scripted input and child output."""

import argparse
import contextlib
import io
import os
import re
import shlex
import sys
import unittest
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_index_level
import test_index_record
import test_models_lock
import test_restore
from forms_harness import COMMAND_PREFIXES
from test_host_steps import FakeHost
from test_index_record import RENDERED

from gideon.cli import build_parser
from gideon.host import (
    agentsession,
    backupset,
    logs,
    menu,
    models,
    report,
    restore,
    startscreen,
)
from gideon.host.index import level, record
from gideon.host.render.qdrant import QDRANT_SERVICE_NAME
from gideon.host.sysio import Command, CommandStream, PathLike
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
    """Record launches and yield each line after the preceding one can be flushed."""

    def __init__(
        self, lines: tuple[str | KeyboardInterrupt, ...], code: int, error: OSError | None,
        *, ancestor: str, attached_lines: tuple[str, ...],
    ) -> None:
        super().__init__(files={
            "/proc/101/stat": "101 (fictitious-shell) S 100 0 0\n",
            "/proc/100/stat": f"100 ({ancestor}) S 1 0 0\n",
            "/proc/1/stat": "1 (fictitious-init) S 0 0 0\n",
        })
        self.lines = lines
        self.attached_lines = attached_lines
        self.code = code
        self.error = error
        self.output = FlushedOutput()
        self.terminal_output = io.StringIO()
        self.visible_lines: list[str] = []
        self.launches: list[tuple[tuple[str, ...], Path, dict[str, str] | None]] = []
        self.attached_launches: list[tuple[tuple[str, ...], Path, dict[str, str] | None]] = []
        self.closed_streams: list[int | None] = []

    def run_attached(self, argv: Command, *, cwd: PathLike, env: Mapping[str, str] | None = None) -> int:
        self.attached_launches.append((tuple(argv), Path(cwd), dict(env) if env is not None else None))
        if self.error is not None:
            raise self.error
        self.terminal_output.writelines(self.attached_lines)
        return self.code

    @contextlib.contextmanager
    def stream_merged(
        self, argv: Command, *, cwd: PathLike, env: Mapping[str, str] | None = None,
    ) -> Iterator[CommandStream]:
        self.launches.append((tuple(argv), Path(cwd), dict(env) if env is not None else None))
        if self.error is not None:
            raise self.error

        first_run = len(self.launches) == 1
        events = iter(self.lines if first_run else ())
        visible_end = len(self.output.visible)

        def read_line() -> str:
            nonlocal visible_end
            if len(self.output.visible) > visible_end:
                self.visible_lines.append(self.output.visible[visible_end:])
                visible_end = len(self.output.visible)
            event = next(events, "")
            if isinstance(event, KeyboardInterrupt):
                raise event
            return event

        stream = CommandStream(iter(read_line, ""), lambda: (self.code if first_run else 0, ""))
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
