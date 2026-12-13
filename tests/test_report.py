"""Shared command forms, next steps, refusal shapes, and fix sentences."""

import os
import shlex
import subprocess
import unittest
from dataclasses import fields

from gideon.host import report
from gideon.host.report import Problem, Timeout, command_detail, failure_lines, refusal


class CommandDetail(unittest.TestCase):
    def test_both_streams_when_both_spoke(self) -> None:
        # A Compose one-off puts its progress on stderr; pgBackRest's error was on stdout.
        both = subprocess.CompletedProcess(["x"], 1, "ERROR: [058]: target timeline\n", " Container created\n")
        self.assertEqual(command_detail(both), "Container created | ERROR: [058]: target timeline")
        self.assertEqual(command_detail(subprocess.CompletedProcess(["x"], 1, "", "boom\n")), "boom")
        self.assertEqual(command_detail(subprocess.CompletedProcess(["x"], 1, "out\n", "")), "out")
        self.assertEqual(command_detail(subprocess.CompletedProcess(["x"], 1, "", "")), "command failed")

    def test_refusal_shape(self) -> None:
        self.assertEqual(refusal("restore", "no set.", "Run it."), "gideon restore: no set. Fix: Run it.")

    def test_command_forms_and_name(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        for installed, command_prefix, plain_prefix in (
            (False, "sudo python3 -m gideon", "python3 -m gideon"),
            (True, "gideon", "gideon"),
        ):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                self.assertEqual(report.command(), command_prefix)
                self.assertEqual(report.command("apply"), f"{command_prefix} apply")
                self.assertEqual(
                    report.command("registry mirror", sudo=False),
                    f"{plain_prefix} registry mirror",
                )
                self.assertEqual(report.command_name("engine verify"), "gideon engine verify")
                self.assertEqual(
                    report.refusal("eval run", "unavailable", "Retry."),
                    "gideon eval run: unavailable Fix: Retry.",
                )

    def test_fix_sentences_follow_the_command_form(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        for installed, apply_sentence, root_sentence in (
            (
                False,
                "Run sudo python3 -m gideon apply, then retry.",
                "Run python3 -m gideon host provision as root, for example with sudo.",
            ),
            (
                True,
                "Run gideon apply, then retry.",
                "Run gideon host provision as root, for example with sudo.",
            ),
        ):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                self.assertEqual(report.apply_fix(), apply_sentence)
                self.assertEqual(report.root_fix("host provision"), root_sentence)


class CommandRuns(unittest.TestCase):
    def test_reads_all_three_rendered_forms_regardless_of_run_form(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        sentences = (
            "Run gideon alerts test, then retry.",
            "Run sudo python3 -m gideon alerts test, then retry.",
            "Run python3 -m gideon alerts test as root, for example with sudo.",
        )
        for installed in (False, True):
            report.set_installed_form(installed)
            for sentence, words in zip(sentences, (
                ("alerts", "test"), ("alerts", "test"), ("alerts", "test", "as", "root"),
            ), strict=True):
                with self.subTest(installed=installed, sentence=sentence):
                    self.assertEqual(report.command_runs(sentence), (words,))

    def test_stops_at_first_closing_punctuation_or_the_end(self) -> None:
        for suffix in (", then retry.", ". Continue later.", "; then retry", ": follow its output", "?!", ")", ""):
            with self.subTest(suffix=suffix):
                sentence = f"Run gideon upgrade v9.9.9-fixture{suffix}"
                self.assertEqual(report.command_runs(sentence), (("upgrade", "v9.9.9-fixture"),))

    def test_angle_span_is_one_word_even_with_spaces_and_punctuation(self) -> None:
        sentence = "Run gideon eval pair --against <fixture run, id>, then read its output."
        self.assertEqual(report.command_runs(sentence), (("eval", "pair", "--against", "<fixture run, id>"),))
        sentence = "Run gideon restore --set <fixture gideon status label>."
        self.assertEqual(report.command_runs(sentence), (("restore", "--set", "<fixture gideon status label>"),))

    def test_unclosed_angle_bracket_ends_the_run_before_it(self) -> None:
        sentence = "Run gideon eval pair --against <fixture unfinished run, then retry."
        self.assertEqual(report.command_runs(sentence), (("eval", "pair", "--against"),))

    def test_returns_two_commands_in_sentence_order(self) -> None:
        sentence = "Run sudo python3 -m gideon status, then gideon logs fixture-service."
        self.assertEqual(report.command_runs(sentence), (("status",), ("logs", "fixture-service")))

    def test_shell_quoted_value_is_one_unquoted_word(self) -> None:
        path = shlex.join(["restore", "--from", "staging", "--at", "2026-09-02 10:30:00+00"])
        sentence = f"Run gideon {path}, then retry."
        self.assertEqual(
            report.command_runs(sentence), (("restore", "--from", "staging", "--at", "2026-09-02 10:30:00+00"),),
        )

    def test_unclosed_quote_ends_the_run_before_it(self) -> None:
        sentence = "Run gideon restore --at '2026-09-02 fixture, then retry."
        self.assertEqual(report.command_runs(sentence), (("restore", "--at"),))

    def test_a_run_ends_where_the_next_command_begins(self) -> None:
        sentence = (
            "Run sudo python3 -m gideon eval run --slice fixture --unsigned or "
            "sudo python3 -m gideon eval run --slice fixture --tuning, then retry."
        )
        self.assertEqual(report.command_runs(sentence), (
            ("eval", "run", "--slice", "fixture", "--unsigned", "or"),
            ("eval", "run", "--slice", "fixture", "--tuning"),
        ))

    def test_closing_backtick_ends_the_run(self) -> None:
        sentence = "Run `gideon host provision --only secrets-dirs`, then retry."
        self.assertEqual(report.command_runs(sentence), (("host", "provision", "--only", "secrets-dirs"),))

    def test_no_command_returns_no_runs(self) -> None:
        for sentence in ("Check the fixture log and retry.", "Read /tmp/gideon fixture status.", "Use gideon-generated data."):
            with self.subTest(sentence=sentence):
                self.assertEqual(report.command_runs(sentence), ())


class FailureLines(unittest.TestCase):
    """A report's failure: its problem line when given, then its fix, nothing collapsed."""

    def test_failure_lines_with_and_without_a_problem(self) -> None:
        self.assertEqual(failure_lines("Repair\nthis"), ("Fix: Repair\nthis",))
        self.assertEqual(
            failure_lines("Repair\nthis", "Problem\nline"),
            ("Problem\nline", "Fix: Repair\nthis"),
        )


class NextStep(unittest.TestCase):
    def test_next_step_shape_and_reader_in_both_command_forms(self) -> None:
        self.addCleanup(report.set_installed_form, report.installed_form())
        for installed, command in (
            (False, "sudo python3 -m gideon backup run --full"),
            (True, "gideon backup run --full"),
        ):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                line = f"Next: {command}"
                self.assertEqual(report.next_step("backup run --full"), line)
                self.assertEqual(report.next_step_command(line), command)
                self.assertEqual(report.next_step_command(line + " \t\n"), command)
                self.assertIsNone(report.next_step_command(f"Fixture output. {line}"))
                self.assertIsNone(report.next_step_command(f"fixture: refuse — try again. Fix: Run {command}."))
                self.assertIsNone(report.next_step_command("Next: \n"))


class TimeoutProblem(unittest.TestCase):
    def test_timeout_is_a_problem_with_the_same_printed_shape(self) -> None:
        timeout = Timeout("the bound expired", "Check the service, then retry.")

        self.assertIsInstance(timeout, Problem)
        self.assertEqual(tuple(field.name for field in fields(timeout)), ("problem", "fix"))
        self.assertEqual(
            refusal("eval run", timeout.problem, timeout.fix),
            "gideon eval run: the bound expired Fix: Check the service, then retry.",
        )
