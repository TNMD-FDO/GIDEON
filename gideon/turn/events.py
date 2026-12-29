"""The research turn's event vocabulary, payloads, and SSE encoding."""

import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Literal, NotRequired, Protocol, TypedDict, overload

EventKind = Literal["passage", "phase", "text", "answer", "failure"]
EndWord = Literal["complete", "truncated", "tripped", "abstained", "unverified"]

# exempt: the wire vocabulary for sentence spans.
SentenceKind = Literal["source_claim", "user_fact", "analysis"]
SentenceShown = Literal["sentence", "placeholder", "removed"]

# exempt: the wire vocabulary for citation forms and pincite words.
CitationForm = Literal["full", "short"]
PinciteWord = Literal["found", "unavailable", "none"]

# exempt: the wire vocabulary for closing parts.
ClosingPartKind = Literal["refusal", "thin_support", "cut_short", "removals", "attachments", "reach", "statutes", "footer"]


class CitationPayload(TypedDict):
    offset: int
    passage: int
    before: str
    text: str
    form: CitationForm
    bare_text: str
    unpinciteable_line: str | None
    pages: str | None
    pincite: PinciteWord
    full_bare_text: str


class QuotationPayload(TypedDict):
    start: int
    end: int
    whole: bool


class SentencePayload(TypedDict):
    start: int
    end: int
    kind: SentenceKind
    shown: SentenceShown
    details: tuple[tuple[int, int], ...]
    citations: list[CitationPayload]
    quotations: list[QuotationPayload]
    reason: str | None


class RemovalReasonPayload(TypedDict):
    reason: str
    count: int


class ClosingPartPayload(TypedDict):
    kind: ClosingPartKind
    text: str
    reasons: NotRequired[list[RemovalReasonPayload]]


class TreatmentPanelPayload(TypedDict):
    heading: str
    paragraphs: list[str]


class _FailureBody(Protocol):
    def to_body(self) -> dict[str, dict[str, object]]: ...


_INLINE_ERROR = "invalid inline composition"


def compose_inline(text: object, sentences: object) -> str:
    """Insert a decoded event's citation strings at its code-point offsets."""

    if not isinstance(text, str) or not isinstance(sentences, list):
        raise ValueError(_INLINE_ERROR)
    insertions: list[tuple[int, str]] = []
    for span in sentences:
        if not isinstance(span, dict):
            raise ValueError(_INLINE_ERROR)
        start, end = span.get("start"), span.get("end")
        citations = span.get("citations", [])
        if (
            type(start) is not int or type(end) is not int or not 0 <= start <= end <= len(text)
            or not isinstance(citations, list) or (start == end and not citations)
        ):
            raise ValueError(_INLINE_ERROR)
        for citation in citations:
            if not isinstance(citation, dict):
                raise ValueError(_INLINE_ERROR)
            offset, passage = citation.get("offset"), citation.get("passage")
            before, rendered = citation.get("before"), citation.get("text")
            if (
                type(offset) is not int or not start <= offset <= end
                or type(passage) is not int or passage < 1
                or not isinstance(before, str) or not isinstance(rendered, str)
            ):
                raise ValueError(_INLINE_ERROR)
            insertions.append((offset, before + rendered))
    return insert_at_offsets(text, insertions)


def compose_reply(text: object, sentences: object, parts: object = ()) -> str:
    """Compose inline citations and the displayed closing paragraphs of an answer."""

    inline = compose_inline(text, sentences)
    # An answer from a service without closing parts composes as its inline text.
    if not isinstance(parts, list | tuple):
        raise ValueError(_INLINE_ERROR)
    assert isinstance(text, str) and isinstance(sentences, list)
    shown = bool(text.strip()) or any(span.get("citations") for span in sentences)
    reply = [inline]
    for part in parts:
        if not isinstance(part, dict):
            raise ValueError(_INLINE_ERROR)
        kind, paragraph = part.get("kind"), part.get("text")
        if not isinstance(kind, str) or not isinstance(paragraph, str):
            raise ValueError(_INLINE_ERROR)
        if kind == "refusal":
            reply.append("\n\n" + paragraph if shown else paragraph)
        elif kind in ("thin_support", "reach", "statutes", "footer"):
            reply.extend(("\n\n", paragraph))
    return "".join(reply)


def insert_at_offsets(text: str, insertions: Iterable[tuple[int, str]]) -> str:
    """Insert strings at known code-point offsets in the original text."""

    parts: list[str] = []
    cursor = 0
    # A stable sort preserves sentence and citation order at shared offsets.
    for offset, citation_text in sorted(insertions, key=lambda insertion: insertion[0]):
        parts.extend((text[cursor:offset], citation_text))
        cursor = offset
    parts.append(text[cursor:])
    return "".join(parts)


def encode(kind: EventKind, payload: Mapping[str, object]) -> bytes:
    """Encode one event with compact JSON on a single data line."""

    data = json.dumps(dict(payload), separators=(",", ":"), allow_nan=False)
    return f"event: {kind}\ndata: {data}\n\n".encode()


def passage(
    number: int, chunk_id: str, pool_rank: int, *,
    name: str, citation: str, document: str, payload: Mapping[str, object],
    attribution: str = "",
    risk_state: Literal["negative", "caution"] | None = None, risk_parenthetical: str | None = None,
    badges: Sequence[str] = (), bare_citation: str = "",
    writing_label: str | None = None,
    treatment_panel: TreatmentPanelPayload | None = None,
) -> bytes:
    return encode("passage", {
        "number": number, "chunk_id": chunk_id, "pool_rank": pool_rank,
        "name": name, "citation": citation, "document": document, "attribution": attribution,
        "risk_state": risk_state, "risk_parenthetical": risk_parenthetical,
        "badges": list(badges), "bare_citation": bare_citation, "writing_label": writing_label,
        "treatment_panel": treatment_panel,
        "payload": dict(payload),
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
    family: str | None = None, sentences: Sequence[SentencePayload] = (), parts: Sequence[ClosingPartPayload] = (),
) -> bytes:
    payload: dict[str, object] = {"text": displayed, "end": end}
    if family is not None:
        payload["family"] = family
    # Milliseconds, as the retrieval reply carries its own.
    payload["timings_ms"] = dict(timings_ms)
    payload["sentences"] = list(sentences)
    payload["parts"] = list(parts)
    return encode("answer", payload)


def failure(error: _FailureBody) -> bytes:
    return encode("failure", error.to_body())
