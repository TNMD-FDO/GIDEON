"""The research turn's event payloads and wire bytes."""

import unittest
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
        }
        self.assertEqual(
            events.text("14 days.", (span,)),
            b'event: text\ndata: {"text":"14 days.","sentences":['
            b'{"start":0,"end":8,"kind":"user_fact","shown":"sentence","details":[[0,7]]}]}\n\n',
        )

    def test_failure_carries_the_fixed_refusal_body(self) -> None:
        self.assertEqual(
            events.failure(TurnFailure(State.GENERATOR_UNAVAILABLE, "generate")),
            b'event: failure\ndata: {"error":{"message":"The generator is unavailable.",'
            b'"type":"server_error","param":"generate","code":"generator_unavailable"}}\n\n',
        )
