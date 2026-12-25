"""Judge generator deltas and release checked text of a Legal answer."""

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final, Literal, Self

from gideon import guardrail
from gideon.api.progress import REASONING_KEYS
from gideon.api.sse import DONE_EVENT
from gideon.turn import events, freeform
from gideon.turn.citation import CitationHit, Piece, TagReader
from gideon.turn.events import ClosingPartPayload, EndWord, SentencePayload
from gideon.turn.hold import (
    HoldReport,
    HoldResult,
    OpenScreen,
    ParagraphHold,
    Release,
    SentenceSpan,
    has_shown_content,
)
from gideon.turn.notice import ClosingPart, RemovalReason
from gideon.turn.research import RELEASE_UNIT, RESEARCH_CONFIG

# The branch identifies Legal chats in the shared guardrail record.
LEGAL_BRANCH: Final = "gideon-legal"
# The reasoning parser's natural end; one in content means reasoning reached the answer.
REASONING_END_MARK: Final = "</think>"

Outcome = Literal["open", "tripped", "finished", "empty", "engine-error"]


@dataclass(frozen=True, slots=True)
class AnswerText:
    """One text event and the report that can be kept once it is sent."""

    event: bytes = field(repr=False)
    report: HoldReport
    is_paragraph: bool


def _sentence_payloads(spans: Iterable[SentenceSpan]) -> list[SentencePayload]:
    return [
        {
            "start": span.start, "end": span.end, "kind": span.kind, "shown": span.shown, "details": span.details,
            "citations": [
                {
                    "offset": cite.offset, "passage": cite.passage, "before": cite.before, "text": cite.text,
                    "form": cite.form, "bare_text": cite.bare_text, "unpinciteable_line": cite.unpinciteable_line,
                    "pages": cite.pages, "pincite": cite.pincite, "full_bare_text": cite.full_bare_text,
                }
                for cite in span.citations
            ],
            "quotations": [{"start": quote.start, "end": quote.end, "whole": quote.whole} for quote in span.quotations],
            "reason": span.reason,
        }
        for span in spans
    ]


def _text_events(releases: Iterable[Release], *, refusal: bool = False) -> tuple[AnswerText, ...]:
    return tuple(
        AnswerText(
            events.text(release.text, _sentence_payloads(release.sentences)),
            release.report, not refusal and has_shown_content(release),
        )
        # A whitespace-only release still carries the stream's bytes; a citation-only one has empty text.
        for release in releases if release.text or any(span.citations for span in release.sentences)
    )


@dataclass(frozen=True, slots=True)
class AnswerStep:
    """Released events and the outcome of processing one generator payload."""

    events: tuple[AnswerText, ...] = field(default=(), repr=False)
    outcome: Outcome = "open"
    finish_reason: str | None = field(default=None, repr=False)
    end: EndWord | None = None
    family: str | None = None
    refusal: str | None = field(default=None, repr=False)
    pending_hold: ParagraphHold[guardrail.Trip] | None = field(default=None, repr=False)
    report: HoldReport | None = None
    _text: str = field(default="", repr=False)
    _sentences: tuple[SentenceSpan, ...] = field(default=(), repr=False)

    @classmethod
    def from_hold(
        cls, result: HoldResult, *, finish_reason: str | None,
        earlier_events: tuple[AnswerText, ...] = (), family: str | None = None,
    ) -> "AnswerStep":
        """Carry a hold resolution into the terminal answer and any further text events."""

        tripped = result.end == "tripped"
        return cls(
            events=earlier_events + _text_events(result.releases, refusal=tripped),
            outcome="tripped" if tripped else "finished",
            finish_reason=finish_reason, end="truncated" if result.end == "complete" and finish_reason == "length" else result.end,
            family=family, refusal=result.refusal, report=result.report, _text=result.text, _sentences=result.sentences,
        )

    @classmethod
    def from_trip(
        cls, hold: ParagraphHold[guardrail.Trip], trip: guardrail.Trip, *, finish_reason: str | None,
        earlier_events: tuple[AnswerText, ...] = (),
    ) -> "AnswerStep":
        """Discard withheld text and send the refusal for an already recorded trip."""

        result = hold.trip(guardrail.refusal_for(trip.family), separator=guardrail.REFUSAL_SEPARATOR)
        return cls.from_hold(result, finish_reason=finish_reason, earlier_events=earlier_events, family=trip.family)

    @property
    def has_checked_text(self) -> bool:
        """Whether the terminal answer shows any checked sentence."""

        return self.end not in (None, "unverified") and any(span.shown == "sentence" for span in self._sentences)

    @property
    def has_cited_text(self) -> bool:
        """Whether a checked sentence in the terminal answer shows a citation."""

        return self.end not in (None, "unverified") and any(
            span.shown == "sentence" and span.citations for span in self._sentences
        )

    @property
    def removal_reasons(self) -> tuple[RemovalReason, ...]:
        """The terminal answer's removal reasons in sentence order."""

        return tuple(span.reason for span in self._sentences if span.reason is not None)

    @property
    def shown_sentences(self) -> tuple[str, ...]:
        """The clean text of the terminal answer's checked sentences in order."""

        if not self.has_checked_text:
            return ()
        return tuple(self._text[span.start:span.end] for span in self._sentences if span.shown == "sentence")

    @property
    def cited_passages(self) -> tuple[int, ...]:
        """Distinct passages cited by checked sentences in display order."""

        if not self.has_checked_text:
            return ()
        return tuple(dict.fromkeys(
            cite.passage for span in self._sentences if span.shown == "sentence" for cite in span.citations
        ))

    def answer_event(self, timings_ms: Mapping[str, float | None], *, parts: Sequence[ClosingPart] = ()) -> bytes | None:
        """Encode the terminal answer after the sender measures the released text."""

        if self.end is None:
            return None
        payloads: list[ClosingPartPayload] = []
        for part in parts:
            payload: ClosingPartPayload = {"kind": part.kind, "text": part.text}
            if part.kind == "removals":
                payload["reasons"] = [{"reason": reason, "count": count} for reason, count in part.counts]
            payloads.append(payload)
        return events.answer(
            self._text, self.end, timings_ms, family=self.family, sentences=_sentence_payloads(self._sentences), parts=payloads,
        )


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """Token counts reported by the generator for an attempt so far."""

    prompt_tokens: int
    completion_tokens: int
    reasoning_tokens: int | None

    @classmethod
    def from_usage(cls, usage: object) -> Self | None:
        """Read the well-formed token counts in a completion usage object."""

        if not isinstance(usage, dict):
            return None
        prompt_tokens = usage.get("prompt_tokens")
        completion_tokens = usage.get("completion_tokens")
        if (
            type(prompt_tokens) is not int or prompt_tokens < 0
            or type(completion_tokens) is not int or completion_tokens < 0
        ):
            return None
        details = usage.get("completion_tokens_details")
        reasoning_tokens = details.get("reasoning_tokens") if isinstance(details, dict) else None
        return cls(
            prompt_tokens, completion_tokens,
            reasoning_tokens if type(reasoning_tokens) is int and reasoning_tokens >= 0 else None,
        )


def stream_state(question: str, source: str, chat_id: str | None = None) -> guardrail.StreamState:
    """Build a fresh lag window context from the question's supplied figures."""

    user_messages: list[object] = [{"role": "user", "content": question}]
    supplied, confirmation = guardrail.message_context(user_messages, len(user_messages))
    return guardrail.StreamState(supplied, confirmation, branch=LEGAL_BRANCH, source=source, chat_id=chat_id)


class AnswerMechanics:
    """Judge and hold the model's answer during one generator attempt."""

    def __init__(
        self, state: guardrail.StreamState, hits: Iterable[CitationHit], config: Mapping[str, object] = RESEARCH_CONFIG,
        *, citation_evidence: freeform.CitationEvidence, finder: freeform.Finder,
    ) -> None:
        self._check = guardrail.StreamCheck(state, judge=guardrail.judge_rendered)
        citations = tuple(hits)
        self._reader = TagReader(citations)
        self._release_unit = config.get(RELEASE_UNIT)
        self._hold = ParagraphHold(
            citations, config, citation_evidence=citation_evidence, finder=finder, screen=self._screen,
            open_screen=OpenScreen(guardrail.LAG_CHARS, max(
                guardrail.RESTATEMENT_LOOKAHEAD_CHARS, guardrail.EXCLUSION_REACH_CHARS, guardrail.EXEMPTION_REACH_CHARS,
            ), self._open_ranges) if self._release_unit == "sentence" else None,
        )
        # Whitespace the window released before any visible answer text: held back, so an
        # attempt whose answer is blank finishes empty and the retry never follows sent text.
        self._held = ""
        self._model_visible = False
        self._usage: TokenUsage | None = None
        self._reasoning_end_marks = 0
        self._reasoning_end_tail = ""
        self.failure: str | None = None

    def __repr__(self) -> str:
        state = self._check.state
        return f"AnswerMechanics(finished={state.finished}, tripped={state.trip is not None})"

    @property
    def usage(self) -> TokenUsage | None:
        """The last well-formed usage from this attempt, if any."""

        return self._usage

    @property
    def reasoning_end_marks(self) -> int:
        """Count of reasoning end marks in the content received so far."""

        return self._reasoning_end_marks

    def _count_marks(self, content: str) -> None:
        """Count marks in content, carrying only a partial mark's prefix to the next delta."""

        text = self._reasoning_end_tail + content
        self._reasoning_end_marks += text.count(REASONING_END_MARK)
        self._reasoning_end_tail = next(
            (REASONING_END_MARK[:length] for length in range(len(REASONING_END_MARK) - 1, 0, -1)
             if text.endswith(REASONING_END_MARK[:length])),
            "",
        )

    def _judge_form(self, text: str, judged: int) -> guardrail.Trip | tuple[tuple[int, int], ...]:
        """Judge a display form from its judged point, returning the ranges a release must keep together."""

        state = self._check.state
        floor = guardrail.judge_floor(text, judged)
        # Text cut mid-phrase can trip where the whole passes, so an open stream's last hits stay undecided.
        verdict = guardrail.judge_rendered(
            (text[floor:],), text[:guardrail.MAX_MATCH_CHARS], state.supplied, state.confirmation,
            prefix=self._release_unit == "sentence" and not state.content.finished, since=max(0, judged - floor),
        )
        if isinstance(verdict, guardrail.Trip):
            return verdict
        return tuple((item.start + floor, item.end + floor) for item in verdict or ())

    def _open_ranges(self, text: str, judged: int) -> tuple[tuple[int, int], ...] | None:
        verdict = self._judge_form(text, judged)
        return None if isinstance(verdict, guardrail.Trip) else verdict

    def _screen(self, text: str, judged: int) -> guardrail.Trip | None:
        verdict = self._judge_form(text, judged)
        if isinstance(verdict, guardrail.Trip):
            guardrail.record_stream_trip(self._check.state, verdict)
            return verdict
        return None

    def process(self, payload: str) -> AnswerStep:
        """Process one reassembled payload and release any text the judge approved."""

        state = self._check.state
        if state.finished:
            return AnswerStep()
        try:
            if state.trip is not None:
                return self._trip_step(state.trip)
            if payload == DONE_EVENT:
                return self._finish()
            chunk = json.loads(payload)
            if isinstance(chunk, dict):
                if (usage := TokenUsage.from_usage(chunk.get("usage"))) is not None:
                    self._usage = usage
                if "error" in chunk and "choices" not in chunk:
                    return self._finish(unfinished="engine-error")
            return self._process_chunk(chunk)
        except Exception as error:  # noqa: BLE001 - unjudgeable payloads fail closed with the exception class alone.
            return self.fail_closed(error)

    def _process_chunk(self, chunk: object) -> AnswerStep:
        choices = chunk.get("choices") if isinstance(chunk, dict) else None
        if not isinstance(choices, list):
            raise TypeError("Stream choices must be a list.")
        if not choices:
            return AnswerStep()
        if len(choices) != 1 or not isinstance(choice := choices[0], dict):
            raise TypeError("Stream choices must contain one object.")
        # An absent index names the only choice there is.
        index = choice.get("index", 0)
        if type(index) is not int or index != 0:
            raise TypeError("Stream choice index must be zero.")
        delta = choice.get("delta")
        if delta is None:
            delta = {}
        if not isinstance(delta, dict):
            raise TypeError("Stream delta must be an object.")
        # Reasoning fields are read only for shape. Only content enters the window.
        for key in REASONING_KEYS:
            reasoning = delta.get(key)
            if reasoning is not None and not isinstance(reasoning, str):
                raise TypeError("Stream reasoning must be text or null.")
        content, finish_reason = delta.get("content"), choice.get("finish_reason")
        if content is not None and not isinstance(content, str):
            raise TypeError("Stream content must be text or null.")
        if finish_reason is not None and not isinstance(finish_reason, str):
            raise TypeError("Stream finish reason must be text or null.")

        if content:
            self._count_marks(content)
        released = self._check.append(content) if content else ""
        if (trip := self._check.state.trip) is not None:
            return self._trip_step(trip, finish_reason=finish_reason)
        if finish_reason is not None:
            return self._finish(released, finish_reason=finish_reason)
        emitted = _text_events(self._feed(released))
        if (trip := self._hold.refusal) is not None:
            return self._trip_step(trip, earlier_events=emitted)
        return AnswerStep(events=emitted)

    def settle(self) -> AnswerStep:
        """Release the judged tail when the stream ends without a finish reason."""

        if self._check.state.finished:
            return AnswerStep()
        try:
            return self._finish()
        except Exception as error:  # noqa: BLE001 - an unjudgeable tail fails closed.
            return self.fail_closed(error)

    def fail_closed(self, error: Exception | None = None) -> AnswerStep:
        """End an unjudgeable stream with a recorded trip and its refusal."""

        state = self._check.state
        if state.finished:
            return AnswerStep()
        if error is not None:
            self.failure = type(error).__name__
        trip = state.trip
        if trip is None:
            trip = guardrail.Trip(guardrail.DEADLINE_FAMILY.name, guardrail.ERROR_PATTERN_ID)
            guardrail.record_stream_trip(state, trip)
        return self._trip_step(trip)

    def _finish(
        self, released: str = "", *, finish_reason: str | None = None,
        unfinished: Literal["open", "engine-error"] = "open",
    ) -> AnswerStep:
        tail = self._check.finish()
        if (trip := self._check.state.trip) is not None:
            emitted = _text_events(self._feed(released, read_ahead=False))
            return self._trip_step(trip, finish_reason=finish_reason, earlier_events=emitted)
        if self._release_unit == "sentence":
            # Close and compare the final lines before making any release of this step.
            pieces = self._read_delta(released + tail) or ()
            releases = self._hold.finish(pieces + self._reader.finish())
        else:
            releases = self._feed(released + tail) + self._hold.feed(self._reader.finish()) + self._hold.finish()
        emitted = _text_events(releases)
        if (trip := self._hold.refusal) is not None:
            return self._trip_step(trip, finish_reason=finish_reason, earlier_events=emitted)
        if finish_reason is None:
            step = AnswerStep(events=emitted, outcome=unfinished)
        elif not self._model_visible:
            step = AnswerStep(outcome="empty", finish_reason=finish_reason)
        elif self._hold.repairable_sentences:
            step = AnswerStep(
                events=emitted, outcome="finished", finish_reason=finish_reason, pending_hold=self._hold,
            )
        else:
            resolved = self._hold.resolve()
            if (trip := self._hold.refusal) is not None:
                return self._trip_step(trip, finish_reason=finish_reason, earlier_events=emitted)
            assert resolved is not None
            step = AnswerStep.from_hold(resolved, finish_reason=finish_reason, earlier_events=emitted)
        self._check.state.finished = True
        return step

    def _trip_step(
        self, trip: guardrail.Trip, *, finish_reason: str | None = None, earlier_events: tuple[AnswerText, ...] = (),
    ) -> AnswerStep:
        step = AnswerStep.from_trip(self._hold, trip, finish_reason=finish_reason, earlier_events=earlier_events)
        self._check.state.finished = True
        return step

    def _feed(self, delta: str, *, read_ahead: bool = True) -> tuple[Release, ...]:
        """Send judged model text to the hold once it has visible content."""

        pieces = self._read_delta(delta)
        if self._release_unit == "sentence" and read_ahead and self._model_visible:
            content = self._check.state.content
            return self._hold.feed(pieces or (), ahead=self._reader.look_ahead(content.text[content.released:]))
        return self._hold.feed(pieces) if pieces is not None else ()

    def _read_delta(self, delta: str) -> tuple[Piece, ...] | None:
        """Pass visible model text to the tag reader, carrying any leading whitespace."""

        if not delta:
            return None
        if not self._model_visible:
            self._held += delta
            if not self._held.strip():
                return None
            delta, self._held = self._held, ""
            self._model_visible = True
        return self._reader.feed(delta)
