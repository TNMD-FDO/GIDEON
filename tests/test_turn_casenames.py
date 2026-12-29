"""Hold the two-party name reader, which code alone runs over the user's own text, and its match against the recorded name."""

import ast
import json
import sys
import unittest
from dataclasses import asdict
from pathlib import Path

from gideon.turn import casenames

FIXTURE = Path(__file__).parent / "fixtures" / "turn" / "case-names.json"


class Reader(unittest.TestCase):
    def test_invented_messages(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        for row in fixture["reader"]:
            with self.subTest(case=row["id"]):
                names = casenames.read_names(row["message"])
                actual = [
                    [[asdict(form) for form in occurrence.forms] for occurrence in name.occurrences]
                    for name in names
                ]
                self.assertEqual(actual, row["names"])

    def test_distinct_name_bound_keeps_later_occurrences(self) -> None:
        captions = [f"Velquill{index} v. Dusklark" for index in range(casenames.CASE_NAME_MAX_NAMES + 2)]
        repeated = captions[0].upper().replace(" V. ", " v.\t")
        message = "; ".join([*captions, repeated])
        names = casenames.read_names(message)
        self.assertEqual(len(names), casenames.CASE_NAME_MAX_NAMES)
        for name, caption in zip(names, captions[:casenames.CASE_NAME_MAX_NAMES], strict=True):
            form, = name.occurrences[0].forms
            self.assertEqual(message[form.start:form.end], caption)
        self.assertEqual([len(name.occurrences) for name in names], [2] + [1] * (len(names) - 1))
        form, = names[0].occurrences[1].forms
        self.assertEqual((form.start, form.end), (message.rindex(repeated), len(message)))
        self.assertEqual(message[form.start:form.end], repeated)

    def test_no_text_in_representations(self) -> None:
        names = casenames.read_names("Cloudthistle Guild v. Frostplume; Cloudthistle Guild v. Frostplume")
        name, = names
        values = [names, name, *name.occurrences, *(form for occurrence in name.occurrences for form in occurrence.forms)]
        for value in values:
            for word in ("Cloudthistle", "Guild", "Frostplume"):
                self.assertNotIn(word, repr(value))

    def test_imports_are_standard_library(self) -> None:
        assert casenames.__file__ is not None
        path = Path(casenames.__file__)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
            if isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                targets = [node.module or ""]
            elif isinstance(node, ast.Import):
                targets = [alias.name for alias in node.names]
            else:
                continue
            for target in targets:
                with self.subTest(line=node.lineno, target=target):
                    self.assertIn(target.partition(".")[0], sys.stdlib_module_names)


class Match(unittest.TestCase):
    def test_recorded_names(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        for index, row in enumerate(fixture["match"]):
            with self.subTest(case=index):
                name, = casenames.read_names(row["message"])
                occurrence, = name.occurrences
                self.assertEqual(
                    [casenames.matches(form, row["recorded"]) for form in occurrence.forms],
                    row["verdicts"],
                )
