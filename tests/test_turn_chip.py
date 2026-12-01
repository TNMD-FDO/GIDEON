"""Source chips for the research turn's selected passages."""

import json
import unittest
from dataclasses import replace
from datetime import date

from test_turn_citation import FIXTURE

from gideon.turn import chip, citation, research
from gideon.turn.finalset import FinalHit
from gideon.turn.passages import Passage


class SourceChips(unittest.TestCase):
    """Each selected passage has a full citation, its chunk text, and its metadata."""

    def setUp(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.citation_hits: list[citation.CitationHit] = []
        self.passages: list[Passage] = []
        self.hits: list[FinalHit] = []
        for number, example in enumerate(fixture["examples"].values(), 1):
            facts = fixture["defaults"] | example["hit"]
            decided = facts["decided_date"]
            risk = facts.get("risk")
            chunk_id = f"{facts['chunk_id']}-{number}"
            citation_hit = citation.CitationHit(**(facts | {
                "number": number,
                "chunk_id": chunk_id,
                "decided_date": date.fromisoformat(decided) if decided is not None else None,
                "reporter_cites": tuple(facts["reporter_cites"]),
                "risk": citation.RiskSignal(**risk) if risk is not None else None,
            }))
            passage = Passage(
                chunk_id=chunk_id, pool_rank=number + 1, section_type=citation_hit.section_type,
                text=f"Fictitious passage {number}.\n Second line of the same chunk. ",
                doc_id=citation_hit.doc_id, section_id=f"fictitious-section-{number}", token_count=14,
            )
            self.citation_hits.append(citation_hit)
            self.passages.append(passage)
            self.hits.append(FinalHit(
                number=number, chunk_id=chunk_id, pool_rank=passage.pool_rank, rank=number,
                stage2_score=0.8, authority_tier=citation_hit.authority_tier, seat="score",
                object=None, doc_id=passage.doc_id, tokens=passage.token_count,
            ))

    def test_chips_carry_full_citations_passage_text_and_wire_payloads(self) -> None:
        chips = chip.build_chips(self.hits, self.passages, self.citation_hits, research.RESEARCH_CONFIG)
        for source, hit, passage, citation_hit in zip(
            chips, self.hits, self.passages, self.citation_hits, strict=True,
        ):
            with self.subTest(number=hit.number):
                self.assertEqual(source.citation, citation.render_citation(replace(citation_hit, pincite=None)))
                if citation_hit.risk is not None:
                    self.assertIn(citation.render_risk(citation_hit.risk), source.citation)
                self.assertEqual(source.document, passage.text)
                self.assertEqual(source.payload, hit.to_wire() | {"section_type": passage.section_type})
                self.assertNotIn(source.citation, repr(source))
                self.assertNotIn(repr(source.document)[1:-1], repr(source))

    def test_unsupported_chip_document_raises(self) -> None:
        for value in ("fictitious-neighbour", "", None, False):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "unsupported chip_document"):
                config = dict(research.RESEARCH_CONFIG, chip_document=value)
                chip.build_chips(self.hits, self.passages, self.citation_hits, config)

    def test_mismatched_sequences_raise(self) -> None:
        first_hit, first_passage, first_citation = self.hits[0], self.passages[0], self.citation_hits[0]
        for reason, hits, passages, citation_hits in (
            ("lengths", self.hits[:-1], self.passages, self.citation_hits),
            ("lengths", self.hits, self.passages[:-1], self.citation_hits),
            ("lengths", self.hits, self.passages, self.citation_hits[:-1]),
            ("numbers", [first_hit], [first_passage], [replace(first_citation, number=first_hit.number + 1)]),
            ("chunk ids", [first_hit], [replace(first_passage, chunk_id="fictitious-other-chunk")], [first_citation]),
            ("chunk ids", [first_hit], [first_passage], [replace(first_citation, chunk_id="fictitious-other-chunk")]),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, f"chip input {reason} do not match"):
                chip.build_chips(hits, passages, citation_hits, research.RESEARCH_CONFIG)

    def test_equal_citations_raise(self) -> None:
        hit, passage, citation_hit = self.hits[0], self.passages[0], self.citation_hits[0]
        other_chunk = "fictitious-other-chunk"
        with self.assertRaisesRegex(ValueError, "^duplicate chip citation$"):
            chip.build_chips(
                (hit, replace(hit, chunk_id=other_chunk)),
                (passage, replace(passage, chunk_id=other_chunk)),
                (citation_hit, replace(citation_hit, chunk_id=other_chunk)),
                research.RESEARCH_CONFIG,
            )
