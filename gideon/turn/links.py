"""Read web link forms in Legal answers and typed addresses in user messages."""

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from heapq import merge
from html import unescape
from html.entities import html5
from string import punctuation
from typing import Final, Literal
from unicodedata import category, normalize

# exempt: a version.
LINK_RULE: Final = 1
LinkReason = Literal["address", "construct"]

# A ``www.`` form starts after anything but a letter or digit, emphasis marks included, as an
# extended autolink does; an end keeps no closing punctuation or emphasis mark.
_ADDRESS = re.compile(r'(?:(?ai:https?://|ftp://)|(?<![^\W_])(?ai:www\.))([^\s\0<>"`|]+)')
_CLOSING_PUNCTUATION = ".,!?;:…)]}'’”*_~"
# The mark alone suffices. Only an angle autolink can also carry its whole target in this span.
_CONSTRUCT = re.compile(
    r"\]\(|\]:"
    r"|<[A-Za-z][A-Za-z0-9+.-]*:(?:[^\s\0<>]*>)?"
    r"|<[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+>"
    r"|(?<![\w:-])(?ai:href|src)[ \t\f]*="
    r"|(?ai:<a)(?=$|[\s/>])"
)
# The construct reader's attribute name, read where it ends before its equals sign.
_ATTRIBUTE_NAME = re.compile(r"(?<![\w:-])(?ai:href|src)\Z")
_HTML_REFERENCE = re.compile(
    r"&(?:#(?:(?P<hex>[xX][0-9A-Fa-f]+)|(?P<decimal>[0-9]+));?"
    rf"|(?P<name>[A-Za-z][A-Za-z0-9]{{0,{max(map(len, html5)) - 1}}};?))"
)

type _Span = tuple[int, int]


@dataclass(frozen=True, slots=True)
class LinkFinding:
    """One link form's half-open span in the typed text and its address, if any."""

    span: _Span
    reason: LinkReason
    address: str | None = field(repr=False)


def _trim(tail: str) -> str:
    """Trim closing punctuation from an address's end, keeping a parenthesis the address balances."""

    opened, closed = tail.count("("), tail.count(")")
    end = len(tail)
    while end and tail[end - 1] in _CLOSING_PUNCTUATION:
        if tail[end - 1] == ")":
            if closed <= opened:
                break
            closed -= 1
        end -= 1
    return tail[:end]


def _destination(tail: str, closer: str) -> str:
    """Cut an explicit destination at its closing delimiter, a link's parenthesis only when unbalanced."""

    depth = 0
    for index, character in enumerate(tail):
        if character == closer and (closer != ")" or depth == 0):
            return tail[:index]
        if closer == ")":
            depth += {"(": 1, ")": -1}.get(character, 0)
    return tail


def _end(text: str, start: int, tail: str) -> str:
    """End a bare address as an autolink trims it, and an explicit destination whole at its delimiter.

    The frontend takes a link's, an angle autolink's, a quoted attribute's, or a reference
    definition's destination as written, so its closing punctuation is part of the address.
    """

    if text[start - 1:start] == "<":
        return _destination(tail, ">")
    # A destination may follow its mark after whitespace, a line break included: a link's, a
    # reference definition's, and an href or src attribute's, quoted or not, around its equals sign.
    lead = _before_space(text, start)
    previous = text[lead - 1:lead]
    if previous in ('"', "'"):
        quote = _before_space(text, lead - 1)
        if text[quote - 1:quote] == "=" and _attribute_name(text, quote - 1):
            return _destination(tail, previous)
    if previous == "=" and _attribute_name(text, lead - 1):
        return tail
    mark = text[max(0, lead - 2):lead]
    if mark == "](":
        return _destination(tail, ")")
    if mark == "]:":
        return tail
    return _trim(tail)


def _attribute_name(text: str, equals: int) -> bool:
    """Whether an equals sign closes an href or src attribute's name, as the construct reader reads one."""

    end = _before_space(text, equals)
    return _ATTRIBUTE_NAME.search(text, max(0, end - 5), end) is not None


def _before_space(text: str, index: int) -> int:
    """Step back over the whitespace directly before an index."""

    while index and text[index - 1].isspace():
        index -= 1
    return index


def _address_findings(text: str) -> Iterator[LinkFinding]:
    for match in _ADDRESS.finditer(text):
        tail = _end(text, match.start(), match[1])
        if tail:
            end = match.start(1) + len(tail)
            yield LinkFinding((match.start(), end), "address", text[match.start():end])


def _findings(text: str) -> Iterator[LinkFinding]:
    constructs = (LinkFinding(match.span(), "construct", None) for match in _CONSTRUCT.finditer(text))
    return merge(_address_findings(text), constructs, key=lambda finding: finding.span[0])


def _html_characters(text: str) -> Iterator[tuple[str, _Span]]:
    """Decode one HTML reference at a time, keeping the span of each decoded character."""

    start = 0
    while start < len(text):
        character = text[start]
        end = start + 1
        match = _HTML_REFERENCE.match(text, start) if character == "&" else None
        if match is not None:
            if (name := match["name"]) is not None:
                # Semicolon-free names can consume a prefix of the candidate alone.
                for length in range(len(name), 0, -1):
                    if name[:length] in html5:
                        character = html5[name[:length]]
                        end = start + 1 + length
                        break
            else:
                hexadecimal = match["hex"] is not None
                digits = (match["hex"][1:] if hexadecimal else match["decimal"]).lstrip("0")
                # Strip leading zeroes before conversion and replace out-of-range code points.
                # Seven significant digits suffice for any Unicode code point in either base.
                if len(digits) <= 7:
                    codepoint = int(digits or "0", 16 if hexadecimal else 10)
                    character = unescape(f"&#{codepoint};")
                else:
                    character = "\ufffd"
                end = match.end()
        for decoded in character:
            yield decoded, (start, end)
        start = end


def _fold(text: str) -> tuple[str, list[_Span]]:
    """Fold characters and preserve the typed extent of every resulting character."""

    normalized = [
        (character, span)
        for decoded, span in _html_characters(text) if category(decoded) != "Cf"
        for character in normalize("NFKC", decoded)
    ]
    characters: list[str] = []
    origins: list[_Span] = []
    index = 0
    while index < len(normalized):
        character, span = normalized[index]
        if character == "\\" and index + 1 < len(normalized) and normalized[index + 1][0] in punctuation:
            index += 1
            character, escaped = normalized[index]
            span = (span[0], escaped[1])
        characters.append(character)
        origins.append(span)
        index += 1
    return "".join(characters), origins


def _folded_findings(text: str) -> Iterator[LinkFinding]:
    # These characters cannot change in the fold.
    if text.isascii() and "&" not in text and "\\" not in text:
        return
    folded, origins = _fold(text)
    for finding in _findings(folded):
        left, right = finding.span
        start, end = origins[left][0], origins[right - 1][1]
        yield LinkFinding((start, end), finding.reason, text[start:end] if finding.reason == "address" else None)


def read_links(text: str) -> Iterator[LinkFinding]:
    """Yield the merged typed and folded web link findings in typed offsets."""

    start = end = 0
    reason: LinkReason = "address"
    for finding in merge(_findings(text), _folded_findings(text), key=lambda finding: finding.span[0]):
        left, right = finding.span
        if left >= end:
            if start < end:
                yield LinkFinding((start, end), reason, text[start:end] if reason == "address" else None)
            start, end, reason = left, right, finding.reason
        else:
            end = max(end, right)
            if finding.reason == "construct":
                reason = "construct"
    if start < end:
        yield LinkFinding((start, end), reason, text[start:end] if reason == "address" else None)


def read_forms(text: str) -> Iterator[LinkFinding]:
    """Yield every form of the typed and folded readings with overlaps kept apart, as a passage holds them."""

    yield from _findings(text)
    yield from _folded_findings(text)


def read_addresses(text: str) -> frozenset[str]:
    """Read the trimmed addresses a message holds, retaining their typed spelling."""

    return frozenset(finding.address for finding in _address_findings(text) if finding.address is not None)


def whole_angle_autolink(text: str) -> bool:
    """Check whether a finding spans an angle autolink's complete form in either reading."""

    return any(
        candidate.startswith("<") and candidate.endswith(">") and _CONSTRUCT.fullmatch(candidate) is not None
        for candidate in (text, _fold(text)[0])
    )
