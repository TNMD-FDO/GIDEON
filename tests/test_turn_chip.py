"""Source chips for the research turn's selected passages."""

import json
import unittest
from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from typing import Any
from unittest.mock import patch

from test_turn_citation import FIXTURE

from gideon.turn import chip, citation, panel, research, risk
from gideon.turn.finalset import FinalHit
from gideon.turn.matterfacts import MatterFacts
from gideon.turn.passages import Passage
from gideon.turn.passagevalue import MatterPassage


def _citation_hit(facts: dict[str, Any]) -> citation.CitationHit:
    decided = facts["decided_date"]
    risk = facts.get("risk")
    return citation.CitationHit(**(facts | {
        "decided_date": date.fromisoformat(decided) if decided is not None else None,
        "reporter_cites": tuple(facts["reporter_cites"]),
        "family_names": citation.read_family_names(facts.get("family_names")),
        "risk": citation.RiskSignal(**(risk | {
            "family_names": citation.read_family_names(risk.get("family_names")),
        })) if risk is not None else None,
    }))


def recorded_names() -> Iterator[tuple[str, citation.CitationHit, str]]:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    for form, example in fixture["names"].items():
        yield form, _citation_hit(fixture["defaults"] | example["hit"]), example["expected"]


class SourceChips(unittest.TestCase):
    """Each selected passage has a name, full citation, chunk text, and metadata."""

    def setUp(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.examples = fixture["examples"]
        self.citation_hits: list[citation.CitationHit] = []
        self.passages: list[Passage] = []
        self.hits: list[FinalHit] = []
        for number, example in enumerate(self.examples.values(), 1):
            facts = fixture["defaults"] | example["hit"]
            chunk_id = f"{facts['chunk_id']}-{number}"
            citation_hit = _citation_hit(facts | {"number": number, "chunk_id": chunk_id})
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
        self.treatment_panels = tuple(
            panel.Panel(f"Fictitious panel {hit.number}", (f"Fictitious treatment for passage {hit.number}.",))
            if hit.number != self.hits[0].number else None
            for hit in self.hits
        )

    def test_matter_chips_use_the_document_and_section_and_distinguish_unnamed_sources(self) -> None:
        """Uploaded evidence carries no opinion treatment or status."""
        hits = tuple(
            replace(hit, authority_tier="matter", seat="score", doc_id=doc_id)
            for hit, doc_id in zip(
                self.hits[:5], ("fixture-ledger", "fixture-ledger", "fixture-book", "fixture-a", "fixture-b"), strict=True,
            )
        )
        passages = tuple(
            MatterPassage(hit.chunk_id, hit.pool_rank, section, "Fictitious upload text.", hit.doc_id, hit.tokens)
            for hit, section in zip(hits, ("heading", "table", "table", "body", "unknown"), strict=True)
        )
        names = ("Fictitious inventory.csv", "Fictitious inventory.csv", "Fictitious inventory.xlsx", None, None)
        cited = tuple(
            replace(base, authority_tier="matter", case_name=name, case_key=None, doc_id=hit.doc_id,
                    section_type=passage.section_type, risk=None)
            for base, hit, passage, name in zip(self.citation_hits[:5], hits, passages, names, strict=True)
        )
        created, author = "2096-02-29", "Fictitious Willow Finch"
        facts = {
            hits[0].chunk_id: MatterFacts("delimited", ()),
            hits[1].chunk_id: MatterFacts("delimited", ("hidden_column",)),
            hits[2].chunk_id: MatterFacts("excel", ("hidden_row", "hidden_column", "hidden_sheet"), created, author),
            hits[3].chunk_id: MatterFacts(None, ()),
            hits[4].chunk_id: MatterFacts("pdf", ("scanned_text",)),
        }
        sources = chip.build_chips(
            hits, passages, cited, (None,) * len(hits), research.RESEARCH_CONFIG, matter_facts=facts,
        )
        self.assertEqual(len({source.name for source in sources}), len(hits))
        self.assertEqual(len({(source.payload["case"], source.payload["writing"]) for source in sources[:2]}), 1)
        for source, hit, passage, name in zip(sources, hits, passages, names, strict=True):
            lead = name or "Matter document"
            short = "Fictitious inventory" if name else lead
            self.assertEqual(source.name, f"{short} [{hit.number}]")
            self.assertEqual(source.citation, f"{lead} [matter] [{hit.number}]")
            self.assertEqual(source.bare_citation, f"{lead} [matter]")
            self.assertEqual(source.document, passage.text)
            self.assertEqual(source.payload, hit.to_wire() | {
                "case": hit.doc_id, "writing": "document", "section_type": passage.section_type,
                "file_type": facts[hit.chunk_id].file_type, "source_facts": list(facts[hit.chunk_id].source_facts),
                "file_created": facts[hit.chunk_id].file_created, "file_author": facts[hit.chunk_id].file_author,
            })
            self.assertEqual(source.badge_keys, ())
            self.assertIsNone(source.risk_state)
            self.assertIsNone(source.risk_parenthetical)
            self.assertIsNone(source.writing_label)
            self.assertIsNone(source.treatment_panel)
            for private in (lead, passage.text, created, author):
                self.assertNotIn(private, repr(source))
            for private in (lead, passage.text):
                self.assertNotIn(private, repr(source.payload))

        for missing in (None, {}, {hits[0].chunk_id: facts[hits[0].chunk_id]}):
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, "missing matter facts"):
                chip.build_chips(
                    hits, passages, cited, (None,) * len(hits), research.RESEARCH_CONFIG, matter_facts=missing,
                )

    def test_matter_names_cut_one_display_extension_only_with_a_nonblank_stem(self) -> None:
        base = replace(self.citation_hits[0], authority_tier="matter", section_type="body")
        for extension in chip.MATTER_EXTENSIONS:
            for suffix in (extension, extension.upper()):
                with self.subTest(suffix=suffix):
                    hit = replace(base, case_name=f"Fictitious.txt{suffix}")
                    self.assertEqual(chip.render_name(hit), f"Fictitious.txt [{hit.number}]")
                    self.assertEqual(citation.render_citation(hit), f"Fictitious.txt{suffix} [matter] [{hit.number}]")
        for name in ("Fictitious", "Fictitious.txt.other", "  .pdf", ".PDF", "Fictitious.tſv"):
            with self.subTest(name=name):
                self.assertEqual(chip.render_name(replace(base, case_name=name)), f"{name} [{base.number}]")

    def test_recorded_names(self) -> None:
        for form, hit, expected in recorded_names():
            with self.subTest(form=form):
                self.assertEqual(chip.render_name(hit), expected)

    def test_pill_short_form_and_source_name_use_the_same_family_name(self) -> None:
        hit, passage, citation_hit = self.hits[0], self.passages[0], self.citation_hits[0]
        citation_hit = replace(citation_hit, case_name="United States v. John Bureau",
                               family_names=("States", "Bureau"), reporter_cites=("999 F.3d 42",), en_banc=False,
                               court_form="6th Cir.", decided_date=date(2099, 3, 4))
        source, = chip.build_chips(
            (hit,), (passage,), (citation_hit,), (None,), research.RESEARCH_CONFIG,
            matter_facts={hit.chunk_id: MatterFacts("word", (), "2096-02-29", "Fictitious Willow Finch")},
        )
        self.assertNotIn("file_type", source.payload)
        self.assertNotIn("source_facts", source.payload)
        self.assertNotIn("file_created", source.payload)
        self.assertNotIn("file_author", source.payload)
        self.assertEqual(source.name, f"Bureau (6th Cir. 2099) [{hit.number}]")
        self.assertEqual(source.bare_citation, "United States v. Bureau, 999 F.3d 42 (6th Cir. 2099)")
        self.assertEqual(source.citation, f"{source.bare_citation} [{hit.number}]")
        self.assertEqual(citation.render_citation(citation_hit, short=True), f"Bureau, 999 F.3d 42 [{hit.number}]")

    def test_carried_and_own_passages_of_the_same_case_have_distinct_chips(self) -> None:
        hit, passage, citation_hit = self.hits[0], self.passages[0], self.citation_hits[0]
        carried = replace(hit, number=hit.number + 1, chunk_id="fixture-carried-chunk", pool_rank=9, rank=9,
                          stage2_score=None, seat="carried")
        carried_passage = replace(passage, chunk_id=carried.chunk_id, pool_rank=carried.pool_rank, text="Fictitious carried passage.")
        carried_citation = replace(citation_hit, number=carried.number, chunk_id=carried.chunk_id)
        first, second = chip.build_chips(
            (hit, carried), (passage, carried_passage), (citation_hit, carried_citation), (None, None), research.RESEARCH_CONFIG,
        )
        self.assertNotEqual(first.name, second.name)
        self.assertEqual(first.payload["case"], second.payload["case"])
        self.assertEqual(first.payload["seat"], hit.seat)
        self.assertEqual(second.payload["seat"], "carried")
        self.assertEqual(second.payload["pool_rank"], carried.pool_rank)
        self.assertEqual(second.document, carried_passage.text)

    def test_chips_carry_names_full_citations_passage_text_and_wire_payloads(self) -> None:
        expected_parts = json.loads(FIXTURE.with_name("citation-pieces.json").read_text(encoding="utf-8"))
        self.assertEqual(expected_parts["citation_format"], citation.CITATION_FORMAT)
        chips = chip.build_chips(self.hits, self.passages, self.citation_hits, self.treatment_panels, research.RESEARCH_CONFIG)
        self.assertEqual({source.risk_state for source in chips}, {"negative", "caution", None})
        labels_by_source: dict[tuple[object, object], str | None] = {}
        for name, source, hit, passage, citation_hit, treatment_panel in zip(
            self.examples, chips, self.hits, self.passages, self.citation_hits, self.treatment_panels, strict=True,
        ):
            with self.subTest(name=name):
                self.assertEqual(source.name, chip.render_name(citation_hit))
                self.assertEqual(source.citation, citation.render_citation(citation_hit))
                parts = citation.build_citation_parts(citation_hit)
                expected = expected_parts[name]
                self.assertEqual(source.bare_citation, parts.bare)
                self.assertEqual(source.badge_keys, parts.badge_keys)
                self.assertEqual(source.badge_keys, tuple(expected["badge_keys"]))
                self.assertEqual(source.writing_label, citation.writing_label(citation_hit))
                key = (source.payload["case"], source.payload["writing"])
                self.assertEqual(source.writing_label, labels_by_source.setdefault(key, source.writing_label))
                if source.writing_label is not None:
                    self.assertNotIn(source.writing_label, repr(source))
                example = self.examples[name]
                if expected["form"] == "full" and "mention" not in example:
                    self.assertEqual(source.bare_citation, expected["bare"])
                risk = citation_hit.risk
                if risk is None:
                    self.assertIsNone(source.risk_state)
                    self.assertIsNone(source.risk_parenthetical)
                else:
                    parenthetical = citation.render_risk(risk)
                    self.assertEqual((source.risk_state, source.risk_parenthetical), (risk.state, parenthetical))
                    self.assertIn(parenthetical, source.citation)
                    self.assertNotIn(parenthetical, repr(source))
                self.assertEqual(source.document, passage.text)
                self.assertEqual(source.payload, hit.to_wire() | {
                    "section_type": passage.section_type, "case": citation_hit.case, "writing": chip._writing(citation_hit),
                })
                self.assertIs(source.treatment_panel, treatment_panel)
                if treatment_panel is not None:
                    for text in (treatment_panel.heading, *treatment_panel.paragraphs):
                        self.assertNotIn(text, repr(source))
                self.assertNotIn(source.name, repr(source))
                self.assertNotIn(source.citation, repr(source))
                self.assertNotIn(source.bare_citation, repr(source))
                self.assertNotIn(repr(source.document)[1:-1], repr(source))

    def test_each_section_type_has_a_distinct_writing_except_the_courts_two_holding_types(self) -> None:
        self.assertEqual(chip.HOLDING_SECTIONS, risk._HOLDING_SECTIONS)
        doc_id = "Quillwhistle"
        author = doc_id
        expected = {
            "syllabus": "syllabus", "headmatter": "headmatter", "majority": "majority", "plurality": "plurality",
            "per_curiam": "majority", "concurrence": f"concurrence:author:{author}", "dissent": f"dissent:author:{author}",
            "concurrence_dissent": f"concurrence_dissent:author:{author}", "footnote": "footnote",
            "appendix": "appendix", "order": "order", "unknown": "unknown",
        }
        self.assertEqual(expected.keys(), citation.SECTION_LABELS.keys())
        for section, writing in expected.items():
            with self.subTest(section=section):
                hit = replace(self.hits[0], doc_id=doc_id)
                passage = replace(self.passages[0], doc_id=doc_id, section_type=section)
                cite = replace(self.citation_hits[0], doc_id=doc_id, section_type=section, section_author=author)
                source, = chip.build_chips((hit,), (passage,), (cite,), (None,), research.RESEARCH_CONFIG)
                self.assertEqual((source.payload["case"], source.payload["writing"]), (doc_id, writing))
                label = citation.SECTION_LABELS[section] if section in citation.LABELLED_SECTIONS else None
                if section in citation.NAMED_SECTIONS:
                    label = f"({author}, J., {citation.NAMED_SECTIONS[section]})"
                self.assertEqual(source.writing_label, label)
                self.assertNotIn(author, repr(source))
                if section in citation.NAMED_SECTIONS:
                    unnamed = replace(cite, section_author=author.upper(), case_key="99001")
                    source, = chip.build_chips((hit,), (passage,), (unnamed,), (None,), research.RESEARCH_CONFIG)
                    self.assertEqual((source.payload["case"], source.payload["writing"]), ("99001", f"{section}:document:{doc_id}"))
                    self.assertEqual(source.writing_label, citation.SECTION_LABELS[section])

    def test_fallback_and_formed_passages_of_one_writing_have_distinct_keys_and_labels(self) -> None:
        hit, passage, base = self.hits[0], self.passages[0], self.citation_hits[0]
        author = "Quillwhistle"
        form = "concurring in the judgment"
        first_passage = replace(passage, section_type="concurrence")
        second_hit = replace(hit, number=hit.number + 1, chunk_id="fictitious-formed-chunk")
        second_passage = replace(first_passage, chunk_id=second_hit.chunk_id)
        for stored in (author, None, author.upper()):
            with self.subTest(author=stored):
                fallback = replace(base, section_type="concurrence", section_author=stored, section_form=None)
                formed = replace(fallback, number=second_hit.number, chunk_id=second_hit.chunk_id, section_form=form)
                first, second = chip.build_chips(
                    (hit, second_hit), (first_passage, second_passage), (fallback, formed), (None, None),
                    research.RESEARCH_CONFIG,
                )
                key = f"concurrence:author:{author}" if stored == author else f"concurrence:document:{base.doc_id}"
                self.assertEqual(first.payload["case"], second.payload["case"])
                self.assertEqual((first.payload["writing"], second.payload["writing"]), (key, f"{key}:form:{form}"))
                fallback_label = f"({author}, J., concurring)" if stored == author else "(concurring opinion)"
                formed_label = f"({author}, J., {form})" if stored == author else f"(opinion {form})"
                self.assertEqual((first.writing_label, second.writing_label), (fallback_label, formed_label))
                self.assertTrue(first.bare_citation.endswith(fallback_label))
                self.assertTrue(second.bare_citation.endswith(formed_label))
                self.assertNotEqual(chip._writing(formed), chip._writing(replace(formed, section_form="concurring in the result")))

                nested = replace(formed, section_type="footnote", section_form=None, footnote_label="2",
                                 parent_section_type="concurrence", parent_section_author=stored, parent_section_form=form)
                nested_chip, = chip.build_chips(
                    (second_hit,), (replace(second_passage, section_type="footnote"),), (nested,), (None,), research.RESEARCH_CONFIG,
                )
                self.assertEqual(nested_chip.payload["writing"], second.payload["writing"])
                self.assertEqual(nested_chip.writing_label, second.writing_label)

    def test_footnote_shares_its_labelled_parent_writing_and_label(self) -> None:
        hit, passage, base = self.hits[0], self.passages[0], self.citation_hits[0]
        author = "Quillwhistle"
        footnote_hit = replace(hit, number=hit.number + 1, chunk_id="fictitious-footnote")
        footnote_passage = replace(passage, chunk_id=footnote_hit.chunk_id, section_type="footnote")
        for section in (*citation.SECTION_LABELS, None):
            for stored in (author, None, author.upper()):
                with self.subTest(section=section, author=stored):
                    parent = replace(base, section_type=section or "majority", section_author=stored)
                    nested = replace(
                        base, number=footnote_hit.number, chunk_id=footnote_hit.chunk_id, section_type="footnote",
                        footnote_label="2", parent_section_type=section, parent_section_author=stored,
                    )
                    sources = chip.build_chips(
                        (hit, footnote_hit), (replace(passage, section_type=parent.section_type), footnote_passage),
                        (parent, nested), (None, None), research.RESEARCH_CONFIG,
                    )
                    first, second = sources
                    self.assertEqual(first.payload["case"], second.payload["case"])
                    if section in citation.LABELLED_SECTIONS:
                        self.assertEqual(second.payload["writing"], first.payload["writing"])
                        self.assertEqual(second.writing_label, first.writing_label)
                        self.assertIsNotNone(second.writing_label)
                        assert second.writing_label is not None
                        self.assertNotIn(second.writing_label, repr(second))
                    else:
                        self.assertEqual(second.payload["writing"], "footnote")
                        self.assertIsNone(second.writing_label)

    def test_unsupported_chip_document_raises(self) -> None:
        for value in ("fictitious-neighbour", "", None, False):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "unsupported chip_document"):
                config = dict(research.RESEARCH_CONFIG, chip_document=value)
                chip.build_chips(self.hits, self.passages, self.citation_hits, self.treatment_panels, config)

    def test_mismatched_sequences_raise(self) -> None:
        first_hit, first_passage, first_citation = self.hits[0], self.passages[0], self.citation_hits[0]
        panels = self.treatment_panels
        for reason, hits, passages, citation_hits, treatment_panels in (
            ("lengths", self.hits[:-1], self.passages, self.citation_hits, panels),
            ("lengths", self.hits, self.passages[:-1], self.citation_hits, panels),
            ("lengths", self.hits, self.passages, self.citation_hits[:-1], panels),
            ("lengths", self.hits, self.passages, self.citation_hits, panels[:-1]),
            ("numbers", [first_hit], [first_passage], [replace(first_citation, number=first_hit.number + 1)], (None,)),
            ("chunk ids", [first_hit], [replace(first_passage, chunk_id="fictitious-other-chunk")], [first_citation], (None,)),
            ("chunk ids", [first_hit], [first_passage], [replace(first_citation, chunk_id="fictitious-other-chunk")], (None,)),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, f"chip input {reason} do not match"):
                chip.build_chips(hits, passages, citation_hits, treatment_panels, research.RESEARCH_CONFIG)

    def test_unrenderable_citation_refuses_before_building_the_name(self) -> None:
        reserved = json.loads(FIXTURE.read_text(encoding="utf-8"))["reserved"]
        for tier in reserved:
            with self.subTest(tier=tier), patch.object(chip, "render_name") as render_name:
                citation_hit = replace(self.citation_hits[0], authority_tier=tier)
                with self.assertRaisesRegex(ValueError, "reserved citation authority tier"):
                    chip.build_chips((self.hits[0],), (self.passages[0],), (citation_hit,), (None,), research.RESEARCH_CONFIG)
                render_name.assert_not_called()

    def test_equal_names_with_distinct_citations_raise(self) -> None:
        hit, passage, citation_hit = self.hits[0], self.passages[0], self.citation_hits[0]
        other_chunk = "fictitious-other-chunk"
        other_citation_hit = replace(citation_hit, chunk_id=other_chunk, reporter_cites=("999 F.3d 404",))
        self.assertNotEqual(citation.render_citation(citation_hit), citation.render_citation(other_citation_hit))
        self.assertEqual(chip.render_name(citation_hit), chip.render_name(other_citation_hit))
        with self.assertRaisesRegex(ValueError, "^duplicate chip name$"):
            chip.build_chips(
                (hit, replace(hit, chunk_id=other_chunk)),
                (passage, replace(passage, chunk_id=other_chunk)),
                (citation_hit, other_citation_hit),
                (None, None),
                research.RESEARCH_CONFIG,
            )
