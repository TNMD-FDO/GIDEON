"""Compose Word stories into canonical text, sections and paragraph anchors."""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Final

from gideon.parse import docwire
from gideon.parse.word_numbers import LIST_NUMBER_RULE

from . import pdflayout, transcripts
from .documents import JSONValue
from .pipeline import Pipeline
from .sections import Section
from .tokens import Counter

# exempt: identity of the paragraph numbering rule.
PARAGRAPH_RULE: Final = 1
# exempt: fixed texts for the three mark kinds.
_MARK_LABELS: Final = {"deleted": "Deleted", "moved": "Moved from here", "comment": "Comment"}

# exempt: the Word reader's ready counts in log order.
COUNT_NAMES: Final = (
    "pictures", "symbols", "nested_tables", "cell_changes", "paragraphs", "headings", "tables", "rows",
    "footnotes", "endnotes", "comments", "deletions", "insertions", "moves", "hidden", "textboxes",
    "numbered", "numbers", "numbers_not_computed", "custom_marks",
    "outline_only", "placeholders", "parts_not_imported", "unreferenced_comments",
)


class WordOutputError(ValueError):
    """The composed document would exceed its byte allowance."""


@dataclass(frozen=True, slots=True)
class ParagraphAnchor:
    kind: str
    label: str
    char_start: int
    char_end: int
    attrs: Mapping[str, JSONValue]


class Text:
    def __init__(self, ceiling_bytes: int) -> None:
        self.ceiling_bytes = ceiling_bytes
        self.pieces: list[str] = []
        self.length = 0
        self.written = 0

    def append(self, piece: str) -> None:
        size = len(piece.encode("utf-8"))
        if self.written + size > self.ceiling_bytes:
            raise WordOutputError
        self.written += size
        self.pieces.append(piece)
        self.length += len(piece)


def mark_lines(mark: docwire.Mark, maximum: int, count: Counter) -> Iterator[str]:
    """Fit each labelled line independently, preferring a break between words."""
    label = _MARK_LABELS[mark.kind]
    if mark.author:
        label += " by " + mark.author
    if mark.date:
        label += ", " + mark.date.partition("T")[0]
    if maximum <= 0:
        raise WordOutputError
    start = 0
    while True:
        prefix = f"[{label} continued: " if start else f"[{label}: "
        # Probe a growing window so a long mark never charges its entire tail per line.
        low = start
        high = min(len(mark.text), start + maximum)
        while count(prefix + mark.text[start:high] + "]") <= maximum:
            if high == len(mark.text):
                yield prefix + mark.text[start:] + "]"
                return
            low = high
            high = min(len(mark.text), start + 2 * (high - start))
        while low + 1 < high:
            middle = (low + high) // 2
            if count(prefix + mark.text[start:middle] + "]") <= maximum:
                low = middle
            else:
                high = middle
        if low == start:
            raise WordOutputError
        cut = low
        while cut > start and not mark.text[cut].isspace():
            cut -= 1
        if cut == start or count(prefix + mark.text[start:cut] + "]") > maximum:
            cut = low
        yield prefix + mark.text[start:cut] + "]"
        start = cut
        while start < len(mark.text) and mark.text[start].isspace():
            start += 1


def compose(
    text: Text, block: docwire.Block, protected: list[tuple[int, int]],
    maximum: int, count: Counter,
) -> dict[str, JSONValue]:
    """Write one block, charging separators and labels as well as its current text."""
    start = text.length
    attrs: dict[str, JSONValue] = {}
    if block.type == "row":
        attrs["table"] = block.table
        attrs["row"] = block.row
        cells: list[JSONValue] = []
        for index, cell in enumerate(block.cells):
            if index:
                text.append("\t")
            opening = text.length
            text.append(cell)
            cells.append([opening, text.length])
        attrs["cells"] = cells
    else:
        text.append(block.text)
    if text.length > start:
        attrs["text"] = [start, text.length]
    if block.level is not None:
        attrs["level"] = block.level
    for name, ranges in (("inserted", block.inserted), ("moved", block.moved), ("hidden", block.hidden)):
        if ranges:
            attrs[name] = [[start + left, start + right] for left, right in ranges]
    if block.numbers:
        attrs["numbers"] = [[start + left, start + right] for left, right in block.numbers]
        protected.extend((start + left, start + right) for left, right in block.numbers)
    if block.uncomputed:
        attrs["uncomputed"] = block.uncomputed
    if block.numbers or block.uncomputed:
        attrs["number_rule"] = LIST_NUMBER_RULE
    marks: list[JSONValue] = []
    for mark in block.marks:
        for index, line in enumerate(mark_lines(mark, maximum, count)):
            if text.length > start:
                text.append("\n")
            opening = text.length
            text.append(line)
            protected.append((opening, text.length))
            entry: dict[str, JSONValue] = {
                "kind": mark.kind, "range": [opening, text.length], "offset": start + mark.offset,
            }
            if mark.end is not None:
                entry["end"] = start + mark.end
            if index:
                entry["continued"] = True
            marks.append(entry)
    attrs["marks"] = marks
    if block.textbox:
        attrs["textbox"] = True
    if block.numbered:
        attrs["numbered"] = True
    if block.pictures:
        attrs["pictures"] = block.pictures
    return attrs


def _governing_heading(
    headings: list[tuple[int, int, JSONValue]], level: int | None, number: int, attrs: dict[str, JSONValue],
) -> None:
    """A heading displaces its peers and descendants before looking up its parent."""
    if level is not None:
        while headings and headings[-1][0] >= level:
            headings.pop()
    if headings:
        _, above, heading = headings[-1]
        attrs["heading"] = heading
        attrs["under"] = number - above
    if level is not None and "text" in attrs:
        headings.append((level, number, attrs["text"]))


def build(
    document: docwire.Document, pipeline: Pipeline, count: Counter, *, ceiling_bytes: int,
) -> tuple[
    str, tuple[Section, ...], tuple[ParagraphAnchor | transcripts.TimeAnchor, ...],
    tuple[tuple[str, int], ...], tuple[tuple[int, int], ...],
]:
    """Tile the nonempty stories and anchor each body or note block in file order."""
    if document.form != "document":
        raise docwire.DocumentWireError
    text = Text(ceiling_bytes)
    sections: list[Section] = []
    anchors: list[ParagraphAnchor] = []
    times: tuple[transcripts.TimeAnchor, ...] = ()
    body_ranges: list[tuple[int, int]] = []
    protected: list[tuple[int, int]] = []
    references: dict[tuple[str, int], int] = {}
    custom_marks: set[tuple[str, int]] = set()
    headings: list[tuple[int, int, JSONValue]] = []
    stories = [story for story in document.stories if story.blocks]
    for index, story in enumerate(stories):
        story_start = text.length
        scheme = story.name.removesuffix("s")
        openings: list[tuple[int, str, str]] = []
        for number, block in enumerate(story.blocks, 1):
            start = text.length
            attrs = compose(text, block, protected, pipeline.chunk_maximum, count)
            if story.name == "body":
                body_ranges.append((start, text.length))
                kind = {"paragraph": "body", "row": "table", "heading": "heading"}[block.type]
                openings.append((start, kind, "element"))
                _governing_heading(headings, block.level, number, attrs)
                for ref in block.references:
                    key = (ref.story, ref.ordinal)
                    references.setdefault(key, start + ref.offset)
                    if ref.custom:
                        custom_marks.add(key)
            elif block.ordinal is not None:
                key = (story.name, block.ordinal)
                if key in references:
                    attrs["ref"] = references[key]
                if key in custom_marks:
                    attrs["custom_mark"] = True
            if story.name != "furniture":
                label = str(number if story.name == "body" else block.ordinal)
                attrs["scheme"] = scheme
                attrs["rule"] = PARAGRAPH_RULE
                anchors.append(ParagraphAnchor("paragraph", label, start, text.length, attrs))
            if number < len(story.blocks) or index + 1 < len(stories):
                text.append("\n\n")
        if story.name == "body":
            sections.extend(pdflayout.heading_sections(openings, text.length))
            times = transcripts.build_word(story.blocks, body_ranges)
        else:
            section_type = "unknown" if story.name == "furniture" else "footnote"
            sections.append(Section(section_type, "element", story_start, text.length, None, None, None))

    counts = tuple((name, getattr(document.counts, name)) for name in COUNT_NAMES)
    if times:
        counts += (("tr_times", len(times)),)
    return "".join(text.pieces), tuple(sections), (*anchors, *times), counts, tuple(protected)
