"""Matter passage facts from fictitious document offsets and anchor attributes."""

import ast
import re
import sys
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

from test_host_import_boundary import absolute_targets

from gideon.parse import allowlist, pageclass, propertywire, table
from gideon.turn import matterfacts
from gideon.turn.matterfacts import Anchor, MatterFacts, passage_facts


class TurnMatterFacts(unittest.TestCase):
    def test_only_standard_library_imports(self) -> None:
        path = Path(matterfacts.__file__)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target in absolute_targets(node, path):
                    with self.subTest(line=node.lineno, target=target):
                        self.assertIn(target.partition(".")[0], sys.stdlib_module_names)

    def test_vocabulary_tracks_the_readers(self) -> None:
        self.assertEqual(matterfacts.FILE_TYPES, allowlist.FILE_TYPES)
        self.assertTrue(matterfacts.SCANNED_CLASSES)
        self.assertLessEqual(matterfacts.SCANNED_CLASSES, set(pageclass.PAGE_CLASSES))
        for file_type in (*allowlist.FILE_TYPES, None):
            with self.subTest(file_type=file_type):
                self.assertEqual(passage_facts(file_type, 0, 3, ()), MatterFacts(file_type, ()))

    def test_author_bound_agrees_with_the_wire_and_the_record(self) -> None:
        migration = Path(__file__).resolve().parents[1] / "migrations/0108_document_properties.sql"
        check = re.search(r"char_length\(author\) BETWEEN 1 AND (\d+)", migration.read_text(encoding="utf-8"))
        assert check is not None
        self.assertEqual(matterfacts.AUTHOR_LIMIT, int(check[1]))
        self.assertEqual(matterfacts.AUTHOR_LIMIT, propertywire.AUTHOR_LIMIT)

    def test_file_metadata_is_optional_and_private(self) -> None:
        day = "2096-02-29"
        author = "Ω" * matterfacts.AUTHOR_LIMIT
        for created, name in ((day, author), (day, None), (None, "Q"), (None, None)):
            with self.subTest(created=created, author=name):
                facts = passage_facts("word", 0, 4, (), file_created=created, file_author=name)
                self.assertEqual((facts.file_created, facts.file_author), (created, name))
                for private in (day, author, "file_created", "file_author"):
                    self.assertNotIn(private, repr(facts))
                for field in ("file_created", "file_author"):
                    with self.assertRaises(FrozenInstanceError):
                        setattr(facts, field, None)

    def test_creation_day_and_author_refuse_bad_forms_without_echoing_values(self) -> None:
        bad_days: tuple[object, ...] = (
            [], False, 20960229, "", "20960229", "2096-W04-4", "2099-02-29", "2096-02-29T01:23:45Z",
        )
        for value in bad_days:
            with self.subTest(created=value), self.assertRaises(ValueError) as caught:
                passage_facts("pdf", 0, 1, (), file_created=value)  # type: ignore[arg-type]
            self.assertNotIn(repr(value), str(caught.exception))
        bad_authors: tuple[object, ...] = ([], True, 23, "", "Z" * (matterfacts.AUTHOR_LIMIT + 1))
        for author in bad_authors:
            with self.subTest(author=author), self.assertRaises(ValueError) as caught:
                passage_facts("excel", 0, 1, (), file_author=author)  # type: ignore[arg-type]
            self.assertNotIn(repr(author), str(caught.exception))

    def test_each_sheet_state_and_row_flag_applies_to_the_whole_overlapping_row(self) -> None:
        for state in table.SHEET_STATES:
            for hidden in (False, True):
                with self.subTest(state=state, hidden=hidden):
                    attrs = {"state": state, "hidden": hidden, "cells": [{"start": 2, "end": 9}]}
                    expected = []
                    if hidden:
                        expected.append("hidden_row")
                    if state != "visible":
                        expected.append("hidden_sheet")
                    facts = passage_facts(None, 8, 15, [("sheet_row", 2, 9, attrs)])
                    self.assertEqual(facts, MatterFacts(None, tuple(expected)))

    def test_only_a_hidden_cell_or_word_range_crossing_into_the_passage_counts(self) -> None:
        for left, right in ((0, 4), (0, 5), (5, 6), (2, 11), (7, 9), (8, 10)):
            cells = [{"start": left, "end": right, "hidden": True}]
            for kind, attrs, key in (
                ("sheet_row", {"cells": cells}, "hidden_column"),
                ("paragraph", {"hidden": [[left, right]]}, "hidden_text"),
            ):
                with self.subTest(kind=kind, left=left, right=right):
                    facts = passage_facts(None, 4, 8, [(kind, 0, 11, attrs)])
                    self.assertEqual(facts.source_facts, (key,) if left < 8 and right > 4 else ())

    def test_only_the_scanned_page_class_counts_even_with_a_hidden_signal(self) -> None:
        for name in pageclass.PAGE_CLASSES:
            with self.subTest(name=name):
                facts = passage_facts("pdf", 2, 5, [("pdf_page", 1, 6, {"class": name, "hidden": 42})])
                self.assertEqual(facts.source_facts, ("scanned_text",) if name == "scan-text-layer" else ())

    def test_facts_are_unique_ordered_frozen_and_private(self) -> None:
        anchors: list[Anchor] = [
            ("pdf_page", 30, 40, {"class": "scan-text-layer"}),
            ("paragraph", 20, 30, {"hidden": [[21, 23], [25, 27]]}),
            ("sheet_row", 10, 20, {"state": "hidden", "cells": [{"start": 10, "end": 20, "hidden": True}]}),
            ("sheet_row", 0, 10, {"hidden": True, "cells": [{"start": 0, "end": 10, "hidden": True}]}),
        ]
        facts = passage_facts("excel", 0, 40, reversed(anchors))
        expected = ("hidden_row", "hidden_column", "hidden_sheet", "hidden_text", "scanned_text")
        self.assertEqual(facts.source_facts, expected)
        self.assertEqual(passage_facts("excel", 0, 40, anchors), facts)
        for key in (*expected, "excel", "file_type", "source_facts"):
            self.assertNotIn(key, repr(facts))
        for name in ("file_type", "source_facts"):
            with self.assertRaises(FrozenInstanceError):
                setattr(facts, name, None)

    def test_unrelated_attributes_are_ignored(self) -> None:
        anchors: list[Anchor] = [
            ("paragraph", 0, 5, {"class": "scan-text-layer", "state": "hidden"}),
            ("pdf_page", 5, 10, {"class": "typed", "hidden": True}),
            ("sheet_row", 10, 15, {"cells": [{"start": 10, "end": 15}], "class": "scan-text-layer"}),
        ]
        self.assertEqual(passage_facts(None, 0, 15, anchors), MatterFacts(None, ()))

    def test_invalid_type_span_or_anchor_refuses_without_echoing_the_record(self) -> None:
        marker = "FICTITIOUS_PRIVATE_ATTR"
        with self.assertRaises(ValueError) as raised:
            passage_facts(marker, 0, 1, ())
        self.assertNotIn(marker, str(raised.exception))
        for start, end in ((-1, 2), (True, 2), (1, 1), (2, 1), (0, False)):
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                passage_facts(None, start, end, ())
        bad: list[Anchor] = [
            (marker, 1, 9, {}), ("paragraph", -1, 9, {}), ("paragraph", True, 9, {}),
            ("paragraph", 5, 5, {}), ("paragraph", 0, 2, {}), ("paragraph", 7, 9, {}),
            ("paragraph", 1, 9, None), ("paragraph", 1, 9, {"hidden": None}),
            ("pdf_page", 1, 9, {}), ("pdf_page", 1, 9, {"class": []}), ("pdf_page", 1, 9, {"class": ""}),
            ("sheet_row", 1, 9, {}), ("sheet_row", 1, 9, {"cells": []}),
            ("sheet_row", 1, 9, {"cells": [None]}), ("sheet_row", 1, 9, {"cells": {}}),
        ]
        cell = {"start": 1, "end": 9}
        for attrs in ({"hidden": 1}, {"state": marker}, {"state": None}):
            bad.append(("sheet_row", 1, 9, {"cells": [cell], **attrs}))
        for defect in ({}, {"end": 4}, {"start": 5}, {**cell, "hidden": 1}):
            bad.append(("sheet_row", 1, 9, {"cells": [cell, defect]}))
        for span in ([1], [1, 2, 3], [False, 3], [2, 3.5], [0, 2], [1, 10], [4, 4], [7, 5], marker):
            bad.append(("paragraph", 1, 9, {"hidden": [[2, 4], span]}))
        for anchor in bad:
            with self.subTest(anchor=anchor), self.assertRaises(ValueError) as raised:
                passage_facts(None, 2, 7, [anchor])
            self.assertNotIn(marker, str(raised.exception))
