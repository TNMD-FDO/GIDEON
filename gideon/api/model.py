"""General's model admission, text admission, and upstream addressing.

The service is the only place that knows the engine's served name: it lists
General's id alone, refuses a body naming any other before the instruction, the
judge, or the engine, and sends an admitted body upstream under the served
name. The engine publishes no port and its key is the service's alone, so the
refusal is what withholds the raw model from every client of the connection.
The refusal names no id, so a caller's value never reaches a response.

General admits text alone, by the shape of each message. A text part must
have exactly the ``type`` and ``text`` keys because an engine may read a part
by its keys whatever its type, so no media address reaches the engine.
"""

import json
from typing import Final

from .errors import error_body

MODEL_NOT_FOUND_STATUS: Final[int] = 404
MODEL_NOT_FOUND_ERROR: Final[dict[str, dict[str, object]]] = error_body(
    "The requested model was not found.",
    error_type="invalid_request_error",
    code="model_not_found",
    param="model",
)
TEXT_ONLY_STATUS: Final[int] = 400
TEXT_ONLY_ERROR: Final[dict[str, dict[str, object]]] = error_body(
    "Only text can be read. Send the message again without the image or file.",
    error_type="invalid_request_error",
    code="unsupported_content",
    param="messages",
)
_TEXT_PART_KEYS: Final = frozenset({"type", "text"})
_REASONING_FIELDS: Final = ("reasoning", "reasoning_content")
# The listed entry is the service's own, so no engine extra rides it.
MODEL_OWNER: Final[str] = "gideon"


def admits_model(body: bytes, model_id: str) -> bool:
    """Accept only a JSON object naming the service's model id."""

    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError):
        return False
    return isinstance(parsed, dict) and isinstance(parsed.get("model"), str) and (
        parsed["model"] == model_id
    )


def admits_text(body: bytes) -> bool:
    """Accept only messages whose content and reasoning fields are text.

    A body that is not an object, or carries no ``messages`` list, is admitted:
    model admission refuses the first, and the engine refuses the second.
    """

    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError):
        return True
    if not isinstance(parsed, dict):
        return True
    messages = parsed.get("messages")
    if not isinstance(messages, list):
        return True

    for message in messages:
        if not isinstance(message, dict):
            return False
        for field in _REASONING_FIELDS:
            reasoning = message.get(field)
            if reasoning is not None and not isinstance(reasoning, str):
                return False
        content = message.get("content")
        if content is None or isinstance(content, str):
            continue
        if not isinstance(content, list) or not all(
            isinstance(part, dict)
            and part.keys() == _TEXT_PART_KEYS
            and part["type"] == "text"
            and isinstance(part["text"], str)
            for part in content
        ):
            return False
    return True


def address_completion_body(body: bytes, engine_model: str) -> bytes:
    """Replace only the model of a readable request with the engine's name."""

    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError):
        return body
    if not isinstance(parsed, dict):
        return body
    parsed["model"] = engine_model
    return json.dumps(parsed, separators=(",", ":")).encode("utf-8")


def model_listing(body: bytes, engine_model: str, model_id: str) -> bytes | None:
    """List General only when the engine lists its configured served name."""

    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("data"), list):
        return None
    for entry in parsed["data"]:
        if isinstance(entry, dict) and entry.get("id") == engine_model:
            created = entry.get("created")
            listing = {
                "object": "list",
                "data": [{
                    "id": model_id,
                    "object": "model",
                    "created": created if type(created) is int else 0,
                    "owned_by": MODEL_OWNER,
                }],
            }
            return json.dumps(listing, separators=(",", ":")).encode("utf-8")
    return None
