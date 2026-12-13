"""The recorded quote rule, its document ranges and alteration spans, and its import boundary."""

import ast
import json
import sys
import unittest
from dataclasses import replace
from itertools import chain
from pathlib import Path

from test_turn_citation import fictitious_hit

from gideon.turn import quotes
from gideon.turn.citation import CanonicalSpan, TagReader

FIXTURE = Path(__file__).parent / "fixtures" / "turn" / "quote-rule.json"


class QuoteRule(unittest.TestCase):
    def test_recorded_cases_match_the_whole_entry_tuple(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(quotes.QUOTE_RULE, fixture["version"])
        self.assertEqual(quotes.BRACKET_GAP_LIMIT, fixture["bracket_gap_limit"])
        base = fictitious_hit()

        for case in fixture["cases"]:
            evidence = {}
            for key, source in case["spans"].items():
                number = int(key)
                chunk_id, doc_id = f"fixture-chunk-{number}", f"fixture-document-{number}"
                span = None
                if source is not None:
                    start, text = source["start"], source["text"]
                    span = CanonicalSpan(chunk_id, doc_id, start, start + len(text), text)
                evidence[number] = replace(base, number=number, chunk_id=chunk_id, doc_id=doc_id, span=span)
            expected = tuple(
                quotes.QuotationEntry(**{
                    **entry, "tag_numbers": tuple(entry["tag_numbers"]),
                    "matched_ranges": tuple(tuple(bounds) for bounds in entry["matched_ranges"]),
                    "alteration_spans": tuple(tuple(bounds) for bounds in entry.get("alteration_spans", ())),
                })
                for entry in case["entries"]
            )
            sentence = case["sentence"]
            for chunks in ((sentence,), tuple(sentence)):
                with self.subTest(case=case["name"], chunks=len(chunks)):
                    reader = TagReader(evidence.values())
                    pieces = tuple(chain.from_iterable(reader.feed(chunk) for chunk in chunks)) + reader.finish()
                    entries = quotes.read_quotations(pieces, evidence)
                    self.assertEqual(entries, expected)
                    for entry in entries:
                        representation = repr(entry)
                        quoted = sentence[entry.start:entry.end].strip('"“”')
                        if quoted:
                            self.assertNotIn(quoted, representation)
                        for hit in evidence.values():
                            if hit.span is not None:
                                self.assertNotIn(hit.span.text, representation)

    def test_typed_gap_spans_agree_with_pattern_gap_count_and_kind(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        for case in fixture["cases"]:
            for entry in case["entries"]:
                if entry["verdict"] != "passed":
                    continue
                with self.subTest(case=case["name"], ordinal=entry["ordinal"]):
                    interior = case["sentence"][entry["start"] + 1:entry["end"] - 1]
                    cut = quotes._cut_bare_markers(interior)
                    kinds = tuple(kind for kind, _ in quotes._gap_spans(cut.text))
                    # Keep edge gaps in the pattern by giving them literal pieces on both sides.
                    pattern = quotes._pattern(f"Fictitious {cut.text} lantern")
                    self.assertEqual(kinds, pattern.gaps)

    def test_folded_quotation_pieces_read_failed_quotations_as_shown(self) -> None:
        hit = fictitious_hit()
        passage = "Fictitious lantern above the imaginary pier stayed lit"
        hit = replace(hit, span=CanonicalSpan(hit.chunk_id, hit.doc_id, 0, len(passage), passage))

        for interior, expected in (
            ("Fictitious lantern [3] stayed lit", ("Fictitious lantern stayed lit",)),
            ("[3]", ()),
        ):
            with self.subTest(interior=interior):
                reader = TagReader((hit,))
                pieces = reader.feed(f'The panel wrote "{interior}" [SRC:1].') + reader.finish()
                entry, = quotes.read_quotations(pieces, {hit.number: hit})
                self.assertEqual(entry.verdict, "failed")
                self.assertEqual(quotes.folded_quotation_pieces(pieces, entry), expected)

    def test_quotes_imports_only_the_standard_library_and_citation(self) -> None:
        source = Path(quotes.__file__).read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                modules = [node.module or ""]
            else:
                continue
            for module in modules:
                with self.subTest(module=module):
                    self.assertTrue(module == "gideon.turn.citation" or module.partition(".")[0] in sys.stdlib_module_names)
