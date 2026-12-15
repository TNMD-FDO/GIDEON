"""Terminal row layout and line buffering over in-memory streams."""

import io
import os
import re
import string
import sys
import unittest
from collections import Counter
from contextlib import AbstractContextManager, redirect_stderr, redirect_stdout
from unittest.mock import Mock, call, patch

from gideon.host import report, style

_SGR = re.compile(r"\x1b\[([0-9]+(?:;[0-9]+)*)m")
_SAFE_CHARACTERS = frozenset(
    string.ascii_letters + string.digits + string.punctuation + " \n√×·—→…›┌┐└┘─│╔╗╚╝═║▀▄█░▒▓"
)
_STAGE = report.StageResult("fixture stage", True, "A sample row for an example run.", "")
_COMMAND_PATH = "fixture inspect-rows"


def fixture_bound(words: tuple[str, ...]) -> int:
    path = tuple(_COMMAND_PATH.split())
    return len(path) if words[:len(path)] == path else 0


def read_row(line: str) -> report.Row:
    row = report.read_row(line)
    assert row is not None
    return row


class FakeTerminal(io.StringIO):
    """Record text and individual writes under a fictitious descriptor."""

    encoding = "utf-8"

    def __init__(self, descriptor: int = 101, *, sink: list[str] | None = None) -> None:
        super().__init__()
        self._descriptor = descriptor
        self.writes: list[str] = [] if sink is None else sink

    def isatty(self) -> bool:
        return True

    def fileno(self) -> int:
        return self._descriptor

    def write(self, text: str, /) -> int:
        count = super().write(text)
        self.writes.append(text)
        return count


def strip_sgr(text: str) -> str:
    return _SGR.sub("", text)


def sgr_codes(text: str) -> list[int]:
    return [int(code) for sequence in _SGR.findall(text) for code in sequence.split(";")]


class DrawnRows(unittest.TestCase):
    def assert_clean_lines(self, drawn: str, width: int, plain: str) -> list[str]:
        visible = strip_sgr(drawn)
        self.assertNotIn("\x1b", visible)
        self.assertLessEqual(set(Counter(visible) - Counter(plain)), _SAFE_CHARACTERS)
        for line in drawn.split("\n"):
            codes = sgr_codes(line)
            self.assertLessEqual(set(codes), {0, 1, 2} | set(range(30, 38)), line)
            if codes:
                self.assertEqual(codes[-1], 0, line)
        lines = visible.split("\n")
        for line in lines:
            self.assertTrue(line)
            self.assertEqual(line, line.rstrip())
            self.assertLessEqual(len(line), min(width, 100), line)
        return lines

    def assert_hanging_indent(self, lines: list[str], column: int) -> None:
        self.assertTrue(lines)
        for line in lines:
            self.assertEqual(len(line) - len(line.lstrip(" ")), column, line)

    def assert_labeled_lines(self, lines: list[str], label: str, column: int) -> None:
        prefix = " " * column + label
        self.assertTrue(lines[0] == prefix or lines[0].startswith(prefix + " "), lines[0])
        if len(lines) > 1:
            self.assert_hanging_indent(lines[1:], len(prefix) + 1)

    def stage_detail_column(self, first: str, row: report.Row, width: int, symbol: str) -> int:
        header = f"  {symbol} {row.name:<19}  "
        if width < 80:
            self.assertEqual(first, header + row.state)
            return 4
        prefix = header + f"{row.state:<8}  "
        self.assertTrue(first.startswith(prefix))
        return len(prefix)

    def test_stage_and_fix_keep_all_words_and_align_at_each_width(self) -> None:
        for state, symbol, tone_code in (
            ("ok", "√", 32),
            ("would declare", "!", 33),
            ("inert", "·", 2),
            ("refuse", "×", 31),
        ):
            name = "example validation stage" if state == "refuse" else "fixture"
            row = report.Row(
                "stage", name=name, state=state,
                detail=(
                    "Read  the sample report fixture-summary beside the example notes, then keep the "
                    "comparison row with the result for the follow-up."
                ),
                fix=(
                    "Retry  the fixture-runner with a fresh example record, then record the result "
                    "beside the sample before moving on."
                ),
            )
            plain = report.write_row(row)
            plain_words = plain.replace(": ", " ", 1).replace(" — ", " ", 1).split()
            for width in (40, 80, 120, 220):
                for colour in (False, True):
                    with self.subTest(state=state, width=width, colour=colour):
                        drawn = style.draw_row(row, width, colour=colour, bound=fixture_bound)
                        lines = self.assert_clean_lines(drawn, width, plain)
                        self.assertEqual(" ".join(lines).split(), [symbol, *plain_words])
                        expected_codes = {0, 1}
                        if colour or tone_code == 2:
                            expected_codes.add(tone_code)
                        self.assertEqual(set(sgr_codes(drawn)), expected_codes)

                        detail_column = self.stage_detail_column(lines[0], row, width, symbol)
                        detail_start = 1 if width < 80 else 0
                        self.assertTrue(lines[detail_start][detail_column:].startswith("Read  the"))
                        fix_prefix = " " * detail_column + f"{report.FIX_LABEL} "
                        fix_start = next(i for i, line in enumerate(lines) if line.startswith(fix_prefix))
                        self.assertTrue(lines[fix_start].startswith(fix_prefix + "Retry  the"))
                        self.assert_hanging_indent(lines[detail_start + 1:fix_start], detail_column)
                        self.assert_labeled_lines(lines[fix_start:], report.FIX_LABEL, detail_column)

    def test_a_name_that_leaves_no_room_sends_the_detail_to_the_next_line(self) -> None:
        detail = "The example answer kept its sources beside the sample question."
        for name_length, below in ((34, False), (35, True), (60, True)):
            with self.subTest(name_length=name_length):
                plain = report.stage_line(report.StageResult("n" * name_length, True, detail, ""))
                lines = style.draw_row(read_row(plain), 80, colour=False, bound=fixture_bound).splitlines()
                if below:
                    self.assertEqual(lines[0], f"  √ {'n' * name_length}  ok")
                    self.assertEqual(lines[1], f"    {detail}")
                else:
                    self.assertEqual(lines[0][50:], "The example answer kept its")

    def test_a_name_wider_than_the_window_wraps_and_keeps_its_state(self) -> None:
        for name, expected in (
            ("example-answer attempt=1 fixture cleanup", [
                "  × example-answer attempt=1 fixture", "    cleanup  refuse", "    The fixture stopped.",
            ]),
            ("example-answer attempt=1 cleanup", [
                "  × example-answer attempt=1 cleanup", "    refuse", "    The fixture stopped.",
            ]),
        ):
            for colour in (False, True):
                with self.subTest(name=name, colour=colour):
                    plain = report.stage_line(report.StageResult(name, False, "The fixture stopped.", ""))
                    drawn = style.draw_row(read_row(plain), 40, colour=colour, bound=fixture_bound)
                    self.assertEqual(self.assert_clean_lines(drawn, 40, plain), expected)

    def test_refusal_fix_and_next_align_and_keep_the_command_at_each_width(self) -> None:
        detail = (
            "The example record was missing during the fictitious validation. "
            "Leave its place in the report open until the example record has been restored."
        )
        for installed, width in ((True, 40), (True, 80), (True, 120), (True, 220), (False, 120)):
            with patch.object(report, "_installed_form", installed):
                command = report.command(_COMMAND_PATH)
                fix = f"Run the fixture using `{command}`, then add the sample result to the example report."
                plain_rows = (
                    report.refusal(_COMMAND_PATH, detail, fix),
                    *report.failure_lines(fix),
                    report.next_step(_COMMAND_PATH),
                )
            for plain in plain_rows:
                row = read_row(plain)
                for colour in (False, True):
                    with self.subTest(kind=row.kind, width=width, colour=colour, installed=installed):
                        drawn = style.draw_row(row, width, colour=colour, bound=fixture_bound)
                        lines = self.assert_clean_lines(drawn, width, plain)
                        expected = plain.split()
                        codes = {0, 1, 36} if colour else {0, 1}
                        if row.kind == "refusal":
                            expected = ["×", *plain.replace(": ", f" {row.state} ", 1).split()]
                            column = self.stage_detail_column(lines[0], row, width, "×")
                            label = report.FIX_LABEL
                            first = next(i for i, line in enumerate(lines) if line.lstrip().startswith(label))
                            detail_start = 1 if width < 80 else 0
                            self.assert_hanging_indent(lines[detail_start + 1:first], column)
                            if colour:
                                codes.add(31)
                        else:
                            column, first = 2, 0
                            label = report.NEXT_LABEL if row.kind == "next" else report.FIX_LABEL
                        self.assert_labeled_lines(lines[first:], label, column)
                        self.assertEqual(" ".join(lines).split(), expected)
                        self.assertEqual(set(sgr_codes(drawn)), codes)
                        marked = f"\x1b[36m{command}\x1b[0m" if colour else command
                        target = marked if row.kind == "next" else f"`{marked}`,"
                        self.assertIn(target, drawn)
                        self.assertIn(f"\x1b[1m{label}\x1b[0m", drawn)

    def test_overwide_next_command_starts_on_its_own_line_and_ignores_the_bound(self) -> None:
        with patch.object(report, "_installed_form", False):
            plain = report.next_step(f"{_COMMAND_PATH} --example-option {'fixture-' * 6}value")
        row = read_row(plain)
        bound = Mock(side_effect=RuntimeError("fixture bound unavailable"))
        drawn = style.draw_row(row, 40, colour=True, bound=bound)
        indent = " " * (2 + len(report.NEXT_LABEL) + 1)
        self.assertEqual(
            drawn.splitlines(),
            [f"  \x1b[1m{report.NEXT_LABEL}\x1b[0m", f"{indent}\x1b[36m{row.command}\x1b[0m"],
        )
        bound.assert_not_called()

    def test_overwide_command_in_a_fix_leaves_the_label_on_its_own_line(self) -> None:
        with patch.object(report, "_installed_form", True):
            command = report.command(f"{_COMMAND_PATH} --example-option {'fixture-' * 5}value")
        plain, = report.failure_lines(f"`{command}`, then finish the example.")
        drawn = style.draw_row(read_row(plain), 40, colour=True, bound=len)
        indent = " " * (2 + len(report.FIX_LABEL) + 1)
        self.assertEqual(drawn.splitlines(), [
            f"  \x1b[1m{report.FIX_LABEL}\x1b[0m",
            f"{indent}`\x1b[36m{command}\x1b[0m`,",
            f"{indent}then finish the example.",
        ])

    def test_command_in_a_detail_keeps_joined_punctuation_and_stays_uncoloured(self) -> None:
        with patch.object(report, "_installed_form", True):
            command = report.command(_COMMAND_PATH)
        detail = f"Read the fixture trace with (`{command}`), then save the sample."
        plain = report.stage_line(report.StageResult("fixture", True, detail, ""))
        drawn = style.draw_row(read_row(plain), 40, colour=True, bound=fixture_bound)
        lines = self.assert_clean_lines(drawn, 40, plain)
        self.assertIn(f"    (`{command}`),", lines)
        self.assertEqual(set(sgr_codes(drawn)), {0, 32})

    def test_bare_prefix_is_one_unit_with_its_joined_punctuation(self) -> None:
        with patch.object(report, "_installed_form", False):
            prefix = report.command()
        plain, = report.failure_lines(f"Read the fixture trace with (`{prefix}`).")
        drawn = style.draw_row(read_row(plain), 40, colour=True, bound=fixture_bound)
        self.assert_clean_lines(drawn, 40, plain)
        self.assertIn(f"       (`\x1b[36m{prefix}\x1b[0m`).", drawn.splitlines())

    def test_character_scan_rejects_a_new_symbol_even_if_it_occurs_in_plain_text(self) -> None:
        with patch.dict(style._TONE_STYLES, {report.Tone.PASSING: ("✓", 32)}):
            plain = report.stage_line(report.StageResult("fixture", True, "The example contains ✓.", ""))
            drawn = style.draw_row(read_row(plain), 80, colour=False, bound=fixture_bound)
        with self.assertRaises(AssertionError):
            self.assert_clean_lines(drawn, 80, plain)


class BufferedRows(unittest.TestCase):
    def setUp(self) -> None:
        self.stdout = FakeTerminal(101)
        self.stderr = FakeTerminal(102)
        self.enterContext(redirect_stdout(self.stdout))
        self.enterContext(redirect_stderr(self.stderr))
        self.terminal_size = self.enterContext(patch(
            "os.get_terminal_size", return_value=os.terminal_size((80, 24)),
        ))
        self.plain = report.stage_line(_STAGE)
        self.row = read_row(self.plain)

    def styled_output(self, bound: style.CommandBound = fixture_bound) -> AbstractContextManager[None]:
        return style.styled_output(plain=False, environment={"TERM": "xterm"}, foreign_stdout=False, bound=bound)

    def drawn_stage(self, width: int = 80) -> str:
        return style.draw_row(self.row, width, colour=True, bound=fixture_bound) + "\n"

    def test_flush_prints_the_prompt_and_only_its_line_continues_plain(self) -> None:
        prompt = "Fixture prompt: "
        with self.styled_output():
            print(prompt, end="", flush=True)
            self.assertEqual(self.stdout.getvalue(), prompt)
            print(self.plain)
            self.assertEqual(self.stdout.getvalue(), f"{prompt}{self.plain}\n")
            report.print_stage(_STAGE)
        self.assertEqual(self.stdout.getvalue(), f"{prompt}{self.plain}\n" + self.drawn_stage())

    def test_leave_writes_a_held_fragment(self) -> None:
        with self.styled_output():
            sys.stdout.write(self.plain)
            self.assertEqual(self.stdout.getvalue(), "")
        self.assertEqual(self.stdout.getvalue(), self.plain)

    def test_several_writes_make_one_drawn_line(self) -> None:
        with self.styled_output():
            for piece in (self.plain[:7], self.plain[7:]):
                self.assertEqual(sys.stdout.write(piece), len(piece))
            self.assertEqual(self.stdout.writes, [])
            sys.stdout.write("\n")
        self.assertEqual(self.stdout.writes, [self.drawn_stage()])

    def test_width_is_read_from_the_stream_for_every_row(self) -> None:
        self.terminal_size.side_effect = [os.terminal_size((40, 24)), os.terminal_size((80, 24))]
        with self.styled_output():
            report.print_stage(_STAGE)
            report.print_stage(_STAGE)
        self.assertEqual(self.terminal_size.call_args_list, [call(self.stdout.fileno())] * 2)
        self.assertEqual(self.stdout.writes, [self.drawn_stage(40), self.drawn_stage(80)])

    def test_zero_width_and_failed_read_fall_back_to_80(self) -> None:
        self.terminal_size.side_effect = [os.terminal_size((0, 24)), OSError("fixture width unavailable")]
        with self.styled_output():
            report.print_stage(_STAGE)
            report.print_stage(_STAGE)
        self.assertEqual(self.stdout.writes, [self.drawn_stage(80)] * 2)

    def test_columns_does_not_override_the_stream_width(self) -> None:
        with patch.dict(os.environ, {"COLUMNS": "40"}), self.styled_output():
            report.print_stage(_STAGE)
        self.assertEqual(self.stdout.writes, [self.drawn_stage(80)])

    def test_a_drawing_fault_writes_each_plain_row(self) -> None:
        plain = (
            self.plain,
            report.refusal(_COMMAND_PATH, "The example failed.", "Retry the example."),
            *report.failure_lines("Retry the example."),
            report.next_step(_COMMAND_PATH),
        )
        with (
            patch.object(style, "draw_row", side_effect=RuntimeError("fixture drawing failure")) as draw,
            self.styled_output(),
        ):
            print(*plain, sep="\n")
        self.assertEqual(draw.call_count, len(plain))
        self.assertEqual(self.stdout.writes, [line + "\n" for line in plain])

    def test_a_fault_in_the_command_bound_writes_each_affected_plain_row(self) -> None:
        fix = f"Run {report.command(_COMMAND_PATH)} again."
        plain = (
            report.stage_line(report.StageResult("fixture", False, "The example failed.", fix)),
            report.refusal(_COMMAND_PATH, "The example failed.", fix),
            *report.failure_lines(fix),
        )
        bound = Mock(side_effect=RuntimeError("fixture bound failure"))
        with self.styled_output(bound):
            print(*plain, sep="\n")
        self.assertEqual(bound.call_count, len(plain))
        self.assertEqual(self.stdout.writes, [line + "\n" for line in plain])

    def test_interleaved_streams_reach_the_shared_sink_in_order(self) -> None:
        sink: list[str] = []
        stdout, stderr = FakeTerminal(111, sink=sink), FakeTerminal(112, sink=sink)
        with redirect_stdout(stdout), redirect_stderr(stderr), self.styled_output():
            report.print_stage(_STAGE)
            print("Fixture diagnostic.", file=sys.stderr)
            report.print_stage(_STAGE)
        self.assertEqual(sink, [self.drawn_stage(), "Fixture diagnostic.\n", self.drawn_stage()])
