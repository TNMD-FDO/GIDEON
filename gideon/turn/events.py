"""The research turn's event vocabulary, payloads, and SSE encoding."""

import json
from collections.abc import Mapping, Sequence
from typing import Literal, Protocol, TypedDict, overload

EventKind = Literal["passage", "phase", "text", "answer", "failure"]
EndWord = Literal["complete", "truncated", "tripped", "abstained", "unverified"]

# exempt: the wire vocabulary for sentence spans.
SentenceKind = Literal["source_claim", "user_fact", "analysis"]
SentenceShown = Literal["sentence", "placeholder", "removed"]


class SentencePayload(TypedDict):
    start: int
    end: int
    kind: SentenceKind
    shown: SentenceShown
    details: tuple[tuple[int, int], ...]


class _FailureBody(Protocol):
    def to_body(self) -> dict[str, dict[str, object]]: ...


def encode(kind: EventKind, payload: Mapping[str, object]) -> bytes:
    """Encode one event with compact JSON on a single data line."""

    data = json.dumps(dict(payload), separators=(",", ":"), allow_nan=False)
    return f"event: {kind}\ndata: {data}\n\n".encode()


def passage(
    number: int, chunk_id: str, pool_rank: int, *,
    name: str, citation: str, document: str, payload: Mapping[str, object],
) -> bytes:
    return encode("passage", {
        "number": number, "chunk_id": chunk_id, "pool_rank": pool_rank,
        "name": name, "citation": citation, "document": document, "payload": dict(payload),
    })


@overload
def phase(stage: Literal["retrieve"], detail: Mapping[str, object], *, line: str) -> bytes: ...


@overload
def phase(stage: Literal["generate", "repair"], detail: int, *, line: str) -> bytes: ...


def phase(stage: Literal["retrieve", "generate", "repair"], detail: Mapping[str, object] | int, *, line: str) -> bytes:
    if isinstance(detail, int):
        key = "sent" if stage == "repair" else "attempt"
        return encode("phase", {"stage": stage, key: detail, "line": line})
    return encode("phase", {"stage": stage, "retrieval": dict(detail), "line": line})


def text(released: str, sentences: Sequence[SentencePayload] = ()) -> bytes:
    return encode("text", {"text": released, "sentences": list(sentences)})


def answer(
    displayed: str, end: EndWord, timings_ms: Mapping[str, float | None], *,
    family: str | None = None, sentences: Sequence[SentencePayload] = (),
) -> bytes:
    payload: dict[str, object] = {"text": displayed, "end": end}
    if family is not None:
        payload["family"] = family
    # Milliseconds, as the retrieval reply carries its own.
    payload["timings_ms"] = dict(timings_ms)
    payload["sentences"] = list(sentences)
    return encode("answer", payload)


def failure(error: _FailureBody) -> bytes:
    return encode("failure", error.to_body())
