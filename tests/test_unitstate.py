"""Scheduled command matching and failed-state recovery over a fake host."""

import os
import shlex
import unittest
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from test_host_steps import FakeHost
from test_render import FIXTURE_CASES, FIXTURES
from test_style import FakeTerminal, Screen, sgr_codes, strip_sgr

from gideon.cli import build_parser, main
from gideon.host import report, unitstate
from gideon.host.backup import RUN_STAGES
from gideon.host.report import Problem

UNIT_DIR = Path("/etc/gideon/rendered/systemd")
CGROUP = "/proc/self/cgroup"
UNIT = "gideon-example.service"
PUSH = ("backup", "push")


def show(unit: str) -> tuple[str, ...]:
    return ("systemctl", "show", "--property=ActiveState", "--value", unit)


def reset(unit: str) -> tuple[str, ...]:
    return ("systemctl", "reset-failed", unit)


def failed_unit(unit: str) -> dict[tuple[str, ...], CompletedProcess[str]]:
    return {
        show(unit): CompletedProcess(show(unit), 0, "failed\n", ""),
        reset(unit): CompletedProcess(reset(unit), 0, "", ""),
    }


def fixture_units(fixture: str) -> dict[str, str]:
    return {
        str(UNIT_DIR / file.name): file.read_text(encoding="utf-8")
        for file in (FIXTURES / fixture / "systemd").iterdir()
    }


def exec_lines(service: str) -> list[str]:
    return [line.removeprefix("ExecStart=") for line in service.splitlines() if line.startswith("ExecStart=")]


def command_words(line: str) -> list[str]:
    return shlex.split(line.split(" -m gideon ", 1)[1])


class ScheduledClear(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = build_parser()
        self.host = FakeHost(commands=failed_unit(UNIT), files={
            str(UNIT_DIR / UNIT): "[Service]\nExecStart=/usr/bin/python3 -m gideon backup push\n",
            str(UNIT_DIR / Path(UNIT).with_suffix(".timer")): "[Timer]\nOnCalendar=daily\n",
        })

    def clear(self, words: Sequence[str]) -> tuple[int, str, str]:
        args = self.parser.parse_args(words)
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = unitstate.clear_failed(self.host, args, self.parser.parse_silently)
        return result, out.getvalue(), err.getvalue()

    def assert_cleared(self, result: tuple[int, str, str], unit: str) -> None:
        self.assertEqual(result, (0, f"unit: ok — cleared an earlier run's failed state for {unit}\n", ""))
        self.assertEqual([argv for argv, _, _ in self.host.runs], [show(unit), reset(unit)])

    def test_each_rendered_timer_matches_its_service_command(self) -> None:
        for fixture, _, _, _ in FIXTURE_CASES:
            units = fixture_units(fixture)
            timers = [Path(path) for path in units if path.endswith(".timer")]
            self.assertTrue(timers)
            for timer in timers:
                service = timer.with_suffix(".service")
                with self.subTest(fixture=fixture, unit=service.name):
                    lines = exec_lines(units[str(service)])
                    command = [line for line in lines if not line.startswith("-")][-1]
                    self.host = FakeHost(files=units, commands=failed_unit(service.name))
                    self.assert_cleared(self.clear(command_words(command)), service.name)

    def test_earlier_backup_command_challenger_and_extra_flag_match_nothing(self) -> None:
        fixture = next(name for name, _, _, build_box in FIXTURE_CASES if build_box)
        units = fixture_units(fixture)
        backup, _ = exec_lines(units[str(UNIT_DIR / "gideon-backup.service")])
        suites, challenger = exec_lines(units[str(UNIT_DIR / "gideon-eval-nightly.service")])
        self.host = FakeHost(files=units)
        for words in (command_words(backup), command_words(challenger), [*command_words(suites), "--force"]):
            with self.subTest(words=words):
                self.assertEqual(self.clear(words), (0, "", ""))
        self.assertEqual(self.host.runs, [])

    def test_backup_push_and_full_verification_keep_separate_units(self) -> None:
        fixture, *_ = FIXTURE_CASES[0]
        units = fixture_units(fixture)
        for unit in ("gideon-backup.service", "gideon-backup-verify.service"):
            with self.subTest(unit=unit):
                command = exec_lines(units[str(UNIT_DIR / unit)])[-1]
                other = "gideon-backup-verify.service" if unit == "gideon-backup.service" else "gideon-backup.service"
                self.host = FakeHost(files=units, commands={**failed_unit(unit), **failed_unit(other)})
                self.assert_cleared(self.clear(command_words(command)), unit)

    def test_flag_order_and_abbreviations_match(self) -> None:
        self.host.files[str(UNIT_DIR / UNIT)] = (
            "[Service]\nExecStart=/usr/bin/python3 -B -m gideon eval run --slice fictitious-suite --kind nightly\n"
        )
        self.assert_cleared(self.clear(("eval", "run", "--kind", "nightly", "--sli", "fictitious-suite")), UNIT)

    def test_plain_output_still_matches(self) -> None:
        self.assert_cleared(self.clear(("--plain", *PUSH)), UNIT)

    def test_service_without_timer_matches_nothing(self) -> None:
        del self.host.files[str(UNIT_DIR / Path(UNIT).with_suffix(".timer"))]
        self.assertEqual(self.clear(PUSH), (0, "", ""))
        self.assertEqual(self.host.runs, [])

    def test_parser_refusals_and_help_print_nothing(self) -> None:
        service = str(UNIT_DIR / UNIT)
        start = self.host.files[service].rstrip()
        for flag in ("--fictional-option", "--help"):
            with self.subTest(flag=flag):
                self.host.files[service] = f"{start} {flag}\n"
                self.assertEqual(self.clear(PUSH), (0, "", ""))
        self.assertEqual(self.host.runs, [])

    def test_unreadable_rendered_units_match_nothing(self) -> None:
        for operation, error in (
            ("listdir", FileNotFoundError()), ("listdir", PermissionError()), ("read_text", RuntimeError()),
        ):
            with self.subTest(operation=operation, error=type(error)), patch.object(self.host, operation, side_effect=error):
                self.assertEqual(self.clear(PUSH), (0, "", ""))
        self.assertEqual(self.host.runs, [])

    def test_run_inside_its_own_service_leaves_state_alone(self) -> None:
        self.host.files[CGROUP] = f"malformed\n0::/system.slice/outer.service/{UNIT}/work\n"
        self.assertEqual(unitstate.own_unit(self.host), UNIT)
        self.assertEqual(self.clear(PUSH), (0, "", ""))
        self.assertEqual(self.host.runs, [])

    def test_unit_outside_failed_state_is_left_alone(self) -> None:
        for state in ("inactive", "active", "activating"):
            with self.subTest(state=state):
                self.host.commands[show(UNIT)] = CompletedProcess(show(UNIT), 0, f"{state}\n", "")
                self.host.runs.clear()
                self.assertEqual(self.clear(PUSH), (0, "", ""))
                self.assertEqual([argv for argv, _, _ in self.host.runs], [show(UNIT)])

    def test_refused_read_or_reset_prints_the_unit_and_fix(self) -> None:
        for argv, returncode, stdout, stderr in (
            (show(UNIT), 1, "failed\n", "fictitious bus error"),
            (show(UNIT), 0, "\n", ""),
            (show(UNIT), 0, "fictional-state\n", ""),
            (reset(UNIT), 1, "", "fictitious permission error"),
        ):
            with self.subTest(argv=argv, returncode=returncode, stdout=stdout):
                self.host.commands = {**failed_unit(UNIT), argv: CompletedProcess(argv, returncode, stdout, stderr)}
                self.host.runs.clear()
                result, out, err = self.clear(PUSH)
                self.assertEqual((result, err), (1, ""))
                self.assertTrue(out.startswith("unit: refuse"), out)
                self.assertIn(UNIT, out)
                self.assertIn(f"Fix: Run sudo systemctl reset-failed {UNIT}.", out)
                expected = [show(UNIT)] if argv == show(UNIT) else [show(UNIT), reset(UNIT)]
                self.assertEqual([call for call, _, _ in self.host.runs], expected)

    def test_main_clears_only_on_exit_zero_and_propagates_a_clear_failure(self) -> None:
        for handler_exit, reset_exit, expected in ((1, 0, 1), (2, 0, 2), (0, 0, 0), (0, 1, 1)):
            with self.subTest(handler_exit=handler_exit, reset_exit=reset_exit):
                self.host.calls.clear()
                self.host.runs.clear()
                self.host.commands[reset(UNIT)] = CompletedProcess(reset(UNIT), reset_exit, "", "")
                out, err = StringIO(), StringIO()
                with (
                    patch("gideon.host.cli.run_backup_push", return_value=handler_exit),
                    redirect_stdout(out), redirect_stderr(err),
                ):
                    result = main(PUSH, host=self.host)
                self.assertEqual((result, err.getvalue()), (expected, ""))
                if handler_exit == 0:
                    self.assertEqual([argv for argv, _, _ in self.host.runs], [show(UNIT), reset(UNIT)])
                    self.assertTrue(out.getvalue().startswith("unit: ok" if reset_exit == 0 else "unit: refuse"))
                else:
                    self.assertEqual((out.getvalue(), self.host.calls), ("", []))

    def test_the_clear_row_is_drawn_like_the_run_it_follows(self) -> None:
        for flags, drawn in (((), True), (("--plain",), False)):
            with self.subTest(flags=flags):
                out = FakeTerminal()
                with (
                    patch("gideon.host.cli.run_backup_push", return_value=0),
                    patch.dict("os.environ", {"TERM": "xterm"}),
                    redirect_stdout(out),
                ):
                    self.assertEqual(main((*flags, *PUSH), host=self.host), 0)
                self.assertEqual(bool(sgr_codes(out.getvalue())), drawn)
                self.assertIn(UNIT, " ".join(strip_sgr(out.getvalue()).split()))


class BackupRunClear(unittest.TestCase):
    applied = report.StageResult(RUN_STAGES[-1], True, "Fictitious backup set recorded.", "")
    reset_error = "Fictitious permission error."

    def setUp(self) -> None:
        self.addCleanup(report.set_installed_form, report.installed_form())
        self.enterContext(patch.dict(os.environ, {"TERM": "xterm", "NO_COLOR": "1"}, clear=True))
        self.enterContext(patch("os.get_terminal_size", return_value=os.terminal_size((100, 24))))

    def backup_with_clear(self, out: StringIO, reset_exit: int) -> None:
        def backup_run(_args: object) -> int:
            report.start_stage(self.applied.name)
            report.print_stage(self.applied)
            return 0

        commands = failed_unit(UNIT)
        if reset_exit:
            commands[reset(UNIT)] = CompletedProcess(reset(UNIT), reset_exit, "", self.reset_error)
        host = FakeHost(commands=commands, files={
            str(UNIT_DIR / UNIT): "[Service]\nExecStart=/usr/bin/python3 -m gideon backup run\n",
            str(UNIT_DIR / Path(UNIT).with_suffix(".timer")): "[Timer]\nOnCalendar=daily\n",
        })
        err = StringIO()
        with (
            patch("gideon.host.backup.run_backup_run", side_effect=backup_run),
            redirect_stdout(out), redirect_stderr(err),
        ):
            code = main(("backup", "run"), host=host)
        self.assertEqual((code, err.getvalue()), (reset_exit, ""))
        self.assertEqual([argv for argv, _, _ in host.runs], [show(UNIT), reset(UNIT)])

    def test_backup_clear_row_precedes_the_final_verdict_on_success_and_failure(self) -> None:
        for reset_exit, symbol, state, title in (
            (0, "√", "ok", "√ backup taken in"),
            (1, "×", "refuse", "× backup run stopped at unit"),
        ):
            with self.subTest(reset_exit=reset_exit):
                out = FakeTerminal()
                self.backup_with_clear(out, reset_exit)
                screen = Screen(out.getvalue())
                self.assertEqual(screen.partial, "")
                unit_index, = [
                    i for i, line in enumerate(screen.lines) if line.startswith(f"  {symbol} {unitstate.STAGE} ")
                ]
                panel_index, = [i for i, line in enumerate(screen.lines) if line.startswith("┌")]
                self.assertTrue(screen.lines[0].startswith(f"  √ {self.applied.name} "))
                self.assertGreater(unit_index, 0)
                self.assertLess(unit_index, panel_index)
                self.assertEqual(screen.lines[unit_index].split()[:3], [symbol, unitstate.STAGE, state])
                self.assertNotRegex(screen.lines[unit_index], r"  \d+s$")
                self.assertFalse(any(f" {unitstate.STAGE} " in frame for frame in screen.frames))
                unit_text = " ".join(" ".join(screen.lines[unit_index:panel_index]).split())
                self.assertIn(UNIT, unit_text)
                if reset_exit:
                    self.assertIn(f"Fix: Run sudo systemctl reset-failed {UNIT}.", unit_text)
                self.assertIn(title, screen.lines[panel_index])
                self.assertIn(f"exit {reset_exit}", screen.lines[panel_index])
                self.assertTrue(screen.lines[-1].startswith("└") and screen.lines[-1].endswith("┘"))

    def test_backup_clear_keeps_the_plain_rows_on_a_pipe(self) -> None:
        for reset_exit, unit_row in (
            (0, f"unit: ok — cleared an earlier run's failed state for {UNIT}"),
            (1, f"unit: refuse — could not clear the failed state of {UNIT}: {self.reset_error} "
                f"Fix: Run sudo systemctl reset-failed {UNIT}."),
        ):
            with self.subTest(reset_exit=reset_exit):
                out = StringIO()
                self.backup_with_clear(out, reset_exit)
                self.assertEqual(out.getvalue(), f"{report.stage_line(self.applied)}\n{unit_row}\n")


class Activity(unittest.TestCase):
    def test_known_states_and_unreadable_activity(self) -> None:
        active: Mapping[str, bool] = {
            "active": True, "activating": True, "reloading": True, "deactivating": True,
            "maintenance": True, "refreshing": True, "inactive": False, "failed": False,
        }
        argv = show(UNIT)
        for state, expected in active.items():
            with self.subTest(state=state):
                host = FakeHost(commands={argv: CompletedProcess(argv, 0, f"{state}\n", "")})
                self.assertEqual(unitstate.active_state(host, UNIT), state)
                self.assertIs(unitstate.is_active(host, UNIT), expected)
        for result in (CompletedProcess(argv, 1, "activating", ""), CompletedProcess(argv, 0, "", "")):
            with self.subTest(result=result):
                host = FakeHost(commands={argv: result})
                self.assertIsInstance(unitstate.is_active(host, UNIT), Problem)
        host = FakeHost()
        with patch.object(host, "run", side_effect=OSError("fictitious execution error")):
            self.assertIsInstance(unitstate.is_active(host, UNIT), Problem)
