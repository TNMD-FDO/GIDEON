"""The versioned lean reader over recorded answers."""

import ast
import sys
import unittest
from pathlib import Path

from test_host_import_boundary import absolute_targets
from test_turn_legs import turn_fixture

from gideon.turn import lean
from gideon.turn.citation import TagReader
from gideon.turn.quotes import opaque_sentence_text


class TurnLean(unittest.TestCase):
    def test_lean_rule_and_recorded_answers(self) -> None:
        fixture = turn_fixture("lean-rule.json")
        self.assertEqual(lean.LEAN_RULE, fixture["version"])
        for case in fixture["cases"]:
            reader = lean.LeanReader()
            tags = TagReader(())
            for position, sentence in enumerate(case["sentences"], start=1):
                with self.subTest(case=case["name"], sentence=position):
                    text = opaque_sentence_text((*tags.feed(sentence["text"]), *tags.finish()))
                    self.assertEqual(reader.read(
                        text, opens_line=sentence["opens_line"], opens_paragraph=sentence["opens_paragraph"],
                    ), sentence["shape"])
                    self.assertNotIn(text, repr(reader))

    def test_lean_imports_only_the_standard_library(self) -> None:
        assert lean.__file__ is not None
        path = Path(lean.__file__)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target in absolute_targets(node, path):
                    with self.subTest(line=node.lineno, target=target):
                        self.assertIn(target.partition(".")[0], sys.stdlib_module_names)
