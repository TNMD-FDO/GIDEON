"""Read quotations in tagged sentences against their canonical passages."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final, Literal
from unicodedata import normalize

from gideon.turn.citation import (
    BARE_MARKER,
    CitationHit,
    FailedTag,
    MarkerCut,
    Piece,
    ResolvedTag,
    TextPiece,
    TextRun,
    remove_bare_markers,
)

QUOTE_RULE: Final = 2
# E51: a starting bound in canonical code points, read by the bracket_too_wide count.
BRACKET_GAP_LIMIT: Final = 100

_DOUBLE_MARKS: Final = frozenset('"“”')
_TAG_PLACEHOLDER: Final = "\0"
_QUOTE_MARKS: Final = frozenset("'\"‘’“”")
_DASHES: Final = frozenset("-‑–—−")
_FOLD_TOKEN: Final = re.compile(r"\s+|(?<!-)-{2,3}(?!-)|.", re.DOTALL)
_ELLIPSIS: Final = re.compile(r"…|\.(?:\s*\.){2,3}")
_GAP_TOKEN: Final = re.compile(r"\[([^\[\]]*)\]|…|\.(?:\s*\.){2,}")
_TERMINAL_PUNCTUATION: Final = frozenset(",.;:?!")
_CLOSING_PUNCTUATION: Final = _TERMINAL_PUNCTUATION | frozenset(")]}")

QuoteFailureReason = Literal["unclosed", "tag_in_quotation", "bracket_too_wide", "in_other_passage", "not_in_passage"]
type _Range = tuple[int, int]
type _Gap = Literal["ellipsis", "bracket"]


@dataclass(frozen=True, slots=True)
class QuotationEntry:
    """A quotation's one-based ordinal, sentence range, and verdict.

    The sentence range includes the outer marks. A passed entry's alteration
    spans include the brackets and use the same sentence offsets. All ranges
    are half-open code-point intervals.
    """

    ordinal: int
    start: int
    end: int
    tag_numbers: tuple[int, ...]
    verdict: Literal["passed", "failed", "unjudged"]
    hit_number: int | None = None
    matched_ranges: tuple[_Range, ...] = ()
    reason: QuoteFailureReason | None = None
    alteration_spans: tuple[_Range, ...] = ()


@dataclass(frozen=True, slots=True)
class TagRun:
    """A sentence's consecutive source tags and their first offset."""

    start: int
    tags: tuple[ResolvedTag | FailedTag, ...]


def tag_runs(pieces: Sequence[Piece]) -> Iterator[TagRun]:
    """Yield the sentence's tag runs in text order."""

    offset = start = 0
    tags: list[ResolvedTag | FailedTag] = []
    for piece in pieces:
        if isinstance(piece, TextPiece):
            if tags and piece.text.strip():
                yield TagRun(start, tuple(tags))
                tags.clear()
        else:
            if not tags:
                start = offset
            tags.append(piece)
        offset += len(piece.text)
    if tags:
        yield TagRun(start, tuple(tags))


def quotation_run_index(run_starts: Sequence[int], end: int) -> int:
    """Pair a quotation with the first following run, falling back to the last run."""

    return min(bisect_left(run_starts, end), len(run_starts) - 1)


def _opens_straight(text: str, index: int) -> bool:
    # A straight mark after a space and before a word opens a nested quotation, so the
    # words it encloses stay inside the outer quotation rather than becoming prose.
    before = text[index - 1] if index else " "
    after = text[index + 1] if index + 1 < len(text) else " "
    return (
        (before.isspace() or before in "([{" or before in _DASHES)
        and not after.isspace() and after != _TAG_PLACEHOLDER and after not in _CLOSING_PUNCTUATION
    )


def quotation_ranges(text: str) -> Iterator[tuple[int, int, bool]]:
    """Yield half-open ranges of enclosing double marks and whether each is paired."""

    start = 0
    closers: list[str] = []
    balanced = True
    # A closed straight pair is held back while a later straight mark may still extend it.
    held: tuple[int, int, bool] | None = None
    for index, mark in enumerate(text):
        if mark not in _DOUBLE_MARKS:
            continue
        if not closers and held is not None:
            if mark == '"' and not _opens_straight(text, index) and _TAG_PLACEHOLDER not in text[held[1]:index]:
                # A closing mark with nothing open means the held pair closed too early, so the
                # words between them stay inside one longer quotation; a tag after the pair settles it.
                held = (held[0], index + 1, held[2])
                continue
            yield held
            held = None
        if closers and mark == closers[-1] and not (mark == '"' and _opens_straight(text, index)):
            closers.pop()
            if not closers:
                if mark == '"':
                    held = (start, index + 1, balanced)
                else:
                    yield start, index + 1, balanced
        elif mark == "”":
            if closers:
                balanced = False
            else:
                yield index, index + 1, False
        else:
            if not closers:
                start = index
                balanced = True
            closers.append('"' if mark == '"' else "”")
    if held is not None:
        yield held
    if closers:
        yield start, len(text), False


def opaque_sentence_text(pieces: Sequence[Piece]) -> str:
    """Keep tags opaque while preserving the offsets of the model's original text."""
    return "".join(piece.text if isinstance(piece, TextPiece) else _TAG_PLACEHOLDER * len(piece.text) for piece in pieces)


def _quotation_ranges(pieces: Sequence[Piece]) -> Iterator[tuple[int, int, bool]]:
    return quotation_ranges(opaque_sentence_text(pieces))


def _cut_bare_markers(text: str) -> MarkerCut:
    """Apply the renderer's marker cut to tag-free text."""

    return remove_bare_markers(TextRun(text, tuple(match.span() for match in BARE_MARKER.finditer(text))))


def _uncut_ranges(cut: MarkerCut, ranges: tuple[_Range, ...]) -> tuple[_Range, ...]:
    if not cut.removed or not ranges:
        return ranges
    kept_offsets: list[int] = []
    offset = 0
    for segment in cut.segments:
        if isinstance(segment, int):
            offset += segment
        else:
            segment_end = offset + len(segment)
            kept_offsets.extend(range(offset, segment_end))
            offset = segment_end
    # A range can span a cut, so map both of its kept endpoints.
    return tuple((kept_offsets[first], kept_offsets[last - 1] + 1) for first, last in ranges)


@dataclass(frozen=True, slots=True)
class _Folded:
    text: str = field(repr=False)
    origins: tuple[_Range, ...]


def _fold(text: str) -> _Folded:
    """Fold whitespace, quotation marks, and dashes with each token's source interval."""

    characters: list[str] = []
    origins: list[_Range] = []
    for match in _FOLD_TOKEN.finditer(text):
        token = match[0]
        if token.isspace():
            if not characters or characters[-1] == "-":
                continue
            token = " "
        elif token[0] in _DASHES:
            if characters and characters[-1] == " ":
                characters.pop()
                origins.pop()
            token = "-"
        elif token in _QUOTE_MARKS:
            token = '"'
        characters.append(token)
        origins.append(match.span())
    if characters and characters[-1] == " ":
        characters.pop()
        origins.pop()
    return _Folded("".join(characters), tuple(origins))


@dataclass(frozen=True, slots=True)
class _Pattern:
    pieces: tuple[str, ...] = field(repr=False)
    gaps: tuple[_Gap, ...]
    optional_terminal: bool


def _gap_spans(text: str) -> Iterator[tuple[_Gap, _Range]]:
    for match in _GAP_TOKEN.finditer(text):
        bracket = match[1]
        if bracket is None:
            if _ELLIPSIS.fullmatch(match[0]):
                yield "ellipsis", match.span()
        else:
            kind: _Gap = "ellipsis" if _ELLIPSIS.fullmatch(bracket.strip()) else "bracket"
            yield kind, match.span()


def _pattern(text: str) -> _Pattern:
    """Read omission and alteration markers in a quotation; source text stays literal."""

    text = normalize("NFC", text).strip()
    pieces: list[str] = []
    gaps: list[_Gap] = []
    start = 0
    for kind, (gap_start, gap_end) in _gap_spans(text):
        pieces.append(_fold(text[start:gap_start]).text)
        gaps.append(kind)
        start = gap_end
    pieces.append(_fold(text[start:]).text)

    first, last = 0, len(pieces) - 1
    # An alteration or omission at an edge needs no matching source text.
    while first < last and not pieces[first]:
        first += 1
    while last > first and not pieces[last]:
        last -= 1
    literals = tuple(pieces[first:last + 1])
    optional_terminal = last == len(pieces) - 1 and bool(text) and text[-1] in _TERMINAL_PUNCTUATION
    return _Pattern(literals, tuple(gaps[first:last]), optional_terminal)


def _has_word(piece: str) -> bool:
    return any(char.isalpha() or char.isdigit() for char in piece)


def _without_terminal(pieces: tuple[str, ...]) -> tuple[str, ...]:
    return (*pieces[:-1], pieces[-1][:-1].rstrip())


def folded_quotation_pieces(pieces: Sequence[Piece], entry: QuotationEntry) -> tuple[str, ...]:
    """Return the quotation's folded literal pieces for the rewrite comparison."""

    text = opaque_sentence_text(pieces)
    if entry.reason == "unclosed" and text[entry.start] == "”":
        # A closing mark with no opening one quotes the words since the last paired quotation.
        start = max((end for _, end, closed in quotation_ranges(text) if closed and end <= entry.start), default=0)
        interior = text[start:entry.start]
    else:
        interior = text[entry.start + 1:entry.end if entry.reason == "unclosed" else entry.end - 1]
    interior = _cut_bare_markers(interior.replace(_TAG_PLACEHOLDER, " ")).text
    for candidate in (interior, interior.replace("[", "").replace("]", "")):
        # Bracketed words alone still name the text a rewrite must not leave as prose.
        pattern = _pattern(candidate)
        literals = _without_terminal(pattern.pieces) if pattern.optional_terminal else pattern.pieces
        if worded := tuple(piece for piece in literals if _has_word(piece)):
            return worded
    return ()


def _folded_prose_text(text: str) -> str:
    return _fold(normalize("NFC", text.replace(_TAG_PLACEHOLDER, " "))).text


def folded_prose(sentences: Iterable[Sequence[Piece]]) -> Iterator[str]:
    """Fold the prose between paired quotations, continuous across sentence and line edges."""

    # Each sentence's marks pair over the same tag-bearing text the reading uses, so prose and
    # quotation agree; only a paired quotation breaks the prose, so a phrase split by a line
    # break or a sentence edge is still read whole.
    carried = ""
    for pieces in sentences:
        text = opaque_sentence_text(pieces)
        start = 0
        for opening, end, closed in quotation_ranges(text):
            if closed:
                yield _folded_prose_text(carried + text[start:opening])
                carried = ""
                start = end
        carried += text[start:] + " "
    yield _folded_prose_text(carried)


@dataclass(frozen=True, slots=True)
class _Match:
    start: int
    end: int
    tail: _Match | None = None


def _occurrences(text: str, piece: str) -> Iterator[int]:
    start = text.find(piece)
    while start != -1:
        yield start
        start = text.find(piece, start + 1)


def _match(folded: _Folded, pieces: tuple[str, ...], gaps: tuple[_Gap, ...], *, limit: int | None) -> _Match | None:
    last = pieces[-1]
    if len(pieces) == 1:
        start = folded.text.find(last)
        return None if start == -1 else _Match(start, start + len(last))

    # Work backwards so each candidate points to a complete suffix, even when an
    # earlier occurrence cannot reach the next piece within the bracket bound.
    matches = [_Match(start, start + len(last)) for start in _occurrences(folded.text, last)]
    for piece, gap in reversed(tuple(zip(pieces[:-1], gaps, strict=True))):
        if not matches:
            return None
        suffixes = matches
        starts = [match.start for match in suffixes]
        matches = []
        for start in _occurrences(folded.text, piece):
            end = start + len(piece)
            index = bisect_left(starts, end)
            if index == len(starts):
                continue
            tail = suffixes[index]
            if gap == "bracket" and limit is not None and folded.origins[tail.start][0] - folded.origins[end - 1][1] > limit:
                continue
            matches.append(_Match(start, end, tail))
    return matches[0] if matches else None


def _find(pattern: _Pattern, folded: _Folded, *, limit: int | None) -> _Match | None:
    matched = _match(folded, pattern.pieces, pattern.gaps, limit=limit)
    if matched is not None or not pattern.optional_terminal:
        return matched
    return _match(folded, _without_terminal(pattern.pieces), pattern.gaps, limit=limit)


def _document_ranges(match: _Match, folded: _Folded, offset: int) -> tuple[_Range, ...]:
    ranges = []
    while True:
        ranges.append((offset + folded.origins[match.start][0], offset + folded.origins[match.end - 1][1]))
        if match.tail is None:
            return tuple(ranges)
        match = match.tail


def _read_quote(
    ordinal: int, start: int, end: int, sentence: str, run: TagRun, *,
    closed: bool, tag_inside: bool, evidence: Mapping[int, CitationHit], folded_spans: dict[int, _Folded],
) -> QuotationEntry:
    numbers = tuple(tag.entry.number for tag in run.tags if tag.entry.number is not None)
    hits = {tag.hit.number: tag.hit for tag in run.tags if isinstance(tag, ResolvedTag)}
    if not closed:
        return QuotationEntry(ordinal, start, end, numbers, "failed", reason="unclosed")
    if tag_inside:
        return QuotationEntry(ordinal, start, end, numbers, "failed", reason="tag_in_quotation")
    if not hits:
        return QuotationEntry(ordinal, start, end, numbers, "unjudged")

    def fold_span(hit: CitationHit) -> _Folded:
        assert hit.span is not None
        if hit.number in folded_spans:
            return folded_spans[hit.number]

        cut = _cut_bare_markers(hit.span.text)
        folded = _fold(cut.text)
        if cut.removed:
            folded = _Folded(folded.text, _uncut_ranges(cut, folded.origins))
        folded_spans[hit.number] = folded
        return folded

    interior_start = start + 1
    cut = _cut_bare_markers(sentence[interior_start:end - 1])
    pattern = _pattern(cut.text)
    reason: QuoteFailureReason = "not_in_passage"
    if all(map(_has_word, pattern.pieces)):
        for hit in hits.values():
            if hit.span is not None:
                folded = fold_span(hit)
                matched = _find(pattern, folded, limit=BRACKET_GAP_LIMIT)
                if matched is not None:
                    ranges = _document_ranges(matched, folded, hit.span.char_start)
                    # Read before normalization and edge trimming to preserve typed offsets.
                    brackets = tuple(span for kind, span in _gap_spans(cut.text) if kind == "bracket")
                    alterations = tuple(
                        (interior_start + first, interior_start + last) for first, last in _uncut_ranges(cut, brackets)
                    )
                    return QuotationEntry(
                        ordinal, start, end, numbers, "passed", hit.number, ranges, alteration_spans=alterations,
                    )
        if "bracket" in pattern.gaps and any(
            hit.span is not None and _find(pattern, fold_span(hit), limit=None) is not None for hit in hits.values()
        ):
            reason = "bracket_too_wide"
        elif any(
            number not in hits and hit.span is not None
            and _find(pattern, fold_span(hit), limit=BRACKET_GAP_LIMIT) is not None
            for number, hit in evidence.items()
        ):
            reason = "in_other_passage"
    return QuotationEntry(ordinal, start, end, numbers, "failed", reason=reason)


def read_quotations(pieces: Sequence[Piece], evidence: Mapping[int, CitationHit]) -> tuple[QuotationEntry, ...]:
    """Read the quotations of a tagged sentence in order using their following tag runs."""

    runs = tuple(tag_runs(pieces))
    if not runs:
        return ()
    starts = [run.start for run in runs]
    sentence = "".join(piece.text for piece in pieces)
    folded_spans: dict[int, _Folded] = {}
    entries = []
    for ordinal, (start, end, closed) in enumerate(_quotation_ranges(pieces), 1):
        inside = bisect_right(starts, start)
        entries.append(_read_quote(
            ordinal, start, end, sentence, runs[quotation_run_index(starts, end)], closed=closed,
            tag_inside=inside < len(starts) and starts[inside] < end, evidence=evidence, folded_spans=folded_spans,
        ))
    return tuple(entries)
