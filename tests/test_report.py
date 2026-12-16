"""Shared command forms, plain report rows, and fix sentences."""

import os
import shlex
import subprocess
import unittest
from dataclasses import fields

from gideon.host import report
from gideon.host.checks import Severity
from gideon.host.provision import StepOutcome
from gideon.host.registry import MirrorOutcome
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

    def test_positions_slice_two_commands_without_the_closing_punctuation(self) -> None:
        self.addCleanup(report.set_installed_form, report.installed_form())
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                prefix = report.command()
                quoted = "'2099-04-05 01:02:03+00'"
                placeholder = "<fixture gideon run>"
                sentence = (
                    f"Run `{prefix} restore --at {quoted}`, "
                    f"then run {prefix} eval pair --against {placeholder}."
                )
                first, second = report.positioned_command_runs(sentence)
                for run, start, source_words, words in (
                    (first, sentence.index(prefix), ("restore", "--at", quoted), ("restore", "--at", quoted[1:-1])),
                    (second, sentence.index(f"{prefix} eval"), ("eval", "pair", "--against", placeholder),
                     ("eval", "pair", "--against", placeholder)),
                ):
                    self.assertEqual(run.prefix_start, start)
                    self.assertEqual(sentence[run.prefix_start:run.prefix_end], prefix)
                    self.assertEqual(run.words, words)
                    beginnings = (run.prefix_end, *run.word_ends[:-1])
                    self.assertEqual(
                        tuple(sentence[a:b].lstrip() for a, b in zip(beginnings, run.word_ends, strict=True)),
                        source_words,
                    )
                self.assertEqual(report.command_runs(sentence), (first.words, second.words))

    def test_bare_prefix_has_positions_and_no_words(self) -> None:
        for sentence in ("Run gideon", "Run gideon.", "Run sudo python3 -m gideon !"):
            with self.subTest(sentence=sentence):
                run, = report.positioned_command_runs(sentence)
                self.assertEqual(sentence[run.prefix_start:run.prefix_end], sentence.removeprefix("Run ").rstrip(". !"))
                self.assertEqual((run.words, run.word_ends), ((), ()))
                self.assertEqual(report.command_runs(sentence), ())


class StageStarts(unittest.TestCase):
    def test_unarmed_start_is_silent_and_armed_starts_keep_their_order(self) -> None:
        names: list[str] = []
        report.start_stage("before")
        with report.observe_stages(names.append):
            report.start_stage("collect")
            report.start_stage("compare")
        report.start_stage("after")

        self.assertEqual(names, ["collect", "compare"])

    def test_nested_observer_is_restored_on_every_exit(self) -> None:
        for failure in (None, RuntimeError("fixture fault"), KeyboardInterrupt()):
            with self.subTest(failure=failure):
                outer: list[str] = []
                inner: list[str] = []
                with report.observe_stages(outer.append):
                    report.start_stage("before")
                    try:
                        with report.observe_stages(inner.append):
                            report.start_stage("inside")
                            if failure is not None:
                                raise failure
                    except (RuntimeError, KeyboardInterrupt) as caught:
                        self.assertIs(caught, failure)
                    report.start_stage("after")
                report.start_stage("unarmed")
                self.assertEqual(outer, ["before", "after"])
                self.assertEqual(inner, ["inside"])

    def test_observer_fault_is_swallowed_but_interrupt_propagates(self) -> None:
        names: list[str] = []
        interrupt = KeyboardInterrupt()

        def observe(name: str) -> None:
            names.append(name)
            if name == "interrupt":
                raise interrupt
            raise RuntimeError("fixture drawing fault")

        with report.observe_stages(observe):
            report.start_stage("fault")
            with self.assertRaises(KeyboardInterrupt) as caught:
                report.start_stage("interrupt")
        report.start_stage("unarmed")
        self.assertIs(caught.exception, interrupt)
        self.assertEqual(names, ["fault", "interrupt"])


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


class ReportRows(unittest.TestCase):
    """A script reads the plain report text, so every row shape reads back to the same bytes."""

    def assert_round_trip(self, line: str, expected: report.Row) -> None:
        row = report.read_row(line)
        if row is None:
            self.fail(f"Could not read report row {line!r}")
        self.assertEqual(row, expected)
        self.assertEqual(report.write_row(row), line)

    def test_stage_rows_keep_the_first_state_and_the_last_fix(self) -> None:
        child = refusal("fixture child", "the fixture failed", "Repair the child.")
        detail = f"child returned {child}; fixture check: failed — stopped"
        result = report.StageResult("fixture run: group A", False, detail, "Retry  the fixture. ")
        self.assert_round_trip(
            report.stage_line(result),
            report.Row("stage", name=result.name, state="refuse", detail=detail, fix=result.fix),
        )

    def test_stage_rows_distinguish_an_empty_fix_from_no_fix(self) -> None:
        for fix, expected_fix in (("", None), ("\n", "")):
            with self.subTest(fix=fix):
                result = report.StageResult("fixture check", True, "", fix)
                self.assert_round_trip(
                    report.stage_line(result),
                    report.Row("stage", name=result.name, state="ok", fix=expected_fix),
                )

    def test_refusal_takes_precedence_over_a_quoted_stage(self) -> None:
        stage = report.StageResult("fixture check", False, "the fixture failed", "Repair the fixture.")
        problem = f"child returned {report.stage_line(stage)}"
        fix = "Retry the fixture."
        self.assert_round_trip(
            refusal("fixture run", problem, fix),
            report.Row("refusal", name=report.command_name("fixture run"), state="refuse",
                       detail=problem, fix=fix),
        )
        self.assertIs(report.STATE_TONES["refuse"], report.Tone.FAILING)

    def test_fix_line_keeps_its_whole_sentence(self) -> None:
        child = refusal("fixture child", "the fixture failed", "Repair the child.")
        fix = f"Check the child refusal: {child}"
        _, line = failure_lines(fix, "The parent fixture stopped.")
        self.assert_round_trip(line, report.Row("fix", fix=fix))

    def test_next_steps_round_trip_in_both_command_forms(self) -> None:
        self.addCleanup(report.set_installed_form, report.installed_form())
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                path = "backup run --full"
                line = report.next_step(path)
                command = report.command(path)
                report.set_installed_form(not installed)
                self.assert_round_trip(line, report.Row("next", command=command))

    def test_near_misses_pass_through(self) -> None:
        for line in (
            "  fixture check: ok — details",
            "fixture check: unknown — details",
            "gideon fixture stub: not implemented; planned for a later slice",
            "2099-04-05T00:00:00.000+00:00 fixture.service: INFO fixture started",
            "fixture check: ok — details\x1b[0m",
            "fixture check: ok — details\tmore",
            "fixture check: ok — details\x85",
            f"{report.NEXT_LABEL}gideon fixture run",
            f"{report.NEXT_LABEL}  gideon fixture run",
            f"{report.NEXT_LABEL} gideon fixture run ",
        ):
            with self.subTest(line=line):
                self.assertIsNone(report.read_row(line))

    def test_vocabulary_matches_the_reported_outcomes(self) -> None:
        stage_words = {
            report.stage_line(report.StageResult("fixture", ok, "", "")).partition(": ")[2].partition(" — ")[0]
            for ok in (False, True)
        }
        self.assertEqual(
            set(report.STATE_TONES),
            {outcome.value for outcome in StepOutcome}
            | {outcome.value for outcome in MirrorOutcome}
            | {severity.value for severity in Severity}
            | stage_words
            | {"declared", "would declare"},
        )


class TimeoutProblem(unittest.TestCase):
    def test_timeout_is_a_problem_with_the_same_printed_shape(self) -> None:
        timeout = Timeout("the bound expired", "Check the service, then retry.")

        self.assertIsInstance(timeout, Problem)
        self.assertEqual(tuple(field.name for field in fields(timeout)), ("problem", "fix"))
        self.assertEqual(
            refusal("eval run", timeout.problem, timeout.fix),
            "gideon eval run: the bound expired Fix: Check the service, then retry.",
        )
