"""The GIDEON wordmark cascade and its one-line fallback."""

import unittest
from functools import partial

from test_style import FakeTerminal, assert_safe_screen, sgr_codes, strip_sgr

from gideon.host import style, wordmark


class Wordmarks(unittest.TestCase):
    def test_size_and_encoding_boundaries(self) -> None:
        indent, gap = wordmark._INDENT, wordmark._GAP
        dimensions: dict[int, tuple[int, int]] = {
            number: (max(len(indent + balance + gap + name) for balance, name in mark), len(mark))
            for number, mark in wordmark._MARKS
        }
        cases = (
            (6, 0, 0, 6, 3), (6, -1, 0, 3, 3), (6, 0, -1, 3, 3),
            (3, 0, 0, 3, 3), (3, -1, 0, 2, 2), (3, 0, -1, 2, 2),
            (2, 0, 0, 2, 2), (2, -1, 0, None, None), (2, 0, -1, None, None),
        )
        for number, width_delta, row_delta, utf8, ascii_only in cases:
            width, height = dimensions[number]
            for encoding, expected in (("utf-8", utf8), ("cp1252", ascii_only)):
                columns, rows = width + width_delta, height + row_delta
                with self.subTest(columns=columns, rows=rows, encoding=encoding):
                    terminal = FakeTerminal()
                    terminal.encoding = encoding
                    picked = wordmark.pick(columns, rows, can_encode=partial(style.can_encode, terminal), colour=True)
                    self.assertEqual(None if picked is None else picked.number, expected)
                    if picked is not None:
                        drawn = "\n".join(picked.lines)
                        self.assertTrue(style.can_encode(terminal, drawn))
                        assert_safe_screen(self, drawn)
                        self.assertLessEqual(len(picked.lines), rows)
                        self.assertLessEqual(max(len(strip_sgr(line)) for line in picked.lines), columns)

    def test_balance_and_name_have_independent_styling_and_keep_their_widths(self) -> None:
        indent, gap = wordmark._INDENT, wordmark._GAP
        for number, stored in wordmark._MARKS:
            plain = tuple(indent + balance + gap + name for balance, name in stored)
            width = max(map(len, plain))
            for colour in (True, False):
                with self.subTest(mark=number, colour=colour):
                    picked = wordmark.pick(width, len(stored), can_encode=lambda text: True, colour=colour)
                    assert picked is not None
                    self.assertEqual(tuple(map(strip_sgr, picked.lines)), plain)
                    assert_safe_screen(self, "\n".join(picked.lines))
                    for drawn, (balance, _) in zip(picked.lines, stored, strict=True):
                        start_of_name = len(style.sgr(balance, style.YELLOW if colour else None)) + len(indent + gap)
                        self.assertEqual(sgr_codes(drawn[:start_of_name]), [style.YELLOW, 0] if colour else [])
                        self.assertCountEqual(
                            sgr_codes(drawn[start_of_name:]),
                            [style.BOLD, style.CYAN, 0, 0] if colour else [style.BOLD, 0],
                        )

    def test_header_with_and_without_a_hostname(self) -> None:
        version = "9999.0-fixture"
        for hostname, expected in ((None, f"GIDEON {version}"), ("fictitious-host", f"GIDEON {version} · fictitious-host")):
            with self.subTest(hostname=hostname):
                header = wordmark.header(version, hostname)
                self.assertEqual(header, expected)
                assert_safe_screen(self, header)
