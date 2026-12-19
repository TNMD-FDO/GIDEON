"""Window layout and attention verdicts for the command menu."""

import unittest
from functools import partial
from itertools import product
from pathlib import Path
from unittest.mock import patch

from test_style import FakeTerminal, assert_safe_screen, sgr_codes, strip_sgr

from gideon.cli import build_parser
from gideon.host import menuscreen, startscreen, style, wordmark

_ENTRIES = tuple(entry for situation in startscreen.SITUATIONS for entry in situation.entries)
_STATUS_NUMBER = next(number for number, entry in enumerate(_ENTRIES, 1) if entry.path == "status")
_ENCODINGS = ("utf-8", "cp1252")


def wrapped_rows(lines: tuple[str, ...], columns: int) -> list[str]:
    rows: list[str] = []
    for drawn in lines:
        line = strip_sgr(drawn)
        rows.extend(line[start:start + columns] for start in range(0, max(1, len(line)), columns))
    return rows


class Layout(unittest.TestCase):
    def setUp(self) -> None:
        parser = build_parser()
        self.purposes = {entry.path: parser.command_help(entry.path) for entry in _ENTRIES}

    def compose(self, columns: int, rows: int, encoding: str) -> menuscreen.Opening:
        terminal = FakeTerminal()
        terminal.encoding = encoding
        screen = menuscreen.compose(
            startscreen.SITUATIONS, self.purposes, style.Window(columns, rows), root=Path("/opt/gideon"),
            version="9999.0-fixture", hostname="fictitious-host", colour=True,
            can_encode=partial(style.can_encode, terminal),
        )
        assert_safe_screen(self, "\n".join(screen.lines))
        return screen

    def test_window_layout_table(self) -> None:
        for columns, rows, two_columns, utf8, ascii_only in (
            (40, 24, False, None, None), (80, 24, False, None, None),
            (99, 40, False, 6, 3), (100, 40, False, 6, 3), (109, 30, False, None, None),
            (110, 30, True, 6, 3), (120, 30, True, 6, 3),
            (120, 45, False, 6, 3), (160, 14, True, None, None), (220, 60, False, 6, 3),
        ):
            for encoding, mark in zip(_ENCODINGS, (utf8, ascii_only), strict=True):
                with self.subTest(columns=columns, rows=rows, encoding=encoding):
                    screen = self.compose(columns, rows, encoding)
                    self.assertEqual((screen.mark, screen.two_columns), (mark, two_columns))
                    self.assertEqual(screen.status_number, _STATUS_NUMBER)
                    visible = strip_sgr("\n".join(screen.lines))
                    for purpose in self.purposes.values():
                        self.assertEqual(purpose in visible, columns >= 100 and not two_columns, purpose)
                    if two_columns:
                        left = startscreen.SITUATIONS[0].heading
                        right = startscreen.SITUATIONS[3].heading
                        self.assertTrue(any(line.startswith(left) and line.endswith(right) for line in visible.splitlines()))

    def test_a_wordmark_preserves_a_fitting_layout_across_windows(self) -> None:
        for columns, rows, encoding in product(range(40, 221), (14, 24, 30, 31, 40, 45, 60), _ENCODINGS):
            with self.subTest(columns=columns, rows=rows, encoding=encoding):
                screen = self.compose(columns, rows, encoding)
                with patch.object(wordmark, "pick", return_value=None):
                    baseline = self.compose(columns, rows, encoding)
                self.assertEqual(screen.two_columns, baseline.two_columns)
                verdict = menuscreen.verdict(None, _STATUS_NUMBER, columns, colour=True)
                prompt_and_verdict = (*verdict, menuscreen.PROMPT, "")
                assert_safe_screen(self, "\n".join(prompt_and_verdict))
                if len(wrapped_rows((*baseline.lines, *prompt_and_verdict), columns)) <= rows:
                    self.assertLessEqual(len(wrapped_rows((*screen.lines, *prompt_and_verdict), columns)), rows)
                if columns >= 100:
                    self.assertTrue(all(len(strip_sgr(line)) <= columns for line in (*screen.lines, *prompt_and_verdict)))

    def test_narrow_windows_keep_the_commands_whole_and_the_verdict_at_the_bottom(self) -> None:
        narrow = self.compose(40, 24, "utf-8")
        lines = [strip_sgr(line) for line in narrow.lines]
        for entry in _ENTRIES:
            with self.subTest(entry=entry):
                command = f"gideon {entry.path} {entry.hint}".rstrip()
                self.assertTrue(any(line.endswith(command) for line in lines), command)
        screen = self.compose(80, 24, "utf-8")
        verdict = menuscreen.verdict(None, screen.status_number, 80, colour=True)
        assert_safe_screen(self, "\n".join((*verdict, menuscreen.PROMPT)))
        visible = wrapped_rows((*screen.lines, *verdict, menuscreen.PROMPT), 80)[-24:]
        self.assertEqual(visible[-2:], [
            f"? box status: could not check · choose {_STATUS_NUMBER} to see why", menuscreen.PROMPT,
        ])


class Verdict(unittest.TestCase):
    def test_exact_verdicts_and_their_colours(self) -> None:
        for count, text, code in (
            (None, "? box status: could not check · choose 7 to see why", style.YELLOW),
            (0, "√ nothing needs attention", style.GREEN),
            (1, "× 1 needs attention · choose 7 to read it", style.RED),
            (2, "× 2 need attention · choose 7 to read them", style.RED),
        ):
            for colour in (True, False):
                with self.subTest(count=count, colour=colour):
                    line, = menuscreen.verdict(count, 7, 80, colour=colour)
                    self.assertEqual(strip_sgr(line), text)
                    self.assertEqual(sgr_codes(line), [code, 0] if colour else [])
                    assert_safe_screen(self, line)

    def test_unknown_verdict_reserves_enough_rows_for_each_count(self) -> None:
        for columns in range(20, 221):
            unknown = menuscreen.verdict(None, _STATUS_NUMBER, columns, colour=False)
            assert_safe_screen(self, "\n".join(unknown))
            for count in (0, 1, 2, 12, 120):
                with self.subTest(columns=columns, count=count):
                    lines = menuscreen.verdict(count, _STATUS_NUMBER, columns, colour=False)
                    assert_safe_screen(self, "\n".join(lines))
                    self.assertLessEqual(len(wrapped_rows(lines, columns)), len(wrapped_rows(unknown, columns)))
                    self.assertTrue(all(line.startswith("  ") for line in lines[1:]))
