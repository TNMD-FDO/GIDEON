"""Copy the clicked Open WebUI Legal answer to the clipboard."""

# Keep imports at module level and in the standard library. Use Python 3.11
# syntax. Omit the dependency-install front matter and the import prefixes
# rewritten by the frontend loader.
import asyncio
import html
import json
import re
from contextlib import suppress
from typing import NamedTuple

# exempt: an operational transport bound on the wait for the page answer, as the Pipe bounds its own.
_ANSWER_SECONDS = 10.0

_COPIED = "Answer copied."
_REFUSED = "The browser could not copy the answer, so click Copy as text again."
_UNCONFIRMED = "The copy could not be confirmed, so check the paste before trying again."
_NOTHING_TO_COPY = "There is no answer text to copy."

# The Pipe's stored answer marks.
_UNDERLINE_OPEN = "<u>"
_UNDERLINE_CLOSE = "</u>"
_WRITING_LABEL_MARK = "*"

_CARD_OPEN = ':::source{subject="%s"}'
_CARD_CLOSE = ":::"
_TABLE_HEADER = ("Source", "Citation", "Notes")
_TABLE_DIVIDER = "| --- | --- | --- |"
_ALERT_OPEN = "> [!%s]"
_WARNING = "WARNING"
_CAUTION = "CAUTION"
_NOTE = "NOTE"
_IMPORTANT = "IMPORTANT"

_CARD_SUBJECT = re.compile(re.escape(_CARD_OPEN) % r'([^"\r\n]*)')
_ALERT_MARKERS = frozenset(_ALERT_OPEN % kind for kind in (_CAUTION, _WARNING, _NOTE, _IMPORTANT))
_SOURCE_ROW = re.compile(r"\| \[[1-9][0-9]*\] \| (?:\\\||[^|])* \| [^|]* \|")
_PILL_PATTERN = r"\[[1-9][0-9]*\]"
_LABEL_PATTERN = (
    rf"{re.escape(_WRITING_LABEL_MARK)}(?:\\.|[^{re.escape(_WRITING_LABEL_MARK)}\\\r\n])+"
    rf"{re.escape(_WRITING_LABEL_MARK)}"
)
_LABEL_BEFORE_PILLS = re.compile(rf"({_LABEL_PATTERN})(?= {_PILL_PATTERN})")
_PILL_GROUP = rf"(?:{_LABEL_PATTERN} )?(?:{_PILL_PATTERN})+"
_PILLS = re.compile(rf"{_PILL_GROUP}(?: {_PILL_GROUP})*")
_UNDERLINE_TAGS = re.compile(f"({re.escape(_UNDERLINE_OPEN)}|{re.escape(_UNDERLINE_CLOSE)})")
_LINK_SITE = re.compile(
    r"(?P<prefix><[a-z][a-z0-9+.-]{1,31})\\*:"
    r"|(?:(?<=http)|(?<=https)|(?<=ftp))\\*:(?=//)"
    r"|(?<=www)\\*\."
    r"|(?<=[a-z0-9.!#$%&'*+/=?^_`{|}~-])\\*@(?=[a-z0-9])"
    r"|(?<=\])\\*[:(]",
    re.IGNORECASE | re.ASCII,
)
_ALERT_LABELS = {_CAUTION: "Caution", _WARNING: "Warning", _NOTE: "Note", _IMPORTANT: "Important"}

_EXECUTE = """try {
    if (!navigator.clipboard || typeof ClipboardItem !== "function") {
        return "unavailable";
    }
    const item = new ClipboardItem({
        "text/html": new Blob([%s], {type: "text/html"}),
        "text/plain": new Blob([%s], {type: "text/plain"}),
    });
    await navigator.clipboard.write([item]);
    return "ok";
} catch (error) {
    const name = error?.name;
    return typeof name === "string" && /^[A-Za-z][A-Za-z0-9]*$/.test(name) ? name : "Error";
}"""


class _Quote(NamedTuple):
    words: str
    pills: str = ""


class _Card(NamedTuple):
    subject: str
    parts: tuple[str | _Quote, ...]


class _Alert(NamedTuple):
    kind: str
    paragraphs: tuple[str, ...]


class _Table(NamedTuple):
    rows: tuple[tuple[str, str, str], ...]


class _Text(NamedTuple):
    lines: tuple[str, ...]


_Block = _Card | _Alert | _Table | _Text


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


def _read_card(subject: str, lines: list[str]) -> _Card:
    parts: list[str | _Quote] = []
    index = 0
    while index < len(lines):
        end = _quote_end(lines, index)
        if end > index:
            words = " ".join(word for line in lines[index:end] if (word := line[1:].strip()))
            parts.append(_Quote(words))
            index = end
        else:
            prose = lines[index].strip()
            if parts and isinstance(quote := parts[-1], _Quote) and not quote.pills and _PILLS.fullmatch(prose):
                # A whole-sentence quotation carries its pills on the line after its block.
                parts[-1] = quote._replace(pills=prose)
            elif prose:
                parts.append(prose)
            index += 1
    return _Card(subject, tuple(parts))


def _read_alert(marker: str, lines: list[str]) -> _Alert:
    kind = marker.removeprefix("> [!").removesuffix("]")
    paragraphs: list[str] = []
    pending: list[str] = []
    for line in lines:
        if words := line[1:].strip():
            pending.append(words)
        elif pending:
            paragraphs.append(" ".join(pending))
            pending.clear()
    if pending:
        paragraphs.append(" ".join(pending))
    return _Alert(kind, tuple(paragraphs))


def _source_cells(line: str) -> tuple[str, str, str]:
    pill, citation, notes = (cell.replace(r"\|", "|").strip() for cell in line[2:-2].split(" | ", 2))
    return pill, citation, notes


def _read_blocks(text: str) -> list[_Block]:
    lines = [line.rstrip("\r\n") for line in text.splitlines(keepends=True)]
    table_header = "| " + " | ".join(_TABLE_HEADER) + " |"
    blocks: list[_Block] = []
    pending: list[str] = []
    in_quote = False
    index = 0
    while index < len(lines):
        line = lines[index]
        end = index + 1
        block: _Block | None = None
        if opener := _CARD_SUBJECT.fullmatch(line):
            closer = _card_end(lines, end)
            if closer is None:
                block = _Text((_undo_link_escapes(opener[1]),))
            else:
                # The card subject is stored verbatim. Only its body was escaped.
                body = [_undo_link_escapes(part) for part in lines[end:closer]]
                block = _read_card(opener[1], body)
                end = closer + 1
        elif line in _ALERT_MARKERS and not in_quote:
            end = _quote_end(lines, end)
            block = _read_alert(line, [_undo_link_escapes(part) for part in lines[index + 1:end]])
        elif line == table_header and end < len(lines) and lines[end] == _TABLE_DIVIDER:
            end += 1
            first_row = end
            while end < len(lines) and _SOURCE_ROW.fullmatch(lines[end]):
                end += 1
            block = _Table(tuple(_source_cells(_undo_link_escapes(row)) for row in lines[first_row:end]))
        elif line.strip():
            pending.append(_undo_link_escapes(line))
            in_quote = in_quote or line.lstrip(" \t").startswith(">")

        if block is not None or not line.strip():
            if pending:
                blocks.append(_Text(tuple(pending)))
                pending.clear()
            if block is not None:
                blocks.append(block)
            in_quote = False
        index = end

    if pending:
        blocks.append(_Text(tuple(pending)))
    return blocks


def _quoted(quote: _Quote) -> str:
    words = f"“{quote.words}”"
    return f"{words} {quote.pills}" if quote.pills else words


def _card_paragraphs(card: _Card) -> tuple[str, list[str | _Quote]]:
    paragraphs: list[str | _Quote] = []
    prose: list[str] = []
    for part in card.parts:
        if isinstance(part, str):
            prose.append(part)
        else:
            if prose:
                paragraphs.append(" ".join(prose))
                prose.clear()
            paragraphs.append(part)
    if prose:
        paragraphs.append(" ".join(prose))
    if paragraphs and isinstance(leading := paragraphs[0], str):
        return leading, paragraphs[1:]
    return "", paragraphs


def _html_inline(text: str) -> str:
    """Escape text and retain only balanced, nonnested underlines in this paragraph."""

    escaped: list[str] = []
    depth = 0
    opening: int | None = None
    for part in _UNDERLINE_TAGS.split(text):
        if part == _UNDERLINE_OPEN:
            if depth == 0:
                opening = len(escaped)
                escaped.append("")
            else:
                opening = None
            depth += 1
        elif part == _UNDERLINE_CLOSE:
            if depth:
                depth -= 1
                if depth == 0 and opening is not None:
                    escaped[opening] = _UNDERLINE_OPEN
                    escaped.append(_UNDERLINE_CLOSE)
        else:
            escaped.append(html.escape(part, quote=True))
    return "".join(escaped)


def _label_words(marked: str) -> str:
    return re.sub(rf"\\([\\{re.escape(_WRITING_LABEL_MARK)}])", r"\1", marked[1:-1])


def _html_lean_prose(text: str) -> str:
    return "".join(
        f"<i>{html.escape(_label_words(part), quote=True)}</i>" if index % 2 else _html_inline(part)
        for index, part in enumerate(_LABEL_BEFORE_PILLS.split(text))
    )


def _html_card(card: _Card) -> str:
    leading, following = _card_paragraphs(card)
    lean = not card.subject.strip()
    inline = _html_lean_prose if lean else _html_inline
    paragraphs = []
    if not lean:
        heading = f"<b>{_html_inline(card.subject)}.</b>"
        if leading:
            heading += f" {_html_inline(leading)}"
        paragraphs.append(f"<p>{heading}</p>")
    elif leading:
        paragraphs.append(f"<p>{inline(leading)}</p>")
    for part in following:
        if isinstance(part, _Quote):
            # A claim written as a blockquote can carry its labels inside the quoted words.
            quoted = inline(f"“{part.words}”")
            if part.pills:
                quoted += f" {inline(part.pills)}"
            paragraphs.append(f"<blockquote><p>{quoted}</p></blockquote>")
        else:
            paragraphs.append(f"<p>{inline(part)}</p>")
    return "".join(paragraphs)


def _html_alert(alert: _Alert) -> str:
    heading = f"<b>{_ALERT_LABELS[alert.kind]}:</b>"
    if alert.paragraphs:
        heading += f" {_html_inline(alert.paragraphs[0])}"
    following = "".join(f"<p>{_html_inline(part)}</p>" for part in alert.paragraphs[1:])
    return f"<p>{heading}</p>{following}"


def _html_table(table: _Table) -> str:
    header = "".join(f"<th>{html.escape(cell, quote=True)}</th>" for cell in _TABLE_HEADER)
    rows = []
    for row in table.rows:
        cells = "".join(f"<td>{_html_inline(cell)}</td>" for cell in row)
        rows.append(f"<tr>{cells}</tr>")
    body = "".join(rows)
    return f"<table><thead><tr>{header}</tr></thead><tbody>{body}</tbody></table>"


def _html_block(block: _Block) -> str:
    if isinstance(block, _Card):
        return _html_card(block)
    if isinstance(block, _Alert):
        return _html_alert(block)
    if isinstance(block, _Table):
        return _html_table(block)
    text = _html_inline("\n".join(block.lines)).replace("\n", "<br>")
    return f"<p>{text}</p>"


def _write_html(blocks: list[_Block]) -> str:
    body = "".join(_html_block(block) for block in blocks)
    return f'<div style="font-family: Calibri, sans-serif">{body}</div>'


def _without_underlines(text: str) -> str:
    return text.replace(_UNDERLINE_OPEN, "").replace(_UNDERLINE_CLOSE, "")


def _plain_card(card: _Card) -> str:
    leading, following = _card_paragraphs(card)
    lean = not card.subject.strip()

    def prose(text: str) -> str:
        return _LABEL_BEFORE_PILLS.sub(lambda match: _label_words(match[1]), text) if lean else text

    lines = []
    if not lean:
        heading = f"{card.subject}."
        if leading:
            heading += f" {leading}"
        lines.append(heading)
    elif leading:
        lines.append(prose(leading))
    for part in following:
        if isinstance(part, _Quote):
            lines.append(f"    {_quoted(part._replace(words=prose(part.words), pills=prose(part.pills)))}")
        else:
            lines.append(prose(part))
    return "\n".join(lines)


def _plain_table(table: _Table) -> str:
    lines = ["Sources"]
    for row in table.rows:
        pill, *details = (_without_underlines(cell).strip() for cell in row)
        sentences = (part if part.endswith((".", "?", "!")) else part + "." for part in details if part)
        lines.append(" ".join((pill, *sentences)))
    return "\n".join(lines)


def _plain_block(block: _Block) -> str:
    if isinstance(block, _Card):
        return _plain_card(block)
    if isinstance(block, _Alert):
        return "\n".join((f"{_ALERT_LABELS[block.kind]}:", *(f"    {part}" for part in block.paragraphs)))
    if isinstance(block, _Table):
        return _plain_table(block)
    return "\n".join(block.lines)


def _write_plain(blocks: list[_Block]) -> str:
    return _without_underlines("\n\n".join(_plain_block(block) for block in blocks))


class Action:
    async def action(self, body, __event_call__, __event_emitter__):
        if not isinstance(body, dict):
            body = {}
        messages = body.get("messages")
        message = messages[-1] if isinstance(messages, list) and messages else None
        message_id = body.get("id")
        text = None
        if (
            isinstance(message_id, str) and message_id
            and isinstance(message, dict) and message.get("id") == message_id
        ):
            text = message.get("content")

        kind, toast = "error", _NOTHING_TO_COPY
        if isinstance(text, str) and text.strip():
            blocks = _read_blocks(text)
            answer_html, answer_plain = _write_html(blocks), _write_plain(blocks)
            code = _EXECUTE % (json.dumps(answer_html, ensure_ascii=True), json.dumps(answer_plain, ensure_ascii=True))
            try:
                result = await asyncio.wait_for(
                    __event_call__({"type": "execute", "data": {"code": code}}),
                    timeout=_ANSWER_SECONDS,
                )
            except Exception:  # noqa: BLE001 - a failed event call leaves the copy unconfirmed.
                result = None

            if result == "ok":
                kind, toast = "success", _COPIED
            elif isinstance(result, str) and (
                result == "unavailable" or (result.isidentifier() and result.endswith("Error"))
            ):
                kind, toast = "error", _REFUSED
            else:
                kind, toast = "warning", _UNCONFIRMED

        # The page may have disconnected before the notification could be delivered.
        with suppress(Exception):
            await __event_emitter__({"type": "notification", "data": {"type": kind, "content": toast}})
        return None
