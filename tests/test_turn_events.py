"""The research turn's event payloads, wire bytes, and inline composition."""

import json
import re
import unittest
from pathlib import Path
from types import MappingProxyType
from typing import get_args

from gideon.turn import events, kinds
from gideon.turn.states import State, TurnFailure


class TurnEvents(unittest.TestCase):
    def test_answer_end_vocabulary(self) -> None:
        self.assertEqual(set(get_args(events.EndWord)), {"complete", "truncated", "tripped", "abstained", "unverified"})

    def test_sentence_vocabulary_matches_the_kind_rule(self) -> None:
        self.assertEqual(get_args(events.SentenceKind), get_args(kinds.SentenceKind))
        self.assertEqual(set(get_args(events.SentenceShown)), {"sentence", "placeholder", "removed"})

    def test_passage_carries_its_number_id_rank_and_source_chip(self) -> None:
        self.assertEqual(
            events.passage(
                2, "fixture-chunk", 7, name="Fictitious party [2]",
                citation="Fictitious case [2]", document="Fictitious chunk.\nSecond line.",
                payload=MappingProxyType({"doc_id": "fixture-doc", "section_type": "majority"}),
            ),
            b'event: passage\ndata: {"number":2,"chunk_id":"fixture-chunk","pool_rank":7,'
            b'"name":"Fictitious party [2]","citation":"Fictitious case [2]","document":"Fictitious chunk.\\nSecond line.",'
            b'"payload":{"doc_id":"fixture-doc","section_type":"majority"}}\n\n',
        )

    def test_retrieve_phase_carries_the_retrieval_reply_and_line(self) -> None:
        retrieval = {"stage": "retrieve", "pool": [{"chunk_id": "fixture-chunk"}]}
        self.assertEqual(
            events.phase("retrieve", retrieval, line="Fictitious search · 1 passage"),
            b'event: phase\ndata: {"stage":"retrieve","retrieval":'
            b'{"stage":"retrieve","pool":[{"chunk_id":"fixture-chunk"}]},'
            b'"line":"Fictitious search \\u00b7 1 passage"}\n\n',
        )

    def test_generate_and_repair_phases_carry_their_counts_and_lines(self) -> None:
        self.assertEqual(
            events.phase("generate", 2, line="Fictitious generation status."),
            b'event: phase\ndata: {"stage":"generate","attempt":2,"line":"Fictitious generation status."}\n\n',
        )
        self.assertEqual(
            events.phase("repair", 3, line="Fictitious repair status."),
            b'event: phase\ndata: {"stage":"repair","sent":3,"line":"Fictitious repair status."}\n\n',
        )

    def test_text_carries_a_paragraph_on_one_data_line(self) -> None:
        self.assertEqual(
            events.text('Fictitious “quoted” text\r\nSecond line'),
            b'event: text\ndata: {"text":"Fictitious \\u201cquoted\\u201d text\\r\\nSecond line","sentences":[]}\n\n',
        )

    def test_answer_carries_the_displayed_text_end_and_timings(self) -> None:
        for end in ("complete", "truncated", "abstained", "unverified"):
            with self.subTest(end=end):
                self.assertEqual(
                    events.answer("Fictitious answer", end, {"total": 2500.0}),
                    b'event: answer\ndata: {"text":"Fictitious answer","end":"'
                    + end.encode() + b'","timings_ms":{"total":2500.0},"sentences":[]}\n\n',
                )

    def test_tripped_answer_carries_the_family(self) -> None:
        self.assertEqual(
            events.answer("Fictitious refusal", "tripped", {"total": 2500.0}, family="fixture-family"),
            b'event: answer\ndata: {"text":"Fictitious refusal","end":"tripped",'
            b'"family":"fixture-family","timings_ms":{"total":2500.0},"sentences":[]}\n\n',
        )

    def test_text_span_encodes_details_as_pairs(self) -> None:
        span: events.SentencePayload = {
            "start": 0, "end": len("14 days."), "kind": "user_fact", "shown": "sentence", "details": ((0, len("14 days")),),
            "citations": [], "quotations": [],
        }
        self.assertEqual(
            events.text("14 days.", (span,)),
            b'event: text\ndata: {"text":"14 days.","sentences":['
            b'{"start":0,"end":8,"kind":"user_fact","shown":"sentence","details":[[0,7]],'
            b'"citations":[],"quotations":[]}]}\n\n',
        )

    def test_text_and_answer_compose_citations_in_order_at_code_point_offsets(self) -> None:
        clean = '🪧 “Fictitious lantern”.\r\nFictitious closing.'
        quote_end = clean.index("”") + 1
        boundary = quote_end + 1
        span: events.SentencePayload = {
            "start": 0, "end": boundary, "kind": "source_claim", "shown": "sentence", "details": (),
            "citations": [
                {"offset": quote_end, "passage": 3, "before": " ", "text": "Fictitious Dock [3]"},
                {"offset": boundary, "passage": 1, "before": " ", "text": "Fictitious Zed [1]"},
                {"offset": boundary, "passage": 2, "before": "; ", "text": "Fictitious Alder [2]"},
            ],
            "quotations": [{"start": clean.index("“"), "end": quote_end, "whole": False}],
        }
        citation_only: events.SentencePayload = {
            "start": boundary, "end": boundary, "kind": "source_claim", "shown": "sentence", "details": (),
            "citations": [{"offset": boundary, "passage": 4, "before": "\t", "text": "Fictitious Beacon [4]"}],
            "quotations": [],
        }
        spans = (span, citation_only)
        expected = (
            '🪧 “Fictitious lantern” Fictitious Dock [3]. Fictitious Zed [1]; Fictitious Alder [2]'
            '\tFictitious Beacon [4]\r\nFictitious closing.'
        )
        for encoded in (events.text(clean, spans), events.answer(clean, "complete", {}, sentences=spans)):
            kind, data, _ = encoded.splitlines()
            with self.subTest(kind=kind):
                body = json.loads(data.removeprefix(b"data: "))
                self.assertEqual(body["text"], clean)
                self.assertEqual(body["sentences"][0]["citations"], span["citations"])
                self.assertEqual(body["sentences"][0]["quotations"], span["quotations"])
                self.assertEqual(events.compose_inline(body["text"], body["sentences"]), expected)

    def test_inline_composition_accepts_text_without_citations(self) -> None:
        text = "Fictitious analysis."
        self.assertEqual(events.compose_inline(text, []), text)
        self.assertEqual(events.compose_inline(text, [{"start": 0, "end": len(text)}]), text)

    def test_inline_composition_refuses_unreadable_spans_and_citations_without_text(self) -> None:
        text = "A fictitious sentence."
        citation = {"offset": 2, "passage": 1, "before": " ", "text": "Fictitious secret citation [1]"}
        span = {"start": 1, "end": len(text) - 1, "citations": [citation]}
        cases: list[tuple[object, object]] = [
            (False, []), (text, None), (text, {}), (text, [False]),
        ]
        span_changes: tuple[dict[str, object], ...] = (
            {"start": None}, {"start": True}, {"start": -1}, {"end": "2"}, {"end": 0}, {"end": len(text) + 1},
            {"end": span["start"], "citations": []}, {"citations": None}, {"citations": {}}, {"citations": [False]},
        )
        citation_changes: tuple[dict[str, object], ...] = (
            {"offset": None}, {"offset": True}, {"offset": 2.0}, {"offset": 0}, {"offset": len(text)},
            {"passage": None}, {"passage": True}, {"passage": 1.0}, {"passage": 0}, {"passage": -1},
            {"before": None}, {"text": []},
        )
        cases.extend((text, [span | change]) for change in span_changes)
        cases.extend((text, [span | {"citations": [citation | change]}]) for change in citation_changes)
        for index, (raw_text, raw_sentences) in enumerate(cases):
            with self.subTest(case=index), self.assertRaisesRegex(ValueError, "^invalid inline composition$"):
                events.compose_inline(raw_text, raw_sentences)

    def test_failure_carries_the_fixed_refusal_body(self) -> None:
        self.assertEqual(
            events.failure(TurnFailure(State.GENERATOR_UNAVAILABLE, "generate")),
            b'event: failure\ndata: {"error":{"message":"The generator is unavailable.",'
            b'"type":"server_error","param":"generate","code":"generator_unavailable"}}\n\n',
        )


class TurnEventsDocument(unittest.TestCase):
    def setUp(self) -> None:
        document = Path(__file__).resolve().parents[1] / "docs" / "turn-events.md"
        self.tables: dict[tuple[str, ...], list[list[str]]] = {}
        headings: list[str] = []
        for line in document.read_text(encoding="utf-8").splitlines():
            if heading := re.fullmatch(r"(##|###) (.+)", line):
                headings[len(heading[1]) - 2:] = [heading[2]]
            elif line.startswith("|") and line.endswith("|"):
                cells = [cell.strip() for cell in line[1:-1].split("|")]
                self.tables.setdefault(tuple(headings), []).append(cells)

    def table_keys(self, *heading: str) -> set[str]:
        _, _, *rows = self.tables[heading]
        names = [row[0] for row in rows]
        for name in names:
            self.assertRegex(name, r"^`[^`]+`$")
        self.assertEqual(len(names), len(set(names)))
        return {name[1:-1] for name in names}

    def test_document_tables_match_every_encoded_event_variant(self) -> None:
        text = "The log says “Fictitious record”."
        quote_end = text.index("”") + 1
        span: events.SentencePayload = {
            "start": 0, "end": len(text), "kind": "source_claim", "shown": "sentence", "details": (),
            "citations": [{"offset": quote_end, "passage": 1, "before": " ", "text": "Fictitious Quay [1]"}],
            "quotations": [{"start": text.index("“"), "end": quote_end, "whole": False}],
        }
        variants = {
            ("`passage`",): events.passage(
                1, "fixture-chunk", 1, name="Fictitious Quay [1]", citation="Fictitious Quay [1]",
                document="Fictitious record.", payload={"section_type": "majority"},
            ),
            ("`phase`", "`retrieve`"): events.phase("retrieve", {"pool": []}, line="Fictitious retrieval status."),
            ("`phase`", "`generate`"): events.phase("generate", 1, line="Fictitious generation status."),
            ("`phase`", "`repair`"): events.phase("repair", 1, line="Fictitious repair status."),
            ("`text`",): events.text(text, (span,)),
            ("`answer`", "Without `family`"): events.answer(text, "complete", {"total": 12.0}, sentences=(span,)),
            ("`answer`", "With `family`"): events.answer(
                text + "\n\nFictitious refusal.", "tripped", {"total": 12.0}, family="fixture-family", sentences=(span,),
            ),
            ("`failure`",): events.failure(TurnFailure(State.GENERATOR_UNAVAILABLE, "generate")),
        }
        document_events = {heading for heading in self.tables if heading[0].startswith("`")}
        self.assertEqual(document_events, variants.keys())
        self.assertEqual({heading[0][1:-1] for heading in document_events}, set(get_args(events.EventKind)))

        for heading, encoded in variants.items():
            with self.subTest(heading=heading):
                name, data, _ = encoded.splitlines()
                kind = name.removeprefix(b"event: ").decode()
                self.assertEqual(kind, heading[0][1:-1])
                body = json.loads(data.removeprefix(b"data: "))
                self.assertEqual(self.table_keys(*heading), body.keys())
                if kind == "phase":
                    self.assertEqual(body["stage"], heading[1][1:-1])
                if kind in {"text", "answer"}:
                    (sentence,) = body["sentences"]
                    (citation,) = sentence["citations"]
                    (quotation,) = sentence["quotations"]
                    self.assertEqual(self.table_keys("Sentence spans"), sentence.keys())
                    self.assertEqual(self.table_keys("Citation entries"), citation.keys())
                    self.assertEqual(self.table_keys("Quotation entries"), quotation.keys())

    def test_document_word_tables_match_the_wire_vocabularies(self) -> None:
        self.assertEqual(self.table_keys("Answer end words"), set(get_args(events.EndWord)))
        self.assertEqual(self.table_keys("Sentence spans", "Sentence kinds"), set(get_args(events.SentenceKind)))
        self.assertEqual(self.table_keys("Sentence spans", "Shown words"), set(get_args(events.SentenceShown)))

    def test_document_offset_example_counts_code_points_and_utf16_units(self) -> None:
        _, _, (example, code_points, utf16_units) = self.tables[("Offsets", "Offset example")]
        self.assertRegex(example, r"^`[^`]+`$")
        text = example[1:-1]
        prefix = text[:text.index(".")]
        self.assertEqual(int(code_points), len(prefix))
        self.assertEqual(int(utf16_units), len(prefix.encode("utf-16-le")) // 2)
        self.assertGreater(int(utf16_units), int(code_points))
