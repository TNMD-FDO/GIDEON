"""Build the bounded query plan request and read the engine's reply."""

import json
from bisect import bisect_right
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import ClassVar, Final, Literal, cast, get_args

type PlanIntent = Literal["lookup", "doctrinal", "standard", "existence"]
type PlanFallbackReason = Literal["timeout", "unavailable", "truncated", "unparsable", "invalid"]
type PlanInvalidDetail = Literal[
    "keys", "intent", "sub_query_count", "sub_query_empty", "sub_query_length",
    "case_name_count", "case_name_length", "type",
]

PLAN_VERSION: Final = "query-plan@3"
PLAN_INTENTS: Final[tuple[PlanIntent, ...]] = get_args(PlanIntent.__value__)

PLAN_TIMEOUT_SECONDS: Final = 4  # E14 and E15's latency reading.
PLAN_MAX_TOKENS: Final = 160  # E15: the legs-live reading's plans used at most 138 completion tokens.
PLAN_HISTORY_LIMIT: Final = 6  # E14 reads the starting window of earlier user messages.
PLAN_MIN_SUB_QUERIES: Final = 1  # exempt: a plan supplies at least one search query.
PLAN_MAX_SUB_QUERIES: Final = 4  # E16 compares the sub-query cap.
PLAN_SUB_QUERY_MIN_CHARS: Final = 1  # exempt: a search query has text.
PLAN_SUB_QUERY_MAX_CHARS: Final = 170  # E15: the legs-live reading's longest sub-query held 168 characters.

# exempt: request bounds corrected by the fallback reading.
PLAN_HISTORY_MAX_CHARS: Final = 12_000
PLAN_MAX_CASE_NAMES: Final = 8
PLAN_CASE_NAME_MAX_CHARS: Final = 120

PLAN_SCHEMA: Final[dict[str, object]] = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": list(PLAN_INTENTS)},
        "case_names": {
            "type": "array",
            "maxItems": PLAN_MAX_CASE_NAMES,
            "items": {"type": "string", "maxLength": PLAN_CASE_NAME_MAX_CHARS},
        },
        "sub_queries": {
            "type": "array",
            "minItems": PLAN_MIN_SUB_QUERIES,
            "maxItems": PLAN_MAX_SUB_QUERIES,
            "items": {"type": "string", "minLength": PLAN_SUB_QUERY_MIN_CHARS, "maxLength": PLAN_SUB_QUERY_MAX_CHARS},
        },
    },
    "required": ["intent", "case_names", "sub_queries"],
    "additionalProperties": False,
}

PLAN_SYSTEM: Final = (
    "Prepare a search plan for the latest message. Use earlier messages only to resolve what the latest "
    "message refers to. Write one to four search queries. Each query must make sense on its own and include "
    "the context it needs. Keep each query short, a phrase of its key terms rather than a full sentence.\n\n"
    "Choose lookup when the user wants a specific case or other authority. Choose doctrinal when the user "
    "asks how the law applies to an issue or set of facts. Choose standard when the user asks for the governing "
    "test, rule, or standard of review. Choose existence when the user asks whether any authority has addressed "
    "an issue or reached a particular holding.\n\n"
    "List each case the user names in a user message, including a case named by one party alone, such as a single "
    "surname, wherever the name stands in the sentence: the subject of a question, or after in, under, or cites. "
    "A name placed before a word such as hearing, challenge, claim, test, motion, or case is the case that hearing "
    "or test is named for, so list it too, after a, an, or a word such as as-applied or separate, and even when the "
    'message also cites a rule or statute. For example, list Velnor in "Does a Velnor hearing apply here?" and '
    'Corvane in "Could he still bring an as-applied Corvane challenge under the rule?" Copy each name exactly as '
    "typed and leave out the words around it. A judge, a client, a statute, a rule, or a court is not a case name. "
    "Write an empty list of case names when the user names no case. "
    "Return only the search plan. Do not answer the question or add citations of your own."
)

_EARLIER_MESSAGES_LABEL: Final = "Earlier user messages:"
_LATEST_MESSAGE_LABEL: Final = "Latest user message:"


@dataclass(frozen=True, slots=True)
class QueryPlan:
    """The selected intent and search text, with counts for the plan summary."""

    mode: ClassVar[Literal["on"]] = "on"
    intent: PlanIntent
    sub_queries: tuple[str, ...] = field(repr=False)
    case_names: tuple[str, ...] = field(repr=False)
    case_names_dropped: int
    history_messages: int
    completion_tokens: int | None


@dataclass(frozen=True, slots=True)
class PlanFallback:
    """A content-free reason to search using the current message alone."""

    mode: ClassVar[Literal["fallback"]] = "fallback"
    reason: PlanFallbackReason
    history_messages: int
    detail: PlanInvalidDetail | None = None


type PlanOutcome = QueryPlan | PlanFallback


def plan_messages(history: Sequence[str], message: str) -> tuple[list[dict[str, str]], tuple[str, ...]]:
    """Build the prompt and return the earlier messages shown, oldest first."""

    shown = tuple(history[-PLAN_HISTORY_LIMIT:])
    remaining = PLAN_HISTORY_MAX_CHARS
    first = len(shown)
    for earlier in reversed(shown):
        remaining -= len(earlier)
        if remaining < 0:
            break
        first -= 1
    shown = shown[first:]

    current = f"{_LATEST_MESSAGE_LABEL}\n{message}"
    if shown:
        numbered = "\n\n".join(f"{number}. {earlier}" for number, earlier in enumerate(shown, start=1))
        current = f"{_EARLIER_MESSAGES_LABEL}\n{numbered}\n\n{current}"
    return [
        {"role": "system", "content": PLAN_SYSTEM},
        {"role": "user", "content": current},
    ], shown


def request_body(served_model_name: str, messages: Sequence[dict[str, str]]) -> dict[str, object]:
    """Build the non-streamed, grammar-bound request with thinking off."""

    return {
        "model": served_model_name,
        "messages": list(messages),
        "max_tokens": PLAN_MAX_TOKENS,
        "temperature": 0,
        "stream": False,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "query_plan", "schema": PLAN_SCHEMA},
        },
        "chat_template_kwargs": {"enable_thinking": False},
    }


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    document = dict(pairs)
    if len(document) != len(pairs):
        raise ValueError("repeated JSON key")
    return document


def _invalid_constant(_: str) -> None:
    raise ValueError("non-JSON constant")


def _invalid_detail(document: dict[str, object]) -> PlanInvalidDetail | None:
    if document.keys() != {"intent", "case_names", "sub_queries"}:
        return "keys"
    intent = document["intent"]
    queries = document["sub_queries"]
    names = document["case_names"]
    if (
        not isinstance(intent, str)
        or not isinstance(queries, list) or any(not isinstance(query, str) for query in queries)
        or not isinstance(names, list) or any(not isinstance(name, str) for name in names)
    ):
        return "type"
    if intent not in PLAN_INTENTS:
        return "intent"
    if not PLAN_MIN_SUB_QUERIES <= len(queries) <= PLAN_MAX_SUB_QUERIES:
        return "sub_query_count"
    if any(not query.strip() for query in queries):
        return "sub_query_empty"
    if any(len(query) > PLAN_SUB_QUERY_MAX_CHARS for query in queries):
        return "sub_query_length"
    if len(names) > PLAN_MAX_CASE_NAMES:
        return "case_name_count"
    if any(len(name) > PLAN_CASE_NAME_MAX_CHARS for name in names):
        return "case_name_length"
    return None


def _fold(text: str) -> str:
    return " ".join(text.casefold().split())


def _fold_with_offsets(message: str) -> tuple[str, list[int]]:
    """Map each folded character to the index of its original character."""

    pieces: list[str] = []
    offsets: list[int] = []
    for index, character in enumerate(message):
        if character.isspace():
            if pieces and pieces[-1] != " ":
                pieces.append(" ")
                offsets.append(index)
        else:
            folded = character.casefold()
            pieces.append(folded)
            offsets.extend([index] * len(folded))
    if pieces and pieces[-1] == " ":
        pieces.pop()
        offsets.pop()
    return "".join(pieces), offsets


def _verbatim_offsets(name: str, folded: str, offsets: Sequence[int]) -> Iterator[tuple[int, int]]:
    if not name:
        return
    cursor = 0
    while (start := folded.find(name, cursor)) != -1:
        end = start + len(name)
        if (start == 0 or not folded[start - 1].isalnum()) and (end == len(folded) or not folded[end].isalnum()):
            yield offsets[start], offsets[end - 1] + 1
            # Resume after the original span if its last character expanded during folding.
            cursor = bisect_right(offsets, offsets[end - 1], lo=end)
        else:
            cursor = start + 1


def _verbatim_span(name: str, messages: Sequence[tuple[str, str, list[int]]]) -> str | None:
    for original, folded, offsets in messages:
        if (span := next(_verbatim_offsets(name, folded, offsets), None)) is not None:
            start, end = span
            return original[start:end]
    return None


def _guard_case_names(names: Sequence[str], shown: Sequence[str], message: str) -> tuple[tuple[str, ...], int]:
    if not names:
        return (), 0
    messages = [(text, *_fold_with_offsets(text)) for text in (message, *reversed(shown))]
    kept: dict[str, str] = {}
    dropped = 0
    for name in names:
        span = _verbatim_span(_fold(name), messages)
        if span is None:
            dropped += 1
        else:
            kept.setdefault(_fold(span), span)
    return tuple(kept.values()), dropped


def case_name_occurrences(message: str, name: str) -> tuple[tuple[int, int], ...]:
    """Return the non-overlapping code-point spans of a name in message order."""

    return tuple(_verbatim_offsets(_fold(name), *_fold_with_offsets(message)))


def read_plan(reply: bytes, shown: Sequence[str], message: str) -> PlanOutcome:
    """Read a completion against the earlier messages shown, oldest first, and the current message."""

    history_messages = len(shown)
    try:
        completion = json.loads(reply)
        match completion:
            case {"choices": [{"finish_reason": "length"}]}:
                return PlanFallback("truncated", history_messages)
            case {"choices": [{"finish_reason": "stop", "message": {"content": str(content)}}]}:
                document = json.loads(content, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
            case _:
                return PlanFallback("unparsable", history_messages)
    except (TypeError, ValueError, RecursionError):
        return PlanFallback("unparsable", history_messages)
    if not isinstance(document, dict):
        return PlanFallback("unparsable", history_messages)
    if (detail := _invalid_detail(document)) is not None:
        return PlanFallback("invalid", history_messages, detail)

    queries: dict[str, str] = {}
    for query in cast(list[str], document["sub_queries"]):
        queries.setdefault(_fold(query), query.strip())
    names, dropped = _guard_case_names(cast(list[str], document["case_names"]), shown, message)
    usage = completion.get("usage")
    tokens = usage.get("completion_tokens") if isinstance(usage, dict) else None
    return QueryPlan(
        cast(PlanIntent, document["intent"]), tuple(queries.values()), names, dropped, history_messages,
        completion_tokens=tokens if type(tokens) is int and tokens >= 0 else None,
    )
