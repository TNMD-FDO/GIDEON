"""Check search queries against the framed message so earlier turns cannot supply query words."""

import json
import re
import unicodedata
from collections.abc import Sequence
from typing import Final

from gideon.host import querytemplate

# Closed-class words only. A query made of them carries nothing typed elsewhere.
FUNCTION_WORDS: Final[frozenset[str]] = frozenset({
    "a", "about", "above", "across", "after", "against", "all", "although", "am", "among",
    "an", "and", "another", "any", "anybody", "anyone", "anything", "are", "around", "as",
    "at", "be", "because", "been", "before", "being", "below", "beneath", "beside", "between",
    "beyond", "both", "but", "by", "can", "cannot", "could", "d", "did", "do", "does",
    "doing", "done", "during", "each", "either", "enough", "every", "everybody", "everyone",
    "everything", "except", "few", "for", "from", "had", "has", "have", "having", "he",
    "her", "hers", "herself", "him", "himself", "his", "how", "i", "if", "in", "into", "is",
    "it", "its", "itself", "less", "ll", "m", "many", "may", "me", "might", "mine", "more",
    "most", "much", "must", "my", "myself", "neither", "never", "no", "nobody", "none",
    "nor", "not", "nothing", "of", "off", "on", "onto", "other", "others", "ought", "our",
    "ours", "ourselves", "out", "over", "past", "per", "re", "s", "several", "shall", "she",
    "should", "since", "so", "some", "somebody", "someone", "something", "such", "t", "than",
    "that", "the", "their", "theirs", "them", "themselves", "these", "they", "this", "those",
    "though", "through", "throughout", "to", "toward", "towards", "under", "unless", "until",
    "up", "upon", "us", "ve", "via", "was", "we", "were", "what", "whatever", "when",
    "whenever", "where", "wherever", "whether", "which", "whichever", "while", "who",
    "whoever", "whom", "whose", "why", "will", "with", "within", "without", "would", "yet",
    "you", "your", "yours", "yourself", "yourselves",
})


def _json_object(raw: bytes | str | None) -> dict[str, object]:
    if raw is None:
        return {}
    try:
        parsed = json.loads(raw)
    except Exception:  # noqa: BLE001 - unreadable calls and completions supply no search terms.
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _first_user_text(call: dict[str, object]) -> str | None:
    """Read the first user message's string or its first text part."""

    messages = call.get("messages")
    if not isinstance(messages, list):
        return None
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    content = part.get("text")
                    break
        return content if isinstance(content, str) else None
    return None


def framed_message(body: bytes) -> str | None:
    """Return the user's message the query step was given, or None when the frame is not one.

    The first opening and the last closing marker are the template's own, so
    marker lines typed inside the message stay part of it.
    """

    content = _first_user_text(_json_object(body))
    if content is None:
        return None
    _, opening, rest = content.partition(querytemplate.FRAME_OPEN + "\n")
    framed, closing, _ = rest.rpartition("\n" + querytemplate.FRAME_CLOSE)
    if opening and closing and framed.startswith(querytemplate.ROLE_PREFIX):
        return framed.removeprefix(querytemplate.ROLE_PREFIX)
    return None


def whole_call_text(body: bytes) -> str | None:
    """Return the first user text of a whole completion, read once for both task openings.

    A streamed turn can paste either opening, so only whole replies are read.
    """

    call = _json_object(body)
    return _first_user_text(call) if call.get("stream") is not True else None


def is_query_text(text: str | None) -> bool:
    return text is not None and text.startswith(querytemplate.OPENING)


def is_query_call(body: bytes) -> bool:
    return is_query_text(whole_call_text(body))


def words(text: str) -> tuple[str, ...]:
    """Fold case and compatibility forms so equivalent spellings match across the two texts."""

    if not isinstance(text, str):
        return ()
    return tuple(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold()))


def kept_queries(text: str, message: str) -> list[str]:
    """Keep each query whose every word is the message's or a function word.

    The text is read from its last brace pair, the span the frontend's parser
    takes, so both sides read the same object. A query holding a brace is
    dropped, since the frontend slices the answer from its last opening
    brace and would read inside the list.
    """

    if not isinstance(text, str) or not isinstance(message, str):
        return []
    start = text.rfind("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return []
    queries = _json_object(text[start:end + 1]).get("queries")
    if not isinstance(queries, list):
        return []
    allowed = FUNCTION_WORDS.union(words(message))
    kept = []
    for query in queries:
        if isinstance(query, str):
            terms = words(query)
            if terms and allowed.issuperset(terms) and "{" not in query and "}" not in query:
                kept.append(query)
    return kept


def completion_text(body: bytes) -> str:
    """Return the first choice's text or an empty string so an unreadable choice supplies no queries."""

    choices = _json_object(body).get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ""
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, str) else ""


def own_completion(content: str, model_id: str, created: int, *, completion_id: str) -> bytes:
    """Build a single stopped completion when the service supplies the answer."""

    body = {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": model_id,
        "choices": [{
            "message": {"role": "assistant", "content": content},
            "index": 0,
            "finish_reason": "stop",
        }],
    }
    return json.dumps(body, separators=(",", ":")).encode("utf-8")


def answer_body(kept: Sequence[str], judged: bytes | None, model_id: str, created: int) -> bytes:
    """Give the frontend one checked list even when the engine supplied no usable completion."""

    content = json.dumps({"queries": list(kept)}, separators=(",", ":"))
    body = _json_object(judged)
    choices = body.get("choices")
    if (
        isinstance(choices, list) and choices and isinstance(choices[0], dict)
        and isinstance(choices[0].get("message"), dict)
    ):
        choice = choices[0]
    else:
        return own_completion(content, model_id, created, completion_id="chatcmpl-gideon-queries")
    choice["index"] = 0
    choice["finish_reason"] = "stop"
    choice["message"]["role"] = "assistant"
    choice["message"]["content"] = content
    body["choices"] = [choice]
    return json.dumps(body, separators=(",", ":")).encode("utf-8")
