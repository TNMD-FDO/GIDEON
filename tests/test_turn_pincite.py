"""The recorded pincite rule and the page values it keeps out of representations."""

import json
import unittest
from dataclasses import replace
from pathlib import Path

from test_turn_citation import fictitious_hit

from gideon.turn import pincite, quotes
from gideon.turn.citation import (
    CanonicalSpan,
    CitationHit,
    MentionPincite,
    PageFacts,
    PageRow,
    PinciteCause,
    TagReader,
)

FIXTURE = Path(__file__).parent / "fixtures" / "turn" / "pincite-rule.json"


class PinciteRule(unittest.TestCase):
    def test_recorded_mentions(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(pincite.PINCITE_RULE, fixture["version"])
        self.assertEqual(pincite.PAGE_FIT_WINDOW, fixture["page_fit_window"])
        base = fictitious_hit()
        for case in fixture["cases"]:
            with self.subTest(case=case["name"]):
                hits: dict[int, CitationHit] = {}
                for key, source in case["hits"].items():
                    number = int(key)
                    chunk_id, doc_id = f"fixture-chunk-{number}", f"fixture-document-{number}"
                    span = None
                    if recorded_span := source["span"]:
                        start, text = recorded_span["start"], recorded_span["text"]
                        span = CanonicalSpan(chunk_id, doc_id, start, start + len(text), text)
                    facts = None
                    if recorded_facts := source["page_facts"]:
                        facts = PageFacts(
                            rows=tuple(PageRow(**row) for row in recorded_facts["rows"]),
                            scheme_count=recorded_facts["scheme_count"],
                            lowest_numeric_label=recorded_facts["lowest_numeric_label"],
                        )
                    hits[number] = replace(
                        base, number=number, chunk_id=chunk_id, doc_id=doc_id,
                        reporter_cites=tuple(source["reporter_cites"]), docket=source.get("docket"),
                        section_type=source.get("section_type", base.section_type), span=span, page_facts=facts,
                    )

                reader = TagReader(hits.values())
                pieces = reader.feed(case["sentence"]) + reader.finish()
                entries = quotes.read_quotations(pieces, hits)
                self.assertEqual(
                    [(entry.verdict, entry.tag_numbers, entry.hit_number, entry.matched_ranges) for entry in entries],
                    [
                        ("passed", tuple(entry["tag_numbers"]), entry["hit_number"],
                         tuple(tuple(bounds) for bounds in entry["matched_ranges"]))
                        for entry in case["quotations"]
                    ],
                )
                mentions = pincite.read_pincites(pieces, entries, hits)
                self.assertEqual(mentions, tuple(MentionPincite(**entry) for entry in case["expected"]))
                self.assert_page_values_hidden(hits, mentions)

    def test_the_first_applicable_cause_wins(self) -> None:
        base = fictitious_hit()
        text = "Fictitious text before the first anchor."
        first_page = int(base.reporter_cites[0].split()[-1])
        span = CanonicalSpan(base.chunk_id, base.doc_id, 0, len(text), text)
        missing = replace(base, span=span, page_facts=PageFacts((), 0, None))
        cases: tuple[tuple[CitationHit, PinciteCause], ...] = (
            (replace(missing, reporter_cites=()), "no_reporter"),
            (missing, "no_anchor"),
            (replace(missing, page_facts=PageFacts((), 2, first_page)), "unbound"),
            (replace(missing, page_facts=PageFacts((), 1, first_page)), "uncovered"),
        )
        for hit, cause in cases:
            with self.subTest(cause=cause):
                reader = TagReader((hit,))
                pieces = reader.feed("The fictitious harbor appears here [SRC:1].") + reader.finish()
                self.assertEqual(pincite.read_pincites(pieces, (), {hit.number: hit}), (
                    MentionPincite("unpinciteable", cause, "passage", None),
                ))

    def assert_page_values_hidden(self, hits: dict[int, CitationHit], mentions: tuple[MentionPincite, ...]) -> None:
        for hit in hits.values():
            if (facts := hit.page_facts) is None:
                continue
            labels = {row.label for row in facts.rows}
            if facts.lowest_numeric_label is not None:
                labels.add(str(facts.lowest_numeric_label))
            for value in (hit, facts, *facts.rows, *mentions):
                for label in labels:
                    self.assertNotIn(label, repr(value))
        for mention in mentions:
            if mention.pages is not None:
                self.assertNotIn(mention.pages, repr(mention))
