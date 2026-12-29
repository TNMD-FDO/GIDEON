"""Pure OCR measures for discovery pages.

Fold compatibility characters, quotes and dashes, preserving case and one
space between words on each nonempty line. Boxes sharing over half the
shorter height form a line, left to right, lines top to bottom, items intact.

Character error: reference lines, longest first, each take the least-edit span
of a remaining piece of the engine text, a tie going to the span nearest the
line's place (its offset scaled to the engine text), then the leftmost. The
span is consumed, so the order of lines among themselves costs nothing. Edits
plus the engine characters never consumed, over the reference's characters,
capped at one. Ordered error aligns the whole page in sequence, same cap.
Invented share: insertions inside spans plus leftovers, over the engine text.

An unreadable marker matches no engine word or one, free, as do the spaces
beside it. One standing apart at a line's end is matched after every line,
taking the unconsumed word beside its line's span; a line of markers alone
takes as many unconsumed words after the line before it. Markers are counted
apart and words holding one drop out of multiset word recall.

Bates capture checks whole identifiers exactly, allowing internal spacing,
and within one edit. Pages without an expected identifier are unscored.
Errors and timeouts miss capture and take maximum error. Empty output and
character error at or above half also count as complete failures.
Confidence averages valid scores by character and by item, counting omissions.
"""

import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Literal

from gideon.evaluation.discovery_marks import UNREADABLE_WORD

_FOLDS = str.maketrans("‘’‚‛“”„‟‐‑‒–—―−", "''''\"\"\"\"-------")


@dataclass(frozen=True, slots=True)
class Item:
    """One engine unit in image coordinates, left, top, right, bottom."""

    text: str = field(repr=False)
    box: tuple[float, float, float, float] = field(repr=False)
    score: float | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class TextScore:
    character_error: float = field(repr=False)
    ordered_error: float = field(repr=False)
    invented: float = field(repr=False)
    unreadable: int = field(repr=False)


@dataclass(frozen=True, slots=True)
class Capture:
    exact: bool = field(repr=False)
    spaceless: bool = field(repr=False)
    near: bool = field(repr=False)


@dataclass(frozen=True, slots=True)
class Confidence:
    weighted: float | None = field(repr=False)
    plain: float | None = field(repr=False)
    omitted: int = field(repr=False)


def normalise(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).translate(_FOLDS)
    return "\n".join(" ".join(line.split()) for line in folded.splitlines() if line.strip())


def _same_line(first: Item, second: Item) -> bool:
    _, top, _, bottom = first.box
    _, other_top, _, other_bottom = second.box
    overlap = min(bottom, other_bottom) - max(top, other_top)
    return 2 * overlap > min(bottom - top, other_bottom - other_top)


def assemble(items: Iterable[Item]) -> str:
    lines: list[list[Item]] = []
    for item in sorted(items, key=lambda item: item.box[1]):
        if not item.text.strip():
            continue
        matches = [line for line in lines if any(_same_line(item, member) for member in line)]
        if not matches:
            lines.append([item])
            continue
        matches[0].append(item)
        for line in matches[1:]:
            matches[0].extend(line)
            lines.remove(line)
    return "\n".join(
        " ".join(item.text for item in sorted(line, key=lambda item: item.box[0])) for line in lines
    )


def word_recall(reference: str, text: str) -> float:
    # A word holding the marker, a legible prefix with it, is nobody's to grade.
    expected = Counter(word for word in normalise(reference).split() if UNREADABLE_WORD not in word)
    found = Counter(normalise(text).split())
    return (expected & found).total() / expected.total() if expected else 1.0


_WORD = "word"
_SPACE = "space"
Element = str


def _elements(line: str) -> list[Element]:
    """Characters, a wildcard per unreadable token, and optional spaces beside it."""
    parts = re.split(f"({re.escape(UNREADABLE_WORD)})", line)
    elements: list[Element] = []
    for index, part in enumerate(parts):
        if part == UNREADABLE_WORD:
            elements.append(_WORD)
            continue
        chars: list[Element] = list(part)
        if chars and index and chars[0] == " ":
            chars[0] = _SPACE
        if chars and index + 1 < len(parts) and chars[-1] == " ":
            chars[-1] = _SPACE
        elements.extend(chars)
    return elements


Cell = tuple[int, int, int]


def _align(
    elements: Sequence[Element], text: str, *, ordered: bool, target: float = 0.0
) -> tuple[int, int, int, int]:
    """Distance, span start and end, and characters inserted inside the span.

    A cell holds the distance, the span's start and the insertions so far. A free
    search takes the least distance, then the start nearest the target, then the
    leftmost start and the longest end.
    """
    row: list[Cell] = [(i, 0, i) if ordered else (0, i, 0) for i in range(len(text) + 1)]
    for element in elements:
        cost, start, inserted = row[0]
        if element == _WORD:
            current = [row[0]]
            run: Cell | None = None
            for end in range(1, len(text) + 1):
                if text[end - 1] == " ":
                    run = None
                else:
                    run = row[end - 1] if run is None else min(run, row[end - 1])
                best = row[end] if run is None else min(row[end], run)
                left, origin, count = current[-1]
                current.append(min(best, (left + 1, origin, count + 1)))
        elif element == _SPACE:
            current = [row[0]]
            for end in range(1, len(text) + 1):
                best = row[end]
                if text[end - 1] == " ":
                    best = min(best, row[end - 1])
                left, origin, count = current[-1]
                current.append(min(best, (left + 1, origin, count + 1)))
        else:
            current = [(cost + 1, start, inserted)]
            for end, actual in enumerate(text, 1):
                sub, origin, extra = row[end - 1]
                delete, previous, added = row[end]
                insert, left, count = current[-1]
                current.append(
                    min(
                        (sub + (actual != element), origin, extra),
                        (delete + 1, previous, added),
                        (insert + 1, left, count + 1),
                    )
                )
        row = current
    end = (
        len(text)
        if ordered
        else min(
            range(len(row)),
            key=lambda i: (row[i][0], abs(row[i][1] - target), row[i][1], row[i][2], -i),
        )
    )
    cost, start, inserted = row[end]
    return cost, start, end, inserted


def _edges(elements: list[Element]) -> tuple[list[Element], int, int]:
    """Peel wildcards standing apart at a line's ends; an attached one stays."""
    core = list(elements)
    lead = trail = 0
    while core and core[0] == _WORD and (len(core) == 1 or core[1] == _SPACE):
        core = core[2:] if len(core) > 1 else []
        lead += 1
    while core and core[-1] == _WORD and (len(core) == 1 or core[-2] == _SPACE):
        core = core[:-2] if len(core) > 1 else []
        trail += 1
    return core, lead, trail


def _pieces(text: str, used: bytearray) -> list[tuple[int, str]]:
    """Unconsumed runs with their offsets, trimmed of the spaces at their ends."""
    pieces = []
    for match in re.finditer(r"[^\x00]+", "".join("\x00" if u else c for c, u in zip(text, used, strict=True))):
        piece = match.group()
        stripped = piece.strip()
        if stripped:
            pieces.append((match.start() + len(piece) - len(piece.lstrip()), stripped))
    return pieces


def _claim_word(text: str, used: bytearray, position: int, forward: bool) -> int | None:
    """Consume the whole unconsumed word beside a span; return the new edge."""
    step = 1 if forward else -1
    index = position if forward else position - 1
    while 0 <= index < len(text) and text[index] == " ":
        index += step
    first = index
    while 0 <= index < len(text) and text[index] != " ":
        index += step
    low, high = (first, index) if forward else (index + 1, first + 1)
    if high <= low or any(used[low:high]):
        return None
    used[low:high] = b"\x01" * (high - low)
    return high if forward else low


def score_text(reference: str, text: str) -> TextScore:
    reference = normalise(reference)
    text = normalise(text).replace("\n", " ")
    ordered = _align(_elements(reference.replace("\n", " ")), text, ordered=True)[0]
    lines = reference.splitlines()
    # A line's place on the page, its offset scaled to the engine text, breaks ties.
    places, position = [], 0
    for line in lines:
        places.append(position * len(text) / max(1, len(reference)))
        position += len(line) + 1
    used = bytearray(len(text))
    spans: dict[int, tuple[int, int]] = {}
    shapes = [_edges(_elements(line)) for line in lines]
    errors = inserted = 0
    for index in sorted(range(len(lines)), key=lambda i: len(lines[i]), reverse=True):
        core = shapes[index][0]
        if not core:
            continue
        pieces = _pieces(text, used)
        if not pieces:
            errors += _align(core, "", ordered=True)[0]
            continue
        place = places[index]
        matches = [
            _align(core, piece, ordered=False, target=place - offset) for offset, piece in pieces
        ]
        best = min(
            range(len(matches)),
            key=lambda i: (matches[i][0], abs(pieces[i][0] + matches[i][1] - place)),
        )
        distance, start, end, extra = matches[best]
        offset = pieces[best][0]
        errors += distance
        inserted += extra
        used[offset + start : offset + end] = b"\x01" * (end - start)
        spans[index] = offset + start, offset + end
    for index in sorted(spans, key=lambda i: len(lines[i]), reverse=True):
        start, end = spans[index]
        _, lead, trail = shapes[index]
        for _ in range(lead):
            if (edge := _claim_word(text, used, start, forward=False)) is None:
                break
            start = edge
        for _ in range(trail):
            if (edge := _claim_word(text, used, end, forward=True)) is None:
                break
            end = edge
        spans[index] = start, end
    # A line of unreadable words alone claims as many words after the line before it.
    for index, (core, lead, _) in enumerate(shapes):
        if core or not lead:
            continue
        before = [i for i in spans if i < index]
        anchor = spans[max(before)][1] if before else 0
        claimed = 0
        for word in re.finditer(r"\S+", text[anchor:]):
            low, high = anchor + word.start(), anchor + word.end()
            if claimed == lead:
                break
            if not any(used[low:high]):
                used[low:high] = b"\x01" * (high - low)
                claimed += 1
        spans[index] = anchor, anchor

    leftover = sum(len(piece) for _, piece in _pieces(text, used))
    return TextScore(
        min(1.0, (errors + leftover) / max(1, len(reference))),
        min(1.0, ordered / max(1, len(reference))),
        (inserted + leftover) / max(1, len(text)),
        reference.count(UNREADABLE_WORD),
    )


def _within_one(first: str, second: str) -> bool:
    if len(first) < len(second):
        first, second = second, first
    for index, char in enumerate(second):
        if first[index] != char:
            skip = 1 if len(first) == len(second) else 0
            return first[index + 1 :] == second[index + skip :]
    return True


def capture(text: str, any_of: Sequence[str]) -> Capture | None:
    """An empty alternatives list marks an unscored page."""
    if not any_of:
        return None
    page = normalise(text).replace("\n", " ")
    spaceless = near = False
    for value in any_of:
        number = normalise(value).replace("\n", " ")
        if not number:
            continue
        # Underscores are punctuation, so only letters and digits bar a match.
        if re.search(r"(?<![^\W_])" + re.escape(number) + r"(?![^\W_])", page):
            return Capture(True, True, True)
        pattern = " *".join(map(re.escape, number.replace(" ", "")))
        if pattern and re.search(r"(?<![^\W_])" + pattern + r"(?![^\W_])", page):
            spaceless = True
        for start in range(len(page)):
            if start and page[start - 1].isalnum():
                continue
            for size in range(max(1, len(number) - 1), len(number) + 2):
                end = start + size
                if end <= len(page) and (end == len(page) or not page[end].isalnum()):
                    near |= _within_one(number, page[start:end])
    return Capture(False, spaceless, near)


def failure_reason(
    text: str, score: TextScore | None = None, failure: Literal["error", "timeout"] | None = None
) -> str | None:
    if failure is not None:
        return failure
    if not text.split():
        return "empty"
    if (
        score is not None and score.character_error >= 0.5
    ):  # exempt: a reading's listing rule, no release value
        return "unread"
    return None


def failed_score(reference: str, any_of: Sequence[str]) -> tuple[TextScore, Capture | None]:
    return TextScore(1, 1, 0, reference.count(UNREADABLE_WORD)), capture("", any_of)


def confidence(items: Iterable[Item]) -> Confidence:
    weighted = total = 0.0
    characters = scored = omitted = 0
    for item in items:
        if (
            not isinstance(item.score, (int, float))
            or isinstance(item.score, bool)
            or not 0 <= item.score <= 1
        ):
            omitted += 1
            continue
        weighted += len(item.text) * item.score
        characters += len(item.text)
        total += item.score
        scored += 1
    return Confidence(
        weighted / characters if characters else None, total / scored if scored else None, omitted
    )
