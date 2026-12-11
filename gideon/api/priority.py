"""Set the engine's completion priority from the caller's source."""

import json
from typing import Final

from gideon import guardrail

# exempt: an eval waits behind a user's turn, level with the engine's other clients, which also send 1.
EVAL_PRIORITY: Final[int] = 1


def apply_priority(body: bytes, source: str) -> bytes:
    """Set eval priority or strip caller-supplied priority from a request object."""

    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError):
        return body
    if not isinstance(parsed, dict):
        return body
    if source == guardrail.EVAL_SOURCE:
        parsed["priority"] = EVAL_PRIORITY
    elif "priority" in parsed:
        del parsed["priority"]
    else:
        return body
    return json.dumps(parsed, separators=(",", ":")).encode("utf-8")
