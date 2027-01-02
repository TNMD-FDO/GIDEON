"""Assemble OCR and native PDF text in a common top-left page frame."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Final

from .pageclass import Rectangle, area_share

# E99 starting value: identify the OCR page rule used for the anchor.
OCR_RULE: Final = 1
# E99 starting value: native lines must cover more than half the recognised box.
OWN_LINE_SHARE: Final = 500
# E101 provisional: identify the handwriting mark rule on an OCR-read page.
OCR_MARK_RULE: Final = 1
# E101 provisional: one low-scored line can flag a margin note.
OCR_MARK_FAMILY: Final = "lowest"
# E101 provisional: flag a score strictly below this many thousandths.
OCR_MARK_CUTOFF: Final = 550
# E101 provisional: keep enough scores to judge the largest line count in the sweep.
OCR_MARK_KEEP: Final = 5


@dataclass(frozen=True, slots=True)
class Item:
    """One text unit in page or image coordinates, left, top, right, bottom."""

    text: str = field(repr=False)
    box: Rectangle = field(repr=False)
    score: float | None = field(default=None, repr=False)


def pixel_box(box: Rectangle, width: float, height: float) -> tuple[int, int, int, int]:
    """Scale top-left image coordinates to thousandths of the page."""
    left, top, right, bottom = box

    def scale(edge: float, extent: float) -> int:
        return max(0, min(1000, round(1000 * edge / extent)))

    return scale(left, width), scale(top, height), scale(right, width), scale(bottom, height)


def pdf_box(box: Rectangle, width: float, height: float) -> tuple[int, int, int, int]:
    """Flip a bottom-left PDF rectangle into the image frame before scaling."""
    left, bottom, right, top = box
    return pixel_box((left, height - top, right, height - bottom), width, height)


def keep_recognised(items: Iterable[Item], own_boxes: Sequence[Rectangle]) -> list[Item]:
    """Keep recognition outside the page's own text, counting overlaps once."""
    return [item for item in items if area_share(item.box, own_boxes) <= OWN_LINE_SHARE]


def confidence(items: Iterable[Item]) -> tuple[float | None, float | None, int]:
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
    return (
        weighted / characters if characters else None, total / scored if scored else None, omitted
    )


def _same_line(first: Item, second: Item) -> bool:
    # E99 starting value: overlap must exceed half the shorter height.
    _, top, _, bottom = first.box
    _, other_top, _, other_bottom = second.box
    overlap = min(bottom, other_bottom) - max(top, other_top)
    return 2 * overlap > min(bottom - top, other_bottom - other_top)


def assemble(items: Iterable[Item]) -> list[Item]:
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
    result = []
    for line in lines:
        line.sort(key=lambda item: item.box[0])
        left, top, right, bottom = zip(*(item.box for item in line), strict=True)
        box = min(left), min(top), max(right), max(bottom)
        weighted, _, _ = confidence(line)
        result.append(Item(" ".join(item.text for item in line), box, weighted))
    return result


def reduce_scores(scores: Iterable[int | None], keep: int = OCR_MARK_KEEP) -> tuple[int, list[int]]:
    """Count scored lines and keep the lowest scores in ascending order."""
    if keep < 0:
        raise ValueError("keep must be nonnegative")
    scored = sorted(score for score in scores if score is not None)
    return len(scored), scored[:keep]


def mark(
    page_confidence: int | None,
    reduction: tuple[int, Sequence[int]],
    family: str = OCR_MARK_FAMILY,
    cutoff: int = OCR_MARK_CUTOFF,
    line_count: int = 1,
) -> bool:
    """Apply a strict cutoff in thousandths to a page with scored lines.

    For lines, keep at least line_count scores to decide every page. With
    fewer kept, the answer is still false if the page has too few scored
    lines or a kept score reaches the cutoff. Otherwise the missing scores
    could change the answer and the rule raises ValueError.
    """
    scored, low = reduction
    if family == "confidence":
        return scored > 0 and page_confidence is not None and page_confidence < cutoff
    if family == "lowest":
        line_count = 1
    elif family != "lines":
        raise ValueError(f"unknown OCR mark family: {family}")

    if line_count < 1:
        raise ValueError("line count must be positive")
    if scored < line_count:
        return False
    under = sum(score < cutoff for score in low)
    if under == len(low) and line_count > len(low):
        raise ValueError("too few scores kept to decide the OCR mark")
    return under >= line_count
