"""Reduce matter anchors to ordered facts about a passage's source."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from typing import Final

FILE_TYPES: Final = frozenset({"text", "delimited", "excel", "pdf", "word", "powerpoint", "html"})
SOURCE_FACTS: Final = ("hidden_row", "hidden_column", "hidden_sheet", "hidden_text", "scanned_text")
SCANNED_CLASSES: Final = frozenset({"scan-text-layer"})
# exempt: the display bound shared by the file reader and the record.
AUTHOR_LIMIT: Final = 100

type Anchor = tuple[str, int, int, object]


@dataclass(frozen=True, slots=True, repr=False)
class MatterFacts:
    """A passage's file type, ordered source facts and file metadata."""

    file_type: str | None
    source_facts: tuple[str, ...]
    file_created: str | None = None
    file_author: str | None = None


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


def file_metadata(file_created: object, file_author: object) -> tuple[str | None, str | None]:
    """Check the two optional file values without repeating them in a refusal."""
    if file_created is not None:
        if not isinstance(file_created, str):
            raise ValueError("invalid creation date")
        try:
            created = date.fromisoformat(file_created)
        except ValueError:
            raise ValueError("invalid creation date") from None
        if created.isoformat() != file_created:
            raise ValueError("invalid creation date")
    if file_author is not None and (not isinstance(file_author, str) or not 1 <= len(file_author) <= AUTHOR_LIMIT):
        raise ValueError("invalid file author")
    return file_created, file_author


def passage_facts(
    file_type: str | None, start: int, end: int, anchors: Iterable[Anchor],
    *, file_created: str | None = None, file_author: str | None = None,
) -> MatterFacts:
    """Read half-open ranges in document coordinates, validating every overlapping anchor."""
    if file_type is not None and (not isinstance(file_type, str) or file_type not in FILE_TYPES):
        raise ValueError("invalid file type")
    created, author = file_metadata(file_created, file_author)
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
    return MatterFacts(file_type, tuple(key for key in SOURCE_FACTS if key in found), created, author)
