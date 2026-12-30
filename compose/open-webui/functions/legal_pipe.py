"""Relay research turns to the Open WebUI Legal chat."""

# Keep module imports to the standard library and pydantic, and import the HTTP
# client at call time. Use Python 3.11 syntax. Omit the dependency-install front
# matter, the four import prefixes rewritten by the loader, and reasoning tags,
# HTML disclosure elements, and reasoning delta keys.
import json
import os
import re
from collections import Counter
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
)
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, Field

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

_CARD_OPEN = ':::source{subject="%s"}'
_CARD_CLOSE = ":::"
_CARD_NAME_SEPARATOR = "; "
_TABLE_HEADER = ("Source", "Citation", "Notes")
_TABLE_DIVIDER = "| --- | --- | --- |"
_ALERT_OPEN = "> [!%s]"
_WARNING = "WARNING"
_CAUTION = "CAUTION"
_NOTE = "NOTE"
_IMPORTANT = "IMPORTANT"
_PUBLISHED = "Published"
_UNPUBLISHED = "Unpublished"
_UNKNOWN_PUBLICATION = "Publication status unknown"
_MATTER_DOCUMENT = "Matter document"
_MATTER_PARTS = {"table": "table", "heading": "heading", "caption": "caption", "footnote": "footnote"}
_UPLOAD_SECTION_TYPES = frozenset({"body", "unknown", *_MATTER_PARTS})
_PERSUASIVE_NOTE = ", persuasive"
_NO_PINCITE_NOTE = ", no pincite"
_SINGLE_REMOVAL_MARK = "[1 sentence removed]"
_MULTIPLE_REMOVALS_MARK = "[%d sentences removed]"
_TREATMENT_SIGNAL = "%s: treatment signal %s."
_CITATION_LABEL = "**Citation**"
_PASSAGE_LABEL = "**Passage**"
_SOURCE_TREATMENT_NOTE = "%s. Treatment signal %s."
# No-break spaces and hyphens keep the source pill's number from wrapping out of view.
_SOURCE_NAME_NO_BREAK = str.maketrans({" ": "\u00a0", "-": "\u2011"})

_LINE_BREAK = re.compile(r"\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")
_PARAGRAPH_BREAK = re.compile(r"\n[^\S\n]*\n")
_CARD_SUBJECT = re.compile(re.escape(_CARD_OPEN) % r'([^"\r\n]*)')
_ALERT_MARKERS = frozenset(_ALERT_OPEN % kind for kind in (_CAUTION, _WARNING, _NOTE, _IMPORTANT))
_SOURCE_ROW = re.compile(r"\| \[[1-9][0-9]*\] \| (?:\\\||[^|])* \| [^|]* \|")
_REMOVAL_MARK = re.compile("|".join((
    re.escape(_SINGLE_REMOVAL_MARK),
    re.escape(_MULTIPLE_REMOVALS_MARK).replace("%d", r"(?:[2-9]|[1-9][0-9]+)"),
)))
_LINK_SITE = re.compile(
    r"(?P<prefix><[a-z][a-z0-9+.-]{1,31})\\*:"
    r"|(?:(?<=http)|(?<=https)|(?<=ftp))\\*:(?=//)"
    r"|(?<=www)\\*\."
    r"|(?<=[a-z0-9.!#$%&'*+/=?^_`{|}~-])\\*@(?=[a-z0-9])"
    r"|(?<=\])\\*[:(]",
    re.IGNORECASE | re.ASCII,
)

_SETTINGS_ERROR = "The research service connection is unavailable."
_CONTEXT_ERROR = "File Context is enabled on this model — GIDEON refuses to answer over unverified context."
_USER_ERROR = "The signed-in user could not be identified."
_FILE_ERROR = "An attached file could not be identified."
_KB_ERROR = "An attached knowledge base could not be identified."
_MESSAGE_ERROR = "The turn requires a user message."
_SIZE_ERROR = "The turn request is too large."
_CONNECTION_ERROR = "The connection to the research service was interrupted."
_REFUSAL_ERROR = "The research service refused the request."
_STREAM_ERROR = "The research service sent an unreadable turn event."
_INCOMPLETE_ERROR = "The research service ended the turn before sending a result."

_Emitter = Callable[[dict[str, Any]], Awaitable[None]]
_Error = dict[str, dict[str, str]]
_StreamItem = str | dict[str, Any]
_SourceKey = tuple[str, str]


class _Passage(NamedTuple):
    number: int
    case: str
    writing: str
    name: str
    citation: str
    risk_state: str | None
    risk_parenthetical: str | None
    badges: tuple[str, ...]
    bare_citation: str
    writing_label: str | None
    matter_section: str | None = None


class _CheckedCitation(NamedTuple):
    offset: int
    passage: int
    before: str
    text: str
    form: Literal["full", "short"] | None = None
    bare_text: str | None = None
    unpinciteable_line: str | None = None
    pages: str | None = None
    pincite: Literal["found", "unavailable", "none"] | None = None
    full_bare_text: str | None = None


class _CheckedQuotation(NamedTuple):
    start: int
    end: int
    whole: bool


class _CheckedSpan(NamedTuple):
    start: int
    end: int
    kind: str
    shown: str
    details: tuple[tuple[int, int], ...]
    citations: tuple[_CheckedCitation, ...]
    quotations: tuple[_CheckedQuotation, ...]


class _PipeError(Exception):
    """Carry a message that can be shown in the chat."""


def _error(message: str) -> _Error:
    return {"error": {"detail": message}}


def _has_sources(metadata: Mapping[str, object]) -> bool:
    sources = metadata.get("sources")
    return sources is not None and (not isinstance(sources, list) or bool(sources))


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


def _escape_links(text: str) -> str:
    # Doubling preserves the backslashes the model typed before a site.
    # A Markdown destination unescapes its scheme, so its parenthesis is a site.
    def escape(match: re.Match[str]) -> str:
        prefix = match["prefix"] or ""
        run = match[0][len(prefix):-1]
        site = match[0][-1]
        # An angle scheme can contain a www site of its own.
        if prefix:
            prefix = _escape_links(prefix)
        return prefix + run * 2 + "\\" + site

    return _LINK_SITE.sub(escape, text)


def _undo_link_escapes(text: str) -> str:
    def undo(match: re.Match[str], *, dots: bool) -> str:
        prefix = match["prefix"] or ""
        site = match[0][-1]
        run = match[0][len(prefix):-1]
        if (site == ".") != dots or len(run) % 2 == 0:
            return match[0]
        return prefix + run[:len(run) // 2] + site

    # Restore www periods within angle schemes before locating their colons.
    text = _LINK_SITE.sub(lambda match: undo(match, dots=True), text)
    return _LINK_SITE.sub(lambda match: undo(match, dots=False), text)


def _quote_end(lines: list[str], start: int) -> int:
    while start < len(lines) and (lines[start] == ">" or lines[start].startswith("> ")):
        start += 1
    return start


def _card_end(lines: list[str], start: int) -> int | None:
    for index in range(start, len(lines)):
        line = lines[index]
        if line == _CARD_CLOSE:
            return index
        if _CARD_SUBJECT.fullmatch(line):
            break
    return None


def _history_card(subject: str, lines: list[str]) -> str:
    pieces = [subject + "."]
    index = 0
    while index < len(lines):
        end = _quote_end(lines, index)
        if end > index:
            words = " ".join(word for line in lines[index:end] if (word := line[1:].strip()))
            pieces.append(f"“{words}”")
            index = end
        else:
            if prose := lines[index].strip():
                pieces.append(prose)
            index += 1
    return " ".join(pieces)


def _strip_history(text: str) -> str:
    """Restore the Pipe's assistant text for a follow-up turn."""

    original = text.splitlines(keepends=True)
    lines = [line.rstrip("\r\n") for line in original]
    table_header = _table_row(*_TABLE_HEADER)
    kept: list[str] = []
    in_quote = False
    index = 0
    while index < len(lines):
        line = lines[index]
        if opener := _CARD_SUBJECT.fullmatch(line):
            closer = _card_end(lines, index + 1)
            if closer is not None:
                ending = original[closer][len(_CARD_CLOSE):]
                # The card subject is stored verbatim. Only its body was escaped.
                body = [_undo_link_escapes(part) for part in lines[index + 1:closer]]
                kept.append(_history_card(opener[1], body) + ending)
                in_quote = False
                index = closer + 1
                continue

        end = index + 1
        if line in _ALERT_MARKERS and not in_quote:
            end = _quote_end(lines, end)
        elif line == table_header and end < len(lines) and lines[end] == _TABLE_DIVIDER:
            end += 1
            while end < len(lines) and _SOURCE_ROW.fullmatch(lines[end]):
                end += 1
        else:
            # Ordinary quotes can continue on a line without a marker.
            ending = original[index][len(line):]
            line = _undo_link_escapes(line)
            quoted = line.lstrip(" \t").startswith(">")
            in_quote = bool(line.strip()) and (in_quote or quoted)
            cleaned = line if quoted else _REMOVAL_MARK.sub("", line)
            if cleaned == line or cleaned.strip():
                kept.append(cleaned + ending)
                index = end
                continue

        # Keep the earlier paragraph break when a removed block sits between two paragraphs.
        if end < len(lines) and not lines[end].strip():
            end += 1
        elif kept and not kept[-1].strip():
            kept.pop()
        in_quote = False
        index = end

    return "".join(kept).replace(_UNDERLINE_OPEN, "").replace(_UNDERLINE_CLOSE, "")


def _history(messages: list[object]) -> list[dict[str, str]]:
    entries = []
    for message in reversed(messages):
        if not isinstance(message, Mapping) or message.get("role") not in ("user", "assistant"):
            continue
        content = _content(message.get("content"))
        if message["role"] == "assistant":
            content = _strip_history(content)
        if content.strip():
            entries.append({"role": message["role"], "text": content})
            if len(entries) == _HISTORY_LIMIT:
                break
    entries.reverse()
    return entries


def _regenerated_question(
    messages: list[object], index: int, message: str, metadata: Mapping[str, object],
) -> int | None:
    """Match the trailing request to the nearest earlier user turn, without message ids."""
    if index != len(messages) - 1 or not message:
        return None
    assistant_id = metadata.get("assistant_message_id")
    if isinstance(assistant_id, str) and assistant_id:
        return None
    user_message = metadata.get("user_message")
    if not isinstance(user_message, Mapping):
        return None
    content = user_message.get("content")
    question = _content(content)
    if question == message or (not question and not isinstance(content, str)):
        return None
    for earlier in range(index - 1, -1, -1):
        entry = messages[earlier]
        if isinstance(entry, Mapping) and entry.get("role") == "user":
            return earlier if _content(entry.get("content")) == question else None
    return None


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
    question_index = _regenerated_question(messages, index, message, metadata)
    form_request = None
    if question_index is not None:
        form_request = message
        index = question_index
        message = _content(messages[index].get("content"))
    if not message.strip():
        raise _PipeError(_MESSAGE_ERROR)

    history = _history(messages[:index])
    payload: dict[str, object] = {"message": message, "history": history}
    if form_request is not None:
        payload["form_request"] = form_request
    token = getattr(getattr(getattr(request, "state", None), "token", None), "credentials", None)
    if token is not None:
        payload["session_token"] = token
    if (message_id := metadata.get("message_id")) is not None:
        payload["message_id"] = message_id
    user_message = metadata.get("user_message")
    if isinstance(user_message, Mapping):
        parent_id = user_message.get("parentId")
        if isinstance(parent_id, str) and parent_id:
            payload["parent_message_id"] = parent_id
    files = metadata.get("files")
    if isinstance(files, list):
        kb_ids: dict[str, None] = {}
        file_ids: dict[str, None] = {}
        for attachment in files:
            if not isinstance(attachment, Mapping):
                continue
            kind = attachment.get("type")
            if kind not in ("collection", "file"):
                continue
            attachment_id = attachment.get("id")
            if not isinstance(attachment_id, str) or not attachment_id:
                raise _PipeError(_KB_ERROR if kind == "collection" else _FILE_ERROR)
            if kind == "collection":
                kb_ids[attachment_id] = None
            else:
                file_ids[attachment_id] = None
        if file_ids:
            payload["file_ids"] = list(file_ids)
        if kb_ids:
            payload["kb_ids"] = list(kb_ids)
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


def _read_citation(
    citation: object, start: int, end: int, passages: Mapping[int, _Passage] | None,
) -> _CheckedCitation:
    if not isinstance(citation, dict):
        raise _PipeError(_STREAM_ERROR)
    offset, passage = citation.get("offset"), citation.get("passage")
    if type(offset) is not int or not start <= offset <= end or type(passage) is not int or passage < 1:
        raise _PipeError(_STREAM_ERROR)
    before, text = _text_field(citation, "before"), _text_field(citation, "text")
    if passages is None:
        return _CheckedCitation(offset, passage, before, text)

    form = citation.get("form")
    if form not in ("full", "short") or passage not in passages:
        raise _PipeError(_STREAM_ERROR)
    bare_text = _text_field(citation, "bare_text")
    unpinciteable_line = citation.get("unpinciteable_line")
    if "unpinciteable_line" not in citation or (
        unpinciteable_line is not None and not isinstance(unpinciteable_line, str)
    ):
        raise _PipeError(_STREAM_ERROR)
    pincite = citation.get("pincite")
    pages = citation.get("pages")
    if pincite not in ("found", "unavailable", "none") or "pages" not in citation:
        raise _PipeError(_STREAM_ERROR)
    if pincite == "found":
        if not isinstance(pages, str) or not pages:
            raise _PipeError(_STREAM_ERROR)
    elif pages is not None:
        raise _PipeError(_STREAM_ERROR)
    full_bare_text = _text_field(citation, "full_bare_text")
    return _CheckedCitation(
        offset, passage, before, text, form, bare_text, unpinciteable_line, pages, pincite, full_bare_text,
    )


def _read_spans(
    payload: dict[str, Any], *, passages: Mapping[int, _Passage] | None = None,
) -> tuple[str, list[_CheckedSpan]]:
    """Read the clean text and its spans, with passage references checked for cards."""

    text = _text_field(payload, "text")
    sentences = payload.get("sentences", [])
    if not isinstance(sentences, list):
        raise _PipeError(_STREAM_ERROR)

    spans: list[_CheckedSpan] = []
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
        if passages is not None and spans and start < spans[-1].end:
            raise _PipeError(_STREAM_ERROR)
        checked_citations = tuple(_read_citation(citation, start, end, passages) for citation in citations)
        checked_quotations: list[_CheckedQuotation] = []
        for quotation in quotations:
            if not isinstance(quotation, dict) or type(whole := quotation.get("whole")) is not bool:
                raise _PipeError(_STREAM_ERROR)
            first, last = _span(quotation.get("start"), quotation.get("end"), start, end)
            if passages is not None and (
                (checked_quotations and first < checked_quotations[-1].end)
                or last - first < 2
                or (text[first], text[last - 1]) not in (('"', '"'), ("“", "”"))
                or (whole and not text[first + 1:last - 1].strip())
            ):
                raise _PipeError(_STREAM_ERROR)
            checked_quotations.append(_CheckedQuotation(first, last, whole))
        checked_details: list[tuple[int, int]] = []
        for detail in details:
            if not isinstance(detail, list) or len(detail) != 2:
                raise _PipeError(_STREAM_ERROR)
            checked_details.append(_span(detail[0], detail[1], start, end))
        spans.append(_CheckedSpan(
            start, end, kind, shown, tuple(checked_details), checked_citations, tuple(checked_quotations),
        ))
    return text, spans


def _offset_spans(spans: list[_CheckedSpan], offset: int) -> list[_CheckedSpan]:
    return [
        span._replace(
            start=span.start + offset,
            end=span.end + offset,
            details=tuple((first + offset, last + offset) for first, last in span.details),
            citations=tuple(citation._replace(offset=citation.offset + offset) for citation in span.citations),
            quotations=tuple(
                quotation._replace(start=quotation.start + offset, end=quotation.end + offset)
                for quotation in span.quotations
            ),
        )
        for span in spans
    ]


def _merged_details(details: tuple[tuple[int, int], ...]) -> Iterator[tuple[int, int]]:
    # The page underlines only an unnested pair.
    ordered = iter(sorted(details))
    first_range = next(ordered, None)
    if first_range is None:
        return
    first, last = first_range
    for start, end in ordered:
        if start <= last:
            last = max(last, end)
        else:
            yield first, last
            first, last = start, end
    yield first, last


def _insert_marks(text: str, spans: list[_CheckedSpan]) -> str:
    # At a shared offset, close the underline, insert citations in listed order,
    # add the label, then open the underline.
    insertions: list[tuple[int, int, int, str]] = []
    for span in spans:
        for citation in span.citations:
            insertions.append((citation.offset, 1, len(insertions), citation.before + citation.text))
        if span.shown == "sentence" and span.kind in ("analysis", "user_fact"):
            insertions.append((span.start, 2, len(insertions), _ANALYSIS_LABEL + " "))
        if span.shown == "sentence" and span.kind == "user_fact":
            for first, last in _merged_details(span.details):
                insertions.append((first, 3, len(insertions), _UNDERLINE_OPEN))
                insertions.append((last, 0, len(insertions), _UNDERLINE_CLOSE))

    if not insertions:
        return _escape_links(text)
    parts: list[str] = []
    cursor = 0
    for offset, _, _, mark in sorted(insertions, key=lambda insertion: insertion[:3]):
        parts.extend((text[cursor:offset], mark))
        cursor = offset
    parts.append(text[cursor:])
    return _escape_links("".join(parts))


def _marked_text(payload: dict[str, Any]) -> str:
    """Insert citations and marks at the service's code point offsets."""

    return _insert_marks(*_read_spans(payload))


def _compose_reply(payload: dict[str, Any]) -> str:
    text, spans = _read_spans(payload)
    inline = _insert_marks(text, spans)
    shown = bool(text.strip()) or any(span.citations for span in spans)
    reply = [inline]
    for kind, paragraph in _closing_parts(payload):
        if kind == "refusal":
            reply.append("\n\n" + paragraph if shown else paragraph)
        elif kind == "attachments":
            reply.extend(("\n\n", _alert(_WARNING, paragraph)))
        elif kind in ("thin_support", "reach", "statutes", "footer"):
            reply.extend(("\n\n", paragraph))
    return "".join(reply)


def _closing_parts(payload: dict[str, Any]) -> Iterator[tuple[str, str]]:
    parts = payload.get("parts", [])
    if not isinstance(parts, list):
        raise _PipeError(_STREAM_ERROR)
    for part in parts:
        if not isinstance(part, dict):
            raise _PipeError(_STREAM_ERROR)
        kind, paragraph = _text_field(part, "kind"), _text_field(part, "text")
        if kind == "removals":
            reasons = part.get("reasons")
            if not isinstance(reasons, list) or any(
                not isinstance(entry, dict) or not isinstance(entry.get("reason"), str)
                or type(entry.get("count")) is not int or entry["count"] < 1
                for entry in reasons
            ):
                raise _PipeError(_STREAM_ERROR)
        yield kind, paragraph


def _source_key(passage: _Passage) -> _SourceKey:
    return passage.case, passage.writing


def _pill(number: int) -> str:
    return f"[{number}]"


def _first_passages(passages: Mapping[int, _Passage]) -> dict[_SourceKey, _Passage]:
    first: dict[_SourceKey, _Passage] = {}
    for passage in passages.values():
        first.setdefault(_source_key(passage), passage)
    return first


def _card_names(passages: Mapping[int, _Passage]) -> dict[_SourceKey, str]:
    first = _first_passages(passages)
    names: dict[_SourceKey, str] = {}
    for key, passage in first.items():
        if passage.name == passage.citation:
            names[key] = passage.bare_citation or passage.name
        else:
            names[key] = passage.name.removesuffix(_pill(passage.number)).rstrip()
    counts = Counter(names.values())
    return {key: first[key].name if counts[name] > 1 else name for key, name in names.items()}


def _shown_names(
    spans: list[_CheckedSpan], passages: Mapping[int, _Passage], names: Mapping[_SourceKey, str],
) -> dict[_SourceKey, str]:
    # A stored header counts only the sources the answer shows, so its pill is one a card or table row carries;
    # a source left uncited keeps its streamed name for the alert text that never shows.
    cited = sorted({citation.passage for span in spans if span.shown == "sentence" for citation in span.citations})
    return {**names, **_card_names({number: passages[number] for number in cited})}


def _source_card(subject: str, body: str) -> str:
    subject = _LINE_BREAK.sub(" ", subject).replace('"', "'")
    subject = re.sub(r"\{(?=\{)", "{ ", subject)
    return "\n".join((_CARD_OPEN % subject, body, _CARD_CLOSE))


def _labelled_name(name: str, label: str | None) -> str:
    if label is None or label in name:
        return name
    pill = re.search(r" \[[1-9][0-9]*\]$", name)
    if pill is not None:
        return f"{name[:pill.start()]} {label}{pill.group()}"
    return f"{name} {label}"


def _quote_lines(text: str) -> str:
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


def _alert(kind: str, *paragraphs: str) -> str:
    text = "\n\n".join(paragraph for paragraph in paragraphs if paragraph)
    if not text:
        return ""
    return (_ALERT_OPEN % kind) + "\n" + _quote_lines(text)


def _table_row(*cells: str) -> str:
    escaped = (_LINE_BREAK.sub(" ", cell).replace("|", r"\|") for cell in cells)
    return "| " + " | ".join(escaped) + " |"


def _card_sources(span: _CheckedSpan, passages: Mapping[int, _Passage]) -> tuple[_SourceKey, ...]:
    if span.kind != "source_claim" or span.shown != "sentence":
        return ()
    return tuple(dict.fromkeys(_source_key(passages[citation.passage]) for citation in span.citations))


def _card_prose(text: str) -> str:
    return text.strip() if any(char.isalpha() or char.isdigit() for char in text) else ""


def _card_sentence(text: str, span: _CheckedSpan) -> tuple[str, bool]:
    numbers = dict.fromkeys(citation.passage for citation in span.citations)
    pills = " ".join(_pill(number) for number in numbers)
    whole = [quotation for quotation in span.quotations if quotation.whole]
    if not whole:
        return text[span.start:span.end] + pills, False

    paragraphs: list[str] = []
    cursor = span.start
    pills_in_lead_in = False
    for quotation in whole:
        prose = _card_prose(text[cursor:quotation.start])
        if prose:
            if not paragraphs:
                prose += pills
                pills_in_lead_in = True
            paragraphs.append(prose)
        paragraphs.append(_quote_lines(text[quotation.start + 1:quotation.end - 1]))
        cursor = quotation.end
    tail = _card_prose(text[cursor:span.end])
    if tail or not pills_in_lead_in:
        paragraphs.append(tail if pills_in_lead_in else tail + pills)
    return "\n\n".join(paragraphs), True


def _outside_card(text: str, span: _CheckedSpan) -> str:
    if span.kind != "user_fact" or span.shown != "sentence":
        return text[span.start:span.end]

    pieces: list[str] = []
    cursor = span.start
    for first, last in _merged_details(span.details):
        pieces.extend((text[cursor:first], _UNDERLINE_OPEN, text[first:last], _UNDERLINE_CLOSE))
        cursor = last
    pieces.append(text[cursor:span.end])
    return "".join(pieces)


def _same_paragraph(gap: str) -> bool:
    return (not gap or gap.isspace()) and not _PARAGRAPH_BREAK.search(_LINE_BREAK.sub("\n", gap))


def _cards_body(
    text: str, spans: list[_CheckedSpan], passages: Mapping[int, _Passage], names: Mapping[_SourceKey, str],
) -> str:
    blocks: list[str] = []
    prose: list[str] = []
    first = _first_passages(passages)
    risks = {
        key: (passage.risk_state, _TREATMENT_SIGNAL % (names[key], passage.risk_parenthetical))
        for key, passage in first.items()
        if passage.risk_parenthetical is not None
    }
    leading = ""
    cursor = index = 0
    while index < len(spans):
        span = spans[index]
        prose.append(text[cursor:span.start])
        index += 1
        cursor = span.end
        if span.shown == "removed":
            count = 1
            while index < len(spans):
                following = spans[index]
                if following.shown != "removed" or not _same_paragraph(text[cursor:following.start]):
                    break
                count += 1
                index += 1
                cursor = following.end
            prose.append(_SINGLE_REMOVAL_MARK if count == 1 else _MULTIPLE_REMOVALS_MARK % count)
            continue

        sources = _card_sources(span, passages)
        if not sources:
            prose.append(_outside_card(text, span))
            continue

        # Fences need their own lines, including where two runs share a paragraph.
        outside = _escape_links("".join(prose))
        if blocks:
            outside = outside.lstrip()
        if outside.strip():
            blocks.append(outside.rstrip())
        elif not blocks:
            leading = outside.strip(" \t")
        prose.clear()

        rendered, whole = _card_sentence(text, span)
        run = [rendered]
        run_sources = set(sources)
        while index < len(spans):
            following = spans[index]
            gap = text[cursor:following.start]
            if not _same_paragraph(gap) or set(_card_sources(following, passages)) != run_sources:
                break
            rendered, following_whole = _card_sentence(text, following)
            run.extend(("\n\n" if whole or following_whole else gap, rendered))
            whole = following_whole
            cursor = following.end
            index += 1
        subject = _CARD_NAME_SEPARATOR.join(_labelled_name(names[key], first[key].writing_label) for key in sources)
        blocks.append(_source_card(subject, _escape_links("".join(run))))
        new_risks = {key: risks.pop(key) for key in sources if key in risks}
        for state, alert in (("negative", _CAUTION), ("caution", _WARNING)):
            paragraphs = [paragraph for risk, paragraph in new_risks.values() if risk == state]
            if paragraphs:
                blocks.append(_alert(alert, *paragraphs))

    prose.append(text[cursor:])
    tail = _escape_links("".join(prose))
    if not blocks:
        return tail
    if tail.strip():
        blocks.append(tail.lstrip())
        tail = ""
    return leading + "\n\n".join(blocks) + tail.lstrip(" \t")


def _draw_cards_body(
    text: str, spans: list[_CheckedSpan], passages: Mapping[int, _Passage], names: Mapping[_SourceKey, str],
) -> str:
    # The answer so far and the finished answer share this layout, so the last drawing equals the finished body.
    return _cards_body(text, spans, passages, names).strip("\r\n")


def _source_notes(
    badges: tuple[str, ...], matter_section: str | None, *, no_pincite: bool, risk_parenthetical: str | None = None,
) -> str:
    if matter_section is not None:
        part = _MATTER_PARTS.get(matter_section)
        return f"{_MATTER_DOCUMENT}, {part}" if part else _MATTER_DOCUMENT
    if "unpublished" in badges:
        notes = _UNPUBLISHED
    elif "unknown" in badges:
        notes = _UNKNOWN_PUBLICATION
    else:
        notes = _PUBLISHED
    if "persuasive" in badges:
        notes += _PERSUASIVE_NOTE
    if no_pincite:
        notes += _NO_PINCITE_NOTE
    if risk_parenthetical is not None:
        notes = _SOURCE_TREATMENT_NOTE % (notes, risk_parenthetical)
    return notes


def _sources_table(
    spans: list[_CheckedSpan], passages: Mapping[int, _Passage], names: Mapping[_SourceKey, str],
) -> str:
    cited: dict[int, _CheckedCitation] = {}
    unavailable: set[int] = set()
    for span in spans:
        if span.shown != "sentence":
            continue
        for entry in span.citations:
            earlier = cited.get(entry.passage)
            if earlier is None or (earlier.pincite != "found" and entry.pincite == "found"):
                cited[entry.passage] = entry
            if entry.pincite == "unavailable":
                unavailable.add(entry.passage)
    if not cited:
        return ""

    rows = [_table_row(*_TABLE_HEADER), _TABLE_DIVIDER]
    for number, entry in cited.items():
        passage = passages[number]
        citation = entry.full_bare_text or passage.bare_citation or names[_source_key(passage)]
        no_pincite = entry.pincite != "found" and number in unavailable
        notes = _source_notes(passage.badges, passage.matter_section, no_pincite=no_pincite)
        rows.append(_table_row(_pill(number), _escape_links(citation), notes))
    return "\n".join(rows)


def _cards_answer(
    payload: dict[str, Any], passages: Mapping[int, _Passage], names: Mapping[_SourceKey, str],
    *, saw_generate: bool,
) -> str:
    text, spans = _read_spans(payload, passages=passages)
    parts = dict(_closing_parts(payload))
    end = _text_field(payload, "end")
    if end in ("abstained", "unverified") or (end == "complete" and not saw_generate):
        return _alert(_NOTE, text.strip(), parts.get("attachments", ""), parts.get("reach", ""))

    names = _shown_names(spans, passages, names)
    body = _draw_cards_body(text, spans, passages, names)
    closing = (
        _alert(_CAUTION, parts["refusal"]) if "refusal" in parts else _alert(_WARNING, parts.get("cut_short", ""))
    )
    blocks = (
        _alert(_WARNING, parts.get("thin_support", "")),
        _alert(_WARNING, parts.get("attachments", "")),
        body,
        closing,
        _alert(_WARNING, parts.get("statutes", "")),
        _sources_table(spans, passages, names),
        _alert(_NOTE, parts.get("removals", ""), parts.get("reach", "")),
        _alert(_IMPORTANT, parts.get("footer", "")),
    )
    return "\n\n".join(block.strip("\r\n") for block in blocks if block.strip())


def _read_passage(payload: dict[str, Any], *, keep: bool) -> tuple[dict[str, Any], _Passage | None]:
    metadata = payload.get("payload")
    risk_state, risk_parenthetical = payload.get("risk_state"), payload.get("risk_parenthetical")
    badges = payload.get("badges")
    if (
        not isinstance(metadata, dict)
        or risk_state not in ("negative", "caution", None)
        or (risk_parenthetical is not None and not isinstance(risk_parenthetical, str))
        or (risk_state is None) != (risk_parenthetical is None)
        or not isinstance(badges, list) or any(not isinstance(badge, str) for badge in badges)
    ):
        raise _PipeError(_STREAM_ERROR)
    name = _text_field(payload, "name")
    citation = _text_field(payload, "citation")
    bare_citation = _text_field(payload, "bare_citation")
    citation_paragraph = bare_citation or citation
    if not citation_paragraph:
        raise _PipeError(_STREAM_ERROR)
    document = _text_field(payload, "document")
    chunk_id = _text_field(payload, "chunk_id")
    badge_keys = tuple(badge for badge in badges if badge in ("persuasive", "unpublished", "unknown"))
    matter_section = None
    if metadata.get("authority_tier") == "matter":
        matter_section = _text_field(metadata, "section_type")
        if matter_section not in _UPLOAD_SECTION_TYPES:
            raise _PipeError(_STREAM_ERROR)
    notes = _source_notes(badge_keys, matter_section, no_pincite=False, risk_parenthetical=risk_parenthetical)
    # Each paragraph stays one line, as a table cell does, so a triple-click copies it whole.
    documents = [
        "\n\n".join((_CITATION_LABEL, _LINE_BREAK.sub(" ", citation_paragraph), f"*{_LINE_BREAK.sub(' ', notes)}*")),
        f"{_PASSAGE_LABEL}\n\n{document}",
    ]
    entries = [{"source": chunk_id}, {**metadata, "source": chunk_id}]
    panel = payload.get("treatment_panel")
    if panel is not None:
        if not isinstance(panel, dict):
            raise _PipeError(_STREAM_ERROR)
        heading = _text_field(panel, "heading")
        paragraphs = panel.get("paragraphs")
        if not heading or not isinstance(paragraphs, list) or not paragraphs or any(
            not isinstance(paragraph, str) or not paragraph for paragraph in paragraphs
        ):
            raise _PipeError(_STREAM_ERROR)
        documents.append("\n\n".join((f"**{heading}**", *paragraphs)))
        entries.append({"source": chunk_id})
    # The pop-up renders each block as Markdown, so an address the layout completes is escaped too.
    documents = [_escape_links(block) for block in documents]
    source = {
        "source": {"name": name.translate(_SOURCE_NAME_NO_BREAK)},
        "document": documents,
        "metadata": entries,
    }
    if not keep:
        return source, None

    number = payload.get("number")
    case, writing = _text_field(metadata, "case"), _text_field(metadata, "writing")
    writing_label = payload.get("writing_label")
    if (
        type(number) is not int or number < 1 or not case or not writing
        or "risk_state" not in payload or "risk_parenthetical" not in payload
        or "writing_label" not in payload
        or (writing_label is not None and (not isinstance(writing_label, str) or not writing_label))
    ):
        raise _PipeError(_STREAM_ERROR)
    return source, _Passage(
        number, case, writing, name, citation, risk_state, risk_parenthetical, badge_keys, bare_citation,
        writing_label, matter_section,
    )


def _status(line: str, *, done: bool) -> dict[str, Any]:
    return {"type": "status", "data": {"description": line, "done": done}}


async def _turn(
    url: str, content: bytes, headers: dict[str, str], emit: _Emitter | None, *, streamed: bool,
    look: Literal["cards", "inline"],
) -> str | _Error:
    import httpx

    retrieve_line = None
    passages: dict[int, _Passage] | None = {} if look == "cards" else None
    names: dict[_SourceKey, str] | None = None
    answer_text = ""
    answer_spans: list[_CheckedSpan] = []
    saw_generate = False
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
                if passages is not None and names is None and kind in ("text", "answer"):
                    names = _card_names(passages)
                match kind:
                    case "passage":
                        if names is not None:
                            raise _PipeError(_STREAM_ERROR)
                        source, passage = _read_passage(data, keep=passages is not None)
                        if passages is not None and passage is not None:
                            passages[passage.number] = passage
                        if emit is not None:
                            await emit({"type": "source", "data": source})
                    case "phase":
                        line = _text_field(data, "line")
                        stage = _text_field(data, "stage")
                        if stage == "retrieve":
                            retrieve_line = line
                        elif stage == "generate":
                            saw_generate = True
                        if emit is not None:
                            await emit(_status(line, done=False))
                    case "text":
                        clean, spans = _read_spans(data, passages=passages)
                        answer_spans.extend(_offset_spans(spans, len(answer_text)))
                        answer_text += clean
                        if streamed and emit is not None:
                            if passages is not None and names is not None:
                                shown_names = _shown_names(answer_spans, passages, names)
                                drawing = _draw_cards_body(answer_text, answer_spans, passages, shown_names)
                            else:
                                drawing = _insert_marks(answer_text, answer_spans)
                            await emit({"type": "replace", "data": {"content": drawing}})
                    case "answer":
                        if passages is not None and names is not None:
                            result = _cards_answer(data, passages, names, saw_generate=saw_generate)
                        else:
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

    class Valves(BaseModel):
        look: Literal["cards", "inline"] = Field(
            default="cards", description="Choose source cards or inline citations for Legal answers.",
        )

    def __init__(self) -> None:
        self.valves = self.Valves()

    async def pipe(
        self, body: Mapping[str, object], __request__: object = None,
        __metadata__: Mapping[str, object] | None = None, __user__: Mapping[str, object] | None = None,
        __event_emitter__: _Emitter | None = None, __task__: str | None = None,
    ) -> str | _Error | AsyncGenerator[_StreamItem, None]:
        if __task__:
            return ""
        metadata = __metadata__ or {}
        if _has_sources(metadata):
            return _error(_CONTEXT_ERROR)
        look = self.valves.look
        try:
            url, key = _settings()
            content, headers = _request(body, __request__, metadata, __user__, key)
        except _PipeError as error:
            return _error(str(error))

        if not body.get("stream"):
            return await _turn(url, content, headers, __event_emitter__, streamed=False, look=look)

        async def stream() -> AsyncGenerator[_StreamItem, None]:
            result = await _turn(url, content, headers, __event_emitter__, streamed=True, look=look)
            # A bare string with this prefix is interpreted as a framed event.
            if isinstance(result, str) and result.startswith("data:"):
                yield {"choices": [{"delta": {"content": result}}]}
            else:
                yield result

        return stream()
