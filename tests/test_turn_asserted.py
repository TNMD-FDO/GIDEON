"""Whole pins and asserted readings over fictitious passages."""

import ast
import importlib
import json
import sys
import unittest
from pathlib import Path
from typing import get_args

from test_host_import_boundary import absolute_targets

from gideon.casecite import found
from gideon.turn import asserted, events, notice
from gideon.turn.asserted import (
    AssertedPassage,
    AssertedRow,
    HeldCase,
    build_asserted,
    read_pin,
)

# The recorded row ends keep the pin cases runnable outside the image.
FIXTURE = json.loads((Path(__file__).parent / "fixtures/turn/asserted-pin.json").read_text(encoding="utf-8"))

try:
    importlib.import_module("eyecite")
except ImportError:
    EYECITE_AVAILABLE = False
else:
    EYECITE_AVAILABLE = True


class AssertedPins(unittest.TestCase):
    def test_only_wire_types_and_standard_library_imports(self) -> None:
        # The wire types' own import of the fixed texts' module is followed, so nothing beyond the
        # standard library is reached from the asserted words.
        allowed = {
            Path(asserted.__file__): ("gideon.turn", events.__name__),
            Path(events.__file__): (notice.__name__,),
            Path(notice.__file__): (),
        }
        for path, internal in allowed.items():
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    for target in absolute_targets(node, path):
                        # A name imported from an allowed module is that module's; the package itself lends none.
                        owner = target.rpartition(".")[0]
                        if target in internal or (owner in internal and owner != "gideon.turn"):
                            continue
                        self.assertIn(target.partition(".")[0], sys.stdlib_module_names)

    def test_forms_follow_the_finder(self) -> None:
        self.assertEqual(get_args(asserted.CiteForm), found.CITE_FORMS)

    def test_whole_pins_at_stored_spans(self) -> None:
        self.assertEqual(asserted.ASSERTED_PIN_RULE, FIXTURE["rule"])
        for case in FIXTURE["finder"] + FIXTURE["cases"]:
            with self.subTest(case=case):
                after = case["after"]
                if case.get("cut"):
                    after = after.rjust(asserted.PIN_WINDOW) + "7"
                window = after[:asserted.PIN_WINDOW]
                self.assertEqual(read_pin(
                    case.get("form", "id"), case["row"], window, document_end=window == after,
                ), case["pin"])

    @unittest.skipUnless(EYECITE_AVAILABLE, "eyecite runs only inside the pinned image")
    def test_real_id_spans_give_the_whole_pin(self) -> None:
        from gideon.casecite.adapter import find_citations

        for case in FIXTURE["finder"]:
            text = case["row"] + case["after"]
            with self.subTest(text=text):
                cite, = find_citations(text)
                self.assertEqual((cite.form, cite.start, cite.end), ("id", 0, len(case["row"])))
                self.assertEqual(read_pin(
                    cite.form, text[cite.start:cite.end], text[cite.end:], document_end=True,
                ), case["pin"])


class AssertedBuilder(unittest.TestCase):
    def setUp(self) -> None:
        self.lines = {
            "not_held": notice.ASSERTED_NOT_HELD, "several_held": notice.ASSERTED_SEVERAL_HELD,
            "no_coordinate": notice.ASSERTED_NO_COORDINATE, "unread": notice.ASSERTED_UNREAD,
        }
        self.case = HeldCase("opinion-a", "Example v. Fiction, 9 Test 1")

    def test_first_mention_orders_entries_and_each_group_keeps_its_mentions(self) -> None:
        passage = AssertedPassage("read", (
            AssertedRow(1, "full", "9 Test 1", "23"),
            AssertedRow(2, "id", None, None),
            AssertedRow(3, "short", "9 Test 1", "24–25"),
            AssertedRow(4, "full", "1 Test 9", None),
            AssertedRow(5, "supra", None, "26"),
            AssertedRow(6, "reference", "2 Test 8", None),
        ))
        matches = {
            "2 Test 8": (self.case, HeldCase("opinion-b", "Another fictional case")),
            "1 Test 9": (), "9 Test 1": (self.case,),
        }
        self.assertEqual(build_asserted(passage, "Example brief", matches, **self.lines), {
            "state": "read", "document": "Example brief", "line": None,
            "entries": [
                {
                    "reading": "held", "coordinate": "9 Test 1", "line": None,
                    "citation": self.case.citation, "opinion": self.case.doc_id,
                    "mentions": [{"form": "full", "pin": "23"}, {"form": "short", "pin": "24–25"}],
                },
                {
                    "reading": "unknown", "coordinate": None, "line": notice.ASSERTED_NO_COORDINATE,
                    "citation": None, "opinion": None,
                    "mentions": [{"form": "id", "pin": None}, {"form": "supra", "pin": "26"}],
                },
                {
                    "reading": "not_held", "coordinate": "1 Test 9", "line": notice.ASSERTED_NOT_HELD,
                    "citation": None, "opinion": None, "mentions": [{"form": "full", "pin": None}],
                },
                {
                    "reading": "unknown", "coordinate": "2 Test 8", "line": notice.ASSERTED_SEVERAL_HELD,
                    "citation": None, "opinion": None, "mentions": [{"form": "reference", "pin": None}],
                },
            ],
        })

    def test_documents_without_rows(self) -> None:
        self.assertIsNone(build_asserted(AssertedPassage("listing", ()), "Bundle", {}, **self.lines))
        for passage, line in ((AssertedPassage("read", ()), None), (AssertedPassage("unread", ()), notice.ASSERTED_UNREAD)):
            with self.subTest(state=passage.state):
                self.assertEqual(build_asserted(passage, "Brief", {}, **self.lines), {
                    "state": passage.state, "document": "Brief", "line": line, "entries": [],
                })

    def test_missing_match_is_refused(self) -> None:
        row = AssertedRow(1, "full", "9 Test 1", None)
        with self.assertRaises(ValueError):
            build_asserted(AssertedPassage("read", (row,)), "Brief", {}, **self.lines)

    def test_reprs_hide_citations_and_pins(self) -> None:
        row = AssertedRow(1, "full", "9 Test 1", "23–24")
        for value in (row, AssertedPassage("read", (row,)), self.case):
            self.assertNotIn("9 Test 1", repr(value))
            self.assertNotIn("23–24", repr(value))
        self.assertNotIn(self.case.citation, repr(self.case))
        self.assertIn(self.case.doc_id, repr(self.case))
