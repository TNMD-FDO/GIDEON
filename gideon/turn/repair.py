"""Request one bounded Legal rewrite and check it against the original answer and evidence."""

import json
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from http import HTTPStatus
from types import MappingProxyType
from typing import Final, Literal, cast

import anyio
import httpx

from gideon import guardrail
from gideon.api.upstream import EngineClient
from gideon.turn import judging
from gideon.turn.answer import TokenUsage, stream_state
from gideon.turn.citation import Piece, TagTally
from gideon.turn.generator import GeneratorSampling
from gideon.turn.hold import ParagraphHold, Position
from gideon.turn.prompt import instruction_for, repair_messages
from gideon.turn.research import (
    INSTRUCTION,
    REPAIR_THINKING,
    RESEARCH_CONFIG,
    valid_thinking_budget,
)

REPAIR_MAX_TOKENS: Final = 2048  # E31: starting reply bound read against removal rate and latency.
REPAIR_TIMEOUT_SECONDS: Final = 20  # E31: starting timeout read against removal rate and latency.
REPAIR_SENTENCE_LIMIT: Final = 8  # exempt: bounds the request.
REPAIR_TEXT_MAX_CHARS: Final = 600  # exempt: a schema bound.

type RepairWord = Literal["complete", "unavailable", "timed_out", "truncated", "invalid", "tripped"]
type _FinishReason = Literal["stop", "length"]


@dataclass(frozen=True, slots=True)
class RepairReply:
    """The completion's parsed rewrites in position order and its reported usage."""

    outcome: RepairWord
    rewrites: tuple[str, ...] = field(default=(), repr=False)
    finish_reason: _FinishReason | None = None
    usage: TokenUsage | None = None


@dataclass(frozen=True, slots=True)
class RewriteTagCounts:
    """Counts of the typed tags and bare markers in the checked rewrites."""

    tags: int
    resolved: int
    outside_final_set: int
    malformed: int
    bare_markers: int = 0


@dataclass(frozen=True, slots=True)
class RepairOutcome:
    """One repair attempt and its checked pieces or removal for each held sentence."""

    thinking_arm: int | Literal["off"]
    sent: int
    outcome: RepairWord
    tag_counts: RewriteTagCounts
    ends: Mapping[Position, tuple[Piece, ...] | None] = field(repr=False)
    finish_reason: _FinishReason | None
    usage: TokenUsage | None
    trip: guardrail.Trip | None


def request_body(
    served_model_name: str, messages: Sequence[dict[str, str]], sampling: GeneratorSampling,
    *, thinking_arm: int | Literal["off"], count: int,
) -> dict[str, object]:
    """Build a non-streamed completion request with exactly one entry per sent sentence."""

    if not 1 <= count <= REPAIR_SENTENCE_LIMIT:
        raise ValueError("repair requires a bounded set of held sentences")
    entry = {
        "type": "object",
        "properties": {
            "position": {"type": "integer", "enum": list(range(1, count + 1))},
            "text": {"type": "string", "maxLength": REPAIR_TEXT_MAX_CHARS},
        },
        "required": ["position", "text"],
        "additionalProperties": False,
    }
    schema = {
        "type": "object",
        "properties": {
            "rewrites": {"type": "array", "items": entry, "minItems": count, "maxItems": count},
        },
        "required": ["rewrites"],
        "additionalProperties": False,
    }
    body: dict[str, object] = {
        "model": served_model_name,
        "messages": list(messages),
        "max_tokens": REPAIR_MAX_TOKENS,
        **sampling.fields,
        "stream": False,
        "response_format": {"type": "json_schema", "json_schema": {"name": "sentence_repair", "schema": schema}},
    }
    if thinking_arm == "off":
        body["chat_template_kwargs"] = {"enable_thinking": False}
    else:
        body["thinking_token_budget"] = thinking_arm
        body["max_tokens"] = REPAIR_MAX_TOKENS + thinking_arm
    return body


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    document = dict(pairs)
    if len(document) != len(pairs):
        raise ValueError("repeated JSON key")
    return document


def _read_rewrites(content: str, count: int) -> tuple[str, ...] | None:
    document = json.loads(content, object_pairs_hook=_unique_object, parse_constant=int)
    if not isinstance(document, dict) or document.keys() != {"rewrites"}:
        return None
    entries = document["rewrites"]
    if not isinstance(entries, list) or len(entries) != count:
        return None
    by_position: dict[int, str] = {}
    for entry in entries:
        if not isinstance(entry, dict) or entry.keys() != {"position", "text"}:
            return None
        position, text = entry["position"], entry["text"]
        if (
            type(position) is not int or not 1 <= position <= count or position in by_position
            or not isinstance(text, str) or len(text) > REPAIR_TEXT_MAX_CHARS
        ):
            return None
        by_position[position] = text
    return tuple(by_position[position] for position in range(1, count + 1))


def read_repair(reply: bytes, count: int) -> RepairReply:
    """Validate the completion envelope and every returned position before using its text."""

    try:
        completion = json.loads(reply, object_pairs_hook=_unique_object, parse_constant=int)
    except (ValueError, RecursionError):
        return RepairReply("invalid")
    if not isinstance(completion, dict):
        return RepairReply("invalid")
    usage = TokenUsage.from_usage(completion.get("usage"))
    match completion:
        case {"choices": [{"finish_reason": "length"}]}:
            return RepairReply("truncated", finish_reason="length", usage=usage)
        case {"choices": [{"finish_reason": "stop", "message": {"content": str(content)}}]}:
            try:
                rewrites = _read_rewrites(content, count)
            except (ValueError, RecursionError):
                rewrites = None
            if rewrites is not None:
                return RepairReply("complete", rewrites, "stop", usage)
            return RepairReply("invalid", finish_reason="stop", usage=usage)
        case _:
            return RepairReply("invalid", usage=usage)


class ShieldedBodyStream(httpx.AsyncByteStream):
    """Shield the stream close that HTTPX performs at the end of a whole-body read."""

    def __init__(self, stream: httpx.AsyncByteStream) -> None:
        self._stream = stream

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._stream.__aiter__()

    async def aclose(self) -> None:
        with anyio.CancelScope(shield=True):
            await self._stream.aclose()


async def _complete(engine: EngineClient, body: dict[str, object], count: int) -> RepairReply:
    encoded = json.dumps(body, separators=(",", ":")).encode()
    upstream = None
    reply = None
    timed_out = False
    deadline = anyio.move_on_after(REPAIR_TIMEOUT_SECONDS)
    try:
        with deadline:
            upstream = await engine.completion(encoded, "application/json")
            if upstream is not None and upstream.status_code == HTTPStatus.OK:
                upstream.stream = ShieldedBodyStream(cast(httpx.AsyncByteStream, upstream.stream))
                reply = await upstream.aread()
    except httpx.TimeoutException:
        timed_out = True
    except httpx.HTTPError:
        reply = None
    finally:
        if upstream is not None:
            with anyio.CancelScope(shield=True):
                try:
                    await upstream.aclose()
                except httpx.HTTPError:
                    reply = None
    await anyio.lowlevel.checkpoint_if_cancelled()
    if timed_out or deadline.cancelled_caught:
        return RepairReply("timed_out")
    return RepairReply("unavailable") if reply is None else read_repair(reply, count)


async def repair_answer(
    engine: EngineClient, served_model_name: str, messages: Sequence[dict[str, str]], sampling: GeneratorSampling,
    hold: ParagraphHold[object], *, question: str, source: str, chat_id: str | None,
    config: Mapping[str, object] = RESEARCH_CONFIG,
) -> RepairOutcome:
    """Try one repair and accept rewrites only after a fresh whole-answer guardrail verdict."""

    bound = config.get("repair_bound")
    if type(bound) is not int or bound != 1:
        raise ValueError("unsupported repair_bound")
    arm = config.get(REPAIR_THINKING)
    if not valid_thinking_budget(arm):
        raise ValueError("unsupported repair_thinking")
    version = instruction_for(config.get(INSTRUCTION))
    held = hold.held_sentences
    sent = hold.repairable_sentences[:REPAIR_SENTENCE_LIMIT]
    body = request_body(
        served_model_name, repair_messages(messages, hold.model_text(), sent, version=version), sampling,
        thinking_arm=arm, count=len(sent),
    )
    reply = await _complete(engine, body, len(sent))
    ends: dict[Position, tuple[Piece, ...] | None] = {entry.sentence.position: None for entry in held}
    tally = TagTally()
    trip = None
    outcome = reply.outcome
    if outcome == "complete":
        rewrites = {entry.sentence.position: text for entry, text in zip(sent, reply.rewrites, strict=True)}
        candidate = hold.model_text(rewrites, screened=True)

        def verify() -> guardrail.Trip | None:
            state = stream_state(question, source, chat_id)
            verdict = guardrail.judge_rendered((candidate,), candidate, state.supplied, state.confirmation)
            if isinstance(verdict, guardrail.Trip):
                guardrail.record_stream_trip(state, verdict)
                return verdict
            for entry in sent:
                position = entry.sentence.position
                pieces, passes = hold.check_rewrite(rewrites[position], held=entry)
                tally.add(pieces)
                if passes:
                    ends[position] = pieces
            return None

        trip = await judging.run(verify)
        if trip is not None:
            outcome = "tripped"
    counts = RewriteTagCounts(
        tally.tags, tally.resolved, tally.outside_final_set, tally.malformed, bare_markers=tally.bare_markers,
    )
    return RepairOutcome(arm, len(sent), outcome, counts, MappingProxyType(ends), reply.finish_reason, reply.usage, trip)
