"""Relay research turns to the Open WebUI Legal chat."""

# Keep module imports in the standard library and import the HTTP client at
# call time. Use Python 3.11 syntax. Omit the dependency-install front matter,
# the four import prefixes rewritten by the loader, and reasoning tags, HTML
# disclosure elements, and reasoning delta keys.
import json
import os
from collections.abc import AsyncGenerator, AsyncIterable, Awaitable, Callable, Mapping
from typing import Any

_SOURCE_HEADER = "X-OpenWebUI-User-Email"
_CHAT_HEADER = "X-OpenWebUI-Chat-Id"
_USER_HEADER = "X-OpenWebUI-User-Id"
_HISTORY_LIMIT = 12
_BODY_LIMIT_BYTES = 256 * 1024
# exempt: transport connect bound following the service's own connection bound.
_CONNECT_SECONDS = 2.0
# exempt: transport silence bound allowing the service's completion read to expire first.
_SILENCE_SECONDS = 660.0

# exempt: the service's fixed label text, which its history reader strips.
_ANALYSIS_LABEL = "[analysis]"
_UNDERLINE_OPEN = "<u>"
_UNDERLINE_CLOSE = "</u>"

_SETTINGS_ERROR = "The research service connection is unavailable."
_USER_ERROR = "The signed-in user could not be identified."
_MESSAGE_ERROR = "The turn requires a user message."
_SIZE_ERROR = "The turn request is too large."
_CONNECTION_ERROR = "The connection to the research service was interrupted."
_REFUSAL_ERROR = "The research service refused the request."
_STREAM_ERROR = "The research service sent an unreadable turn event."
_INCOMPLETE_ERROR = "The research service ended the turn before sending a result."

_Emitter = Callable[[dict[str, Any]], Awaitable[None]]
_Error = dict[str, dict[str, str]]
_StreamItem = str | dict[str, Any]


class _PipeError(Exception):
    """Carry a message that can be shown in the chat."""


def _error(message: str) -> _Error:
    return {"error": {"detail": message}}


def _settings() -> tuple[str, str]:
    base = os.environ.get("OPENAI_API_BASE_URLS", "").strip().rstrip("/")
    key = os.environ.get("OPENAI_API_KEYS", "").strip()
    if not base.endswith("/v1") or not key or ";" in base or ";" in key:
        raise _PipeError(_SETTINGS_ERROR)
    return base.removesuffix("/v1") + "/turn", key


def _content(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part["text"] for part in content
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
        )
    return ""


def _history(messages: list[object]) -> list[dict[str, str]]:
    entries = []
    for message in reversed(messages):
        if not isinstance(message, Mapping) or message.get("role") not in ("user", "assistant"):
            continue
        content = _content(message.get("content"))
        if message["role"] == "assistant":
            content = content.replace(_UNDERLINE_OPEN, "").replace(_UNDERLINE_CLOSE, "")
        if content.strip():
            entries.append({"role": message["role"], "text": content})
            if len(entries) == _HISTORY_LIMIT:
                break
    entries.reverse()
    return entries


def _request(
    body: Mapping[str, object], request: object, metadata: Mapping[str, object],
    user: Mapping[str, object] | None, key: str,
) -> tuple[bytes, dict[str, str]]:
    if not isinstance(user, Mapping):
        raise _PipeError(_USER_ERROR)
    email = user.get("email")
    user_id = user.get("id")
    if not isinstance(email, str) or not email.strip() or not isinstance(user_id, str) or not user_id.strip():
        raise _PipeError(_USER_ERROR)

    messages = body.get("messages")
    if not isinstance(messages, list):
        raise _PipeError(_MESSAGE_ERROR)
    for index in range(len(messages) - 1, -1, -1):
        entry = messages[index]
        if isinstance(entry, Mapping) and entry.get("role") == "user":
            message = _content(entry.get("content"))
            break
    else:
        raise _PipeError(_MESSAGE_ERROR)
    if not message.strip():
        raise _PipeError(_MESSAGE_ERROR)

    history = _history(messages[:index])
    payload: dict[str, object] = {"message": message, "history": history}
    token = getattr(getattr(getattr(request, "state", None), "token", None), "credentials", None)
    if token is not None:
        payload["session_token"] = token
    if (message_id := metadata.get("message_id")) is not None:
        payload["message_id"] = message_id
    while True:
        # The service bounds the UTF-8 bytes sent, so measure exactly those.
        encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
        if len(encoded) <= _BODY_LIMIT_BYTES:
            break
        if not history:
            raise _PipeError(_SIZE_ERROR)
        del history[0]

    headers = {
        "Authorization": f"Bearer {key}", "Content-Type": "application/json",
        _SOURCE_HEADER: email, _USER_HEADER: user_id,
    }
    chat_id = metadata.get("chat_id")
    if isinstance(chat_id, str):
        headers[_CHAT_HEADER] = chat_id
    return encoded, headers


def _service_message(data: object) -> str | None:
    if isinstance(data, dict) and isinstance(error := data.get("error"), dict):
        message = error.get("message")
        if isinstance(message, str) and message:
            return message
    return None


async def _read_events(lines: AsyncIterable[str]) -> AsyncGenerator[tuple[str, dict[str, Any]], None]:
    incoming = aiter(lines)
    async for line in incoming:
        if not line:
            continue
        kind = line.removeprefix("event: ")
        if kind == line or kind not in ("passage", "phase", "text", "answer", "failure"):
            raise _PipeError(_STREAM_ERROR)
        data = await anext(incoming, "")
        if not data.startswith("data: ") or await anext(incoming, None) != "":
            raise _PipeError(_STREAM_ERROR)
        try:
            # int() refuses NaN and Infinity, which the service never encodes.
            payload = json.loads(data.removeprefix("data: "), parse_constant=int)
        except (ValueError, RecursionError):
            raise _PipeError(_STREAM_ERROR) from None
        if not isinstance(payload, dict):
            raise _PipeError(_STREAM_ERROR)
        yield kind, payload
        if kind in ("answer", "failure"):
            return
    raise _PipeError(_INCOMPLETE_ERROR)


def _text_field(payload: dict[str, Any], name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str):
        raise _PipeError(_STREAM_ERROR)
    return value


def _span(start: object, end: object, lower: int, upper: int, *, allow_empty: bool = False) -> tuple[int, int]:
    if (
        type(start) is not int or type(end) is not int or not lower <= start <= end <= upper
        or (start == end and not allow_empty)
    ):
        raise _PipeError(_STREAM_ERROR)
    return start, end


def _marked_text(payload: dict[str, Any]) -> str:
    """Insert citations and marks at the service's code point offsets."""

    text = _text_field(payload, "text")
    sentences = payload.get("sentences", [])
    if not isinstance(sentences, list):
        raise _PipeError(_STREAM_ERROR)

    # At a shared offset, close the underline, insert citations in listed order,
    # add the label, then open the underline.
    insertions: list[tuple[int, int, int, str]] = []
    for sentence in sentences:
        if not isinstance(sentence, dict):
            raise _PipeError(_STREAM_ERROR)
        kind, shown, details = sentence.get("kind"), sentence.get("shown"), sentence.get("details")
        citations, quotations = sentence.get("citations", []), sentence.get("quotations", [])
        if (
            kind not in ("source_claim", "analysis", "user_fact")
            or shown not in ("sentence", "placeholder", "removed")
            or not isinstance(details, list)
            or not isinstance(citations, list)
            or not isinstance(quotations, list)
        ):
            raise _PipeError(_STREAM_ERROR)
        if "reason" in sentence:
            reason = sentence["reason"]
            if (shown == "removed" and not isinstance(reason, str)) or (shown != "removed" and reason is not None):
                raise _PipeError(_STREAM_ERROR)
        start, end = _span(sentence.get("start"), sentence.get("end"), 0, len(text), allow_empty=bool(citations))
        for citation in citations:
            if not isinstance(citation, dict):
                raise _PipeError(_STREAM_ERROR)
            offset, passage = citation.get("offset"), citation.get("passage")
            if type(offset) is not int or not start <= offset <= end or type(passage) is not int or passage < 1:
                raise _PipeError(_STREAM_ERROR)
            rendered = _text_field(citation, "before") + _text_field(citation, "text")
            insertions.append((offset, 1, len(insertions), rendered))
        for quotation in quotations:
            if not isinstance(quotation, dict) or type(quotation.get("whole")) is not bool:
                raise _PipeError(_STREAM_ERROR)
            _span(quotation.get("start"), quotation.get("end"), start, end)
        if shown == "sentence" and kind in ("analysis", "user_fact"):
            insertions.append((start, 2, len(insertions), _ANALYSIS_LABEL + " "))
        spans: list[tuple[int, int]] = []
        for detail in details:
            if not isinstance(detail, list) or len(detail) != 2:
                raise _PipeError(_STREAM_ERROR)
            spans.append(_span(detail[0], detail[1], start, end))
        if shown == "sentence" and kind == "user_fact":
            # The page underlines only an unnested pair, so overlapping or touching details become one.
            merged: list[list[int]] = []
            for first, last in sorted(spans):
                if merged and first <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], last)
                else:
                    merged.append([first, last])
            for first, last in merged:
                insertions.append((first, 3, len(insertions), _UNDERLINE_OPEN))
                insertions.append((last, 0, len(insertions), _UNDERLINE_CLOSE))

    if not insertions:
        return text
    parts: list[str] = []
    cursor = 0
    for offset, _, _, mark in sorted(insertions, key=lambda insertion: insertion[:3]):
        parts.extend((text[cursor:offset], mark))
        cursor = offset
    parts.append(text[cursor:])
    return "".join(parts)


def _compose_reply(payload: dict[str, Any]) -> str:
    inline = _marked_text(payload)
    parts = payload.get("parts", [])
    if not isinstance(parts, list):
        raise _PipeError(_STREAM_ERROR)
    shown = bool(payload["text"].strip()) or any(span.get("citations") for span in payload.get("sentences", []))
    reply = [inline]
    for part in parts:
        if not isinstance(part, dict):
            raise _PipeError(_STREAM_ERROR)
        kind, paragraph = _text_field(part, "kind"), _text_field(part, "text")
        if kind == "refusal":
            reply.append("\n\n" + paragraph if shown else paragraph)
        elif kind in ("thin_support", "reach", "footer"):
            reply.extend(("\n\n", paragraph))
        elif kind == "removals":
            reasons = part.get("reasons")
            if not isinstance(reasons, list) or any(
                not isinstance(entry, dict) or not isinstance(entry.get("reason"), str)
                or type(entry.get("count")) is not int or entry["count"] < 1
                for entry in reasons
            ):
                raise _PipeError(_STREAM_ERROR)
    return "".join(reply)


def _source(payload: dict[str, Any]) -> dict[str, Any]:
    metadata = payload.get("payload")
    risk_state, risk_parenthetical = payload.get("risk_state"), payload.get("risk_parenthetical")
    if (
        not isinstance(metadata, dict)
        or risk_state not in ("negative", "caution", None)
        or (risk_parenthetical is not None and not isinstance(risk_parenthetical, str))
        or (risk_state is None) != (risk_parenthetical is None)
    ):
        raise _PipeError(_STREAM_ERROR)
    name = _text_field(payload, "name")
    citation = _text_field(payload, "citation")
    document = _text_field(payload, "document")
    return {
        "source": {"name": name},
        "document": [f"{citation}\n\n{document}"],
        "metadata": [{**metadata, "source": _text_field(payload, "chunk_id")}],
    }


def _status(line: str, *, done: bool) -> dict[str, Any]:
    return {"type": "status", "data": {"description": line, "done": done}}


async def _turn(
    url: str, content: bytes, headers: dict[str, str], emit: _Emitter | None, *, streamed: bool,
) -> str | _Error:
    import httpx

    retrieve_line = None
    result: str | _Error = _error(_INCOMPLETE_ERROR)
    try:
        timeout = httpx.Timeout(_CONNECT_SECONDS, read=_SILENCE_SECONDS)
        async with (
            httpx.AsyncClient(timeout=timeout, trust_env=False) as client,
            client.stream("POST", url, content=content, headers=headers) as response,
        ):
            if not response.is_success:
                await response.aread()
                try:
                    message = _service_message(response.json())
                except (ValueError, RecursionError):
                    message = None
                return _error(message or _REFUSAL_ERROR)

            async for kind, data in _read_events(response.aiter_lines()):
                match kind:
                    case "passage":
                        source = _source(data)
                        if emit is not None:
                            await emit({"type": "source", "data": source})
                    case "phase":
                        line = _text_field(data, "line")
                        if _text_field(data, "stage") == "retrieve":
                            retrieve_line = line
                        if emit is not None:
                            await emit(_status(line, done=False))
                    case "text":
                        text = _marked_text(data)
                        if streamed and emit is not None:
                            await emit({"type": "message", "data": {"content": text}})
                    case "answer":
                        result = _compose_reply(data)
                    case "failure":
                        result = _error(_service_message(data) or _STREAM_ERROR)
    except _PipeError as error:
        result = _error(str(error))
    except (httpx.HTTPError, httpx.InvalidURL, UnicodeError):
        result = _error(_CONNECTION_ERROR)

    if retrieve_line is not None and emit is not None:
        await emit(_status(retrieve_line, done=True))
    return result


class Pipe:
    """Carry the user's question and the service's answer between the two processes."""

    async def pipe(
        self, body: Mapping[str, object], __request__: object = None,
        __metadata__: Mapping[str, object] | None = None, __user__: Mapping[str, object] | None = None,
        __event_emitter__: _Emitter | None = None, __task__: str | None = None,
    ) -> str | _Error | AsyncGenerator[_StreamItem, None]:
        if __task__:
            return ""
        try:
            url, key = _settings()
            content, headers = _request(body, __request__, __metadata__ or {}, __user__, key)
        except _PipeError as error:
            return _error(str(error))

        if not body.get("stream"):
            return await _turn(url, content, headers, __event_emitter__, streamed=False)

        async def stream() -> AsyncGenerator[_StreamItem, None]:
            result = await _turn(url, content, headers, __event_emitter__, streamed=True)
            # A bare string with this prefix is interpreted as a framed event.
            if isinstance(result, str) and result.startswith("data:"):
                yield {"choices": [{"delta": {"content": result}}]}
            else:
                yield result

        return stream()
