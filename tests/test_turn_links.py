"""The versioned link reader, its typed offsets, and its import boundary."""

import ast
import sys
import unittest
from pathlib import Path

from test_host_import_boundary import absolute_targets
from test_turn_legs import turn_fixture

from gideon.turn import freeform, links


class TurnLinks(unittest.TestCase):
    def test_version_and_recorded_findings(self) -> None:
        fixture = turn_fixture("link-rule.json")
        self.assertEqual(links.LINK_RULE, fixture["version"])
        for case in fixture["cases"]:
            with self.subTest(case=case["name"]):
                text = case["line"]
                expected = tuple(
                    links.LinkFinding(tuple(entry["span"]), entry["reason"], entry["address"])
                    for entry in case["findings"]
                )
                findings = tuple(links.read_links(text))
                self.assertEqual(findings, expected)
                self.assertEqual(links.read_addresses(text), frozenset(case["addresses"]))
                if not (case["messages"] or case["quotations"]):
                    self.assertEqual("held" if findings else "shown", case["outcome"])
                for finding in findings:
                    start, end = finding.span
                    if finding.reason == "address":
                        self.assertEqual(text[start:end], finding.address)
                    else:
                        self.assertIsNone(finding.address)
                    self.assertNotIn(text[start:end], repr(finding))

    def test_fold_offsets_cover_each_character_of_an_expansion_or_escape(self) -> None:
        parts = (
            ("ﬃ", "ffi"), (" ", " "), ("&NotEqualTilde;", "≂̸"),
            ("\\:", ":"), ("\u200d", ""), ("&#x2f;", "/"), ("Ｗ", "W"),
        )
        origins = []
        offset = 0
        for typed, folded in parts:
            end = offset + len(typed)
            origins.extend([(offset, end)] * len(folded))
            offset = end
        self.assertEqual(links._fold("".join(typed for typed, _ in parts)), (
            "".join(folded for _, folded in parts), origins,
        ))

    def test_addresses_at_the_line_bound(self) -> None:
        prefix = "https://lantern.invalid/"
        address = prefix + "x" * (freeform.READ_CHAR_LIMIT - len(prefix) - 1)
        text = address + "."
        self.assertEqual(tuple(links.read_links(text)), (links.LinkFinding((0, len(address)), "address", address),))
        self.assertEqual(links.read_addresses(text), frozenset({address}))
        # A line of incomplete starts has no address, including at the bound.
        near_misses = ("http:/ www " * freeform.READ_CHAR_LIMIT)[:freeform.READ_CHAR_LIMIT]
        self.assertEqual(tuple(links.read_links(near_misses)), ())

        prefix, suffix = "http&#", "58;//lantern.invalid."
        text = prefix + "0" * (freeform.READ_CHAR_LIMIT - len(prefix) - len(suffix)) + suffix
        self.assertEqual(tuple(links.read_links(text)), (links.LinkFinding((0, len(text) - 1), "address", text[:-1]),))
        self.assertEqual(links.read_addresses(text), frozenset())
        self.assertEqual(tuple(links.read_links(text.replace("0", "9"))), ())

    def test_message_reader_deduplicates_addresses_across_lines(self) -> None:
        cases = turn_fixture("link-rule.json")["cases"]
        text = "\n".join(case["line"] for case in cases)
        expected = frozenset(address for case in cases for address in case["addresses"])
        self.assertEqual(links.read_addresses(text), expected)

    def test_link_reader_imports_only_the_standard_library(self) -> None:
        assert links.__file__ is not None
        path = Path(links.__file__)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target in absolute_targets(node, path):
                    with self.subTest(line=node.lineno, target=target):
                        self.assertIn(target.partition(".")[0], sys.stdlib_module_names)
