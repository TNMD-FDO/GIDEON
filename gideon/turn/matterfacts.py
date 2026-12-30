"""Reduce matter anchors to ordered facts about a passage's source."""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final

FILE_TYPES: Final = frozenset({"text", "delimited", "excel", "pdf", "word", "powerpoint", "html"})
SOURCE_FACTS: Final = ("hidden_row", "hidden_column", "hidden_sheet", "hidden_text", "scanned_text")
SCANNED_CLASSES: Final = frozenset({"scan-text-layer"})

type Anchor = tuple[str, int, int, object]


@dataclass(frozen=True, slots=True, repr=False)
class MatterFacts:
    """A passage's detected file type and source facts in display order."""

    file_type: str | None
    source_facts: tuple[str, ...]


def _overlaps(start: int, end: int, left: object, right: object, lower: int, upper: int) -> bool:
    if not (type(left) is int and type(right) is int and lower <= left < right <= upper):
        raise ValueError("invalid anchor range")
    return left < end and start < right


def _sheet_facts(
    start: int, end: int, left: int, right: int, attrs: dict[str, object], found: set[str],
) -> None:
    hidden = attrs.get("hidden", False)
    state = attrs.get("state", "visible")
    cells = attrs.get("cells")
    if not (
        type(hidden) is bool and state in ("visible", "hidden", "very_hidden")
        and isinstance(cells, list) and cells
    ):
        raise ValueError("invalid sheet row")
    if hidden:
        found.add("hidden_row")
    if state != "visible":
        found.add("hidden_sheet")
    for cell in cells:
        if not isinstance(cell, dict) or type(cell.get("hidden", False)) is not bool:
            raise ValueError("invalid sheet cell")
        if _overlaps(start, end, cell.get("start"), cell.get("end"), left, right) and cell.get("hidden"):
            found.add("hidden_column")


def passage_facts(file_type: str | None, start: int, end: int, anchors: Iterable[Anchor]) -> MatterFacts:
    """Read half-open ranges in document coordinates, validating every overlapping anchor."""
    if file_type is not None and (not isinstance(file_type, str) or file_type not in FILE_TYPES):
        raise ValueError("invalid file type")
    if not (type(start) is int and type(end) is int and 0 <= start < end):
        raise ValueError("invalid passage range")
    found: set[str] = set()
    for kind, left, right, attrs in anchors:
        if not (
            type(left) is int and type(right) is int and 0 <= left < right
            and left < end and start < right and isinstance(attrs, dict)
        ):
            raise ValueError("invalid passage anchor")
        if kind == "sheet_row":
            _sheet_facts(start, end, left, right, attrs, found)
        elif kind == "paragraph":
            ranges = attrs.get("hidden", [])
            if not isinstance(ranges, list):
                raise ValueError("invalid hidden ranges")
            for span in ranges:
                if not isinstance(span, list) or len(span) != 2:
                    raise ValueError("invalid hidden range")
                if _overlaps(start, end, span[0], span[1], left, right):
                    found.add("hidden_text")
        elif kind == "pdf_page":
            page_class = attrs.get("class")
            if not isinstance(page_class, str) or not page_class:
                raise ValueError("invalid page class")
            if page_class in SCANNED_CLASSES:
                found.add("scanned_text")
        else:
            raise ValueError("invalid anchor kind")
    return MatterFacts(file_type, tuple(key for key in SOURCE_FACTS if key in found))
