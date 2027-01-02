"""Shared request sizing, tokenizer addressing, and context window refusal."""

import json
from dataclasses import dataclass
from typing import Final, Literal

from .errors import error_body

KIND: Final = "request_too_long"
REFUSAL_TEXT: Final = "This message is too long. Shorten it, or send only the part you want answered."
# exempt: HTTP status for a request that exceeds the service's size limit.
REFUSAL_STATUS: Final = 413
REFUSAL_ERROR: Final = error_body(REFUSAL_TEXT, error_type="invalid_request_error", code=KIND)
REFUSED_LOG_TEXT: Final = "Request refused because it exceeds the context window."
HISTORY_LEFT_LOG_TEXT: Final = "Earlier messages were left out to fit the context window."
NEARING_LOG_TEXT: Final = "The request passed the warning share of the context window."
LEFT_OUT_SENTENCE: Final = (
    "This chat is too long for GIDEON to read whole. Its earliest messages were left out of this answer."
)
NEARING_SENTENCE: Final = (
    "This chat is nearing the length GIDEON can read whole. Its earliest messages will soon be left out "
    "of its answers, so restate what still matters or start a new chat."
)
NOTE_OPEN: Final = "> [!NOTE]"

# E96: reserve the E30 answer bound plus room for reasoning.
REPLY_ROOM_TOKENS: Final = 24_576
# E102: warn past this share of the room available for the request.
WARN_SHARE_PERCENT: Final = 75
# exempt: the count can omit the template's thinking tokens.
COUNT_MARGIN_TOKENS: Final = 64
# exempt: the generation prompt adds tokens beyond the request bytes.
BYTE_MARGIN: Final = 1_024
# exempt: bound repeated counts even when removing messages makes little progress.
MAX_COUNTS: Final = 4
# exempt: keep small requests within every served window before the first count.
UNCOUNTED_FLOOR_BYTES: Final = 64 * 1024


def _note(sentence: str) -> str:
    """Quote the notice as one line in a Note block."""

    return f"{NOTE_OPEN}\n> {sentence}"


def left_out_note() -> str:
    """The Note a turn that left earlier messages out carries."""

    return _note(LEFT_OUT_SENTENCE)


def nearing_note() -> str:
    """The Note a turn nearing the window carries before anything is left out."""

    return _note(NEARING_SENTENCE)


@dataclass(frozen=True, slots=True, repr=False)
class Cut:
    """Carry the kept body without exposing its messages in diagnostics."""

    body: bytes
    history_left: bool

    def __repr__(self) -> str:
        return f"Cut(history_left={self.history_left}, bytes={len(self.body)})"


def _parse(body: bytes) -> dict[str, object] | None:
    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _role(message: object) -> object:
    return message.get("role") if isinstance(message, dict) else None


def _indexes(messages: list[object]) -> range:
    if not messages:
        return range(0)
    start = 1 if _role(messages[0]) == "system" else 0
    stop = len(messages) - 1
    # A turn that ends on a reply to continue keeps the question it continues.
    questions = [index for index in range(start, stop) if _role(messages[index]) == "user"]
    if _role(messages[stop]) != "user" and questions:
        stop = questions[-1]
    return range(start, stop)


def has_messages(body: bytes) -> bool:
    """Whether the body is a chat request whose history the fit can read."""

    parsed = _parse(body)
    return parsed is not None and isinstance(parsed.get("messages"), list)


def droppable(body: bytes) -> list[int]:
    """Protect the leading instruction and the turn's own messages from its last question on."""

    parsed = _parse(body)
    messages = parsed.get("messages") if parsed else None
    return list(_indexes(messages)) if isinstance(messages, list) else []


def _compact(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode("utf-8")


def _cut(body: bytes, mode: Literal["estimate", "exchange", "half", "all"], count: int = 0, limit: int = 0) -> Cut:
    parsed = _parse(body)
    if parsed is None:
        return Cut(body, False)
    messages = parsed.get("messages")
    if not isinstance(messages, list):
        return Cut(body, False)
    indexes = _indexes(messages)
    if not indexes:
        return Cut(body, False)

    start, stop = indexes.start, indexes.stop
    keep = start
    if mode == "all":
        keep = stop
    elif mode == "exchange":
        while keep < stop and _role(messages[keep]) != "user":
            keep += 1
        if keep < stop:
            keep += 1
    else:
        sizes = [len(_compact(message)) for message in messages]
        if mode == "half":
            target = (sum(sizes[start:stop]) + 1) // 2
        else:
            if count <= limit:
                return Cut(body, False)
            # Round up the bytes needed so an exact fit keeps the next message.
            target = (sum(sizes) * (count - limit) + count - 1) // count
        while keep < stop and target > 0:
            target -= sizes[keep]
            keep += 1

    # Replies lose their question when a cut ends inside an exchange.
    while keep < stop and _role(messages[keep]) != "user":
        keep += 1
    parsed["messages"] = messages[:start] + messages[keep:]
    return Cut(_compact(parsed), keep > start)


def first_cut(body: bytes, count: int, budget: int) -> Cut:
    """Estimate the oldest prefix to remove from each message's share of the bytes."""

    return _cut(body, "estimate", count, budget)


def next_cut(body: bytes) -> Cut:
    """Remove the oldest remaining user exchange."""

    return _cut(body, "exchange")


def halved(body: bytes) -> Cut:
    """Remove at least half the droppable bytes when the engine gives no figure."""

    return _cut(body, "half")


def drop_all(body: bytes) -> Cut:
    """Keep only the protected messages for the final count."""

    return _cut(body, "all")


def budget(window: int) -> int:
    """Reserve space for the reply and template tokens omitted from the count."""

    return window - REPLY_ROOM_TOKENS - COUNT_MARGIN_TOKENS


def warn_threshold(room: int) -> int:
    """Return the last token count that needs no warning."""

    return room * WARN_SHARE_PERCENT // 100


def fits_uncounted(body: bytes, window: int | None) -> bool:
    """Pass only bodies that can be neither over budget nor nearing the window."""

    if window is None:
        return len(body) <= UNCOUNTED_FLOOR_BYTES
    return len(body) + BYTE_MARGIN <= warn_threshold(budget(window))


def fits_budget(body: bytes, window: int | None) -> bool:
    """Whether the bytes prove the request fits even if counting fails."""

    return window is not None and len(body) + BYTE_MARGIN <= budget(window)


def count_body(body: bytes, engine_model: str) -> bytes:
    """Address the served model and use the tokenizer's name for prior reasoning."""

    parsed = _parse(body)
    if parsed is None:
        return body
    parsed["model"] = engine_model
    messages = parsed.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if isinstance(message, dict) and "reasoning_content" in message:
                message["reasoning"] = message.pop("reasoning_content")
    return _compact(parsed)


def is_window_refusal(status: int, content: bytes) -> bool:
    """Identify the engine's token and character limits by the rejected parameter."""

    if status != 400:
        return False
    try:
        reply = json.loads(content)
    except (ValueError, RecursionError):
        return False
    error = reply.get("error") if isinstance(reply, dict) else None
    return isinstance(error, dict) and error.get("param") in ("input_tokens", "input_text")
