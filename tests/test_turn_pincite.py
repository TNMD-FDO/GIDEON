"""The recorded pincite rule and the page values it keeps out of representations."""

import json
import unittest
from collections.abc import Mapping
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any

from test_turn_citation import fictitious_hit
from test_turn_hold import PARAGRAPH_CONFIG, citation_inputs

from gideon.evaluation import answer_gates, research_door
from gideon.turn import events, hold, pincite, quotes
from gideon.turn.answer import _sentence_payloads
from gideon.turn.citation import (
    CanonicalSpan,
    CitationHit,
    MentionPincite,
    PageFacts,
    PageRow,
    PinciteCause,
    TagReader,
)
from gideon.turn.research import PARAPHRASE_PINCITE

FIXTURE = Path(__file__).parent / "fixtures" / "turn" / "pincite-rule.json"


def _fixture_hits(sources: Mapping[str, Any]) -> dict[int, CitationHit]:
    base = fictitious_hit()
    hits: dict[int, CitationHit] = {}
    for key, source in sources.items():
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
            own_cites=tuple(source.get("own_cites", ())),
            section_type=source.get("section_type", base.section_type), span=span, page_facts=facts,
        )
    return hits


class PinciteRule(unittest.TestCase):
    def test_words_keep_uncut_offsets_and_hide_text(self) -> None:
        words = pincite._words("[8]Ca[1]fe\u0301_42, blue [3]boats!")
        self.assertEqual([(word.text, word.start, word.end) for word in words], [
            ("café", 3, 11), ("42", 12, 14), ("blueboats", 16, 29),
        ])
        for word in words:
            self.assertNotIn(word.text, repr(word))

    def test_shared_paraphrase_runs(self) -> None:
        fixture = json.loads(FIXTURE.with_name("paraphrase-runs.json").read_text(encoding="utf-8"))
        self.assertEqual(pincite.PARAPHRASE_RUN_WORDS, fixture["run_words"])
        for case in fixture["cases"]:
            with self.subTest(case=case["name"]):
                start, text = case["span"]["start"], case["span"]["text"]
                span = CanonicalSpan("fixture-chunk", "fixture-document", start, start + len(text), text)
                self.assertEqual(
                    pincite._places(pincite._words(case["text"]), span),
                    [tuple(place) for place in case["places"]],
                )

    def test_recorded_mentions(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(pincite.PINCITE_RULE, fixture["version"])
        self.assertEqual(pincite.PAGE_FIT_WINDOW, fixture["page_fit_window"])
        for case in fixture["cases"]:
            with self.subTest(case=case["name"]):
                hits = _fixture_hits(case["hits"])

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
                mentions = pincite.read_pincites(pieces, entries, hits, paraphrase_pincite=case.get("arm", "off"))
                if case.get("arm", "off") == "off":
                    self.assertEqual(mentions, pincite.read_pincites(pieces, entries, hits))
                self.assertEqual(mentions, tuple(MentionPincite(**entry) for entry in case["expected"]))
                self.assert_page_values_hidden(hits, mentions)

    def test_the_measure_replays_each_narrowed_page_set_from_the_rendered_answer(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        for case in fixture["cases"]:
            narrowed = sum(mention["basis"] == "span" for mention in case["expected"])
            if not narrowed:
                continue
            with self.subTest(case=case["name"]):
                self.assert_replayed(_fixture_hits(case["hits"]), case["sentence"], len(case["expected"]), narrowed)

        single = next(case for case in fixture["cases"] if case["name"] == "one page within three")
        hits = _fixture_hits(single["hits"])
        sentence = single["sentence"]
        draft = f"{sentence.removesuffix('.')}; [SRC:1]. The log also says {sentence}"
        first, shared, repeated = self.assert_replayed(hits, draft, 3, 3)
        self.assertEqual(first.lead, shared.lead)
        self.assertNotEqual(first.text, shared.text)
        self.assertEqual(shared.text, repeated.text)
        self.assertNotEqual(shared.lead, repeated.lead)

    def assert_replayed(
        self, hits: dict[int, CitationHit], draft: str, mentions: int, narrowed: int,
    ) -> tuple[research_door.PlacedCitation, ...]:
        passages = []
        chunks = {}
        for hit in hits.values():
            span, facts = hit.span, hit.page_facts
            assert span is not None and facts is not None
            passages.append(research_door.Passage(hit.number, hit.chunk_id, hit.doc_id, span.text))
            chunks[hit.chunk_id] = answer_gates.ChunkFacts(
                hit.doc_id, "fixture-pipeline", span.char_start, span.char_end, sha256(span.text.encode()).hexdigest(),
                answer_gates.OpinionFacts(hit.reporter_cites, hit.docket, hit.case_name),
                tuple(answer_gates.PageRow(row.label, row.char_start, row.char_end, "fixture") for row in facts.rows),
            )

        config = {**PARAGRAPH_CONFIG, PARAPHRASE_PINCITE: "on"}
        gate = hold.ParagraphHold[object](hits.values(), config, **citation_inputs())
        reader = TagReader(hits.values())
        gate.finish(reader.feed(draft) + reader.finish())
        result = gate.resolve()
        assert result is not None
        self.assertEqual(result.end, "complete")
        sentences = _sentence_payloads(result.sentences)
        answer = events.compose_inline(result.text, sentences)
        placed = tuple(
            cite for sentence in sentences
            for cite in research_door._read_sentence_span(sentence, result.text).citations or ()
        )
        self.assertEqual(len(placed), mentions)
        self.assertTrue(all(cite.lead for cite in placed))
        counts = result.report.citations
        self.assertEqual(counts.pincite_basis["span"], narrowed)
        report = answer_gates.ReportCounts(
            counts.full, counts.short, counts.pincites.get("pinned", 0), counts.pincites.get("ranged", 0),
            counts.unpinciteable_lines, paraphrase_pincite=result.report.paraphrase_pincite,
            span=counts.pincite_basis["span"], passage=counts.pincite_basis.get("passage", 0),
        )
        reading = answer_gates.measure(answer, "", passages, chunks, report=report, placed_citations=placed)
        self.assertEqual(reading.pincite_precision.codes, ())
        self.assertTrue(reading.pincite_precision.counted)
        self.assertEqual(dict(reading.pincite_precision.tallies).get("narrowed"), narrowed)
        return placed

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
                pieces = reader.feed(f"{text} [SRC:1].") + reader.finish()
                self.assertEqual(pincite.read_pincites(pieces, (), {hit.number: hit}, paraphrase_pincite="on"), (
                    MentionPincite("unpinciteable", cause, "passage", None),
                ))

    def assert_page_values_hidden(self, hits: dict[int, CitationHit], mentions: tuple[MentionPincite, ...]) -> None:
        for hit in hits.values():
            if hit.span is not None and hit.span.text:
                self.assertNotIn(hit.span.text, repr(hit.span))
                self.assertNotIn(hit.span.text, repr(hit))
            for cite in hit.own_cites:
                self.assertNotIn(cite, repr(hit))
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
