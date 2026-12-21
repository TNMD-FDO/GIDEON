"""Terminal row layout and line buffering over in-memory streams."""

import io
import os
import re
import string
import sys
import unittest
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import (
    AbstractContextManager,
    contextmanager,
    nullcontext,
    redirect_stderr,
    redirect_stdout,
    suppress,
)
from functools import partial
from threading import Event, Thread, current_thread
from unittest.mock import Mock, call, patch

from gideon.host import report, style, sysio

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


def assert_safe_screen(case: unittest.TestCase, raw: str, *, plain: str = "", live: bool = False) -> None:
    """Check generated characters against the terminal alphabet."""
    visible = strip_sgr(raw)
    if live:
        visible = visible.replace("\r", "").replace("\x1b[K", "")
    unsafe = set(Counter(visible) - Counter(plain)) - _SAFE_CHARACTERS
    case.assertFalse(unsafe, f"Characters outside the terminal alphabet: {sorted(unsafe)!r}")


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
    copier: Callable[[str], None] | None = None,
) -> Iterator[None]:
    """Route styled stdout and stderr to fixture terminals of the same width."""

    environment = {"TERM": "xterm"} if colour else {"TERM": "xterm", "NO_COLOR": "1"}
    with (
        redirect_stdout(stdout), redirect_stderr(stderr),
        patch("os.get_terminal_size", return_value=os.terminal_size((width, 24))),
        style.styled_output(plain=False, environment=environment, foreign_stdout=False, bound=fixture_bound, copier=copier),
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
        assert_safe_screen(self, drawn, plain=plain)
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


class CopiedOutput(unittest.TestCase):
    """The copy preserves the same text as an unstyled run."""

    def assert_plain_copy(self, emit: Callable[[], None]) -> str:
        plain = io.StringIO()
        copied: list[str] = []
        screen: list[str] = []
        with patch.object(report, "_installed_form", True):
            with redirect_stdout(plain), redirect_stderr(plain):
                emit()
            with terminal_output(FakeTerminal(sink=screen), FakeTerminal(102, sink=screen), copier=copied.append):
                emit()
        self.assertEqual("".join(copied), plain.getvalue())
        return "".join(screen)

    def test_copies_rows_on_both_streams_and_a_flushed_fragment_once(self) -> None:
        def emit() -> None:
            report.print_stage(_STAGE)
            print("Fictitious diagnostic.", file=sys.stderr)
            print("Fictitious unfinished ", end="", flush=True)
            sys.stdout.write("line")

        raw = self.assert_plain_copy(emit)
        self.assertIn("√", strip_sgr(raw))
        self.assertTrue(raw.endswith("Fictitious unfinished line"))

    def test_copies_the_rows_and_next_steps_held_for_success_and_refusal_panels(self) -> None:
        def emit(code: int) -> None:
            stage = report.StageResult("sample", code == 0, "The fictitious check finished.",
                                       "Retry the fictitious check." if code else "")
            with style.live_run("fixture", "sampled", (stage.name,), clock=lambda: 0.0, threaded=False) as run:
                report.start_stage(stage.name)
                report.print_stage(stage)
                print(report.next_step(_COMMAND_PATH))
                run.finish(code)

        for code in (0, 1):
            with self.subTest(code=code):
                raw = self.assert_plain_copy(partial(emit, code))
                self.assertIn(f"exit {code}", strip_sgr(raw))
                self.assertIn("Next: gideon fixture inspect-rows", strip_sgr(raw))
                if code:
                    self.assertIn("refused, below", raw)

    def test_copies_folded_checks_and_does_not_repeat_replayed_checks(self) -> None:
        fold = style.Fold("Fictitious summary:", _COMMAND_PATH)
        folded = "fixture folded: pass — The fictitious folded check passed."
        replayed = "fixture replayed: pass — The fictitious replayed check passed."

        def emit() -> None:
            with style.live_run("fixture", "sampled", ("collect", "compare"), clock=lambda: 0.0, threaded=False) as run:
                report.start_stage("collect")
                with run.nested(fold=fold):
                    print(folded)
                    print(f"{fold.summary_label} One check finished.")
                report.print_stage(report.StageResult("collect", True, "The fictitious collection passed.", ""))
                report.start_stage("compare")
                with run.nested(fold=fold):
                    print(replayed)
                report.print_stage(report.StageResult("compare", True, "The fictitious comparison passed.", ""))
                run.finish(0)

        visible = strip_sgr(self.assert_plain_copy(emit))
        self.assertIn("1 check: 1 pass", visible)
        self.assertNotIn("The fictitious folded check passed.", visible)
        self.assertIn("The fictitious replayed check passed.", visible)

    def test_copies_a_nested_next_step_that_the_panel_omits(self) -> None:
        def emit() -> None:
            with style.live_run("fixture", "sampled", ("sample",), clock=lambda: 0.0, threaded=False) as run:
                report.start_stage("sample")
                with run.nested(omit_next="apply"):
                    print(report.next_step("apply"))
                    print(report.next_step(_COMMAND_PATH))
                report.print_stage(report.StageResult("sample", True, "The fictitious sample passed.", ""))
                run.finish(0)

        visible = strip_sgr(self.assert_plain_copy(emit))
        self.assertNotIn("Next: gideon apply", visible)
        self.assertIn("Next: gideon fixture inspect-rows", visible)

    def test_copies_plain_blocks_whether_drawing_succeeds_or_falls_back(self) -> None:
        def fault(*_: object) -> str:
            raise ValueError("Fictitious block drawing fault.")

        def emit() -> None:
            style.draw_block(("Fictitious plain heading.",), lambda *_: "Fictitious drawn heading.")
            style.draw_block(("Fictitious fallback heading.",), fault)

        self.assertEqual(self.assert_plain_copy(emit), "Fictitious drawn heading.\nFictitious fallback heading.\n")

    def test_copies_a_row_once_when_drawing_raises(self) -> None:
        with patch.object(style, "draw_row", side_effect=ValueError("Fictitious row drawing fault.")):
            raw = self.assert_plain_copy(lambda: report.print_stage(_STAGE))
        self.assertEqual(raw, report.stage_line(_STAGE) + "\n")

    def test_foreign_and_ineligible_stdout_are_copied_without_drawing(self) -> None:
        text = report.stage_line(_STAGE) + "\n"
        environment = {"TERM": "xterm"}
        for stdout, foreign in ((FakeTerminal(), True), (io.StringIO(), False)):
            with self.subTest(foreign=foreign):
                copied: list[str] = []
                with (
                    redirect_stdout(stdout), redirect_stderr(FakeTerminal(102)),
                    style.styled_output(
                        plain=False, environment=environment, foreign_stdout=foreign, bound=fixture_bound, copier=copied.append,
                    ),
                ):
                    self.assertIsNot(sys.stdout, stdout)
                    self.assertIsNone(style.styled_stdout())
                    self.assertEqual(sys.stdout.write(text), len(text))
                self.assertEqual(stdout.getvalue(), text)
                self.assertEqual("".join(copied), text)

    def test_plain_mode_copies_both_streams_without_drawing(self) -> None:
        stdout, stderr = FakeTerminal(), FakeTerminal(102)
        text = report.stage_line(_STAGE) + "\n"
        diagnostic = "Fictitious diagnostic\n"
        copied: list[str] = []
        with (
            redirect_stdout(stdout), redirect_stderr(stderr),
            style.styled_output(
                plain=True, environment={"TERM": "xterm"}, foreign_stdout=False, bound=fixture_bound, copier=copied.append,
            ),
        ):
            self.assertIsNot(sys.stdout, stdout)
            self.assertIsNot(sys.stderr, stderr)
            self.assertIsNone(style.styled_stdout())
            sys.stdout.write(text)
            sys.stderr.write(diagnostic)
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), (text, diagnostic))
        self.assertEqual("".join(copied), text + diagnostic)

    def test_a_failed_copy_pipe_preserves_the_screen_and_result(self) -> None:
        def render(copier: Callable[[str], None] | None) -> tuple[int, str]:
            stdout, stderr = FakeTerminal(), FakeTerminal(102)
            with (
                terminal_output(stdout, stderr, copier=copier),
                style.live_run("fixture", "sampled", (_STAGE.name,), clock=lambda: 0.0, threaded=False) as run,
            ):
                report.start_stage(_STAGE.name)
                report.print_stage(_STAGE)
                print("Fictitious final line.")
                code = run.finish(7)
            return code, stdout.getvalue()

        baseline = render(None)
        reader, writer = os.pipe()
        os.close(reader)
        try:
            with sysio.plain_copy({sysio._PLAIN_COPY_FD: str(writer)}) as copier:
                assert copier is not None
                self.assertEqual(render(copier), baseline)
        finally:
            with suppress(OSError):
                os.close(writer)
        self.assertEqual(baseline[0], 7)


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
        assert_safe_screen(self, raw, live=True)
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

    def test_stage_updates_keep_the_line_clock_and_count_until_the_closing_row(self) -> None:
        updates = (
            report.StageResult("compare", True, "Compared the first example.", ""),
            report.StageResult("compare", True, "Compared the second example.", ""),
        )
        with (
            terminal_output(self.stdout, self.stderr),
            style.live_run("fixture", "sampled", self.stages, clock=lambda: self.now, threaded=False) as run,
        ):
            report.start_stage("compare")
            for elapsed, update in zip((4, 7), updates, strict=True):
                self.now = float(elapsed)
                style.print_stage_update(update)
                frame = Screen("".join(self.sink)).partial
                self.assertIn(" compare ", frame)
                self.assertIn("1/2", frame)
                self.assertTrue(frame.endswith(f"  {elapsed}s"), frame)
            self.now = 11.0
            report.print_stage(report.StageResult("compare", True, "Finished the example comparison.", ""))
            run.finish(0)

        screen = self.assert_screen()
        expected = "".join(drawn_output(report.stage_line(update), 100) for update in updates)
        self.assertEqual(screen.lines[:len(updates)], strip_sgr(expected).splitlines())
        closing = screen.lines[len(updates)]
        self.assertIn("Finished the example comparison.", closing)
        self.assertTrue(closing.endswith("  11s"), closing)

    def test_stage_update_uses_the_normal_row_without_an_armed_run(self) -> None:
        update = report.StageResult("compare", True, "Compared the example.", "")
        plain = report.stage_line(update) + "\n"
        with terminal_output(self.stdout, self.stderr):
            style.print_stage_update(update)
        self.assertEqual(self.stdout.getvalue(), drawn_output(plain, 100))

        for armed in (False, True):
            with self.subTest(armed=armed):
                out = io.StringIO()
                with (
                    redirect_stdout(out),
                    style.live_run("fixture", "sampled", self.stages, threaded=False, enabled=armed) as run,
                ):
                    report.start_stage("compare")
                    style.print_stage_update(update)
                    run.finish(0)
                self.assertEqual(out.getvalue(), plain)

    def test_interrupted_stage_update_leaves_the_closing_row_timed(self) -> None:
        update = report.StageResult("compare", True, "Compared the example.", "")
        with (
            terminal_output(self.stdout, self.stderr),
            style.live_run("fixture", "sampled", self.stages, clock=lambda: self.now, threaded=False) as run,
        ):
            report.start_stage("compare")
            with patch.object(report, "print_stage", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                style.print_stage_update(update)
            self.now = 9.0
            report.print_stage(update)
            run.finish(0)
        closing = self.assert_screen().lines[0]
        self.assertTrue(closing.endswith("  9s"), closing)

    def test_a_refusal_holds_its_stage_and_count_through_two_later_stages(self) -> None:
        stages = ("collect", "compare", "release", "record")
        for detail in ("Fictitious comparison failed.", "Fictitious comparison failed.\tExample diagnostic."):
            refused = report.StageResult("compare", False, detail, "Retry the example comparison.")
            with (
                self.subTest(detail=detail), terminal_output(self.stdout, self.stderr),
                style.live_run("fixture", "sampled", stages, clock=lambda: self.now, threaded=False) as run,
            ):
                self.sink.clear()
                self.now = 0.0
                report.start_stage("collect")
                report.print_stage(report.StageResult("collect", True, "Collected the examples.", ""))
                report.start_stage(refused.name)
                report.print_stage(refused)
                for name, elapsed in (("release", 4.0), ("record", 7.0)):
                    report.start_stage(name)
                    self.now += elapsed
                    run.tick()
                    report.print_stage(report.StageResult(name, True, "Finished the example step.", ""))
                run.finish(1)

            screen = Screen("".join(self.sink))
            self.assertEqual(screen.partial, "")
            title, = [line for line in screen.lines if line.startswith("┌")]
            self.assertIn("× fixture stopped at compare", title)
            for name, elapsed in (("release", 4), ("record", 7)):
                frames = [frame for frame in screen.frames if f" {name} " in frame]
                self.assertTrue(frames, name)
                self.assertTrue(all("1/4" in frame for frame in frames), frames)
                row, = [line for line in screen.lines if line.startswith(f"  √ {name} ")]
                self.assertTrue(row.endswith(f"  {elapsed}s"), row)
            if "\t" in detail:
                self.assertIsNone(report.read_row(report.stage_line(refused)))
                self.assertIn(report.stage_line(refused), screen.lines)

    def test_later_refusal_is_held_once_alongside_the_first_refusal(self) -> None:
        release = report.Row(
            "stage", name="release", state="refuse", detail="The fictitious release failed.",
            fix="Retry the example release.",
        )
        with (
            terminal_output(self.stdout, self.stderr),
            style.live_run(
                "fixture", "sampled", (*self.stages, release.name), clock=lambda: self.now, threaded=False,
            ) as run,
        ):
            for row in (self.refused, release):
                report.start_stage(row.name)
                print(report.write_row(row))
            run.finish(1, stopped_at="fixture unit")

        screen = self.assert_screen()
        title, = [line for line in screen.lines if line.startswith("┌")]
        self.assertIn("× fixture stopped at compare", title)
        panel_index = screen.lines.index(title)
        self.assertEqual(sum("refused, below" in line for line in screen.lines[:panel_index]), 2)
        for row in (self.refused, release):
            self.assert_refusal_once(screen, row)


    def test_repeated_starts_use_the_next_place_even_after_a_skipped_row(self) -> None:
        stages = ("scan", "scan", "compare", "scan", "record")
        steps = (
            ("scan", "skipped", 0), ("scan", "ok", 1), ("compare", "ok", 2),
            ("scan", "ok", 3), ("scan", "refuse", 4), ("clear", "ok", 4),
            ("record", "ok", 4), ("clear", "ok", 5),
        )
        for width in (40, 80, 120, 220):
            for colour in (False, True):
                with (
                    self.subTest(width=width, colour=colour),
                    terminal_output(self.stdout, self.stderr, width=width, colour=colour),
                    style.live_run("fixture", "sampled", stages, clock=lambda: self.now, threaded=False) as run,
                ):
                    self.sink.clear()
                    for name, state, done in steps:
                        report.start_stage(name)
                        self.now += 2.0
                        run.tick()
                        frame = Screen("".join(self.sink)).partial
                        self.assertIn(f" {name} ", frame)
                        self.assertTrue(frame.endswith(f"{done}/{len(stages)}  2s"), frame)
                        print(report.write_row(report.Row("stage", name=name, state=state, detail="Example scan.")))
                    run.finish(0)

                screen = self.assert_screen(width)
                rows = [line for line in screen.lines if line.endswith("  2s")]
                self.assertEqual(len(rows), len(steps))
                self.assertNotIn("refused, below", "\n".join(screen.lines))
                self.assertIn("√ sampled in", screen.lines[-2])

    def test_second_occurrence_refusal_holds_its_place_and_verdict(self) -> None:
        stages = ("scan", "compare", "scan", "record")
        refusal = report.StageResult("scan", False, "The example scan failed.", "Retry the example scan.")
        with (
            terminal_output(self.stdout, self.stderr),
            style.live_run("fixture", "sampled", stages, threaded=False) as run,
        ):
            for name in stages[:2]:
                report.start_stage(name)
                report.print_stage(report.StageResult(name, True, "Example passed.", ""))
            report.start_stage(refusal.name)
            report.print_stage(refusal)
            report.start_stage("record")
            report.print_stage(report.StageResult("record", True, "Example recorded.", ""))
            run.finish(1, stopped_at="fixture unit")

        screen = self.assert_screen()
        self.assertIn("× fixture stopped at scan", "\n".join(screen.lines))
        self.assertTrue(any(" record " in frame and "2/4" in frame for frame in screen.frames))
        self.assert_refusal_once(screen, read_row(report.stage_line(refusal)))

    def test_nested_rows_leave_the_parent_stage_running(self) -> None:
        refusal = report.StageResult("compare", False, "The nested example differed.", "Retry the nested example.")
        diagnostic = report.refusal("fixture scan", "The nested example stopped.", "Check the example.")
        unreadable = "compare: refuse — Fixture diagnostic\twith a tab."
        next_step = report.next_step(_COMMAND_PATH)
        for width in (40, 80, 120, 220):
            for colour in (False, True):
                with (
                    self.subTest(width=width, colour=colour),
                    terminal_output(self.stdout, self.stderr, width=width, colour=colour),
                    style.live_run("fixture", "sampled", self.stages, clock=lambda: self.now, threaded=False) as run,
                ):
                    self.sink.clear()
                    self.now = 0.0
                    self.assertTrue(run.drawing)
                    report.start_stage("compare")
                    with run.nested():
                        for elapsed, write in enumerate((
                            lambda: report.print_stage(refusal),
                            lambda: print(unreadable),
                            lambda: print(diagnostic, file=sys.stderr),
                        ), start=3):
                            self.now = float(elapsed)
                            report.start_stage("collect")
                            write()
                            frame = Screen("".join(self.sink)).partial
                            self.assertIn(" compare ", frame)
                            self.assertTrue(frame.endswith(f"1/2  {elapsed}s"), frame)
                        print(next_step)
                    self.now = 11.0
                    report.print_stage(report.StageResult("compare", True, "The parent example passed.", ""))
                    report.start_stage("clear")
                    report.print_stage(report.StageResult("clear", True, "The example cleared.", ""))
                    run.finish(0)

                raw = "".join(self.sink)
                self.assertEqual(raw.count(unreadable + "\n"), 1)
                self.assertEqual(31 in sgr_codes(raw), colour)
                assert_safe_screen(self, raw, plain=unreadable, live=True)
                self.sink[:] = [raw.replace("\t", "")]
                screen = self.assert_screen(width)
                row, problem = (
                    strip_sgr(drawn_output(line, width, colour=colour)).splitlines()
                    for line in (report.stage_line(refusal), diagnostic)
                )
                expected = [*row, unreadable.replace("\t", ""), *problem]
                self.assertEqual(screen.lines[:len(expected)], expected)
                self.assertTrue(screen.lines[len(expected)].endswith("  11s"))
                self.assertTrue(any(" clear " in frame and "2/2" in frame for frame in screen.frames))
                panel = screen.lines[next(i for i, line in enumerate(screen.lines) if line.startswith("┌")):]
                self.assertNotIn(refusal.detail, " ".join(panel))
                self.assert_refusal_once(screen, read_row(report.stage_line(refusal)))
                self.assertIn(next_step, " ".join(line.strip("│ ") for line in panel))

    def test_nested_restore_chain_keeps_its_other_steps_in_the_panel_or_plain_fallback(self) -> None:
        for width in (40, 80, 120, 220):
            for colour in (False, True):
                for installed, sudo in ((True, False), (False, True), (False, False)):
                    report.set_installed_form(installed)
                    provision = (
                        f"{report.command('host provision', sudo=sudo)} (the first provision's "
                        "mode flags), because this set records no gideon ids"
                    )
                    apply, promote, backup = (
                        report.command(path, sudo=sudo) for path in ("apply", "index promote fixture", "backup run --full")
                    )
                    for opening in ((), (provision,)):
                        chain = report.write_row(
                            report.Row("next", command=", then ".join((*opening, apply, promote, backup))),
                        )
                        steps = (*opening, promote, backup)
                        for fault in (False, True):
                            with (
                                self.subTest(width=width, colour=colour, installed=installed, sudo=sudo,
                                             reason=bool(opening), fault=fault),
                                terminal_output(self.stdout, self.stderr, width=width, colour=colour),
                                patch.object(style, "draw_panel", side_effect=ValueError("Fixture panel fault."))
                                if fault else nullcontext(),
                                style.live_run("fixture", "sampled", self.stages, threaded=False) as run,
                            ):
                                self.sink.clear()
                                report.start_stage("compare")
                                with run.nested(omit_next="apply"):
                                    before = len(self.sink)
                                    print(chain)
                                    self.assertEqual(len(self.sink), before)
                                run.finish(0)

                            screen = self.assert_screen(width)
                            expected = [report.write_row(report.Row("next", command=step)) for step in steps]
                            if fault:
                                self.assertEqual(screen.lines, expected)
                            else:
                                body = [line.strip("│ ") for line in screen.lines[1:-1]]
                                self.assertEqual(" ".join(body), " ".join(expected))
                                if width == 40 and opening:
                                    self.assertGreater(
                                        next(i for i, line in enumerate(body[1:], start=1)
                                             if line.startswith(report.NEXT_LABEL)), 1,
                                    )

    def test_nested_next_omits_only_the_whole_command(self) -> None:
        apply = report.command("apply")
        steps = (
            f"{apply} --fixture-option",
            f"{apply}, because the example needs it.",
            f"{apply} (only after the example check).",
            f"{apply}, then check the example.",
        )
        with (
            terminal_output(self.stdout, self.stderr),
            style.live_run("fixture", "sampled", self.stages, threaded=False) as run,
            run.nested(omit_next="apply"),
        ):
            print(report.next_step("apply"))
            for step in steps:
                print(report.write_row(report.Row("next", command=step)))
        self.assertEqual(self.assert_screen().lines, [
            report.write_row(report.Row("next", command=step)) for step in steps
        ])

    def test_nested_exit_restores_the_previous_stage_and_omission(self) -> None:
        next_step = report.next_step("apply")
        for failure in (None, RuntimeError("fixture fault"), KeyboardInterrupt()):
            with (
                self.subTest(failure=failure), terminal_output(self.stdout, self.stderr),
                style.live_run("fixture", "sampled", self.stages, clock=lambda: self.now, threaded=False) as run,
            ):
                self.sink.clear()
                self.now = 0.0
                report.start_stage("compare")
                with run.nested(omit_next="apply"):
                    try:
                        with run.nested(omit_next="fixture review"):
                            if failure is not None:
                                raise failure
                    except (RuntimeError, KeyboardInterrupt) as caught:
                        self.assertIs(caught, failure)
                    print(next_step)
                    style.print_stage_update(report.StageResult("compare", True, "The nested example passed.", ""))
                    print(next_step)
                print(next_step)
                self.now = 11.0
                report.print_stage(report.StageResult("compare", True, "The parent example passed.", ""))
                run.finish(0)

            screen = self.assert_screen()
            self.assertFalse(screen.lines[0].endswith("  11s"))
            self.assertTrue(screen.lines[1].endswith("  11s"))
            self.assertEqual(sum(next_step in line for line in screen.lines), 1)

    def test_inert_nested_run_echoes_the_original_chain(self) -> None:
        out = io.StringIO()
        chain = report.next_step("apply") + f", then {report.command('backup run --full')}"
        with (
            redirect_stdout(out),
            style.live_run("fixture", "sampled", self.stages, threaded=False) as run,
            run.nested(omit_next="apply"),
        ):
            self.assertFalse(run.drawing)
            print(chain)
            run.finish(0)
        self.assertEqual(out.getvalue(), chain + "\n")


    def test_fold_counts_all_check_states_and_keeps_visible_rows_whole(self) -> None:
        fold = style.Fold("Fixture summary:", _COMMAND_PATH)
        checks = (
            "fixture pass: pass — The example passed.",
            "fixture inert: inert — The example was inert.",
            "fixture warn: warn — Check the example. Fix: Read the fixture.",
            "fixture refuse: refuse — The check refused. Fix: Retry the fixture.",
            "fixture control: pass — Fictitious detail\twith a tab.",
            "fixture other: blocked — This state is outside the fold.",
        )
        for width in (40, 80, 120, 220):
            for colour in (False, True):
                with (
                    self.subTest(width=width, colour=colour),
                    terminal_output(self.stdout, self.stderr, width=width, colour=colour),
                    style.live_run("fixture", "sampled", self.stages, clock=lambda: 0.0, threaded=False) as run,
                ):
                    self.sink.clear()
                    report.start_stage("collect")
                    with run.nested(fold=fold):
                        print(*checks, f"{fold.summary_label} Six example rows.", sep="\n")
                    report.print_stage(report.StageResult("collect", True, "The original example detail.", ""))
                    report.start_stage("compare")
                    report.print_stage(report.StageResult("compare", True, "The next example detail.", ""))
                    run.finish(0)

                raw = "".join(self.sink)
                self.assertEqual(raw.count(checks[4] + "\n"), 1)
                assert_safe_screen(self, raw, plain=checks[4], live=True)
                self.sink[:] = [raw.replace("\t", "")]
                screen = self.assert_screen(width)
                before = strip_sgr(drawn_output("\n".join(checks[2:4]), width, colour=colour)).splitlines()
                after = strip_sgr(drawn_output(checks[5], width, colour=colour)).splitlines()
                expected = [*before, checks[4].replace("\t", ""), *after]
                self.assertEqual(screen.lines[:len(expected)], expected)
                timed = [line for line in screen.lines if line.endswith("  0s")]
                self.assertEqual([line.split()[1] for line in timed], list(self.stages))
                readable = " ".join(" ".join(line.removesuffix("  0s") for line in screen.lines[len(expected):]).split())
                summary = f"5 checks: 2 pass, 1 inert, 1 warn, 1 refuse · {report.command(_COMMAND_PATH)} lists them"
                self.assertIn(summary, readable)
                self.assertIn("The next example detail.", readable)
                self.assertNotIn("The original example detail.", readable)
                self.assertNotIn(fold.summary_label, readable)

    def test_folded_refusal_counts_one_check_and_keeps_the_parent_fix_in_the_panel(self) -> None:
        fold = style.Fold("Fixture summary:", _COMMAND_PATH)
        for width in (40, 80, 120, 220):
            for colour in (False, True):
                with (
                    self.subTest(width=width, colour=colour),
                    terminal_output(self.stdout, self.stderr, width=width, colour=colour),
                    style.live_run("fixture", "sampled", self.stages, clock=lambda: 0.0, threaded=False) as run,
                ):
                    self.sink.clear()
                    report.start_stage(self.refused.name)
                    with run.nested(fold=fold):
                        print("fixture check: refuse — The specimen failed. Fix: Retry the sample.")
                        print(f"{fold.summary_label} One failed check.")
                    print(report.write_row(self.refused))
                    run.finish(1)

                screen = self.assert_screen(width)
                top = next(index for index, line in enumerate(screen.lines) if line.startswith("┌"))
                self.assertIn("× fixture stopped at compare", screen.lines[top])
                before = " ".join(" ".join(line.removesuffix("  0s") for line in screen.lines[:top]).split())
                self.assertIn("1 check: 1 refuse · refused, below", before)
                self.assertIn("The specimen failed. Fix: Retry the sample.", before)
                self.assertNotIn(self.refused.detail, before)
                self.assert_refusal_once(screen, self.refused)

    def test_unfinished_fold_replays_untimed_rows_in_order_on_every_exit(self) -> None:
        fold = style.Fold("Fixture summary:", _COMMAND_PATH)
        checks = ("first example: pass — The first passed.", "second example: inert — The second was inert.")
        stage = report.StageResult("collect", True, "The original example detail.", "")
        for width in (40, 80, 120, 220):
            for colour in (False, True):
                for failure in (None, RuntimeError("fixture fault"), KeyboardInterrupt()):
                    with (
                        self.subTest(width=width, colour=colour, failure=failure),
                        terminal_output(self.stdout, self.stderr, width=width, colour=colour),
                        style.live_run("fixture", "sampled", self.stages, clock=lambda: 0.0, threaded=False) as run,
                    ):
                        self.sink.clear()
                        report.start_stage(stage.name)
                        try:
                            with run.nested(fold=fold):
                                before = len(self.sink)
                                print(*checks, sep="\n")
                                self.assertEqual(len(self.sink), before)
                                if failure is not None:
                                    raise failure
                        except (RuntimeError, KeyboardInterrupt) as caught:
                            self.assertIs(caught, failure)
                        report.print_stage(stage)
                        run.finish(0)

                    screen = self.assert_screen(width)
                    expected = strip_sgr(drawn_output("\n".join(checks), width, colour=colour)).splitlines()
                    self.assertEqual(screen.lines[:len(expected)], expected)
                    self.assertTrue(screen.lines[len(expected)].endswith("  0s"))
                    self.assertIn(stage.detail, "\n".join(screen.lines[len(expected):]))
                    self.assertNotIn("2 checks:", "\n".join(screen.lines))

    def test_empty_fold_prints_the_summary_and_keeps_the_stage_detail(self) -> None:
        fold = style.Fold("Fixture summary:", _COMMAND_PATH)
        summary = f"{fold.summary_label} No checks ran."
        with (
            terminal_output(self.stdout, self.stderr),
            style.live_run("fixture", "sampled", self.stages, clock=lambda: 0.0, threaded=False) as run,
        ):
            report.start_stage("collect")
            with run.nested(fold=fold):
                print(summary)
            report.print_stage(report.StageResult("collect", True, "The original example detail.", ""))
            run.finish(0)
        screen = self.assert_screen()
        self.assertEqual(screen.lines[0], summary)
        self.assertIn("The original example detail.", screen.lines[1])

    def test_folded_stage_drawing_fault_prints_its_original_plain_line(self) -> None:
        fold = style.Fold("Fixture summary:", _COMMAND_PATH)
        check = "fixture check: pass — The example passed."
        stage = report.StageResult("collect", True, "The original example detail.", "")
        draw = style.draw_row

        def draw_with_fault(
            row: report.Row, width: int, *, colour: bool, bound: style.CommandBound, elapsed: float | None = None,
        ) -> str:
            if row.name == stage.name:
                raise ValueError("fixture row layout failed")
            return draw(row, width, colour=colour, bound=bound, elapsed=elapsed)

        with (
            terminal_output(self.stdout, self.stderr),
            patch.object(style, "draw_row", side_effect=draw_with_fault),
            style.live_run("fixture", "sampled", self.stages, clock=lambda: 0.0, threaded=False) as run,
        ):
            report.start_stage(stage.name)
            with run.nested(fold=fold):
                print(check)
                print(f"{fold.summary_label} One example check.")
            report.print_stage(stage)
            run.finish(0)
        screen = self.assert_screen()
        self.assertEqual(screen.lines[:-2], [
            *strip_sgr(drawn_output(check, 100)).splitlines(), report.stage_line(stage),
        ])

    def test_inert_fold_prints_all_checks_and_the_summary(self) -> None:
        out = io.StringIO()
        fold = style.Fold("Fixture summary:", _COMMAND_PATH)
        lines = ("fixture check: pass — The example passed.", f"{fold.summary_label} One check.")
        with (
            redirect_stdout(out),
            style.live_run("fixture", "sampled", self.stages, threaded=False) as run,
            run.nested(fold=fold),
        ):
            print(*lines, sep="\n")
        self.assertEqual(out.getvalue().splitlines(), list(lines))

    def test_heading_fits_or_wraps_above_the_stage_under_way(self) -> None:
        short = "Fixture: ok — a heading"
        long = " ".join(("The example heading has several words",) * 4)
        for width in (40, 80, 120, 220):
            for colour in (False, True):
                with (
                    self.subTest(width=width, colour=colour),
                    terminal_output(self.stdout, self.stderr, width=width, colour=colour),
                    style.live_run("fixture", "sampled", self.stages, clock=lambda: 0.0, threaded=False) as run,
                ):
                    self.sink.clear()
                    report.start_stage("collect")
                    run.heading(short)
                    run.heading(long)
                    current = Screen("".join(self.sink))
                    self.assertIn(" collect ", current.partial)
                    report.print_stage(report.StageResult("collect", True, "The example passed.", ""))
                    run.finish(0)

                screen = self.assert_screen(width)
                cap = min(width, 100)
                self.assertEqual(current.lines[0], f"── {short} " + "─" * (cap - len(short) - 4))
                self.assertEqual(" ".join(current.lines[1:]), long)
                self.assertTrue(all(len(line) <= cap for line in current.lines))
                raw = "".join(self.sink)
                self.assertIn(f"\x1b[1m{short}\x1b[0m", raw)
                self.assertIn("\x1b[2m──\x1b[0m", raw)
                self.assertTrue(all(" collect " in frame for frame in screen.frames))

    def test_heading_is_silent_without_its_screen_or_on_a_drawing_fault(self) -> None:
        with (
            redirect_stdout(self.stdout),
            style.live_run("fixture", "sampled", self.stages, enabled=False) as inert,
        ):
            inert.heading("An inert fixture heading")
        with terminal_output(self.stdout, self.stderr):
            unarmed = style.LiveRun(style.styled_stdout(), "fixture", "sampled", self.stages,
                                   clock=lambda: 0.0, threaded=False)
            unarmed.heading("The fixture is not armed")
            with (
                style.live_run("fixture", "sampled", self.stages, threaded=False) as run,
                patch.object(style, "_terminal_width", side_effect=ValueError("fixture drawing failed")),
            ):
                run.heading("The fixture cannot be drawn")
        self.assertEqual(self.stdout.getvalue(), "")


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
    def test_redraw_thread_keeps_drawing_inside_a_nested_block(self) -> None:
        sink: list[str] = []
        stdout, stderr = TickTerminal(sink), FakeTerminal(102, sink=sink)
        with (
            terminal_output(stdout, stderr),
            style.live_run("fixture", "sampled", (_STAGE.name,)) as run,
        ):
            with run.nested():
                report.start_stage("nested fixture")
            report.start_stage(_STAGE.name)
            with run.nested():
                stdout.ready.clear()
                self.assertTrue(stdout.ready.wait(3), "the daemon did not draw inside the nested block")
            report.print_stage(_STAGE)
            run.finish(0)
        screen = Screen("".join(sink))
        self.assertTrue(screen.frames)
        self.assertTrue(all(f" {_STAGE.name} " in frame for frame in screen.frames))
        self.assertEqual(screen.partial, "")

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
                    assert_safe_screen(self, "".join(sink), live=True)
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


class StatusLayouts(unittest.TestCase):
    def test_fact_rows_align_or_stack_as_a_group_and_keep_the_fix_command_whole(self) -> None:
        command = f"sudo python3 -m gideon {_COMMAND_PATH}"
        facts = (
            style.FactRow(report.Tone.FAILING, "fixture service", "Unavailable", f"Run {command}, then retry."),
            style.FactRow(None, "fixture", "Available"),
            style.FactRow(None, "", "An unnamed fact"),
        )
        for width, aligned in ((80, True), (36, False)):
            for colour in (True, False):
                with self.subTest(width=width, colour=colour):
                    drawn = style.draw_fact_rows(facts, width, colour=colour, bound=fixture_bound)
                    rows = [strip_sgr(line) for line in drawn]
                    self.assertTrue(rows[0].startswith("× fixture service"))
                    self.assertIn("\x1b[2mfixture service\x1b[0m", drawn[0])
                    self.assertEqual(any(31 in sgr_codes(line) for line in drawn if "Unavailable" in line), colour)
                    fix = next(line for line in rows if "Fix:" in line)
                    if aligned:
                        available = next(line for line in rows if "Available" in line)
                        detail_column = rows[0].index("Unavailable")
                        self.assertEqual(available.index("Available"), detail_column)
                    else:
                        self.assertEqual(rows[:2], ["× fixture service", "    Unavailable"])
                        self.assertEqual(rows[-3:-1], ["  fixture", "    Available"])
                        detail_column = rows[1].index("Unavailable")
                    self.assertEqual(fix.index("Fix:"), detail_column)
                    self.assertTrue(any(command in line for line in rows))
                    self.assertEqual(rows[-1], "  An unnamed fact")

    def test_fact_name_wraps_under_its_first_character(self) -> None:
        fact = style.FactRow(report.Tone.ATTENTION, "fixture name with several words", "Read the fixture")
        lines = style.draw_fact_rows((fact,), 20, colour=False, bound=fixture_bound)
        self.assertEqual(strip_sgr("\n".join(lines)).splitlines(), [
            "! fixture name with", "  several words", "    Read the fixture",
        ])

    def test_page_right_text_moves_and_wraps_at_the_edge(self) -> None:
        page = style.PageEntry(report.Tone.FAILING, "Fixture page", "silenced, firing 30m", "Fixture summary", "/fixture")
        for width, right_lines in ((64, ("silenced, firing 30m",)), (28, ("silenced, firing 30m",)),
                                   (19, ("silenced, firing", "30m"))):
            with self.subTest(width=width):
                drawn = style.draw_page_entry(page, width, colour=True, bound=fixture_bound)
                rows = [strip_sgr(line) for line in drawn]
                self.assertTrue(rows[0].startswith("× Fixture page"))
                self.assertIn("\x1b[1mFixture page\x1b[0m", drawn[0])
                for i, line in enumerate(right_lines, start=int(width != 64)):
                    self.assertTrue(rows[i].endswith(line))
                    self.assertEqual(len(rows[i]), width)
                    self.assertIn(f"\x1b[2m{line}\x1b[0m", drawn[i])
                self.assertEqual(rows[-2:], ["  Fixture summary", "  Runbook: /fixture"])
                self.assertTrue(all(len(row) <= width for row in rows))

    def test_long_runbook_path_moves_whole_under_its_label(self) -> None:
        path = "/fixture/docs/runbooks/sample-service.md"
        page = style.PageEntry(report.Tone.FAILING, "Fixture page", runbook=f"{path} §4")
        for width, expected in (
            (60, [f"  Runbook: {path} §4"]),
            (46, ["  Runbook:", f"  {path} §4"]),
            (42, ["  Runbook:", f"  {path}", "  §4"]),
        ):
            with self.subTest(width=width):
                lines = style.draw_page_entry(page, width, colour=False, bound=fixture_bound)
                self.assertEqual([strip_sgr(line) for line in lines[1:]], expected)

    def test_panel_refuses_a_control_character_in_its_edge(self) -> None:
        for title, right in (("Fixture\x07", ""), ("Fixture", "right\ntext")):
            with self.subTest(title=title, right=right), self.assertRaises(ValueError):
                style.draw_panel(title, right, ("Fixture body",), 40, report.Tone.NEUTRAL, colour=False)

    def test_page_omits_missing_parts_and_uses_summary_as_missing_title(self) -> None:
        for heading, summary, runbook, expected in (
            ("", "Fixture summary", "/fixture", ("× Fixture summary", "  Runbook: /fixture")),
            ("Fixture page", "", "/fixture", ("× Fixture page", "  Runbook: /fixture")),
            ("Fixture page", "Fixture summary", "", ("× Fixture page", "  Fixture summary")),
        ):
            with self.subTest(heading=heading, summary=summary, runbook=runbook):
                page = style.PageEntry(report.Tone.FAILING, heading, summary=summary, runbook=runbook)
                lines = style.draw_page_entry(page, 40, colour=False, bound=fixture_bound)
                self.assertEqual(tuple(map(strip_sgr, lines)), expected)
                self.assertIn(f"\x1b[1m{heading or summary}\x1b[0m", lines[0])

    def test_neutral_panel_title_is_bold_with_colour(self) -> None:
        panel = style.draw_panel("Fixture heading", "", ("Fixture body",), 40, report.Tone.NEUTRAL, colour=True)
        self.assertIn("\x1b[1mFixture heading\x1b[0m", panel.splitlines()[0])


class DrawnBlocks(unittest.TestCase):
    def test_live_run_without_outcome_prints_refusal_and_next_without_a_verdict(self) -> None:
        out, err = FakeTerminal(), FakeTerminal(102)
        failed = report.StageResult("fixture scan", False, "Fixture scan stopped.", "Inspect the fixture.")
        next_line = report.next_step(_COMMAND_PATH)
        with (
            terminal_output(out, err),
            style.live_run("fixture", stages=(failed.name,), threaded=False, clock=lambda: 0.0) as run,
        ):
            report.start_stage(failed.name)
            report.print_stage(failed)
            print(next_line)
            before = Screen(out.getvalue())
            shown = " ".join(" ".join(before.lines).split())
            self.assertIn(failed.detail, shown)
            self.assertIn(f"Fix: {failed.fix}", shown)
            self.assertIn(next_line, shown)
            self.assertEqual(run.finish(1), 1)
        after = Screen(out.getvalue())
        self.assertEqual(after.lines, before.lines)
        self.assertEqual(after.partial, "")

    def test_draw_block_preserves_each_unfinished_fragment_above_the_block(self) -> None:
        for name, flush in (("stdout", False), ("stdout", True), ("stderr", True)):
            with self.subTest(stream=name, flush=flush):
                sink: list[str] = []
                out, err = FakeTerminal(sink=sink), FakeTerminal(102, sink=sink)
                with (
                    terminal_output(out, err),
                    style.live_run("fixture", stages=("fixture read",), threaded=False, clock=lambda: 0.0),
                ):
                    report.start_stage("fixture read")
                    stream = getattr(sys, name)
                    print("Fixture prompt", end="", file=stream, flush=flush)
                    print(" still open", end="", file=stream)
                    style.draw_block(("Plain fixture",), lambda *_: "Drawn fixture\nFixture body")
                screen = Screen("".join(sink))
                self.assertEqual(screen.lines, ["Fixture prompt still open", "Drawn fixture", "Fixture body"])
                self.assertEqual(screen.partial, "")

    def test_draw_block_fallback_and_unstyled_output_are_plain(self) -> None:
        plain = ("Fixture heading", "Fixture check: ok — all well")

        def fault(*_: object) -> str:
            raise ValueError("Fixture drawing failed")

        out, err = FakeTerminal(), FakeTerminal(102)
        with terminal_output(out, err, colour=False):
            style.draw_block(plain, fault)
        self.assertEqual(out.getvalue(), "\n".join(plain) + "\n")

        pipe = io.StringIO()
        with redirect_stdout(pipe):
            style.draw_block(plain, lambda *_: "Drawn fixture")
        self.assertEqual(pipe.getvalue(), out.getvalue())


class TerminalWindow(unittest.TestCase):
    def test_each_dimension_has_its_own_fallback(self) -> None:
        terminal = FakeTerminal()
        for measured, expected in (
            ((133, 39), (133, 39)), ((0, 39), (80, 39)),
            ((133, 0), (133, 24)), ((0, 0), (80, 24)), (None, (80, 24)),
        ):
            with self.subTest(measured=measured):
                size = os.terminal_size(measured) if measured is not None else None
                with patch("os.get_terminal_size", return_value=size, side_effect=OSError if size is None else None):
                    self.assertEqual(style.terminal_window(terminal), style.Window(*expected))


class TonelessPanel(unittest.TestCase):
    def test_title_is_bold_and_frame_uses_colour_when_enabled(self) -> None:
        title, body = "Fictitious command", "Fictitious key labels."
        for colour in (True, False):
            with self.subTest(colour=colour):
                panel = style.draw_panel(title, "", (body,), 40, colour=colour)
                top, middle, bottom = strip_sgr(panel).splitlines()
                self.assertEqual(len(top), len(middle))
                self.assertEqual(len(middle), len(bottom))
                self.assertIn(title, top)
                self.assertIn(body, middle)
                self.assertIn(style.sgr(title, style.BOLD), panel)
                self.assertEqual(style.CYAN in sgr_codes(panel), colour)
                if colour:
                    self.assertTrue(all(style.CYAN in sgr_codes(line) for line in panel.splitlines()))
                else:
                    self.assertEqual(sgr_codes(panel), [style.BOLD, 0])
                assert_safe_screen(self, panel)


class BlockedRead:
    """Release a fixture read explicitly and join its worker during cleanup."""

    def __init__(self) -> None:
        self.started = Event()
        self.release = Event()
        self.worker: Thread | None = None

    def __call__(self) -> int:
        self.worker = current_thread()
        self.started.set()
        if not self.release.wait(3):
            raise TimeoutError("fixture read was not released")
        return 2

    def finish(self) -> None:
        self.release.set()
        if not self.started.wait(3) or self.worker is None:
            raise AssertionError("fixture read did not start")
        self.worker.join(3)
        if self.worker.is_alive():
            raise AssertionError("fixture read did not finish")


class SpinnerWait(unittest.TestCase):
    def setUp(self) -> None:
        self.out = FakeTerminal()

    def assert_erased(self) -> Screen:
        raw = self.out.getvalue()
        self.assertTrue(raw.endswith("\r\x1b[K"))
        screen = Screen(raw)
        self.assertEqual(screen.partial, "")
        assert_safe_screen(self, raw, live=True)
        return screen

    def blocked_read(self) -> BlockedRead:
        read = BlockedRead()
        self.addCleanup(read.finish)
        return read

    def test_result_and_raised_work_both_erase_the_line(self) -> None:
        for read, expected in ((Mock(return_value=7), 7), (Mock(side_effect=OSError("fixture read")), None)):
            with self.subTest(expected=expected):
                self.out = FakeTerminal()
                result = style.spinner_wait(self.out, read, "Reading fixture status", timeout=2, colour=True)
                self.assertEqual(result, expected)
                read.assert_called_once_with()
                self.assert_erased()

    def test_thread_start_failure_erases_the_line(self) -> None:
        read = Mock()
        with patch.object(style.Thread, "start", side_effect=RuntimeError("fixture thread unavailable")):
            self.assertIsNone(style.spinner_wait(self.out, read, "Reading fixture status", timeout=2, colour=True))
        read.assert_not_called()
        self.assert_erased()

    def test_timeout_erases_and_late_worker_never_writes(self) -> None:
        read = self.blocked_read()
        self.assertIsNone(style.spinner_wait(self.out, read, "Reading fixture status", timeout=0.02, colour=True))
        self.assert_erased()
        writes = list(self.out.writes)
        read.finish()
        assert read.worker is not None
        self.assertTrue(read.worker.daemon)
        self.assertEqual(self.out.writes, writes)

    def test_interrupt_erases_the_visible_frame_and_propagates(self) -> None:
        read = self.blocked_read()
        write = self.out.write

        def interrupt(text: str) -> int:
            count = write(text)
            if len(self.out.writes) == 1:
                raise KeyboardInterrupt
            return count

        with patch.object(self.out, "write", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            style.spinner_wait(self.out, read, "Reading fixture status", timeout=2, colour=True)
        self.assertTrue(self.assert_erased().frames)

    def test_write_failure_does_not_discard_the_read_result(self) -> None:
        read = self.blocked_read()
        write = self.out.write

        def fail_first_write(text: str) -> int:
            count = write(text)
            if len(self.out.writes) == 1:
                read.release.set()
                raise OSError("fixture write failed")
            return count

        with patch.object(self.out, "write", side_effect=fail_first_write):
            self.assertEqual(style.spinner_wait(self.out, read, "Reading fixture status", timeout=2, colour=True), 2)
        self.assert_erased()

    def test_frames_fit_a_narrow_window(self) -> None:
        read = self.blocked_read()
        width = 12
        write = self.out.write

        def release_after_two_frames(text: str) -> int:
            count = write(text)
            if len(self.out.writes) == 2:
                read.release.set()
            return count

        with (
            patch("os.get_terminal_size", return_value=os.terminal_size((width, 24))),
            patch.object(self.out, "write", side_effect=release_after_two_frames),
        ):
            self.assertEqual(style.spinner_wait(
                self.out, read, "Reading a long fixture status", timeout=2, colour=True,
            ), 2)
        frames = self.assert_erased().frames
        self.assertGreaterEqual(len(frames), 2)
        self.assertTrue(all(0 < len(frame) <= width for frame in frames))
