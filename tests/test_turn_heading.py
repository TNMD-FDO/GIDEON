"""The versioned heading reader over recorded lines."""

import ast
import sys
import unittest
from pathlib import Path

from test_host_import_boundary import absolute_targets
from test_turn_citation import fictitious_hit
from test_turn_legs import turn_fixture

from gideon.turn import heading
from gideon.turn.citation import TagReader, TextPiece


def opaque_line(text: str) -> str:
    reader = TagReader((fictitious_hit(),))
    return "".join(piece.text if isinstance(piece, TextPiece) else "\0" for piece in reader.feed(text) + reader.finish())


class TurnHeading(unittest.TestCase):
    def test_heading_rule_and_recorded_lines(self) -> None:
        fixture = turn_fixture("heading-rule.json")
        self.assertEqual(heading.HEADING_RULE, fixture["version"])
        for case in fixture["cases"]:
            with self.subTest(case=case["name"]):
                result = heading.read_heading(opaque_line(case["line"]))
                span = tuple(case["number_span"]) if case["number_span"] is not None else None
                expected = heading.Heading(case["shape"], span) if case["shape"] is not None else None
                self.assertEqual(result, expected)
                self.assertEqual(heading.can_close_heading(opaque_line(case["open_text"])), case["can_close"])
                expected_repr = "None" if expected is None else f"Heading(shape={case['shape']!r}, number_span={span!r})"
                self.assertEqual(repr(result), expected_repr)

    def test_heading_imports_only_the_standard_library(self) -> None:
        assert heading.__file__ is not None
        path = Path(heading.__file__)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target in absolute_targets(node, path):
                    with self.subTest(line=node.lineno, target=target):
                        self.assertIn(target.partition(".")[0], sys.stdlib_module_names)
