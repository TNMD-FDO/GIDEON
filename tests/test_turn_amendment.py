"""Deterministic amendment-search triggers and search text."""

import ast
import sys
import unittest
from pathlib import Path

from gideon.extraction.contract import KEYED_TYPES, OBJECT_TYPES, ExactObject
from gideon.turn import amendment
from gideon.turn.config import RETRIEVAL_CONFIG


class AmendmentSearch(unittest.TestCase):
    def test_trigger_only_for_statutory_types_anywhere_in_the_extraction(self) -> None:
        expected = {"statute", "appendix_statute", "bare_section"}
        self.assertEqual(amendment.TRIGGER_TYPES, expected)
        self.assertLessEqual(expected, set(OBJECT_TYPES))
        cap = RETRIEVAL_CONFIG["exact_object_cap"]
        assert isinstance(cap, int)
        leading = tuple(ExactObject("caption", index * 10, index * 10 + 8, f"Name{index:04d}") for index in range(cap + 1))
        self.assertFalse(amendment.triggered(()))
        for object_type in OBJECT_TYPES:
            with self.subTest(object_type=object_type):
                start = leading[-1].end + 1
                obj = ExactObject(object_type, start, start + 7, "Fixture",
                                  key="fixture-key" if object_type in KEYED_TYPES else None)
                self.assertEqual(amendment.triggered((obj,)), object_type in expected)
                self.assertEqual(amendment.triggered(iter((*leading, obj))), object_type in expected)

    def test_sentence_seats_and_verbatim_search_text(self) -> None:
        self.assertEqual(amendment.AMENDMENT_SENTENCE, "Has Congress amended this statute?")
        self.assertEqual(amendment.AMENDMENT_SEATS, 3)
        message = "  Fictitious question about § 98765?\n"
        self.assertEqual(amendment.search_text(message), message + " " + amendment.AMENDMENT_SENTENCE)

    def test_imports_are_standard_library_or_the_contract(self) -> None:
        tree = ast.parse(Path(amendment.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                names = [node.module or ""]
            else:
                continue
            for name in names:
                self.assertTrue(name == "gideon.extraction.contract" or name.split(".")[0] in sys.stdlib_module_names, name)
