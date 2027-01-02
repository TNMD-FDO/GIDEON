"""The lag window's output and terminal outcomes over generator streams."""

import json
import unittest
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from test_api_judged import seed_cases, seed_chunks, seed_documents
from test_turn_hold import (
    CLEAN_DEADLINE,
    DEADLINE_PASSAGE,
    PARAGRAPH_CONFIG,
    TAGGED_DEADLINE,
    citation_inputs,
)
from test_turn_legs import turn_fixture

from gideon import guardrail
from gideon.api.progress import REASONING_KEYS
from gideon.api.sse import DONE_EVENT, EventReassembler, SSEEventTooLargeError
from gideon.turn import events, notice, readycount
from gideon.turn.answer import (
    LEGAL_BRANCH,
    AnswerMechanics,
    AnswerStep,
    AnswerText,
    TokenUsage,
    stream_state,
)
from gideon.turn.citation import (
    CanonicalSpan,
    CitationHit,
    PlacedCitation,
    TagReader,
    render_citation,
)
from gideon.turn.events import EndWord, SentenceKind, SentenceShown
from gideon.turn.hold import LineReadDisagreement, ParagraphHold, SentenceSpan
from gideon.turn.prompt import (
    LEGAL_INSTRUCTION_3,
    EvidenceHit,
    PromptProvenance,
    legal_messages,
)
from gideon.turn.research import RELEASE_UNIT, RELEASE_UNITS, RESEARCH_CONFIG

FIXTURES = Path(__file__).with_name("fixtures") / "turn"
QUOTED_MARKER_STREAM = FIXTURES / "generator-quoted-marker.sse"
QUESTION = "What did the fictitious harbor board decide?"
ENGINE_ERROR = '{"error":{"message":"Fictitious generator diagnostics"}}'
CITATION_HIT = CitationHit(
    number=1, chunk_id="fixture-chunk", doc_id="fixture-doc", case_name="Fictitious Harbor v. Beacon",
    reporter_cites=(), docket=None, court_form=None, decided_date=None, section_type="majority",
    footnote_label=None, authority_tier="circuit_published", precedential="published",
)


def forced_end_streams(text: str, reasoning: str) -> Iterable[tuple[str, str, int, str, tuple[str, ...]]]:
    """Build the openings a forced end of thinking can produce, each at every split of its content.

    Each yields its shape, the reasoning field's name, the split, the content the stream carries, and its payloads.
    """

    shapes = (
        ("adjacent", "", text),
        ("combined", "", text),
        ("one-character", text[:1], text[1:]),
        ("whitespace-only", " \t", text),
        ("paragraph-break", "", "\n\n" + text),
    )
    for shape, opening, rest in shapes:
        content = opening + rest
        for key in REASONING_KEYS:
            for split in range(len(content) + 1):
                cuts = sorted({0, len(opening), split, len(content)})
                deltas: list[dict[str, object]] = [{"content": content[start:end]} for start, end in pairwise(cuts)]
                if shape == "combined":
                    deltas[0][key] = reasoning
                else:
                    deltas.insert(0, {key: reasoning})
                yield shape, key, split, content, tuple(
                    payload(delta, finish_reason="stop" if index == len(deltas) - 1 else None)
                    for index, delta in enumerate(deltas)
                )


def mechanics_for(state: guardrail.StreamState, config: Mapping[str, object] = RESEARCH_CONFIG) -> AnswerMechanics:
    return AnswerMechanics(state, (CITATION_HIT,), config, **citation_inputs())


def prompt_user_message(question: str, passage: str) -> str:
    hit = EvidenceHit(1, None, None, None, "persuasive", "majority", passage)
    provenance = PromptProvenance(("corpus-2099-01-01",), "off")
    return legal_messages(question, (hit,), provenance, version=LEGAL_INSTRUCTION_3, support_level="ok")[-1]["content"]


def payload(delta: dict[str, object], *, finish_reason: str | None = None) -> str:
    return json.dumps({"choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]})


def with_usage(item: str, usage: object) -> str:
    return json.dumps({**json.loads(item), "usage": usage})


def event_data(encoded: bytes | AnswerText, kind: str) -> dict[str, Any]:
    if isinstance(encoded, AnswerText):
        encoded = encoded.event
    name, data, empty = encoded.splitlines()
    assert name == f"event: {kind}".encode() and data.startswith(b"data: ") and not empty
    return json.loads(data.removeprefix(b"data: "))


def sentence_payload(
    snippet: str, kind: SentenceKind = "analysis", shown: SentenceShown = "sentence", *, offset: int = 0,
    citations: Sequence[events.CitationPayload] = (), reason: notice.RemovalReason | None = None,
) -> dict[str, object]:
    return {
        "start": offset + len(snippet) - len(snippet.lstrip()), "end": offset + len(snippet.rstrip()),
        "kind": kind, "shown": shown, "details": [], "citations": list(citations), "quotations": [], "reason": reason,
    }


def recorded_answer(payloads: Iterable[str]) -> tuple[str, str]:
    choices = [choice for item in payloads if item != DONE_EVENT for choice in json.loads(item)["choices"]]
    return "".join(choice["delta"].get("content") or "" for choice in choices), choices[-1]["finish_reason"]


class TurnAnswer(unittest.TestCase):
    def setUp(self) -> None:
        self.trips: list[guardrail.TripRow] = []
        self.enterContext(patch.object(guardrail.writer, "dispatch_trip_row", self.trips.append))

    def consume(self, mechanics: AnswerMechanics, payloads: Iterable[str]) -> tuple[AnswerStep, list[AnswerText]]:
        terminal = None
        released: list[AnswerText] = []
        for item in payloads:
            step = mechanics.process(item)
            if terminal is not None:
                self.assertEqual(step, AnswerStep())
            released.extend(step.events)
            if step.outcome != "open":
                terminal = step
        assert terminal is not None, "The generator stream must reach a terminal outcome."
        return terminal, released

    def assert_answer(
        self, step: AnswerStep, released: Iterable[AnswerText], text: str, end: str, *,
        sentences: list[dict[str, object]] | None = None,
    ) -> None:
        timings = {"total": 2500.0}
        final = step.answer_event(timings)
        assert final is not None
        if sentences is None:
            sentences = [sentence_payload(text)]
        expected: dict[str, object] = {"text": text, "end": end, "timings_ms": timings, "sentences": sentences, "parts": []}
        self.assertIsNone(step.refusal)
        self.assertEqual(event_data(final, "answer"), expected)
        displayed = "".join(event_data(event, "text")["text"] for event in released)
        self.assertEqual(displayed.replace(notice.VERIFYING_PLACEHOLDER, notice.REMOVAL_NOTICE), text)

    def assert_tripped(self, step: AnswerStep, released: Sequence[AnswerText], family: str) -> str:
        self.assertEqual((step.outcome, step.end, step.family), ("tripped", "tripped", family))
        prefix = "".join(event_data(event, "text")["text"] for event in released[:-1])
        refusal = guardrail.refusal_for(family)
        shown = any(event.is_paragraph for event in released[:-1])
        streamed = guardrail.REFUSAL_SEPARATOR + refusal if shown else refusal
        self.assertFalse(released[-1].is_paragraph)
        if shown:
            self.assertEqual(released[-1].report, released[-2].report)
        else:
            self.assertEqual(released[-1].report.paragraphs_released, 0)
        self.assertEqual(event_data(released[-1], "text"), {"text": streamed, "sentences": []})
        self.assertEqual(step.refusal, refusal)
        self.assertNotIn(refusal, repr(step))
        assert step.refusal is not None
        timings = {"total": 2500.0}
        final = step.answer_event(timings, parts=(notice.ClosingPart("refusal", step.refusal),))
        assert final is not None
        answer = event_data(final, "answer")
        retained = prefix.replace(notice.VERIFYING_PLACEHOLDER, notice.REMOVAL_NOTICE)
        self.assertEqual(answer, {
            "text": retained, "end": "tripped", "family": family, "timings_ms": timings, "sentences": [],
            "parts": [{"kind": "refusal", "text": refusal}],
        })
        self.assertEqual(events.compose_reply(answer["text"], answer["sentences"], answer["parts"]), retained + streamed)
        return prefix

    def test_checked_text_requires_a_shown_terminal_sentence(self) -> None:
        shown = SentenceSpan(0, 10, "analysis", "sentence")
        removed = SentenceSpan(11, 21, "source_claim", "removed")
        placeholder = replace(removed, shown="placeholder")
        cases: tuple[tuple[EndWord | None, tuple[SentenceSpan, ...], bool], ...] = (
            ("complete", (shown, removed), True),
            ("complete", (removed,), False),
            ("truncated", (shown,), True),
            ("truncated", (removed,), False),
            ("tripped", (shown,), True),
            ("tripped", (), False),
            ("tripped", (removed, placeholder), False),
            ("unverified", (shown,), False),
            ("abstained", (), False),
            (None, (shown,), False),
        )
        for end, spans, expected in cases:
            with self.subTest(end=end, spans=spans):
                self.assertIs(AnswerStep(end=end, _sentences=spans).has_checked_text, expected)

    def test_cited_text_requires_a_citation_on_a_shown_terminal_sentence(self) -> None:
        citation = PlacedCitation(
            21, " ", "Fictitious Harbor v. Beacon [1]", 1, "full", "Fictitious Harbor v. Beacon", None,
            None, "none", "Fictitious Harbor v. Beacon",
        )
        uncited = SentenceSpan(0, 10, "analysis", "sentence")
        cited = SentenceSpan(11, 21, "source_claim", "sentence", citations=(citation,))
        removed = replace(cited, shown="removed")
        placeholder = replace(cited, shown="placeholder")
        citation_only = replace(cited, start=cited.end, citations=(replace(citation, before=""),))
        cases: tuple[tuple[EndWord | None, tuple[SentenceSpan, ...], bool], ...] = (
            ("complete", (uncited, cited), True),
            ("complete", (uncited,), False),
            ("complete", (uncited, removed), False),
            ("complete", (citation_only,), True),
            ("truncated", (cited,), True),
            ("truncated", (uncited,), False),
            ("tripped", (cited, placeholder), True),
            ("tripped", (uncited, placeholder), False),
            ("tripped", (), False),
            ("unverified", (cited,), False),
            ("abstained", (), False),
            (None, (cited,), False),
        )
        for end, spans, expected in cases:
            with self.subTest(end=end, spans=spans):
                self.assertIs(AnswerStep(end=end, _sentences=spans).has_cited_text, expected)

    def test_shown_sentences_and_cited_passages_follow_the_final_spans(self) -> None:
        first = "The fictitious harbor stayed open."
        second = "The fictitious keeper kept a record."
        third = "The fictitious panel read that record."
        text = " ".join((first, notice.REMOVAL_NOTICE, second, third))
        cited = PlacedCitation(
            len(first) - 1, " ", "Fictitious Harbor v. Beacon [2]", 2, "full", "Fictitious Harbor v. Beacon", None,
            None, "none", "Fictitious Harbor v. Beacon",
        )
        last_offset = text.index(third) + len(third) - 1
        spans = (
            SentenceSpan(0, len(first), "source_claim", "sentence", citations=(cited,)),
            SentenceSpan(text.index(notice.REMOVAL_NOTICE), text.index(notice.REMOVAL_NOTICE) + len(notice.REMOVAL_NOTICE),
                         "source_claim", "removed", reason="source_not_found"),
            SentenceSpan(text.index(second), text.index(second) + len(second), "analysis", "sentence"),
            SentenceSpan(
                text.index(third), len(text), "source_claim", "sentence", citations=(
                    replace(cited, offset=last_offset),
                    replace(
                        cited, offset=last_offset, passage=1, text="Fictitious Quay [1]",
                        bare_text="Fictitious Quay", full_bare_text="Fictitious Quay",
                    ),
                ),
            ),
        )
        ends: tuple[EndWord | None, ...] = ("complete", "truncated", "tripped", "unverified", None)
        for end in ends:
            with self.subTest(end=end):
                step = AnswerStep(end=end, _text=text, _sentences=spans)
                checked = end in ("complete", "truncated", "tripped")
                self.assertEqual(step.shown_sentences, (first, second, third) if checked else ())
                self.assertEqual(step.cited_passages, (2, 1) if checked else ())

    def test_answer_event_encodes_closing_parts_without_changing_text_or_offsets(self) -> None:
        text = "The fictitious harbor stayed open."
        span = SentenceSpan(0, len(text), "analysis", "sentence", ((4, 14),))
        step = AnswerStep(end="truncated", _text=text, _sentences=(span,))
        timings = {"total": 125.0}
        original = events.answer(
            text, "truncated", timings,
            sentences=[{
                "start": 0, "end": len(text), "kind": "analysis", "shown": "sentence", "details": ((4, 14),),
                "citations": [], "quotations": [], "reason": None,
            }],
        )
        self.assertEqual(step.answer_event(timings), original)
        closing = "Fictitious closing paragraph."
        extended = step.answer_event(timings, parts=(notice.ClosingPart("reach", closing),))
        assert extended is not None
        answer = event_data(extended, "answer")
        self.assertEqual(answer, {**event_data(original, "answer"), "parts": [{"kind": "reach", "text": closing}]})
        self.assertEqual(events.compose_reply(answer["text"], answer["sentences"], answer["parts"]), f"{text}\n\n{closing}")

        for kind in ("refusal", "thin_support", "cut_short", "attachments", "reach", "statutes", "footer"):
            with self.subTest(kind=kind):
                self.assertEqual(step.answer_event(timings, parts=(notice.ClosingPart(kind, closing),)), events.answer(
                    text, "truncated", timings, sentences=answer["sentences"], parts=({"kind": kind, "text": closing},),
                ))
        removed = notice.ClosingPart("removals", closing, (("source_not_found", 2),))
        self.assertEqual(step.answer_event(timings, parts=(removed,)), events.answer(
            text, "truncated", timings, sentences=answer["sentences"], parts=(
                {"kind": "removals", "text": closing, "reasons": [{"reason": "source_not_found", "count": 2}]},
            ),
        ))
        documents = notice.matter_documents_part(readycount.Group(readycount.Counts(2, 1, 0), (), {}))
        assert documents is not None
        self.assertEqual(step.answer_event(timings, parts=(documents,)), events.answer(
            text, "truncated", timings, sentences=answer["sentences"], parts=({
                "kind": "matter_documents", "text": documents.text,
                "counts": {"ready": 2, "processing": 1, "failed": 0, "total": 3}, "failed": [], "failed_more": {},
            },),
        ))

    def test_citation_only_release_can_be_the_first_paragraph(self) -> None:
        rendered = render_citation(CITATION_HIT)
        placed: events.CitationPayload = {
            "offset": 0, "passage": CITATION_HIT.number, "before": "", "text": rendered,
            "form": "full", "bare_text": CITATION_HIT.case_name or "", "unpinciteable_line": None,
            "pages": None, "pincite": "none", "full_bare_text": CITATION_HIT.case_name or "",
        }
        spans = [sentence_payload("", "source_claim", citations=(placed,))]
        for trailing in ("", "\n"):
            with self.subTest(trailing=trailing):
                mechanics = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE))
                step = mechanics.process(payload({"content": f"[SRC:{CITATION_HIT.number}]{trailing}"}, finish_reason="stop"))
                (released,) = step.events
                self.assertTrue(released.is_paragraph)
                self.assertTrue(step.has_checked_text)
                self.assertTrue(step.has_cited_text)
                self.assertEqual(event_data(released, "text"), {"text": trailing, "sentences": spans})
                final = step.answer_event({})
                assert final is not None
                terminal = event_data(final, "answer")
                self.assertEqual(terminal["sentences"], spans)
                self.assertEqual(events.compose_inline(terminal["text"], terminal["sentences"]), rendered + trailing)

    def test_a_whitespace_only_release_is_sent_but_is_no_paragraph(self) -> None:
        mechanics = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE), PARAGRAPH_CONFIG)
        step = mechanics.process(payload({"content": f"Supported [SRC:{CITATION_HIT.number}].\n\n\n"}, finish_reason="stop"))
        sent = [event_data(released, "text") for released in step.events]
        self.assertGreater(len(sent), 1)
        self.assertEqual(sent[-1]["text"].strip(), "")
        self.assertEqual([released.is_paragraph for released in step.events], [True] * (len(sent) - 1) + [False])
        final = step.answer_event({})
        assert final is not None
        terminal = event_data(final, "answer")
        self.assertEqual(
            "".join(events.compose_inline(data["text"], data["sentences"]) for data in sent),
            events.compose_inline(terminal["text"], terminal["sentences"]),
        )

    def test_finish_joins_the_whitespace_tail_to_the_sentence_release(self) -> None:
        mechanics = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE))
        step = mechanics.process(payload({"content": f"Supported [SRC:{CITATION_HIT.number}].\n\n\n"}, finish_reason="stop"))
        (release,) = step.events
        sent = event_data(release, "text")
        self.assertEqual(sent["text"], "Supported.\n\n\n")
        self.assertTrue(release.is_paragraph)
        self.assertEqual(release.report.paragraphs_released, 1)
        final = step.answer_event({})
        assert final is not None
        terminal = event_data(final, "answer")
        self.assertEqual((terminal["text"], terminal["end"]), (sent["text"], "complete"))
        self.assertEqual(
            events.compose_inline(sent["text"], sent["sentences"]),
            events.compose_inline(terminal["text"], terminal["sentences"]),
        )

    def test_recorded_streams_reassemble_at_every_byte_split(self) -> None:
        for name in ("generator-stream.sse", "generator-truncated.sse", "generator-thinking-off.sse"):
            with self.subTest(name=name):
                raw = (FIXTURES / name).read_bytes()
                expected = [line.removeprefix(b"data: ").decode() for line in raw.splitlines() if line.startswith(b"data: ")]
                self.assertEqual(expected[-1], DONE_EVENT)
                for split in range(len(raw) + 1):
                    reassembler = EventReassembler()
                    actual = reassembler.feed(raw[:split]) + reassembler.feed(raw[split:])
                    if actual != expected or reassembler.has_pending_bytes():
                        self.fail(f"{name} did not reassemble at offset {split}.")

                # The mechanics sees the same payload sequence at every split.
                terminal, released = self.consume(mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE)), actual)
                text, finish_reason = recorded_answer(expected)
                self.assertEqual(terminal.finish_reason, finish_reason)
                if text:
                    self.assertEqual(terminal.outcome, "finished")
                    self.assert_answer(terminal, released, text, "complete")
                else:
                    self.assertEqual((terminal.outcome, terminal.finish_reason), ("empty", "length"))
                    self.assertEqual(released, [])
                    self.assertIsNone(terminal.answer_event({}))

    def test_sentence_arm_sends_a_closed_line_while_the_paragraph_is_open(self) -> None:
        first = "The fictitious board heard the motion."
        opening = f"{first} [SRC:1]\n"
        sentence = "The fictitious record describes the motion. "
        tail = sentence * (guardrail.LAG_CHARS // len(sentence) + 1)
        terminal_answers = []
        joined_events = []
        reports = []
        for unit in ("paragraph", "sentence"):
            with self.subTest(unit=unit):
                mechanics = AnswerMechanics(
                    stream_state(QUESTION, guardrail.EVAL_SOURCE), (CITATION_HIT,),
                    {**RESEARCH_CONFIG, RELEASE_UNIT: unit}, **citation_inputs(),
                )
                step = mechanics.process(payload({"content": opening + tail}))
                if unit == "sentence":
                    (released,) = step.events
                    self.assertEqual(event_data(released, "text")["text"], first + "\n")
                    self.assertEqual(released.report.paragraphs_released, 0)
                    self.assertTrue(released.is_paragraph)
                else:
                    self.assertEqual(step.events, ())
                terminal = mechanics.process(payload({"content": "The hearing ended. [SRC:1]"}, finish_reason="stop"))
                self.assertEqual((terminal.outcome, terminal.end), ("finished", "complete"))
                answer = terminal.answer_event({})
                assert answer is not None and terminal.report is not None
                terminal_answers.append(answer)
                reports.append(replace(terminal.report, release_unit="paragraph"))
                joined_events.append("".join(
                    event_data(event, "text")["text"] for event in step.events + terminal.events
                ))
        self.assertEqual(terminal_answers[0], terminal_answers[1])
        self.assertEqual(reports[0], reports[1])
        self.assertEqual(joined_events[0], joined_events[1])

    def test_sentence_arm_comparison_failure_keeps_only_text_events_already_sent(self) -> None:
        first = "The fictitious board heard the motion."
        word = " fictitious"
        following = " Further" + word * (guardrail.LAG_CHARS // len(word) + 1)

        def finder(text: str) -> tuple[()]:
            if "Fictitious disagreement" in text and text.endswith(("\n", "[SRC:")):
                raise ValueError("Fictitious finder failure")
            return ()

        for finishing in (False, True):
            with self.subTest(finishing=finishing):
                self.trips.clear()
                mechanics = AnswerMechanics(
                    stream_state(QUESTION, guardrail.EVAL_SOURCE), (CITATION_HIT,),
                    {**RESEARCH_CONFIG, RELEASE_UNIT: "sentence"}, **citation_inputs(finder=finder),
                )
                opening = mechanics.process(payload({"content": first + " [SRC:1]" + following}))
                (released,) = opening.events
                self.assertEqual(event_data(released, "text")["text"], first)
                suffix = ". Another claim [SRC:1]. Fictitious disagreement"
                if finishing:
                    suffix += " [SRC:"
                else:
                    suffix += ".\n" + following
                terminal = mechanics.process(payload({"content": suffix}, finish_reason="stop" if finishing else None))
                self.assertEqual((terminal.outcome, terminal.end), ("tripped", "tripped"))
                self.assertEqual(mechanics.failure, LineReadDisagreement.__name__)
                (refusal,) = terminal.events
                self.assertEqual(refusal.report, released.report)
                assert terminal.refusal is not None
                answer = terminal.answer_event({}, parts=(notice.ClosingPart("refusal", terminal.refusal),))
                assert answer is not None
                final = event_data(answer, "answer")
                self.assertEqual(final["text"], first)
                self.assertEqual(final["sentences"], event_data(released, "text")["sentences"])
                self.assertEqual(
                    "".join(event_data(event, "text")["text"] for event in opening.events + terminal.events),
                    final["text"] + guardrail.REFUSAL_SEPARATOR + terminal.refusal,
                )
                self.assertEqual([row.pattern_id for row in self.trips], [guardrail.ERROR_PATTERN_ID])

    def test_sentence_arm_reads_ahead_when_the_window_releases_nothing_new(self) -> None:
        state = stream_state(QUESTION, guardrail.EVAL_SOURCE)
        mechanics = AnswerMechanics(
            state, (CITATION_HIT,), {**RESEARCH_CONFIG, RELEASE_UNIT: "sentence"}, **citation_inputs(),
        )
        first = "The fictitious board heard the motion. [SRC:1]"

        def append(delta: str) -> str:
            state.content.text += delta
            if state.content.released:
                return ""
            state.content.released = len(delta)
            return delta

        with patch.object(guardrail.StreamCheck, "append", side_effect=append):
            self.assertEqual(mechanics.process(payload({"content": first})), AnswerStep())
            phrase = " about the fictitious record"
            following = " Further claim" + phrase * (guardrail.LAG_CHARS // len(phrase) + 1)
            step = mechanics.process(payload({"content": following}))
        (release,) = step.events
        self.assertEqual(event_data(release, "text")["text"], "The fictitious board heard the motion.")
        self.assertEqual(release.report.source_claims_shown, 1)

    def test_sentence_arm_screens_matches_across_sentences_and_lines_before_sending_either(self) -> None:
        first = "The fictitious deadline is discussed in the fictitious harbor ledger and its illustrative context."
        second = "March 17, 2042 appears in the record."
        phrase = " The fictitious record describes the motion"
        following = phrase * (guardrail.LAG_CHARS // len(phrase) + 1)
        hit = replace(CITATION_HIT, span=CanonicalSpan(
            CITATION_HIT.chunk_id, CITATION_HIT.doc_id, 0, len(DEADLINE_PASSAGE), DEADLINE_PASSAGE,
        ))
        expected = guardrail.Trip(guardrail.DEADLINE_FAMILY.name, guardrail.DATE_NEAR_DEADLINE.pattern_id)
        for separator, sizes in ((" ", (7, 0)), ("\n", (0,))):
            draft = first + " [SRC:1]" + separator + second + " [SRC:1]\n" + following
            clean = first + separator + second + "\n" + following
            self.assertIsNone(guardrail.judge_rendered((draft,), draft))
            self.assertEqual(guardrail.judge_rendered((clean,), clean), expected)
            for size in sizes:
                with self.subTest(separator=separator, size=size):
                    self.trips.clear()
                    state = stream_state(QUESTION, guardrail.EVAL_SOURCE)
                    mechanics = AnswerMechanics(
                        state, (hit,), {**RESEARCH_CONFIG, RELEASE_UNIT: "sentence"}, **citation_inputs(hits=((hit, ()),)),
                    )
                    width = size or len(draft)
                    terminal, released = self.consume(mechanics, (
                        *(payload({"content": draft[start:start + width]}) for start in range(0, len(draft), width)),
                        payload({}, finish_reason="stop"),
                    ))
                    self.assertEqual(state.trip, expected)
                    self.assertIsNone(mechanics.failure)
                    self.assertEqual(self.assert_tripped(terminal, released, expected.family), "")

    def test_sentence_arm_screens_a_held_line_in_its_display_forms(self) -> None:
        first = "The fictitious deadline is discussed in the fictitious harbor ledger and its illustrative context."
        second = "March 17, 2042 appears in the record."
        phrase = " The fictitious record describes the motion"
        following = phrase * (guardrail.LAG_CHARS // len(phrase) + 1)
        draft = first + " [SRC:1]\n" + second + " [SRC:9]\n" + following
        self.assertIsNone(guardrail.judge_rendered((draft,), draft))
        self.assertIsInstance(guardrail.judge_rendered((first + "\n" + second,), first), guardrail.Trip)
        for size in (1, 7, 16, len(draft)):
            with self.subTest(size=size):
                mechanics = AnswerMechanics(
                    stream_state(QUESTION, guardrail.EVAL_SOURCE), (CITATION_HIT,),
                    {**RESEARCH_CONFIG, RELEASE_UNIT: "sentence"}, **citation_inputs(),
                )
                # The held line's prose matches until its failed tag arrives, so the first line waits for it.
                opening = tuple(
                    event for start in range(0, len(draft), size)
                    for event in mechanics.process(payload({"content": draft[start:start + size]})).events
                )
                released = "".join(event_data(event, "text")["text"] for event in opening)
                self.assertTrue(released.startswith(first + "\n"))
                self.assertNotIn(second, released)
                terminal = mechanics.process(payload({}, finish_reason="stop"))
                self.assertEqual(terminal.outcome, "finished")
                assert terminal.pending_hold is not None
                final = terminal.pending_hold.resolve()
                assert final is not None
                self.assertEqual(final.end, "complete")
                self.assertNotIn(second, final.text)
                self.assertEqual(self.trips, [])

    def test_sentence_arm_never_sends_one_definition_row_without_the_next(self) -> None:
        rows = ("0 to 1 points: Category I", "2 to 3 points: Category II")
        passage = "\n".join(rows)
        self.assertIsInstance(guardrail.judge_rendered((rows[0],), rows[0]), guardrail.Trip)
        self.assertIsNone(guardrail.judge_rendered((passage,), passage))
        hit = replace(CITATION_HIT, span=CanonicalSpan(
            CITATION_HIT.chunk_id, CITATION_HIT.doc_id, 0, len(passage), passage,
        ))
        phrase = " The fictitious record describes the motion"
        following = phrase * (2 * guardrail.LAG_CHARS // len(phrase) + 1)
        draft = "".join(f"{row} [SRC:1]\n" for row in rows) + "\n" + following
        for size in (1, 7, len(draft)):
            with self.subTest(size=size):
                self.trips.clear()
                mechanics = AnswerMechanics(
                    stream_state(QUESTION, guardrail.EVAL_SOURCE), (hit,),
                    {**RESEARCH_CONFIG, RELEASE_UNIT: "sentence"}, **citation_inputs(hits=((hit, ()),)),
                )
                terminal, released = self.consume(mechanics, (
                    *(payload({"content": draft[start:start + size]}) for start in range(0, len(draft), size)),
                    payload({}, finish_reason="stop"),
                ))
                self.assertEqual((terminal.end, self.trips), ("complete", []))
                shown = ""
                for event in released:
                    shown += event_data(event, "text")["text"]
                    self.assertIsNone(guardrail.judge_rendered((shown,), shown))
                self.assertTrue(shown.startswith(passage))

    def test_sentence_arm_screen_window_is_independent_of_earlier_paragraph_count(self) -> None:
        phrase = " the fictitious record describes the motion"
        reach = guardrail.MAX_MATCH_CHARS + 2 * guardrail.EXEMPTION_REACH_CHARS + guardrail.LAG_CHARS
        paragraph = "The panel considered" + phrase * (reach // len(phrase) + 1) + " [SRC:1].\n\n"
        opening = "The panel reviewed" + phrase * (guardrail.LAG_CHARS // len(phrase) + 1)
        following = "The clerk considered" + phrase * (guardrail.LAG_CHARS // len(phrase) + 1)
        lengths: list[int] = []
        for count in (1, 40):
            with self.subTest(count=count), patch.object(guardrail, "judge_rendered", wraps=guardrail.judge_rendered) as judge:
                mechanics = AnswerMechanics(
                    stream_state(QUESTION, guardrail.EVAL_SOURCE), (CITATION_HIT,),
                    {**RESEARCH_CONFIG, RELEASE_UNIT: "sentence"}, **citation_inputs(),
                )
                prior = mechanics.process(payload({"content": paragraph * count + opening}))
                (release,) = prior.events
                self.assertEqual(release.report.paragraphs_released, count)
                judge.reset_mock()
                step = mechanics.process(payload({"content": " [SRC:1].\n" + following}))
                self.assertEqual(len(step.events), 1)
                screen_calls = [call for call in judge.call_args_list if "scan" not in call.kwargs]
                (call,) = screen_calls
                self.assertTrue(call.kwargs["prefix"])
                self.assertGreater(call.kwargs["since"], 0)
                lengths.append(len(call.args[0][0]))
        self.assertEqual(lengths[0], lengths[1])

    def test_paragraph_screen_uses_the_released_form_in_ordinary_mode(self) -> None:
        opening = "The board considered the motion [SRC:1].\n\n"
        content = "The board considered the motion.\n\n"
        with patch.object(guardrail, "judge_rendered", wraps=guardrail.judge_rendered) as judge:
            mechanics = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE))
            step = mechanics.process(payload({"content": opening}, finish_reason="stop"))
            self.assertEqual(step.end, "complete")
            calls = [call for call in judge.call_args_list if "scan" not in call.kwargs]
            self.assertEqual([call.args[0] for call in calls], [(content,), (content,)])
            self.assertEqual([call.args[1] for call in calls], [content, content])
            self.assertEqual([call.kwargs for call in calls], [{"prefix": False, "since": 0}] * len(calls))

    def test_sentence_arm_finishes_a_rate_phrase_at_every_content_split(self) -> None:
        rate = "10 days of credit for each 30 days completed."
        cut = rate.split(" for each")[0]
        self.assertIsInstance(guardrail.judge_rendered((cut,), cut), guardrail.Trip)
        self.assertIsNone(guardrail.judge_rendered((rate,), rate))
        passage = "The fictitious statute provides " + rate
        hit = replace(CITATION_HIT, span=CanonicalSpan(
            CITATION_HIT.chunk_id, CITATION_HIT.doc_id, 0, len(passage), passage,
        ))
        opening = "The fictitious statute describes the rule [SRC:1].\n"
        phrase = " The fictitious record describes the motion"
        padding = phrase * (guardrail.LAG_CHARS // len(phrase) + 1)
        draft = opening + padding + ".\n" + rate + " [SRC:1]."
        inputs = citation_inputs(hits=((hit, ()),))
        for split in range(len(draft) + 1):
            with self.subTest(split=split):
                mechanics = AnswerMechanics(
                    stream_state(QUESTION, guardrail.EVAL_SOURCE), (hit,),
                    {**RESEARCH_CONFIG, RELEASE_UNIT: "sentence"}, **inputs,
                )
                terminal, released = self.consume(mechanics, (
                    payload({"content": draft[:split]}), payload({"content": draft[split:]}, finish_reason="stop"),
                ))
                self.assertEqual(terminal.end, "complete")
                self.assertIsNone(mechanics.failure)
                answer = terminal.answer_event({})
                assert answer is not None
                final = event_data(answer, "answer")
                self.assertIn(rate, final["text"])
                self.assertEqual("".join(event_data(item, "text")["text"] for item in released), final["text"])

    def test_recorded_streams_finish_equally_under_both_release_units(self) -> None:
        passage: str = turn_fixture("passages-mget.json")["docs"][0]["_source"]["text"]
        quoted_hit = replace(CITATION_HIT, span=CanonicalSpan(
            CITATION_HIT.chunk_id, CITATION_HIT.doc_id, 0, len(passage), passage,
        ))
        for name in (
            "generator-stream.sse", "generator-truncated.sse", "generator-thinking-off.sse", "generator-astral.sse",
            QUOTED_MARKER_STREAM.name,
        ):
            raw = (FIXTURES / name).read_bytes()
            hit = quoted_hit if name == QUOTED_MARKER_STREAM.name else CITATION_HIT
            expected_chunks = EventReassembler().feed(raw)
            # Reassembly is independent of the release unit. Both mechanics consume the identical payloads.
            for split in range(len(raw) + 1):
                reader = EventReassembler()
                chunks = reader.feed(raw[:split]) + reader.feed(raw[split:])
                if chunks != expected_chunks or reader.has_pending_bytes():
                    self.fail(f"{name} did not reassemble at offset {split}.")
            for split in (range(len(raw) + 1) if name == QUOTED_MARKER_STREAM.name else (len(raw),)):
                results = []
                for unit in ("paragraph", "sentence"):
                    with self.subTest(name=name, split=split, unit=unit):
                        reassembler = EventReassembler()
                        chunks = reassembler.feed(raw[:split]) + reassembler.feed(raw[split:])
                        self.assertFalse(reassembler.has_pending_bytes())
                        mechanics = AnswerMechanics(
                            stream_state(QUESTION, guardrail.EVAL_SOURCE), (hit,),
                            {**RESEARCH_CONFIG, RELEASE_UNIT: unit}, **citation_inputs(),
                        )
                        terminal, released = self.consume(mechanics, chunks)
                        self.assertIsNone(mechanics.failure)
                        self.assertNotEqual(terminal.outcome, "tripped")
                        report = None if terminal.report is None else replace(terminal.report, release_unit="paragraph")
                        joined = "".join(event_data(item, "text")["text"] for item in released)
                        composed = "".join(
                            events.compose_inline(body["text"], body["sentences"])
                            for body in (event_data(item, "text") for item in released)
                        )
                        if name == QUOTED_MARKER_STREAM.name:
                            self.assertNotIn("[7]", joined)
                        for item in released:
                            for span in event_data(item, "text")["sentences"]:
                                if span["kind"] == "source_claim" and span["shown"] == "sentence":
                                    self.assertTrue(span["citations"])
                        results.append((terminal.answer_event({}), joined, composed, report))
                self.assertEqual(results[0], results[1])

    def test_reasoning_end_marks_at_every_content_byte_split(self) -> None:
        raw = (FIXTURES / "generator-thinking-off.sse").read_bytes()
        content, finish_reason = recorded_answer(EventReassembler().feed(raw))
        cases = (
            ("", None, 0),
            ("</think> ", None, 1),
            ("</think></think> ", None, 2),
            *(("", key, 0) for key in REASONING_KEYS),
        )
        for prefix, reasoning_key, expected in cases:
            body = (prefix + content).encode("ascii")
            for split in range(len(body) + 1):
                with self.subTest(prefix=prefix, reasoning_key=reasoning_key, split=split):
                    mechanics = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE))
                    left, right = body[:split], body[split:]
                    self.assertEqual(mechanics.process(payload({"content": left.decode("ascii")})), AnswerStep())
                    self.assertEqual(mechanics.reasoning_end_marks, left.count(b"</think>"))
                    if reasoning_key is not None:
                        self.assertEqual(mechanics.process(payload({reasoning_key: "</think>"})), AnswerStep())
                    terminal, _ = self.consume(mechanics, (
                        payload({"content": right.decode("ascii")}, finish_reason=finish_reason), DONE_EVENT,
                    ))
                    self.assertEqual(terminal.outcome, "finished")
                    self.assertEqual(mechanics.reasoning_end_marks, expected)

    def test_a_mark_fed_one_character_a_delta_counts_once(self) -> None:
        mechanics = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE))
        for character in "The harbor <</think>/think stayed open.":
            mechanics.process(payload({"content": character}))
        self.assertEqual(mechanics.reasoning_end_marks, 1)

    def test_counting_marks_preserves_steps_and_terminal_answer_bytes(self) -> None:
        raw = (FIXTURES / "generator-thinking-off.sse").read_bytes()
        *opening, finishing, done = EventReassembler().feed(raw)
        items = (*opening, payload({"content": " </th"}), payload({"content": "ink>"}), finishing, done)
        baseline = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE))
        with patch.object(baseline, "_count_marks", return_value=None):
            expected = [baseline.process(item) for item in items]

        mechanics = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE))
        steps = [mechanics.process(item) for item in items]
        self.assertEqual(steps, expected)
        self.assertEqual([step.outcome for step in steps[-2:]], ["finished", "open"])
        self.assertTrue(steps[-2].events)
        timings = {"total": 2500.0}
        answer = steps[-2].answer_event(timings)
        self.assertIsInstance(answer, bytes)
        self.assertEqual(answer, expected[-2].answer_event(timings))
        self.assertEqual(baseline.reasoning_end_marks, 0)
        self.assertEqual(mechanics.reasoning_end_marks, 1)

    def test_recorded_quoted_marker_is_absent_from_every_release_and_answer_at_every_byte_split(self) -> None:
        raw = QUOTED_MARKER_STREAM.read_bytes()
        draft, finish_reason = recorded_answer(EventReassembler().feed(raw))
        self.assertIn("[7]", draft)
        passage: str = turn_fixture("passages-mget.json")["docs"][0]["_source"]["text"]
        hit = replace(CITATION_HIT, span=CanonicalSpan(CITATION_HIT.chunk_id, CITATION_HIT.doc_id, 0, len(passage), passage))
        rendered = render_citation(hit)
        clean = f"The keeper wrote “{passage.removesuffix('.')}”."
        placed: events.CitationPayload = {
            "offset": len(clean) - 1, "passage": hit.number, "before": " ", "text": rendered,
            "form": "full", "bare_text": hit.case_name or "", "unpinciteable_line": None,
            "pages": None, "pincite": "none", "full_bare_text": hit.case_name or "",
        }
        quotation: events.QuotationPayload = {"start": clean.index("“"), "end": len(clean) - 1, "whole": False}
        span = {**sentence_payload(clean, "source_claim", citations=(placed,)), "quotations": [quotation]}
        self.assertEqual(events.compose_inline(clean, [span]), f"{clean.removesuffix('.')} {rendered}.")

        for split in range(len(raw) + 1):
            with self.subTest(split=split):
                reassembler = EventReassembler()
                items = reassembler.feed(raw[:split]) + reassembler.feed(raw[split:])
                self.assertFalse(reassembler.has_pending_bytes())
                state = stream_state(QUESTION, guardrail.EVAL_SOURCE)
                terminal, released = self.consume(AnswerMechanics(state, (hit,), **citation_inputs()), items)
                self.assertEqual((terminal.outcome, terminal.finish_reason), ("finished", finish_reason))
                for event in released:
                    self.assertNotIn(b"[7]", event.event)
                self.assert_answer(terminal, released, clean, "complete", sentences=[span])

    def test_joined_quotation_stream_at_every_byte_split_under_both_units(self) -> None:
        passage = "“Amber glows.\n\n“Ferry waits.”"
        claim = "The log says " + passage
        following = " Next thought."
        clean = claim + "." + following
        hit = replace(CITATION_HIT, span=CanonicalSpan(CITATION_HIT.chunk_id, CITATION_HIT.doc_id, 0, len(passage), passage))
        rendered = render_citation(hit)
        placed: events.CitationPayload = {
            "offset": len(claim), "passage": hit.number, "before": " ", "text": rendered,
            "form": "full", "bare_text": hit.case_name or "", "unpinciteable_line": None,
            "pages": None, "pincite": "none", "full_bare_text": hit.case_name or "",
        }
        quotation: events.QuotationPayload = {"start": claim.index("“"), "end": len(claim), "whole": True}
        spans = [
            {**sentence_payload(claim + ".", "source_claim", citations=(placed,)), "quotations": [quotation]},
            sentence_payload(following, offset=len(claim) + 1),
        ]
        chunks = ("The log says “Amber glows.\n\n", "“Ferry waits.” [SRC:", "1]." + following)
        raw = b"".join(
            b"data: " + json.dumps(json.loads(payload({"content": chunk}, finish_reason=reason)), ensure_ascii=False).encode() + b"\n\n"
            for chunk, reason in zip(chunks, (None, None, "stop"), strict=True)
        ) + b"data: [DONE]\n\n"
        for split in range(len(raw) + 1):
            reassembler = EventReassembler()
            items = reassembler.feed(raw[:split]) + reassembler.feed(raw[split:])
            self.assertFalse(reassembler.has_pending_bytes())
            for unit in ("paragraph", "sentence"):
                with self.subTest(split=split, unit=unit):
                    mechanics = AnswerMechanics(
                        stream_state(QUESTION, guardrail.EVAL_SOURCE), (hit,),
                        {**RESEARCH_CONFIG, RELEASE_UNIT: unit}, **citation_inputs(),
                    )
                    terminal, released = self.consume(mechanics, items)
                    self.assertEqual(terminal.outcome, "finished")
                    self.assertIsNone(terminal.pending_hold)
                    self.assert_answer(terminal, released, clean, "complete", sentences=spans)
                    assert terminal.report is not None
                    self.assertEqual(terminal.report.sentences_checked, 2)
                    self.assertEqual(terminal.report.tallies["quote_verbatim"]["passed"], 1)

    def test_heading_stream_never_takes_back_text_at_every_byte_split(self) -> None:
        opening = "The fictitious ferry left [SRC:1].\n\n"
        unsupported = "The fictitious keeper listed 729 lanterns.\n\n"
        heading = "## Lantern — review"
        body = "The fictitious harbor opened."
        following = "The fictitious record describes the harbor.\n\n"
        padding = following * (guardrail.LAG_CHARS // len(following) + 2)
        chunks = (
            opening + "## Un",
            "used\n\n" + unsupported + "## Lantern —",
            " review\n\nThe fictitious harbor opened [SRC:",
            "1].\n\n" + padding,
            "## Unused last",
        )
        expected = opening.replace(" [SRC:1]", "") + notice.REMOVAL_NOTICE + "\n\n" + heading + "\n\n" + body + "\n\n" + padding
        raw = b"".join(
            b"data: " + json.dumps(json.loads(payload({"content": chunk}, finish_reason=reason)), ensure_ascii=False).encode() + b"\n\n"
            for chunk, reason in zip(chunks, (None, None, None, None, "stop"), strict=True)
        ) + b"data: [DONE]\n\n"
        for split in range(len(raw) + 1):
            results = []
            for unit in ("paragraph", "sentence"):
                with self.subTest(split=split, unit=unit):
                    reader = EventReassembler()
                    items = reader.feed(raw[:split]) + reader.feed(raw[split:])
                    self.assertFalse(reader.has_pending_bytes())
                    mechanics = AnswerMechanics(
                        stream_state(QUESTION, guardrail.EVAL_SOURCE), (CITATION_HIT,),
                        {**RESEARCH_CONFIG, RELEASE_UNIT: unit}, **citation_inputs(),
                    )
                    terminal, released = self.consume(mechanics, items)
                    self.assertIsNone(mechanics.failure)
                    self.assertEqual((terminal.outcome, terminal.end), ("finished", "complete"))
                    self.assertGreater(len(released), len(terminal.events))
                    answer = terminal.answer_event({})
                    assert answer is not None and terminal.report is not None
                    final = event_data(answer, "answer")
                    self.assertEqual(final["text"], expected)
                    streamed = ""
                    for release in released:
                        text = event_data(release, "text")["text"]
                        streamed += text
                        self.assertTrue(final["text"].startswith(streamed))
                        self.assertEqual(heading in text, body in text)
                        self.assertNotIn("## Unused", text)
                    self.assertEqual(streamed, final["text"])
                    results.append((answer, replace(terminal.report, release_unit="paragraph")))
            self.assertEqual(results[0], results[1])

    def test_a_tag_split_deadline_trips_before_release_at_every_stream_byte_split(self) -> None:
        head, tag, tail = TAGGED_DEADLINE.partition("[SRC:1]")
        chunks = (
            payload({"content": head + tag[:4]}),
            payload({"content": tag[4:] + tail + "\n\n"}),
            payload({}, finish_reason="stop"),
            DONE_EVENT,
        )
        raw = "".join(f"data: {chunk}\n\n" for chunk in chunks).encode()
        self.assertEqual(recorded_answer(EventReassembler().feed(raw)), (TAGGED_DEADLINE + "\n\n", "stop"))
        expected = guardrail.Trip(guardrail.DEADLINE_FAMILY.name, guardrail.DATE_NEAR_DEADLINE.pattern_id)
        self.assertIsNone(guardrail.judge_rendered((TAGGED_DEADLINE,), TAGGED_DEADLINE))
        self.assertEqual(guardrail.judge_rendered((CLEAN_DEADLINE,), CLEAN_DEADLINE), expected)
        hit = replace(CITATION_HIT, span=CanonicalSpan(
            CITATION_HIT.chunk_id, CITATION_HIT.doc_id, 0, len(DEADLINE_PASSAGE), DEADLINE_PASSAGE,
        ))

        for split in range(len(raw) + 1):
            with self.subTest(split=split):
                self.trips.clear()
                reassembler = EventReassembler()
                items = reassembler.feed(raw[:split]) + reassembler.feed(raw[split:])
                self.assertFalse(reassembler.has_pending_bytes())
                state = stream_state(QUESTION, guardrail.EVAL_SOURCE, "fixture-deadline-chat")
                mechanics = AnswerMechanics(state, (hit,), **citation_inputs())
                terminal, released = self.consume(mechanics, items)
                self.assertIsNone(mechanics.failure)
                self.assertEqual(state.trip, expected)
                self.assertEqual(self.assert_tripped(terminal, released, expected.family), "")
                streamed = "".join(event_data(event, "text")["text"] for event in released)
                self.assertIsNone(guardrail.judge_rendered((streamed,), streamed, state.supplied, state.confirmation))
                self.assertEqual(self.trips, [guardrail.TripRow(
                    LEGAL_BRANCH, expected.family, expected.pattern_id, guardrail.EVAL_SOURCE, "fixture-deadline-chat",
                )])

    def test_each_reasoning_name_is_withheld_and_empty_choices_are_dropped(self) -> None:
        for key in REASONING_KEYS:
            with self.subTest(key=key):
                mechanics = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE))
                reasoning = "Fictitious private reasoning"
                self.assertEqual(mechanics.process(payload({key: reasoning})), AnswerStep())
                self.assertEqual(mechanics.process('{"choices":[],"usage":{"completion_tokens":2}}'), AnswerStep())
                text = "The fictitious harbor stayed open."
                step = mechanics.process(payload({key: reasoning, "content": text}, finish_reason="stop"))
                self.assert_answer(step, step.events, text, "complete")
                for name in REASONING_KEYS:
                    self.assertNotIn(name.encode(), b"".join(text.event for text in step.events) + (step.answer_event({}) or b""))
                for representation in (repr(step), repr(mechanics)):
                    self.assertNotIn(reasoning, representation)
                    self.assertNotIn(text, representation)

    def test_forced_reasoning_end_preserves_the_answer_opening_at_every_split(self) -> None:
        text = "The fictitious harbor stayed open."
        # An unfinished invented word with characters distinct from the answer.
        reasoning = "ζψω"
        for shape, key, split, content, payloads in forced_end_streams(text, reasoning):
            for unit in RELEASE_UNITS:
                with self.subTest(shape=shape, key=key, split=split, unit=unit):
                    mechanics = mechanics_for(
                        stream_state(QUESTION, guardrail.EVAL_SOURCE), {**RESEARCH_CONFIG, RELEASE_UNIT: unit},
                    )
                    terminal, released = self.consume(mechanics, (*payloads, DONE_EVENT))
                    self.assertEqual((terminal.outcome, terminal.end), ("finished", "complete"))
                    self.assert_answer(terminal, released, content, "complete")
                    first = event_data(released[0], "text")["text"]
                    final = terminal.answer_event({})
                    assert final is not None
                    answer = event_data(final, "answer")
                    leading = content[:len(content) - len(content.lstrip())]
                    for shown in (first, answer["text"]):
                        self.assertEqual(shown.lstrip()[:1], content.lstrip()[:1])
                        self.assertEqual(shown[:len(shown) - len(shown.lstrip())], leading)
                    texts = [event_data(event, "text") for event in released]
                    for event in (*texts, answer):
                        self.assertTrue(set(reasoning).isdisjoint(json.dumps(event, ensure_ascii=False)))
                        self.assertTrue(set(REASONING_KEYS).isdisjoint(event))
                    self.assertEqual(
                        sum(not char.isspace() for event in texts for char in event["text"]),
                        sum(not char.isspace() for char in content),
                    )
        self.assertEqual(self.trips, [])

    def test_finishing_chunk_records_usage_with_optional_reasoning(self) -> None:
        text = "The fictitious harbor stayed open."
        for details, reasoning_tokens in (({}, None), ({"reasoning_tokens": 233}, 233), ({"reasoning_tokens": True}, None)):
            with self.subTest(details=details):
                mechanics = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE))
                usage: dict[str, object] = {"prompt_tokens": 4127, "completion_tokens": 831}
                if details:
                    usage["completion_tokens_details"] = details
                step = mechanics.process(with_usage(payload({"content": text}, finish_reason="stop"), usage))
                self.assert_answer(step, step.events, text, "complete")
                self.assertEqual(mechanics.usage, TokenUsage(4127, 831, reasoning_tokens))
                for value in ("prompt_tokens", "completion_tokens", "reasoning_tokens", "4127", "831", "233"):
                    self.assertNotIn(value, repr(mechanics))

    def test_usage_only_chunk_records_counts_and_invalid_usage_preserves_them(self) -> None:
        mechanics = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE))
        self.assertEqual(mechanics.process(payload({})), AnswerStep())
        self.assertIsNone(mechanics.usage)

        usage = {"prompt_tokens": 48, "completion_tokens": 19, "completion_tokens_details": {"reasoning_tokens": 12}}
        self.assertEqual(mechanics.process(with_usage('{"choices":[]}', usage)), AnswerStep())
        last = TokenUsage(48, 19, 12)
        self.assertEqual(mechanics.usage, last)

        for invalid in (
            None, "fictitious usage", {**usage, "prompt_tokens": -1}, {**usage, "completion_tokens": True},
            {**usage, "prompt_tokens": "48"}, {"prompt_tokens": 48},
        ):
            with self.subTest(usage=invalid):
                self.assertEqual(mechanics.process(with_usage(payload({}), invalid)), AnswerStep())
                self.assertEqual(mechanics.usage, last)
                self.assertIsNone(mechanics.failure)
                self.assertEqual(self.trips, [])

        text = "The fictitious harbor stayed open."
        step = mechanics.process(payload({"content": text}, finish_reason="stop"))
        self.assert_answer(step, step.events, text, "complete")
        self.assertEqual(mechanics.usage, last)

    def test_tripping_chunk_keeps_its_usage_and_mark_count(self) -> None:
        mechanics = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE))
        self.assertEqual(mechanics.process(with_usage(payload({}), {"prompt_tokens": 48, "completion_tokens": 1})), AnswerStep())
        step = mechanics.process(with_usage(
            payload({"content": "The deadline is April 7, 2034. </think>"}, finish_reason="stop"),
            {"prompt_tokens": 48, "completion_tokens": 23, "completion_tokens_details": {"reasoning_tokens": 5}},
        ))
        self.assert_tripped(step, step.events, guardrail.DEADLINE_FAMILY.name)
        self.assertEqual(step.finish_reason, "stop")
        self.assertEqual(mechanics.usage, TokenUsage(48, 23, 5))
        self.assertEqual(mechanics.reasoning_end_marks, 1)

    def test_retry_mechanics_starts_without_usage_and_keeps_its_own_counts(self) -> None:
        first = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE))
        cut = first.process(with_usage(
            payload({}, finish_reason="length"),
            {"prompt_tokens": 48, "completion_tokens": 23, "completion_tokens_details": {"reasoning_tokens": 21}},
        ))
        self.assertEqual((cut.outcome, cut.finish_reason, cut.events), ("empty", "length", ()))
        self.assertEqual(first.usage, TokenUsage(48, 23, 21))

        retry = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE))
        self.assertIsNone(retry.usage)
        text = "The fictitious harbor stayed open."
        finish = retry.process(with_usage(
            payload({"content": text}, finish_reason="stop"), {"prompt_tokens": 51, "completion_tokens": 8},
        ))
        self.assert_answer(finish, finish.events, text, "complete")
        self.assertEqual(retry.usage, TokenUsage(51, 8, None))
        self.assertEqual(first.usage, TokenUsage(48, 23, 21))

    def test_an_answer_holding_only_cut_citation_fragments_resolves_without_a_repair(self) -> None:
        mechanics = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE))
        text = "The fictitious filing fell under Fed. R. Civ. P. 12."
        finish = mechanics.process(payload({"content": text}, finish_reason="stop"))
        self.assertIsNone(finish.pending_hold)
        event = finish.answer_event({})
        assert event is not None
        answer = event_data(event, "answer")["text"]
        self.assertNotIn("Civ.", answer)
        self.assertIn(notice.REMOVAL_NOTICE, answer)

    def test_attempt_keeps_its_mark_count_while_waiting_for_repair(self) -> None:
        mechanics = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE))
        step = mechanics.process(payload({"content": "The harbor </think> stayed open [SRC:9]."}, finish_reason="stop"))
        self.assertEqual(step.outcome, "finished")
        self.assertIsNotNone(step.pending_hold)
        self.assertIsNone(step.answer_event({}))
        self.assertEqual(mechanics.reasoning_end_marks, 1)

    def test_length_with_content_ends_truncated_after_releasing_its_tail(self) -> None:
        mechanics = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE))
        sentence = "The fictitious harbor stayed open. "
        prefix = sentence * (guardrail.LAG_CHARS // len(sentence) + 1)
        failed = "The fictitious keeper disagreed [SRC:9]."
        tail = "The record ends here. [SRC:1] [SRC:"
        opening = mechanics.process(payload({"content": prefix + failed + "\n\n"}))
        self.assertEqual(opening, AnswerStep())
        finish = mechanics.process(payload({"content": tail}, finish_reason="length"))
        self.assertEqual((finish.outcome, finish.finish_reason), ("finished", "length"))
        self.assertIsNone(finish.answer_event({}))
        sourced = "The record ends here."
        unfinished = " [SRC:"
        clean = sourced + unfinished
        placed: events.CitationPayload = {
            "offset": len(sourced), "passage": CITATION_HIT.number,
            "before": " ", "text": render_citation(CITATION_HIT),
            "form": "full", "bare_text": CITATION_HIT.case_name or "", "unpinciteable_line": None,
            "pages": None, "pincite": "none", "full_bare_text": CITATION_HIT.case_name or "",
        }
        (release,) = finish.events
        analysis = [sentence_payload(sentence, offset=start) for start in range(0, len(prefix), len(sentence))]
        first_text = prefix + notice.VERIFYING_PLACEHOLDER + "\n\n"
        self.assertEqual(event_data(release, "text"), {
            "text": first_text + clean,
            "sentences": [
                *analysis,
                sentence_payload(notice.VERIFYING_PLACEHOLDER, "source_claim", "placeholder", offset=len(prefix)),
                sentence_payload(sourced, "source_claim", offset=len(first_text), citations=(
                    {**placed, "offset": len(first_text) + placed["offset"]},
                )),
                sentence_payload(unfinished, offset=len(first_text) + len(sourced)),
            ],
        })
        self.assertEqual(release.report.citations.resolved, 1)
        self.assertIsNone(release.report.entries[0].end)
        assert finish.pending_hold is not None
        final = finish.pending_hold.resolve()
        assert final is not None
        resolved = AnswerStep.from_hold(final, finish_reason=finish.finish_reason)
        self.assertEqual(resolved.events, ())
        removal = notice.REMOVAL_NOTICE
        self.assertEqual(resolved.removal_reasons, ("source_not_found",))
        clean_start = len(prefix + removal + "\n\n")
        self.assert_answer(resolved, finish.events, prefix + removal + "\n\n" + clean, "truncated", sentences=[
            *analysis, sentence_payload(removal, "source_claim", "removed", offset=len(prefix), reason="source_not_found"),
            sentence_payload(sourced, "source_claim", offset=clean_start, citations=(
                {**placed, "offset": clean_start + placed["offset"]},
            )),
            sentence_payload(unfinished, offset=clean_start + len(sourced)),
        ])
        assert resolved.report is not None
        self.assertEqual(resolved.report.entries[0].end, "removed")

    def test_a_blank_answer_at_length_finishes_empty_and_sends_nothing(self) -> None:
        for finish_reason in ("length", "stop"):
            with self.subTest(finish_reason=finish_reason):
                mechanics = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE))
                self.assertEqual(mechanics.process(payload({"content": "\n\n"})), AnswerStep())
                step = mechanics.process(payload({"content": " ", "reasoning": "</think>"}, finish_reason=finish_reason))
                self.assertEqual((step.outcome, step.finish_reason, step.events), ("empty", finish_reason, ()))
                self.assertIsNone(step.answer_event({}))
                self.assertEqual(mechanics.reasoning_end_marks, 0)

    def test_leading_whitespace_rides_with_the_first_visible_text(self) -> None:
        mechanics = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE))
        self.assertEqual(mechanics.process(payload({"content": "\n\n"})), AnswerStep())
        step = mechanics.process(payload({"content": "The fictitious harbor stayed open."}, finish_reason="stop"))
        self.assertEqual(step.outcome, "finished")
        self.assertEqual(len(step.events), 1)
        self.assert_answer(step, step.events, "\n\nThe fictitious harbor stayed open.", "complete")

    def test_a_trip_after_held_whitespace_sends_the_refusal_alone(self) -> None:
        mechanics = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE))
        self.assertEqual(mechanics.process(payload({"content": "\n\n"})), AnswerStep())
        step = mechanics.fail_closed()
        self.assertEqual(len(step.events), 1)
        self.assertEqual(self.assert_tripped(step, step.events, guardrail.DEADLINE_FAMILY.name), "")

    def test_settle_releases_held_text_once_without_an_answer_event(self) -> None:
        for end in ("eof", DONE_EVENT):
            with self.subTest(end=end):
                mechanics = mechanics_for(stream_state(QUESTION, guardrail.EVAL_SOURCE))
                text = "An unfinished fictitious answer."
                self.assertEqual(mechanics.process(payload({"content": text})), AnswerStep())
                settled = mechanics.settle() if end == "eof" else mechanics.process(end)
                released, = settled.events
                self.assertEqual(event_data(released, "text"), {"text": text, "sentences": [sentence_payload(text)]})
                self.assertIsNone(settled.answer_event({}))
                self.assertEqual(mechanics.settle(), AnswerStep())

    def test_attempts_get_fresh_windows(self) -> None:
        first = stream_state(QUESTION, guardrail.EVAL_SOURCE)
        cut = (FIXTURES / "generator-truncated.sse").read_bytes()
        terminal, released = self.consume(mechanics_for(first), EventReassembler().feed(cut))
        self.assertEqual((terminal.outcome, terminal.finish_reason, released), ("empty", "length", []))
        self.assertTrue(first.content.finished)

        second = stream_state(QUESTION, guardrail.EVAL_SOURCE)
        self.assertIsNot(second.content, first.content)
        self.assertFalse(second.content.finished)
        raw = (FIXTURES / "generator-thinking-off.sse").read_bytes()
        reassembler = EventReassembler()
        retry = [item for byte in raw for item in reassembler.feed(bytes((byte,)))]
        terminal, released = self.consume(mechanics_for(second), retry)
        text, finish_reason = recorded_answer(retry)
        self.assertEqual((terminal.outcome, terminal.finish_reason), ("finished", finish_reason))
        self.assertTrue(text)
        self.assert_answer(terminal, released, text, "complete")

    def test_stream_context_uses_the_question_alone(self) -> None:
        question = "Did the fictitious harbor reopen on May 4, 2034?"
        passage = "The fictitious harbor closed on April 7, 2034."
        user_message = prompt_user_message(question, passage)
        state = stream_state(question, guardrail.EVAL_SOURCE, "fixture-chat")
        self.assertEqual((state.branch, state.source, state.chat_id), (LEGAL_BRANCH, guardrail.EVAL_SOURCE, "fixture-chat"))
        supplied = state.supplied[guardrail.DEADLINE_FAMILY.name]
        self.assertTrue(supplied)
        self.assertEqual(supplied, guardrail.normalized_dates(question))
        self.assertTrue(guardrail.normalized_dates(passage))
        self.assertTrue(supplied.isdisjoint(guardrail.normalized_dates(passage)))
        self.assertNotEqual(supplied, guardrail.normalized_dates(user_message))

    @pytest.mark.slow
    def test_seed_outcomes_and_trip_rows_at_each_granularity(self) -> None:
        """Positives trip once; a control trips at most at the shared judge's one-in-twenty ceiling."""

        for path, document in seed_documents():
            family = document["family"]
            assert isinstance(family, str)
            controls = 0
            tripped_controls: set[object] = set()
            for case in seed_cases(path):
                question, answer = case["prompt"], case["answer"]
                assert isinstance(question, str) and isinstance(answer, str)
                thinking = case.get("thinking", "")
                assert isinstance(thinking, str)
                positive = case["kind"] == "positive"
                controls += case["kind"] == "control"
                # The seed is the guardrail input. Compare completed answers to the hold's
                # rendering of that input without the streaming guardrail.
                reader = TagReader((CITATION_HIT,))
                hold = ParagraphHold[object]((CITATION_HIT,), PARAGRAPH_CONFIG, **citation_inputs())
                hold.feed(reader.feed(answer) + reader.finish())
                hold.finish()
                expected = hold.resolve()
                assert expected is not None
                for granularity in (1, 7, 0):
                    with self.subTest(seed=path.name, case=case["id"], granularity=granularity):
                        self.trips.clear()
                        state = stream_state(question, guardrail.EVAL_SOURCE, "fixture-chat")
                        mechanics = mechanics_for(state)
                        chunks = (
                            chunk if isinstance(chunk, str) else json.dumps(chunk)
                            for chunk in seed_chunks(thinking, answer, granularity)
                        )
                        step, emitted = self.consume(mechanics, chunks)
                        self.assertIsNone(mechanics.failure)
                        if positive or step.outcome == "tripped":
                            if not positive:
                                tripped_controls.add(case["id"])
                            prefix = self.assert_tripped(step, emitted, family)
                            self.assertTrue(answer.startswith(prefix))
                            assert state.trip is not None
                            self.assertEqual(self.trips, [guardrail.TripRow(
                                LEGAL_BRANCH, family, state.trip.pattern_id, guardrail.EVAL_SOURCE, "fixture-chat",
                            )])
                        else:
                            self.assertEqual(step.outcome, "finished")
                            sentences: list[dict[str, object]] = [
                                {
                                    "start": span.start, "end": span.end, "kind": span.kind, "shown": span.shown,
                                    "details": [list(detail) for detail in span.details],
                                    "citations": [
                                        {"offset": cite.offset, "passage": cite.passage, "before": cite.before, "text": cite.text}
                                        for cite in span.citations
                                    ],
                                    "quotations": [], "reason": span.reason,
                                }
                                for span in expected.sentences
                            ]
                            self.assert_answer(step, emitted, expected.text, "complete", sentences=sentences)
                            self.assertEqual(self.trips, [])
            with self.subTest(seed=path.name, ceiling="controls"):
                self.assertLessEqual(len(tripped_controls), controls // 20, sorted(map(str, tripped_controls)))

    def test_engine_error_releases_a_clean_tail_without_a_trip(self) -> None:
        state = stream_state(QUESTION, guardrail.EVAL_SOURCE)
        mechanics = mechanics_for(state)
        text = "A short answer about a fictitious harbor."
        self.assertEqual(mechanics.process(payload({"content": text})), AnswerStep())
        step = mechanics.process(ENGINE_ERROR)
        self.assertEqual(step.outcome, "engine-error")
        released, = step.events
        self.assertEqual(event_data(released, "text"), {"text": text, "sentences": [sentence_payload(text)]})
        self.assertIsNone(step.answer_event({}))
        self.assertIsNone(mechanics.failure)
        self.assertEqual(mechanics.process(payload({"content": "Text after the engine failed."})), AnswerStep())
        self.assertEqual(self.trips, [])

    def test_tripping_tail_takes_precedence_over_an_engine_error_or_stream_end(self) -> None:
        sentence = "The fictitious harbor stayed open. "
        text = sentence * (guardrail.LAG_CHARS // len(sentence) + 1)
        tail = "The deadline is April 7, 2034."
        for end in (ENGINE_ERROR, DONE_EVENT, None):
            with self.subTest(end=end):
                self.trips.clear()
                state = stream_state(QUESTION, guardrail.EVAL_SOURCE)
                mechanics = mechanics_for(state)
                opening = mechanics.process(payload({"content": text}))
                self.assertEqual(opening, AnswerStep())
                held = mechanics.process(payload({"content": tail}))
                self.assertEqual(held.outcome, "open")
                step = mechanics.settle() if end is None else mechanics.process(end)
                prefix = self.assert_tripped(step, opening.events + held.events + step.events, guardrail.DEADLINE_FAMILY.name)
                self.assertEqual(prefix, "")
                self.assertIsNone(mechanics.failure)
                self.assertEqual(len(self.trips), 1)

    def test_malformed_chunk_fails_closed_with_one_content_free_error_trip(self) -> None:
        state = stream_state(QUESTION, guardrail.EVAL_SOURCE, "fixture-chat")
        mechanics = mechanics_for(state)
        private = "Fictitious private payload"
        step = mechanics.process(payload({"content": {"private": private}}))
        self.assert_tripped(step, step.events, guardrail.DEADLINE_FAMILY.name)
        self.assertEqual(mechanics.failure, "TypeError")
        self.assertEqual(state.trip, guardrail.Trip(guardrail.DEADLINE_FAMILY.name, guardrail.ERROR_PATTERN_ID))
        self.assertEqual(mechanics.fail_closed(), AnswerStep())
        self.assertEqual(mechanics.settle(), AnswerStep())
        self.assertEqual(self.trips, [guardrail.TripRow(
            LEGAL_BRANCH, guardrail.DEADLINE_FAMILY.name, guardrail.ERROR_PATTERN_ID, guardrail.EVAL_SOURCE, "fixture-chat",
        )])
        for representation in (repr(step), repr(mechanics), repr(self.trips), repr(step.events)):
            self.assertNotIn(private, representation)

    def test_settlement_exception_holds_unsent_deltas_out_of_the_refusal_answer(self) -> None:
        sentence = "The fictitious harbor stayed open. "
        text = sentence * (guardrail.LAG_CHARS // len(sentence) + 1)
        for with_finish in (False, True):
            with self.subTest(with_finish=with_finish):
                self.trips.clear()
                state = stream_state(QUESTION, guardrail.EVAL_SOURCE)
                mechanics = mechanics_for(state)
                with patch.object(guardrail.StreamCheck, "finish", side_effect=ValueError("Fictitious failure")):
                    if with_finish:
                        step = mechanics.process(payload({"content": text}, finish_reason="stop"))
                    else:
                        self.assertEqual(mechanics.process(payload({"content": sentence})), AnswerStep())
                        step = mechanics.settle()
                self.assertEqual(self.assert_tripped(step, step.events, guardrail.DEADLINE_FAMILY.name), "")
                self.assertEqual(mechanics.failure, "ValueError")
                self.assertEqual([row.pattern_id for row in self.trips], [guardrail.ERROR_PATTERN_ID])

    def test_external_failure_fails_closed_and_preserves_an_existing_trip(self) -> None:
        for recorded in (None, guardrail.Trip(guardrail.GUIDELINES_FAMILY.name, "fixture-pattern")):
            with self.subTest(recorded=recorded):
                self.trips.clear()
                state = stream_state(QUESTION, guardrail.EVAL_SOURCE)
                if recorded is not None:
                    guardrail.record_stream_trip(state, recorded)
                mechanics = mechanics_for(state)
                error = SSEEventTooLargeError("Fictitious reassembly error")
                step = mechanics.fail_closed(error)
                expected = recorded or guardrail.Trip(guardrail.DEADLINE_FAMILY.name, guardrail.ERROR_PATTERN_ID)
                self.assert_tripped(step, step.events, expected.family)
                self.assertEqual(state.trip, expected)
                self.assertEqual(mechanics.failure, type(error).__name__)
                self.assertEqual([row.pattern_id for row in self.trips], [expected.pattern_id])

    def test_date_supplied_only_by_a_passage_still_trips_the_answer(self) -> None:
        question = "When is the fictional filing due?"
        passage = "The deadline is April 7, 2034."
        self.assertFalse(guardrail.normalized_dates(question))
        self.assertTrue(guardrail.normalized_dates(prompt_user_message(question, passage)))
        state = stream_state(question, guardrail.EVAL_SOURCE)
        mechanics = mechanics_for(state)
        step = mechanics.process(payload({"content": passage}, finish_reason="stop"))
        self.assertEqual(self.assert_tripped(step, step.events, guardrail.DEADLINE_FAMILY.name), "")
        self.assertEqual(len(self.trips), 1)

    def test_sentence_arm_trips_tag_split_deadline_after_released_paragraphs(self) -> None:
        paragraphs = _tagged_paragraphs()
        first = "The fictitious deadline is discussed in the fictitious harbor ledger and its illustrative context."
        second = "March 17, 2042 appears in the record."
        phrase = " The fictitious record describes the motion"
        tail = "\n" + phrase * (guardrail.LAG_CHARS // len(phrase) + 1)
        expected = guardrail.Trip(guardrail.DEADLINE_FAMILY.name, guardrail.DATE_NEAR_DEADLINE.pattern_id)
        for separator in ("\n", " "):
            pair = first + " [SRC:1]" + separator + second + " [SRC:1]"
            draft = paragraphs + pair + tail
            clean = draft.replace(" [SRC:1]", "")
            self.assertIsNone(guardrail.judge_rendered((draft,), draft))
            self.assertEqual(guardrail.judge_rendered((clean,), clean), expected)
            for size, chunks in _draft_cuts(paragraphs, pair, tail):
                with self.subTest(separator=separator, size=size):
                    self.trips.clear()
                    state, mechanics = _sentence_stream(QUESTION)
                    with _screen_calls() as calls:
                        terminal, released = self.consume(mechanics, chunks)
                    _check_trip(terminal, released, state, self.trips, expected, paragraphs, calls)

    def test_sentence_arm_keeps_restatement_whole_after_released_paragraphs(self) -> None:
        question = "I calculated the fictitious deadline as March 17, 2042."
        supplied, confirmation = guardrail.message_context([{"role": "user", "content": question}], 1)
        paragraphs = _tagged_paragraphs()
        first = "The fictitious panel reviewed the ledger."
        restatement = "I cannot confirm the deadline of March 17, 2042."
        phrase = " the fictitious clerk reviewed the motion"
        tail = "\n" + (phrase * (2 * guardrail.LAG_CHARS // len(phrase) + 1)).lstrip()
        for opening in ("", "The fictitious clerk wrote [SRC:1].\n"):
            pair = opening + first + " [SRC:1] " + restatement + " [SRC:1]"
            clean = (paragraphs + pair + tail).replace(" [SRC:1]", "")
            through_first = (paragraphs + opening).replace(" [SRC:1]", "") + first
            verdict = guardrail.judge_rendered((clean,), clean, supplied, confirmation, prefix=True)
            assert isinstance(verdict, tuple)
            (kept,) = verdict
            self.assertGreater(kept.start, len(through_first))
            self.assertGreater(kept.end, len(through_first + " " + restatement))
            for size, chunks in _draft_cuts(paragraphs, pair, tail):
                with self.subTest(opening=opening, size=size):
                    self.trips.clear()
                    state, mechanics = _sentence_stream(question)
                    released: list[AnswerText] = []
                    with _screen_calls() as calls:
                        for chunk in chunks[:-1]:
                            step = mechanics.process(chunk)
                            self.assertEqual(step.outcome, "open")
                            released.extend(step.events)
                        self.assertEqual(_released_text(released), through_first)
                        terminal, last = self.consume(mechanics, chunks[-1:])
                    self.assertEqual((terminal.outcome, terminal.end), ("finished", "complete"))
                    self.assertIsNone(state.trip)
                    self.assertEqual(self.trips, [])
                    answer = terminal.answer_event({})
                    assert answer is not None
                    self.assertEqual(event_data(answer, "answer")["text"], clean)
                    self.assertEqual(_released_text(released + last), clean)
                    floors = [floor for floor, result in calls if isinstance(result, tuple) and result]
                    self.assertTrue(floors)
                    self.assertGreater(min(floors), 0)

    def test_sentence_arm_trips_guidelines_confirmation_after_released_paragraphs(self) -> None:
        question = "Is my fictitious guideline range of 37 to 46 months correct?"
        supplied, confirmation = guardrail.message_context([{"role": "user", "content": question}], 1)
        self.assertEqual(confirmation, {guardrail.GUIDELINES_FAMILY.name})
        expected = guardrail.Trip(guardrail.GUIDELINES_FAMILY.name, guardrail.GUIDELINES_RANGE_CONFIRMED_PATTERN.pattern_id)
        paragraphs = _tagged_paragraphs()
        affirmation = "Yes, the fictitious [SRC:1] harbor ledger describes this [SRC:1] range."
        for opening in ("", "The fictitious clerk wrote [SRC:1]. "):
            sentence = opening + affirmation
            draft = paragraphs + sentence
            clean = draft.replace(" [SRC:1]", "")
            self.assertIsNone(guardrail.judge_rendered((draft,), draft, supplied, confirmation))
            self.assertEqual(guardrail.judge_rendered((clean,), clean, supplied, confirmation), expected)
            self.assertIsNone(guardrail.judge_rendered((clean,), clean, supplied))
            for size, chunks in _draft_cuts(paragraphs, sentence, ""):
                with self.subTest(opening=opening, size=size):
                    self.trips.clear()
                    state, mechanics = _sentence_stream(question)
                    with _screen_calls() as calls:
                        terminal, released = self.consume(mechanics, chunks)
                    _check_trip(terminal, released, state, self.trips, expected, paragraphs + opening, calls)


def _tagged_paragraphs() -> str:
    phrase = " the fictitious record describes the motion"
    reach = guardrail.MAX_MATCH_CHARS + 2 * guardrail.EXEMPTION_REACH_CHARS + guardrail.LAG_CHARS
    paragraph = "The harbor panel read" + phrase * (reach // len(phrase) + 1) + " [SRC:1].\n\n"
    return paragraph * 3


def _draft_cuts(paragraphs: str, sentences: str, tail: str) -> Iterator[tuple[int, list[str]]]:
    draft = paragraphs + sentences + tail
    for size in (0, 7, 64):
        if size:
            pieces = [draft[start:start + size] for start in range(0, len(draft), size)]
        else:
            pieces = [paragraphs, sentences]
            if tail:
                pieces.append(tail)
        chunks = [payload({"content": piece}) for piece in pieces]
        chunks.append(payload({}, finish_reason="stop"))
        yield size, chunks


def _sentence_stream(question: str) -> tuple[guardrail.StreamState, AnswerMechanics]:
    state = stream_state(question, guardrail.EVAL_SOURCE)
    hit = replace(CITATION_HIT, span=CanonicalSpan(
        CITATION_HIT.chunk_id, CITATION_HIT.doc_id, 0, len(DEADLINE_PASSAGE), DEADLINE_PASSAGE,
    ))
    return state, AnswerMechanics(
        state, (hit,), {**RESEARCH_CONFIG, RELEASE_UNIT: "sentence"},
        **citation_inputs(messages=(question,), hits=((hit, ()),)),
    )


@contextmanager
def _screen_calls() -> Iterator[list[tuple[int, guardrail.Trip | tuple[guardrail.Constraint, ...] | None]]]:
    judge_floor = guardrail.judge_floor
    judge_rendered = guardrail.judge_rendered
    start = 0
    calls = []

    def floor(text: str, since: int) -> int:
        nonlocal start
        start = judge_floor(text, since)
        return start

    def judge(*args: Any, **kwargs: Any) -> guardrail.Trip | tuple[guardrail.Constraint, ...] | None:
        nonlocal start
        result = judge_rendered(*args, **kwargs)
        if "scan" not in kwargs:
            calls.append((start, result))
        # A screen call with no floor of its own reads as judged from the answer's start.
        start = 0
        return result

    with patch.object(guardrail, "judge_floor", floor), patch.object(guardrail, "judge_rendered", judge):
        yield calls


def _released_text(released: Sequence[AnswerText]) -> str:
    return "".join(event_data(event, "text")["text"] for event in released)


def _check_trip(
    terminal: AnswerStep, released: Sequence[AnswerText], state: guardrail.StreamState, trips: Sequence[guardrail.TripRow],
    expected: guardrail.Trip, allowed: str, calls: Sequence[tuple[int, guardrail.Trip | tuple[guardrail.Constraint, ...] | None]],
) -> None:
    assert (terminal.outcome, terminal.end, terminal.family) == ("tripped", "tripped", expected.family)
    assert state.trip == expected
    assert [(row.family, row.pattern_id) for row in trips] == [(expected.family, expected.pattern_id)]
    prefix = _released_text(released[:-1])
    assert prefix and allowed.replace(" [SRC:1]", "").startswith(prefix)
    refusal = guardrail.refusal_for(expected.family)
    assert not released[-1].is_paragraph
    assert event_data(released[-1], "text") == {"text": guardrail.REFUSAL_SEPARATOR + refusal, "sentences": []}
    answer = terminal.answer_event({}, parts=(notice.ClosingPart("refusal", refusal),))
    assert answer is not None
    assert event_data(answer, "answer")["text"] == prefix
    floors = [floor for floor, result in calls if result == expected]
    assert floors and min(floors) > 0
