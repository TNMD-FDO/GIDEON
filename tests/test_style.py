"""Terminal row layout and line buffering over in-memory streams."""

import io
import os
import re
import string
import sys
import unittest
from collections import Counter
from collections.abc import Iterator
from contextlib import (
    AbstractContextManager,
    contextmanager,
    nullcontext,
    redirect_stderr,
    redirect_stdout,
)
from threading import Event, Thread, current_thread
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


class Screen:
    """Replay the terminal's carriage returns, erases, and newlines."""

    def __init__(self, raw: str) -> None:
        self.frames: list[str] = []
        self.lines: list[str] = []
        line, column = "", 0
        for part in re.split(r"(\r|\x1b\[K|\n)", strip_sgr(raw)):
            if part == "\r":
                if line:
                    self.frames.append(line)
                column = 0
            elif part == "\x1b[K":
                line = line[:column]
            elif part == "\n":
                self.lines.append(line)
                line, column = "", 0
            elif part:
                line = line[:column] + part + line[column + len(part):]
                column += len(part)
        self.partial = line


@contextmanager
def terminal_output(
    stdout: FakeTerminal, stderr: FakeTerminal, *, width: int = 100, colour: bool = True,
) -> Iterator[None]:
    """Route styled stdout and stderr to fixture terminals of the same width."""

    environment = {"TERM": "xterm"} if colour else {"TERM": "xterm", "NO_COLOR": "1"}
    with (
        redirect_stdout(stdout), redirect_stderr(stderr),
        patch("os.get_terminal_size", return_value=os.terminal_size((width, 24))),
        style.styled_output(plain=False, environment=environment, foreign_stdout=False, bound=fixture_bound),
    ):
        yield


def drawn_output(plain: str, width: int, *, colour: bool = True, bound: style.CommandBound = fixture_bound) -> str:
    """Draw the plain run's report rows and keep its other lines as printed."""

    return "".join(
        (style.draw_row(row, width, colour=colour, bound=bound) if (row := report.read_row(line)) else line) + "\n"
        for line in plain.splitlines()
    )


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


class RowTimes(unittest.TestCase):
    def test_elapsed_is_dim_at_the_right_and_detail_wraps_before_it(self) -> None:
        detail = "Compare the example readings before saving the sample result and recording its source."
        row = read_row(report.stage_line(report.StageResult("fixture", True, detail, "")))
        for elapsed, duration in ((38.9, "38s"), (192.8, "3m 12s"), (3723.7, "1h 02m 03s")):
            for colour in (False, True):
                with self.subTest(duration=duration, colour=colour):
                    drawn = style.draw_row(row, 80, colour=colour, bound=fixture_bound, elapsed=elapsed)
                    first, *rest = strip_sgr(drawn).splitlines()
                    before = first.removesuffix(duration)
                    self.assertEqual(len(first), 80)
                    self.assertTrue(before.endswith("  "))
                    self.assertTrue(before.rstrip().endswith(tuple(detail.split())))
                    self.assertIn(f"\x1b[2m{duration}\x1b[0m", drawn)
                    self.assertTrue(rest)
                    self.assertEqual(" ".join([before, *rest]).split(), ["√", row.name, row.state, *detail.split()])

    def test_elapsed_takes_its_own_line_when_the_header_leaves_no_room(self) -> None:
        name = "fixture result name with room"
        row = read_row(report.stage_line(report.StageResult(name, True, "Example detail.", "")))
        drawn = style.draw_row(row, 40, colour=False, bound=fixture_bound, elapsed=3723.5)
        lines = strip_sgr(drawn).splitlines()
        self.assertIn(name, lines[0])
        self.assertEqual(lines[1], "1h 02m 03s".rjust(40))
        self.assertEqual(lines[2].strip(), row.detail)
        self.assertTrue(all(len(line) <= 40 and line == line.rstrip() for line in lines))


class LiveOutput(unittest.TestCase):
    stages = ("collect", "compare")
    refused = report.Row(
        "stage", name="compare", state="failed", detail="The fictitious comparison differed.",
        fix="Retry the example comparison.",
    )

    def setUp(self) -> None:
        self.now = 0.0
        self.sink: list[str] = []
        self.stdout = FakeTerminal(sink=self.sink)
        self.stderr = FakeTerminal(102, sink=self.sink)
        self.addCleanup(report.set_installed_form, report.installed_form())
        report.set_installed_form(True)

    def assert_screen(self, width: int = 100) -> Screen:
        raw = "".join(self.sink)
        screen = Screen(raw)
        self.assertEqual(screen.partial, "")
        self.assertLessEqual(set(strip_sgr(raw).replace("\r", "").replace("\x1b[K", "")), _SAFE_CHARACTERS)
        for line in re.split(r"[\r\n]", raw):
            codes = sgr_codes(line)
            self.assertLessEqual(set(codes), {0, 1, 2} | set(range(30, 38)))
            if codes:
                self.assertEqual(codes[-1], 0)
        for frame in screen.frames:
            self.assertLess(len(frame), min(width, 100), frame)
            self.assertEqual(frame, frame.rstrip())
        return screen

    def assert_refusal_once(self, screen: Screen, row: report.Row) -> None:
        words = " ".join(line.strip("│ ") for line in screen.lines).split()
        readable = " ".join(words)
        self.assertEqual(readable.count(row.detail), 1, readable)
        self.assertEqual(readable.count(f"{report.FIX_LABEL} {row.fix}"), 1, readable)

    def test_frames_timed_rows_and_success_at_each_width(self) -> None:
        for width in (40, 80, 120, 220):
            for colour in (False, True):
                with self.subTest(width=width, colour=colour):
                    self.sink.clear()
                    self.now = 0.0
                    with (
                        terminal_output(self.stdout, self.stderr, width=width, colour=colour),
                        style.live_run(
                            "fixture", "sampled", self.stages, clock=lambda: self.now, threaded=False,
                        ) as run,
                    ):
                        self.now = 4.0
                        for name in (*self.stages, "clear"):
                            report.start_stage(name)
                            self.now += 1.5
                            run.tick()
                            report.print_stage(report.StageResult(name, True, "The example passed.", ""))
                        self.assertEqual(run.finish(0), 0)

                    screen = self.assert_screen(width)
                    self.assertGreaterEqual(len(screen.frames), 6)
                    fractions = [re.search(r"\b(\d+)/(\d+)  ", frame) for frame in screen.frames]
                    self.assertTrue(all(fractions), screen.frames)
                    counts = [int(match[1]) for match in fractions if match]
                    self.assertEqual(counts, sorted(counts))
                    self.assertEqual(set(counts), set(range(len(self.stages) + 1)))
                    self.assertEqual({int(match[2]) for match in fractions if match}, {len(self.stages)})
                    for name, done in zip((*self.stages, "clear"), range(len(self.stages) + 1), strict=True):
                        frames = [frame for frame in screen.frames if f" {name} " in frame]
                        self.assertTrue(frames, name)
                        self.assertTrue(all(f"{done}/{len(self.stages)}" in frame for frame in frames))
                        row, = [line for line in screen.lines if line.startswith(f"  √ {name} ")]
                        self.assertEqual(len(row), min(width, 100))
                        self.assertTrue(row.endswith("  1s"), row)
                    top, bottom = screen.lines[-2:]
                    self.assertIn("√ sampled in 8s", top)
                    self.assertIn("exit 0", top)
                    self.assertTrue(bottom.startswith("└") and bottom.endswith("┘"))
                    self.assertEqual((len(top), len(bottom)), (min(width, 100),) * 2)

    def test_bar_drops_out_before_the_name_is_cut(self) -> None:
        name = "fictitious measurement"
        for width, cut in ((36, False), (24, True)):
            with (
                self.subTest(width=width), terminal_output(self.stdout, self.stderr, width=width),
                style.live_run("fixture", "sampled", (name,), threaded=False) as run,
            ):
                self.sink.clear()
                report.start_stage(name)
                run.finish(0)
            frame, = self.assert_screen(width).frames
            self.assertNotRegex(frame, r"[█░]")
            self.assertTrue(frame.endswith("0/1  0s"), frame)
            shown = frame[4:].split("  ", 1)[0]
            self.assertTrue(name.startswith(shown))
            self.assertEqual(shown == name, not cut)

    def test_panel_keeps_refusals_and_next_steps_at_each_width(self) -> None:
        command = report.command(_COMMAND_PATH)
        refusal = report.Row(
            "stage", name="compare", state="failed", detail=self.refused.detail, fix=command,
        )
        next_steps = (report.next_step(_COMMAND_PATH), report.next_step("fixture review"))
        for width in (40, 80, 120, 220):
            for colour in (False, True):
                for result, held_refusal in ((0, False), (0, True), (1, True)):
                    with (
                        self.subTest(width=width, colour=colour, result=result, held_refusal=held_refusal),
                        terminal_output(self.stdout, self.stderr, width=width, colour=colour),
                        style.live_run("fixture", "sampled", self.stages, threaded=False) as run,
                    ):
                        self.sink.clear()
                        report.start_stage(refusal.name)
                        if held_refusal:
                            print(report.write_row(refusal))
                        before = len(self.sink)
                        print(*next_steps, sep="\n")
                        self.assertEqual(len(self.sink), before)
                        run.finish(result)

                    screen = self.assert_screen(width)
                    top = next(index for index, line in enumerate(screen.lines) if line.startswith("┌"))
                    panel = screen.lines[top:]
                    self.assertTrue(all(len(line) == min(width, 100) for line in panel), panel)
                    self.assertEqual(sum(f"exit {result}" in line for line in panel), 1)
                    self.assertIn("× fixture stopped at compare" if result else "√ sampled in", panel[0])
                    self.assertTrue(panel[-1].endswith("┘"))
                    body = [line.strip("│ ") for line in panel[1:-1]]
                    next_body = [line for line in body if line.startswith(report.NEXT_LABEL)]
                    self.assertEqual(next_body, list(next_steps))
                    drawn = next(text for text in self.sink if strip_sgr(text).startswith("┌"))
                    self.assertIn(31 if result and colour else 32 if colour else 1, sgr_codes(drawn))
                    self.assertIn(f"\x1b[2mexit {result}\x1b[0m", drawn)
                    if held_refusal:
                        self.assertIn("refused, below", "\n".join(screen.lines[:top]))
                        self.assert_refusal_once(screen, refusal)
                        self.assertEqual(body[:4], [refusal.detail, "", f"Fix: {command}", ""])
                        if width == 40 and result:
                            self.assertIn("exit 1", panel[-1])
                        self.assertIn(f"\x1b[36m{command}\x1b[0m" if colour else command, drawn)

    def test_overwide_command_stays_whole_and_uses_an_open_body_line(self) -> None:
        path = f"{_COMMAND_PATH} --fixture-option {'sample-' * 10}value"
        command = report.command(path)
        with (
            terminal_output(self.stdout, self.stderr, width=40),
            style.live_run("fixture", "sampled", self.stages, threaded=False) as run,
        ):
            report.start_stage("compare")
            print(report.next_step(path))
            run.finish(0)

        screen = self.assert_screen(40)
        line, = [line for line in screen.lines if command in line]
        self.assertGreater(len(line), 40)
        self.assertTrue(line.startswith("│ "))
        self.assertTrue(line.endswith(command))

    def test_long_title_wraps_inside_the_panel_and_exit_moves_to_the_bottom(self) -> None:
        title = "× Fictitious collection stopped while comparing the example records"
        for colour in (False, True):
            with self.subTest(colour=colour):
                panel = style.draw_panel(title, "exit 7", ("Example body.",), 40, report.Tone.FAILING, colour=colour)
                top, *body, bottom = strip_sgr(panel).splitlines()
                self.assertEqual(top, f"┌{'─' * 38}┐")
                self.assertIn("exit 7", bottom)
                self.assertEqual(" ".join(line.strip("│ ") for line in body[:-1]), title)
                self.assertEqual(body[-1].strip("│ "), "Example body.")
                self.assertTrue(all(len(line) == 40 for line in (top, *body, bottom)))

    def test_exception_and_interrupt_preserve_the_error_and_restore_next_steps(self) -> None:
        next_steps = (report.next_step(_COMMAND_PATH), report.next_step("fixture review"))
        for failure in (RuntimeError("fixture work failed"), KeyboardInterrupt()):
            with (
                self.subTest(failure=failure), self.assertRaises(type(failure)) as caught,
                terminal_output(self.stdout, self.stderr),
                style.live_run("fixture", "sampled", self.stages, threaded=False),
            ):
                self.sink.clear()
                report.start_stage("compare")
                print(*next_steps, sep="\n")
                raise failure
            self.assertIs(caught.exception, failure)
            screen = self.assert_screen()
            self.assertTrue(screen.frames)
            self.assertEqual(screen.lines, list(next_steps))

    def test_exception_after_a_refusal_has_a_panel_without_an_exit_code(self) -> None:
        refusal = self.refused
        failure = RuntimeError("fixture cleanup failed")
        with (
            self.assertRaises(RuntimeError) as caught, terminal_output(self.stdout, self.stderr),
            style.live_run("fixture", "sampled", self.stages, threaded=False),
        ):
            report.start_stage(refusal.name)
            print(report.write_row(refusal))
            raise failure
        screen = self.assert_screen()
        self.assertIs(caught.exception, failure)
        self.assertIn("× fixture stopped at compare", "\n".join(screen.lines))
        self.assertNotRegex("\n".join(screen.lines), r"\bexit \d")
        self.assert_refusal_once(screen, refusal)

    def test_interrupt_writing_a_short_row_still_shows_the_held_problem(self) -> None:
        write = self.stdout.write
        interrupt = KeyboardInterrupt()

        def interrupt_short(text: str) -> int:
            if "refused, below" in text:
                raise interrupt
            return write(text)

        with (
            self.assertRaises(KeyboardInterrupt) as caught,
            patch.object(self.stdout, "write", side_effect=interrupt_short),
            terminal_output(self.stdout, self.stderr),
            style.live_run("fixture", "sampled", self.stages, threaded=False),
        ):
            report.start_stage(self.refused.name)
            print(report.write_row(self.refused))
        screen = self.assert_screen()
        self.assertIs(caught.exception, interrupt)
        self.assert_refusal_once(screen, self.refused)
        self.assertTrue(screen.lines[0].startswith("┌"))

    def test_panel_fault_restores_every_held_line_in_order(self) -> None:
        first = report.StageResult("collect", False, "The example input differed.", "Retry the example input.")
        next_line = report.next_step(_COMMAND_PATH)
        write = self.stdout.write

        def fail_panel(text: str) -> int:
            if strip_sgr(text).startswith("┌"):
                raise OSError("fixture panel write failed")
            return write(text)

        for fault in (
            patch.object(style, "draw_panel", side_effect=ValueError("fixture panel layout failed")),
            patch.object(self.stdout, "write", side_effect=fail_panel),
        ):
            with (
                self.subTest(fault=fault.attribute), fault, terminal_output(self.stdout, self.stderr),
                style.live_run("fixture", "sampled", self.stages, threaded=False) as run,
            ):
                self.sink.clear()
                print(next_line)
                report.start_stage(first.name)
                report.print_stage(first)
                report.start_stage(self.refused.name)
                print(report.write_row(self.refused))
                run.finish(1)
            screen = self.assert_screen()
            self.assertEqual(screen.lines[-3:], [
                report.stage_line(first), report.write_row(self.refused), next_line,
            ])
            self.assert_refusal_once(screen, read_row(report.stage_line(first)))
            self.assert_refusal_once(screen, self.refused)

    def test_closed_stream_preserves_the_handler_outcome(self) -> None:
        for failure in (None, RuntimeError("fixture handler fault")):
            stdout = FakeTerminal(sink=self.sink)
            raised = self.assertRaises(RuntimeError)
            expected = raised if failure else nullcontext()
            with (
                self.subTest(failure=failure), expected,
                terminal_output(stdout, self.stderr),
                style.live_run("fixture", "sampled", self.stages, threaded=False) as run,
            ):
                self.sink.clear()
                report.start_stage(self.refused.name)
                print(report.write_row(self.refused))
                stdout.close()
                if failure:
                    raise failure
                self.assertEqual(run.finish(1), 1)
            if failure:
                self.assertIs(raised.exception, failure)
            self.assertTrue(stdout.closed)
            self.assertTrue(self.assert_screen().frames)

    def test_unreadable_refusal_prints_whole_and_clear_does_not_change_the_title(self) -> None:
        refusal = report.Row(
            "stage", name=self.refused.name, state="refuse", detail=f"{self.refused.detail} \x07",
            fix=self.refused.fix,
        )
        plain = report.write_row(refusal)
        for clear in (False, True):
            with (
                self.subTest(clear=clear), terminal_output(self.stdout, self.stderr),
                style.live_run("fixture", "sampled", self.stages, threaded=False) as run,
            ):
                self.sink.clear()
                report.start_stage(refusal.name)
                print(plain)
                if clear:
                    report.start_stage("clear")
                    report.print_stage(report.StageResult("clear", True, "The example cleared.", ""))
                run.finish(1)
            raw = "".join(self.sink)
            self.assertEqual(raw.count(plain + "\n"), 1)
            self.assertEqual(raw.count("\x07"), 1)
            self.sink[:] = [raw.replace("\x07", "")]
            screen = self.assert_screen()
            self.assertIn("× fixture stopped at compare", screen.lines[-2])
            self.assertTrue(screen.lines[-1].startswith("└"))
            self.assert_refusal_once(screen, self.refused)

    def test_neighbour_rows_are_drawn_whole_above_the_live_stage(self) -> None:
        model = report.Row("stage", name="fixture model", state="failed", detail="Example model stopped.",
                           fix="Retry the example model.")
        diagnostic = read_row(report.refusal("fixture scan", "Example stderr refusal.", "Inspect the sample."))
        with (
            terminal_output(self.stdout, self.stderr),
            style.live_run("fixture", "sampled", self.stages, clock=lambda: self.now, threaded=False) as run,
        ):
            report.start_stage(self.refused.name)
            print(report.write_row(model))
            print(report.write_row(diagnostic), file=sys.stderr)
            print(report.write_row(self.refused), file=sys.stderr)
            self.now = 38.0
            run.tick()
            report.print_stage(report.StageResult(self.refused.name, True, "Example comparison passed.", ""))
            run.finish(0)
        screen = self.assert_screen()
        expected = "".join(drawn_output(report.write_row(row), 100) for row in (model, diagnostic, self.refused))
        self.assertEqual(screen.lines[:len(expected.splitlines())], strip_sgr(expected).splitlines())
        self.assertTrue(all(" compare " in frame for frame in screen.frames))
        self.assertTrue(any(line.startswith("  √ compare ") and line.endswith("38s") for line in screen.lines))
        self.assert_refusal_once(screen, self.refused)

    def test_flushed_fragment_pauses_ticks_until_newline_or_the_panel(self) -> None:
        for stream_name in ("stdout", "stderr"):
            for newline in (False, True):
                with (
                    self.subTest(stream=stream_name, newline=newline), terminal_output(self.stdout, self.stderr),
                    style.live_run("fixture", "sampled", self.stages, clock=lambda: self.now, threaded=False) as run,
                ):
                    self.sink.clear()
                    report.start_stage("compare")
                    stream = getattr(sys, stream_name)
                    print("Fictitious prompt", end="", file=stream, flush=True)
                    before = len(self.sink)
                    self.now += 1
                    run.tick()
                    self.assertEqual(len(self.sink), before)
                    print(" completed.", end="\n" if newline else "", file=stream)
                    if newline:
                        self.assertTrue(Screen("".join(self.sink)).partial)
                    run.finish(0)
                screen = self.assert_screen()
                self.assertEqual(screen.lines[0], "Fictitious prompt completed.")
                self.assertTrue(screen.lines[1].startswith("┌"))


class TickTerminal(FakeTerminal):
    """Signal when two redraws have reached stdout from the background thread."""

    def __init__(self, sink: list[str]) -> None:
        super().__init__(sink=sink)
        self.main = current_thread()
        self.ticks: list[Thread] = []
        self.ready = Event()

    def write(self, text: str, /) -> int:
        result = super().write(text)
        if current_thread() is not self.main:
            self.ticks.append(current_thread())
            if len(self.ticks) >= 2:
                self.ready.set()
        return result


class RedrawThread(unittest.TestCase):
    def test_real_ticks_and_neighbour_writes_leave_a_clean_screen_on_every_exit(self) -> None:
        for failure in (None, RuntimeError("fixture fault"), KeyboardInterrupt()):
            with self.subTest(failure=failure):
                sink: list[str] = []
                stdout, stderr = TickTerminal(sink), FakeTerminal(102, sink=sink)
                with terminal_output(stdout, stderr):
                    error: BaseException | None = None
                    try:
                        with style.live_run("fixture", "sampled", (_STAGE.name,)) as run:
                            report.start_stage(_STAGE.name)
                            self.assertTrue(stdout.ready.wait(3), "the daemon did not draw twice")
                            print("Fictitious stdout.")
                            print("Fictitious stderr.", file=sys.stderr)
                            stdout.ready.clear()
                            self.assertTrue(stdout.ready.wait(3), "redraws did not continue after output")
                            if failure:
                                raise failure
                            report.print_stage(_STAGE)
                            self.assertEqual(run.finish(0), 0)
                    except (RuntimeError, KeyboardInterrupt) as caught:
                        error = caught
                    self.assertIs(error, failure)
                    screen = Screen("".join(sink))
                    self.assertEqual(screen.lines[:2], ["Fictitious stdout.", "Fictitious stderr."])
                    self.assertEqual(screen.partial, "")
                    self.assertGreaterEqual(len(screen.frames), 3)
                    self.assertTrue(all(" fixture stage " in frame and len(frame) < 100 for frame in screen.frames))
                    self.assertEqual(len(set(stdout.ticks)), 1)
                    worker = stdout.ticks[0]
                    self.assertTrue(worker.daemon)
                    self.assertFalse(worker.is_alive())
                    self.assertLessEqual(
                        set(strip_sgr("".join(sink)).replace("\r", "").replace("\x1b[K", "")), _SAFE_CHARACTERS,
                    )
                    self.assertLessEqual(set(sgr_codes("".join(sink))), {0, 1, 2, 32, 36})

    def test_failed_thread_start_preserves_the_row_and_the_verdict(self) -> None:
        stdout, stderr = FakeTerminal(), FakeTerminal(102)
        with (
            patch.object(style.Thread, "start", side_effect=RuntimeError("fixture thread unavailable")),
            terminal_output(stdout, stderr),
            style.live_run("fixture", "sampled", (_STAGE.name,), clock=lambda: 0.0) as run,
        ):
            report.start_stage(_STAGE.name)
            report.print_stage(_STAGE)
            run.finish(0)
        screen = Screen(stdout.getvalue())
        self.assertEqual(screen.partial, "")
        row = style.draw_row(read_row(report.stage_line(_STAGE)), 100, colour=True, bound=fixture_bound, elapsed=0)
        self.assertEqual(screen.lines[:-2], strip_sgr(row).splitlines())
        self.assertIn("√ sampled in 0s", screen.lines[-2])
