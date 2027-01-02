"""The research turn's event payloads, wire bytes, and reply composition."""

import json
import re
import unittest
from dataclasses import fields
from pathlib import Path
from types import MappingProxyType
from typing import get_args

from gideon.turn import asserted, chip, citation, events, kinds, matterfacts, notice
from gideon.turn.states import State, TurnFailure

MALFORMED_CLOSING_PARTS: tuple[object, ...] = (
    None, {}, "Fictitious raw parts.", [False], [{}],
    [{"kind": "reach"}], [{"text": "Fictitious reach."}], [{"kind": 1, "text": "Fictitious reach."}],
    [{"kind": "reach", "text": []}], [{"kind": "fictitious_new_part", "text": None}],
)


class TurnEvents(unittest.TestCase):
    def test_answer_end_vocabulary(self) -> None:
        self.assertEqual(set(get_args(events.EndWord)), {"complete", "truncated", "tripped", "abstained", "unverified"})

    def test_sentence_vocabulary_matches_the_kind_rule(self) -> None:
        self.assertEqual(get_args(events.SentenceKind), get_args(kinds.SentenceKind))
        self.assertEqual(set(get_args(events.SentenceShown)), {"sentence", "placeholder", "removed"})

    def test_closing_part_vocabulary(self) -> None:
        self.assertEqual(
            get_args(events.ClosingPartKind),
            ("refusal", "thin_support", "cut_short", "removals", "attachments", "matter_documents", "reach", "statutes", "footer"),
        )

    def test_closing_payloads_keep_the_fields_of_each_kind(self) -> None:
        for kind in get_args(events.ClosingPartKind):
            with self.subTest(kind=kind):
                part = notice.ClosingPart(kind, "Invented closing.")
                expected: dict[str, object] = {"kind": kind, "text": part.text}
                if kind == "removals":
                    part = notice.ClosingPart(kind, part.text, (("source_not_found", 2),))
                    expected["reasons"] = [{"reason": "source_not_found", "count": 2}]
                if kind == "matter_documents":
                    part = notice.ClosingPart(kind, part.text, matter_documents={
                        "counts": {"ready": 1, "processing": 0, "failed": 3, "total": 4},
                        "failed": [{"name": "Fiction.zip", "container": True, "reasons": {"empty": 2}}],
                        "failed_more": {"encrypted": 1},
                    })
                    assert part.matter_documents is not None
                    expected.update(part.matter_documents)
                self.assertEqual(events.closing_part_payload(part), expected)
                self.assertEqual(list(events.closing_part_payload(part)), list(expected))
        with self.assertRaises(ValueError):
            events.closing_part_payload(notice.ClosingPart("matter_documents", "Invented missing fields."))

    def test_opinion_path_depends_on_the_passage_id_and_tier(self) -> None:
        chunk_id = "0123456789abcdef" * 4
        path = events.OPINION_PREFIX + chunk_id
        self.assertEqual(events.opinion_path(chunk_id, {"authority_tier": "controlling"}), path)
        self.assertEqual(events.opinion_path(chunk_id, {}), path)
        self.assertIsNone(events.opinion_path(chunk_id, {"authority_tier": "matter"}))
        for invalid in ("fixture-chunk", chunk_id[:-1], chunk_id + "0", chunk_id.upper(), chunk_id[:-1] + "g"):
            with self.subTest(chunk_id=invalid):
                self.assertIsNone(events.opinion_path(invalid, {}))

    def test_passage_carries_its_number_id_rank_and_source_chip(self) -> None:
        self.assertEqual(
            events.passage(
                2, "fixture-chunk", 7, name="Fictitious party [2]",
                citation="Fictitious case (negative cite — check) (dissenting opinion) [persuasive] [unpublished] [2]",
                document="Fictitious chunk.\nSecond line.",
                attribution="Fictitious case (Fictitious Court 2099) | Persuasive authority | Dissenting opinion",
                risk_state="caution", risk_parenthetical="(negative cite — check)",
                badges=("persuasive", "unpublished"), bare_citation="Fictitious case (dissenting opinion)",
                writing_label="(dissenting opinion)",
                treatment_panel={"heading": "Fictitious signals", "paragraphs": ["Fictitious first.", "Fictitious second."]},
                payload=MappingProxyType({
                    "doc_id": "fixture-doc", "section_type": "dissent", "case": "99001", "writing": "dissent:document:fixture-doc",
                }),
            ),
            b'event: passage\ndata: {"number":2,"chunk_id":"fixture-chunk","pool_rank":7,'
            b'"name":"Fictitious party [2]",'
            b'"citation":"Fictitious case (negative cite \\u2014 check) (dissenting opinion) [persuasive] [unpublished] [2]",'
            b'"document":"Fictitious chunk.\\nSecond line.",'
            b'"attribution":"Fictitious case (Fictitious Court 2099) | Persuasive authority | Dissenting opinion",'
            b'"risk_state":"caution",'
            b'"risk_parenthetical":"(negative cite \\u2014 check)",'
            b'"badges":["persuasive","unpublished"],"bare_citation":"Fictitious case (dissenting opinion)",'
            b'"writing_label":"(dissenting opinion)",'
            b'"treatment_panel":{"heading":"Fictitious signals","paragraphs":["Fictitious first.","Fictitious second."]},'
            b'"opinion_path":null,"asserted_citations":null,'
            b'"payload":{"doc_id":"fixture-doc","section_type":"dissent","case":"99001","writing":"dissent:document:fixture-doc"}}\n\n',
        )

    def test_passage_encodes_missing_risk_citation_parts_and_panel(self) -> None:
        self.assertEqual(
            events.passage(1, "fixture-chunk", 1, name="Fictitious party", citation="Fictitious opinion",
                           document="Fictitious text.", payload={}),
            b'event: passage\ndata: {"number":1,"chunk_id":"fixture-chunk","pool_rank":1,'
            b'"name":"Fictitious party","citation":"Fictitious opinion","document":"Fictitious text.",'
            b'"attribution":"","risk_state":null,"risk_parenthetical":null,"badges":[],"bare_citation":"",'
            b'"writing_label":null,"treatment_panel":null,"opinion_path":null,"asserted_citations":null,"payload":{}}\n\n',
        )

    def test_asserted_words_follow_the_displayed_states_readings_and_forms(self) -> None:
        self.assertEqual(set(get_args(events.AssertedState)), set(get_args(asserted.State)) - {"listing"})
        self.assertEqual(set(get_args(events.AssertedReading)), {"held", "not_held", "unknown"})
        self.assertEqual(get_args(events.AssertedMentionPayload.__annotations__["form"]), get_args(asserted.CiteForm))

    def test_asserted_citations_travel_beside_the_stored_payload(self) -> None:
        self.assertEqual(
            events.passage(
                1, "fixture-chunk", 1, name="Fictitious brief", citation="Fictitious brief [1]",
                document="Fictitious passage.", payload={"doc_id": "fixture-doc"},
                asserted_citations={
                    "state": "read", "document": "Fictitious brief", "line": None,
                    "entries": [{
                        "reading": "held", "coordinate": "9 Test 1", "citation": "Fictitious Quay, 9 Test 1",
                        "opinion": "fixture-opinion", "line": None,
                        "mentions": [{"form": "full", "pin": "23"}, {"form": "id", "pin": None}],
                    }],
                },
            ),
            b'event: passage\ndata: {"number":1,"chunk_id":"fixture-chunk","pool_rank":1,'
            b'"name":"Fictitious brief","citation":"Fictitious brief [1]","document":"Fictitious passage.",'
            b'"attribution":"","risk_state":null,"risk_parenthetical":null,"badges":[],"bare_citation":"",'
            b'"writing_label":null,"treatment_panel":null,"opinion_path":null,'
            b'"asserted_citations":{"state":"read","document":"Fictitious brief","line":null,"entries":['
            b'{"reading":"held","coordinate":"9 Test 1","citation":"Fictitious Quay, 9 Test 1",'
            b'"opinion":"fixture-opinion","line":null,"mentions":[{"form":"full","pin":"23"},{"form":"id","pin":null}]}]},'
            b'"payload":{"doc_id":"fixture-doc"}}\n\n',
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
                    + end.encode() + b'","timings_ms":{"total":2500.0},"sentences":[],"parts":[]}\n\n',
                )

    def test_answer_encodes_closing_parts_after_sentences(self) -> None:
        self.assertEqual(
            events.answer("Fictitious answer.", "complete", {}, parts=(
                {"kind": "thin_support", "text": "Fictitious support."},
                {"kind": "removals", "text": "Fictitious removals.", "reasons": [{"reason": "fictitious", "count": 2}]},
                {"kind": "attachments", "text": "Fictitious attachment notice."},
                {"kind": "reach", "text": "Fictitious scope."},
                {"kind": "footer", "text": "Fictitious footer."},
            )),
            b'event: answer\ndata: {"text":"Fictitious answer.","end":"complete","timings_ms":{},"sentences":[],'
            b'"parts":[{"kind":"thin_support","text":"Fictitious support."},'
            b'{"kind":"removals","text":"Fictitious removals.","reasons":[{"reason":"fictitious","count":2}]},'
            b'{"kind":"attachments","text":"Fictitious attachment notice."},'
            b'{"kind":"reach","text":"Fictitious scope."},{"kind":"footer","text":"Fictitious footer."}]}\n\n',
        )

    def test_tripped_answer_carries_the_family(self) -> None:
        self.assertEqual(
            events.answer("Fictitious refusal", "tripped", {"total": 2500.0}, family="fixture-family"),
            b'event: answer\ndata: {"text":"Fictitious refusal","end":"tripped",'
            b'"family":"fixture-family","timings_ms":{"total":2500.0},"sentences":[],"parts":[]}\n\n',
        )

    def test_text_span_encodes_details_as_pairs(self) -> None:
        span: events.SentencePayload = {
            "start": 0, "end": len("14 days."), "kind": "user_fact", "shown": "sentence", "details": ((0, len("14 days")),),
            "citations": [], "quotations": [], "reason": None,
        }
        self.assertEqual(
            events.text("14 days.", (span,)),
            b'event: text\ndata: {"text":"14 days.","sentences":['
            b'{"start":0,"end":8,"kind":"user_fact","shown":"sentence","details":[[0,7]],'
            b'"citations":[],"quotations":[],"reason":null}]}\n\n',
        )

    def test_text_and_answer_compose_citations_in_order_at_code_point_offsets(self) -> None:
        clean = '🪧 “Fictitious lantern”.\r\nFictitious closing.'
        quote_end = clean.index("”") + 1
        boundary = quote_end + 1
        span: events.SentencePayload = {
            "start": 0, "end": boundary, "kind": "source_claim", "shown": "sentence", "details": (),
            "citations": [
                {
                    "offset": quote_end, "passage": 3, "before": " ", "text": "Fictitious Dock [3]",
                    "form": "full", "bare_text": "Fictitious Dock", "unpinciteable_line": None,
                    "pages": None, "pincite": "none", "full_bare_text": "Fictitious Dock",
                },
                {
                    "offset": boundary, "passage": 1, "before": " ", "text": "Fictitious Zed [1]",
                    "form": "short", "bare_text": "Fictitious Zed", "unpinciteable_line": None,
                    "pages": None, "pincite": "none", "full_bare_text": "Fictitious Zed v. Quay",
                },
                {
                    "offset": boundary, "passage": 2, "before": "; ", "text": "Fictitious Alder [2]",
                    "form": "full", "bare_text": "Fictitious Alder", "unpinciteable_line": None,
                    "pages": None, "pincite": "none", "full_bare_text": "Fictitious Alder",
                },
            ],
            "quotations": [{"start": clean.index("“"), "end": quote_end, "whole": False}], "reason": None,
        }
        citation_only: events.SentencePayload = {
            "start": boundary, "end": boundary, "kind": "source_claim", "shown": "sentence", "details": (),
            "citations": [{
                "offset": boundary, "passage": 4, "before": "\t", "text": "Fictitious Beacon [4]",
                "form": "full", "bare_text": "Fictitious Beacon", "unpinciteable_line": None,
                "pages": None, "pincite": "none", "full_bare_text": "Fictitious Beacon",
            }],
            "quotations": [], "reason": None,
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

    def test_reply_composes_only_displayed_parts_in_wire_order(self) -> None:
        text = "Fictitious answer."
        parts = [
            {"kind": "thin_support", "text": "Fictitious support."},
            {"kind": "cut_short", "text": "Fictitious truncation."},
            {"kind": "removals", "text": "Fictitious removal.", "reasons": [{"reason": "fictitious", "count": 1}]},
            {"kind": "attachments", "text": "Fictitious attachment notice."},
            {"kind": "matter_documents", "text": "Invented private document name."},
            {"kind": "reach", "text": "Fictitious reach."},
            {"kind": "fictitious_new_part", "text": "Fictitious extra."},
            {"kind": "statutes", "text": "Fictitious statute notice."},
            {"kind": "footer", "text": "Fictitious footer."},
        ]
        self.assertEqual(events.compose_reply(text, []), text)
        self.assertEqual(events.compose_reply(text, [], []), text)
        self.assertEqual(
            events.compose_reply(text, [], parts),
            f"{text}\n\nFictitious support.\n\nFictitious reach.\n\nFictitious statute notice.\n\nFictitious footer.",
        )

    def test_refusal_separator_follows_wire_text_and_citations(self) -> None:
        refusal = "Fictitious refusal."
        parts = [{"kind": "refusal", "text": refusal}, {"kind": "reach", "text": "Fictitious reach."}]
        closing = f"{refusal}\n\nFictitious reach."
        citation = [{"start": 0, "end": 0, "citations": [
            {"offset": 0, "passage": 1, "before": "", "text": "Fictitious Quay [1]"},
        ]}]
        for text, sentences, expected in (
            ("", [], closing), (" \t", [], " \t" + closing),
            ("Fictitious answer.", [], "Fictitious answer.\n\n" + closing),
            ("", citation, "Fictitious Quay [1]\n\n" + closing),
        ):
            with self.subTest(text=text, citations=bool(sentences)):
                self.assertEqual(events.compose_reply(text, sentences, parts), expected)

    def test_reply_refuses_unreadable_parts_without_text(self) -> None:
        for index, parts in enumerate(MALFORMED_CLOSING_PARTS):
            with self.subTest(case=index), self.assertRaisesRegex(ValueError, "^invalid inline composition$"):
                events.compose_reply("Fictitious private answer.", [], parts)

    def test_failure_carries_the_fixed_refusal_body(self) -> None:
        self.assertEqual(
            events.failure(TurnFailure(State.GENERATOR_UNAVAILABLE, "generate")),
            b'event: failure\ndata: {"error":{"message":"The answer could not be completed. Try again in a minute.",'
            b'"type":"server_error","param":"generate","code":"generator_unavailable"}}\n\n',
        )


class TurnEventsDocument(unittest.TestCase):
    def setUp(self) -> None:
        document = Path(__file__).resolve().parents[1] / "docs" / "turn-events.md"
        self.tables: dict[tuple[str, ...], list[list[str]]] = {}
        headings: list[str] = []
        for line in document.read_text(encoding="utf-8").splitlines():
            if heading := re.fullmatch(r"(#{2,4}) (.+)", line):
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
        bare_citation = "Fictitious Quay, 999 F.4th 41"
        parenthetical = "(negative cite — check)"
        badge_keys = ("persuasive", "unpublished")
        badge_text = "[persuasive] [unpublished]"
        line = notice.UNPINCITEABLE_LINE
        span: events.SentencePayload = {
            "start": 0, "end": len(text), "kind": "source_claim", "shown": "sentence", "details": (),
            "citations": [{
                "offset": quote_end, "passage": 1, "before": " ",
                "text": f"{bare_citation} {line} {parenthetical} {badge_text} [1]",
                "form": "full", "bare_text": bare_citation, "unpinciteable_line": line,
                "pages": None, "pincite": "unavailable", "full_bare_text": bare_citation,
            }],
            "quotations": [{"start": text.index("“"), "end": quote_end, "whole": False}], "reason": None,
        }
        retained = f"{text} {notice.REMOVAL_NOTICE}"
        reason = notice.removal_reason("tag_resolution", "malformed")
        removed_span: events.SentencePayload = {
            "start": len(text) + 1, "end": len(retained), "kind": "source_claim", "shown": "removed", "details": (),
            "citations": [], "quotations": [], "reason": reason,
        }
        parts: tuple[events.ClosingPartPayload, ...] = (
            {"kind": "refusal", "text": "Fictitious refusal."},
            {"kind": "thin_support", "text": "Fictitious support notice."},
            {"kind": "cut_short", "text": "Fictitious length notice."},
            {"kind": "removals", "text": "Fictitious removal notice.", "reasons": [{"reason": reason, "count": 1}]},
            {"kind": "attachments", "text": "Fictitious attachment notice."},
            {"kind": "matter_documents", "text": "Fictitious document figures.",
             "counts": {"ready": 1, "processing": 0, "failed": 0, "total": 1}, "failed": [], "failed_more": {}},
            {"kind": "reach", "text": "Fictitious search limits."},
            {"kind": "statutes", "text": "Fictitious statute notice."},
            {"kind": "footer", "text": "Fictitious footer."},
        )
        variants = {
            ("`passage`",): events.passage(
                1, "abcdef01" * 8, 1, name="Fictitious Quay [1]", citation=f"{bare_citation} {parenthetical} {badge_text} [1]",
                risk_state="caution", risk_parenthetical=parenthetical,
                badges=badge_keys, bare_citation=bare_citation,
                treatment_panel={"heading": "Fictitious signals", "paragraphs": ["Fictitious treatment."]},
                document="Fictitious record.", payload={
                    "doc_id": "fixture-doc", "section_type": "majority", "case": "99001", "writing": "majority",
                },
            ),
            ("`phase`", "`retrieve`"): events.phase("retrieve", {"pool": []}, line="Fictitious retrieval status."),
            ("`phase`", "`generate`"): events.phase("generate", 1, line="Fictitious generation status."),
            ("`phase`", "`repair`"): events.phase("repair", 1, line="Fictitious repair status."),
            ("`text`",): events.text(text, (span,)),
            ("`answer`", "Without `family`"): events.answer(text, "complete", {"total": 12.0}, sentences=(span,)),
            ("`answer`", "With `family`"): events.answer(
                retained, "tripped", {"total": 12.0}, family="fixture-family", sentences=(span, removed_span), parts=parts,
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
                if kind == "passage":
                    _, field_type, meaning = next(row for row in self.tables[heading] if row[0] == "`opinion_path`")
                    self.assertEqual(field_type, "String or `null`")
                    self.assertIn("`chunk_id`", meaning)
                    self.assertEqual(body["opinion_path"], events.OPINION_PREFIX + body["chunk_id"])
                    _, field_type, meaning = next(row for row in self.tables[heading] if row[0] == "`treatment_panel`")
                    self.assertEqual(field_type, "Object or `null`")
                    self.assertEqual(set(re.findall(r"`([^`]+)`", meaning)), body["treatment_panel"].keys())
                    _, field_type, meaning = next(row for row in self.tables[heading] if row[0] == "`payload`")
                    self.assertEqual(field_type, "Object")
                    self.assertEqual(set(re.findall(r"`([^`]+)`", meaning)), body["payload"].keys())
                    self.assertIn("by `case` and `writing` together", meaning)
                if kind == "phase":
                    self.assertEqual(body["stage"], heading[1][1:-1])
                if kind in {"text", "answer"}:
                    sentence, *remaining = body["sentences"]
                    (citation,) = sentence["citations"]
                    (quotation,) = sentence["quotations"]
                    self.assertEqual(self.table_keys("Sentence spans"), sentence.keys())
                    self.assertEqual(self.table_keys("Citation entries"), citation.keys())
                    self.assertEqual(self.table_keys("Quotation entries"), quotation.keys())
                    if "family" in body:
                        (removed,) = remaining
                        self.assertEqual(self.table_keys("Sentence spans"), removed.keys())
                        self.assertEqual((removed["shown"], removed["reason"]), ("removed", reason))
                    else:
                        self.assertEqual(remaining, [])
                if kind == "answer" and "family" in body:
                    part_keys = self.table_keys("Closing parts")
                    self.assertEqual(self.table_keys("Closing parts", "Closing part kinds"), {part["kind"] for part in body["parts"]})
                    for part in body["parts"]:
                        if part["kind"] == "removals":
                            self.assertEqual(part_keys - {"counts", "failed", "failed_more"}, part.keys())
                            (entry,) = part["reasons"]
                            self.assertEqual(self.table_keys("Closing parts", "Removal reason entries"), entry.keys())
                        elif part["kind"] == "matter_documents":
                            self.assertEqual(part_keys - {"reasons"}, part.keys())
                        else:
                            self.assertEqual(part_keys - {"reasons", "counts", "failed", "failed_more"}, part.keys())

    def test_asserted_tables_match_the_wire_fields_and_words(self) -> None:
        heading = ("Matter passages", "Asserted citations")
        self.assertEqual(self.table_keys(*heading), events.AssertedCitationsPayload.__required_keys__)
        self.assertEqual(self.table_keys(*heading, "Citation entries"), events.AssertedEntryPayload.__required_keys__)
        self.assertEqual(self.table_keys(*heading, "Citation mentions"), events.AssertedMentionPayload.__required_keys__)
        self.assertEqual(self.table_keys(*heading, "Citation states"), set(get_args(events.AssertedState)))
        self.assertEqual(self.table_keys(*heading, "Citation readings"), set(get_args(events.AssertedReading)))
        forms = events.AssertedMentionPayload.__annotations__["form"]
        self.assertEqual(self.table_keys(*heading, "Mention forms"), set(get_args(forms)))

    def test_document_word_tables_match_the_wire_vocabularies(self) -> None:
        self.assertEqual(self.table_keys("Matter passages", "File types"), matterfacts.FILE_TYPES)
        self.assertEqual(self.table_keys("Matter passages", "Source facts"), set(matterfacts.SOURCE_FACTS))
        metadata = {field.name for field in fields(matterfacts.MatterFacts)} - {"file_type", "source_facts"}
        self.assertEqual(self.table_keys("Matter passages", "File metadata"), metadata)
        _, _, *facts = self.tables[("Matter passages", "Source facts")]
        self.assertEqual([key for key, _ in facts], [f"`{key}`" for key in matterfacts.SOURCE_FACTS])
        _, _, *types = self.tables[("Matter passages", "File types")]
        shown = {extension.strip(" `") for *_, extensions in types for extension in extensions.split(",")}
        self.assertEqual(shown | {".zip"}, chip.MATTER_EXTENSIONS)
        self.assertEqual(self.table_keys("Badges"), citation.BADGE_KEYS)
        self.assertEqual(self.table_keys("Citation entries", "Citation forms"), set(get_args(events.CitationForm)))
        _, _, *forms = self.tables[("Citation entries", "Citation forms")]
        self.assertEqual(dict(forms)["`short`"], "A later displayed citation to the same case.")
        self.assertEqual(get_args(events.CitationForm), get_args(citation.CitationForm))
        self.assertEqual(self.table_keys("Citation entries", "Pincite words"), set(get_args(events.PinciteWord)))
        self.assertEqual(get_args(events.PinciteWord), get_args(citation.PinciteWord))
        _, _, *phrases = self.tables[("Matter documents", "Matter failure reasons")]
        self.assertEqual({word.strip("`"): phrase for word, phrase in phrases}, notice.MATTER_FAILURE_PHRASES)
        self.assertEqual(len(phrases), len(notice.MATTER_FAILURE_PHRASES))
        self.assertEqual(self.table_keys("Answer end words"), set(get_args(events.EndWord)))
        self.assertEqual(self.table_keys("Sentence spans", "Sentence kinds"), set(get_args(events.SentenceKind)))
        self.assertEqual(self.table_keys("Sentence spans", "Shown words"), set(get_args(events.SentenceShown)))
        self.assertEqual(self.table_keys("Closing parts", "Closing part kinds"), set(get_args(events.ClosingPartKind)))
        self.assertEqual(self.table_keys("Removal reasons"), set(get_args(notice.RemovalReason)))

    def test_document_offset_example_counts_code_points_and_utf16_units(self) -> None:
        _, _, (example, code_points, utf16_units) = self.tables[("Offsets", "Offset example")]
        self.assertRegex(example, r"^`[^`]+`$")
        text = example[1:-1]
        prefix = text[:text.index(".")]
        self.assertEqual(int(code_points), len(prefix))
        self.assertEqual(int(utf16_units), len(prefix.encode("utf-16-le")) // 2)
        self.assertGreater(int(utf16_units), int(code_points))
