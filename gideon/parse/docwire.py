"""Versioned document records and their assembly into ordered stories."""

import json
import re
import unicodedata
from collections import Counter, defaultdict, deque
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field, fields
from typing import Any, BinaryIO, ClassVar, Final

from . import table
from .limits import LimitExceeded

# exempt: identity of the document wire and its closed story, block and mark vocabularies.
DOCUMENT_WIRE_VERSION: Final = 3
# exempt: U+FFFF is forbidden in XML and reserved for an unsettled Word note reference.
NOTE_PLACEHOLDER: Final = "\uffff"
STORIES: Final = ("body", "footnotes", "endnotes", "furniture")
_NOTE_STORIES: Final = STORIES[1:3]
_SLIDE_STORIES: Final = ("slide", "notes", "comments")
BLOCK_TYPES: Final = frozenset({"heading", "paragraph", "row"})
MARK_KINDS: Final = frozenset({"deleted", "moved", "comment"})


class DocumentWireError(ValueError):
    """The document wire could not be assembled."""


@dataclass(frozen=True, slots=True)
class Header:
    kind: ClassVar[str] = "header"
    version: int = DOCUMENT_WIRE_VERSION
    form: str = "document"
    first_slide_number: int | None = None


@dataclass(frozen=True, slots=True)
class Story:
    kind: ClassVar[str] = "story"
    name: str
    position: int | None = None
    hidden: bool = False


@dataclass(frozen=True, slots=True)
class Mark:
    kind: str
    text: str = field(repr=False)
    offset: int
    author: str | None = field(default=None, repr=False)
    date: str | None = field(default=None, repr=False)
    end: int | None = None
    unreferenced: bool = False


@dataclass(frozen=True, slots=True)
class Reference:
    story: str
    ordinal: int
    offset: int
    custom: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class _Skipped:
    pictures: int = 0
    symbols: int = 0
    nested_tables: int = 0
    cell_changes: int = 0


@dataclass(frozen=True, slots=True)
class Block(_Skipped):
    kind: ClassVar[str] = "block"
    type: str
    text: str = field(default="", repr=False)
    cells: tuple[str, ...] = field(default=(), repr=False)
    level: int | None = None
    table: int | None = None
    row: int | None = None
    ordinal: int | None = None
    inserted: tuple[tuple[int, int], ...] = ()
    moved: tuple[tuple[int, int], ...] = ()
    hidden: tuple[tuple[int, int], ...] = ()
    marks: tuple[Mark, ...] = ()
    references: tuple[Reference, ...] = ()
    textbox: bool = False
    numbered: bool = False
    numbers: tuple[tuple[int, int], ...] = ()
    uncomputed: int = 0
    outline_only: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class _StoryCounts(_Skipped):
    placeholders: int = 0
    parts_not_imported: int = 0
    media: int = 0
    objects: int = 0
    charts: int = 0
    diagrams: int = 0


@dataclass(frozen=True, slots=True)
class StoryEnd(_StoryCounts):
    kind: ClassVar[str] = "story_end"
    empty_notes: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class Closing(_StoryCounts):
    kind: ClassVar[str] = "closing"
    paragraphs: int = 0
    headings: int = 0
    tables: int = 0
    rows: int = 0
    footnotes: int = 0
    endnotes: int = 0
    comments: int = 0
    deletions: int = 0
    insertions: int = 0
    moves: int = 0
    hidden: int = 0
    textboxes: int = 0
    numbered: int = 0
    numbers: int = 0
    numbers_not_computed: int = 0
    custom_marks: int = 0
    outline_only: int = 0
    unreferenced_comments: int = 0
    slides: int = 0
    hidden_slides: int = 0
    notes_pages: int = 0


Record = Header | Story | Block | StoryEnd | Closing


@dataclass(frozen=True, slots=True)
class StoryBlocks:
    name: str
    blocks: tuple[Block, ...]
    end: StoryEnd
    position: int | None = None
    hidden: bool = False


@dataclass(frozen=True, slots=True)
class Document:
    stories: tuple[StoryBlocks, ...]
    counts: Closing
    form: str
    first_slide_number: int | None


def _natural(value: object) -> bool:
    return type(value) is int and value >= 0


def _positive(value: object) -> bool:
    return type(value) is int and value > 0


def _compositions(text: str, normalized: str) -> Iterator[int]:
    """Yield the input boundary needed to finish each normalized character.

    Canonical ordering is stable for equal combining characters. Match their
    decompositions in occurrence order, including compositions across a mark.
    """
    positions: dict[str, deque[int]] = defaultdict(deque)
    for index, char in enumerate(text, 1):
        for unit in unicodedata.normalize("NFD", char):
            positions[unit].append(index)
    boundary = 0
    for char in normalized:
        for unit in unicodedata.normalize("NFD", char):
            boundary = max(boundary, positions[unit].popleft())
        yield boundary


def block_text(text: str, offsets: Iterable[int] = ()) -> tuple[str, tuple[int, ...]]:
    """Apply the block rule and return the supplied boundaries in their original order."""
    requested = tuple(offsets)
    if any(not _offset(offset, len(text)) for offset in requested):
        raise DocumentWireError
    text = text.replace("\r", "\n").replace("\f", "\n")
    text = "".join(
        " " if char != "\n" and unicodedata.category(char) == "Cc" else char for char in text
    )
    normalized = unicodedata.normalize("NFC", text)
    result = re.sub(r"\n+", "\n", normalized).strip()
    if not requested:
        return result, ()

    boundaries = range(1, len(text) + 1) if normalized == text else _compositions(text, normalized)
    left = len(normalized) - len(normalized.lstrip())
    right = len(normalized.rstrip())
    positions: dict[int, int] = {}
    pending = sorted(set(requested), reverse=True)
    length = 0
    for index, boundary in enumerate(boundaries):
        while pending and pending[-1] < boundary:
            positions[pending.pop()] = length
        if not pending:
            break
        if left <= index < right and not (index and normalized.startswith("\n\n", index - 1)):
            length += 1
    return result, tuple(positions.get(offset, length) for offset in requested)


class _Totals:
    """Accumulate the reader's closing record and independently recount it on assembly."""

    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()
        self.tables: set[int] = set()
        self.notes: set[int] = set()
        self.story = ""

    def add(self, record: Record) -> None:
        if isinstance(record, Story):
            self.story = record.name
            if record.name == "slide":
                self.counts["slides"] += 1
                self.counts["hidden_slides"] += record.hidden
            elif record.name == "notes":
                self.counts["notes_pages"] += 1
            self.tables.clear()
            self.notes.clear()
            return
        if not isinstance(record, Block | StoryEnd):
            return
        for item in fields(_Skipped if isinstance(record, Block) else _StoryCounts):
            self.counts[item.name] += getattr(record, item.name)
        if isinstance(record, StoryEnd) and self.story in _NOTE_STORIES:
            self.counts[self.story] += len(self.notes) + len(record.empty_notes)
        elif isinstance(record, Block):
            if record.ordinal is not None:
                self.notes.add(record.ordinal)
            if record.table is not None and record.table not in self.tables:
                self.tables.add(record.table)
                self.counts["tables"] += 1
            self.counts[record.type + "s"] += 1
            self.counts["insertions"] += len(record.inserted)
            # Count a move at its destination. Its source mark describes the same move.
            self.counts["moves"] += len(record.moved)
            self.counts["hidden"] += len(record.hidden)
            self.counts["textboxes"] += record.textbox
            self.counts["numbered"] += record.numbered
            self.counts["numbers"] += len(record.numbers)
            self.counts["numbers_not_computed"] += record.uncomputed
            self.counts["custom_marks"] += sum(ref.custom for ref in record.references)
            self.counts["outline_only"] += record.outline_only
            for mark in record.marks:
                if mark.kind == "comment":
                    self.counts["comments"] += 1
                    self.counts["unreferenced_comments"] += mark.unreferenced
                elif mark.kind == "deleted":
                    self.counts["deletions"] += 1


@dataclass(slots=True)
class _Budget:
    ceiling_bytes: int
    wire_bytes: int = 0
    text_bytes: int = 0

    def charge_wire(self, size: int) -> None:
        self.wire_bytes += size
        if self.wire_bytes > self.ceiling_bytes:
            raise LimitExceeded("written")

    @staticmethod
    def _size(text: str) -> int:
        if NOTE_PLACEHOLDER in text:
            raise DocumentWireError
        return len(text.encode())

    def charge_text(self, record: Record) -> None:
        if isinstance(record, Block):
            self.text_bytes += self._size(record.text)
            self.text_bytes += sum(self._size(cell) for cell in record.cells)
            for mark in record.marks:
                self.text_bytes += self._size(mark.text)
                self.text_bytes += self._size(mark.author or "") + self._size(mark.date or "")
            if self.text_bytes > self.ceiling_bytes:
                raise LimitExceeded("written")


class DocumentWriter:
    """Write one line at a time, holding both byte ceilings before each write."""

    def __init__(self, output: BinaryIO, ceiling_bytes: int) -> None:
        self._output = output
        self._budget = _Budget(ceiling_bytes)
        self._totals = _Totals()

    def closing(self) -> Closing:
        return Closing(**self._totals.counts)

    def write(self, record: Record) -> None:
        self._budget.charge_text(record)
        line = (json.dumps(
            {"kind": record.kind, **asdict(record)}, ensure_ascii=False, separators=(",", ":"),
        ) + "\n").encode("utf-8")
        self._budget.charge_wire(len(line))
        self._totals.add(record)
        self._output.write(line)


def _offset(value: int, length: int) -> bool:
    return _natural(value) and value <= length


def _line(text: str) -> bool:
    return isinstance(text, str) and "\n" not in text and text == block_text(text)[0]


def _check_mark(mark: Mark, length: int) -> None:
    if not (
        mark.kind in MARK_KINDS and _line(mark.text) and _offset(mark.offset, length)
        and (mark.author is None or _line(mark.author))
        and (mark.date is None or _line(mark.date))
        and type(mark.unreferenced) is bool
    ):
        raise DocumentWireError
    if mark.kind != "comment" and (mark.end is not None or mark.unreferenced):
        raise DocumentWireError
    if mark.end is not None and (
        mark.unreferenced or not _offset(mark.end, length) or mark.end < mark.offset
    ):
        raise DocumentWireError


def _check_block(block: Block) -> None:
    if not (
        block.type in BLOCK_TYPES
        and _natural(block.uncomputed)
        and isinstance(block.text, str) and block.text == block_text(block.text)[0]
        and all(isinstance(cell, str) and cell == table.cell_text(cell) for cell in block.cells)
        and (block.text or any(block.cells) or block.marks)
        and all(type(flag) is bool for flag in (block.textbox, block.numbered, block.outline_only))
        and all(_natural(getattr(block, item.name)) for item in fields(_Skipped))
    ):
        raise DocumentWireError
    if block.type == "heading":
        if block.level is None or not _natural(block.level) or block.level > 9 or block.outline_only:
            raise DocumentWireError
    elif block.level is not None:
        raise DocumentWireError
    if block.type == "row":
        if block.text or not block.cells or not _positive(block.table) or not _positive(block.row):
            raise DocumentWireError
        length = sum(map(len, block.cells)) + len(block.cells) - 1
    else:
        if block.cells or block.table is not None or block.row is not None:
            raise DocumentWireError
        length = len(block.text)
    previous = 0
    for start, end in block.numbers:
        if not (_natural(start) and _natural(end) and previous <= start < end <= length):
            raise DocumentWireError
        previous = end
    for ranges in (block.inserted, block.moved, block.hidden):
        for start, end in ranges:
            if not (_natural(start) and _natural(end) and start < end <= length):
                raise DocumentWireError
    for mark in block.marks:
        _check_mark(mark, length)
    for ref in block.references:
        if not (
            ref.story in _NOTE_STORIES and _positive(ref.ordinal) and _offset(ref.offset, length)
            and type(ref.custom) is bool
        ):
            raise DocumentWireError


def _array(value: object) -> list[Any]:
    if not isinstance(value, list):
        raise DocumentWireError
    return value


def _decode(line: bytes) -> Record:
    data = json.loads(line.decode("utf-8"))
    kind = data.pop("kind")
    if kind == Header.kind:
        header = Header(**data)
        if type(data["version"]) is not int or header.version != DOCUMENT_WIRE_VERSION:
            raise DocumentWireError
        first = header.first_slide_number
        if data["form"] == "document" and first is None:
            return header
        if header.form == "presentation" and first is not None and _natural(first) and first <= 9999:
            return header
    elif kind == Story.kind:
        story = Story(**data)
        if type(story.hidden) is not bool or (story.hidden and story.name != "slide"):
            raise DocumentWireError
        if story.name in _SLIDE_STORIES:
            if _positive(story.position):
                return story
        elif story.name in STORIES and story.position is None:
            return story
    elif kind == Block.kind:
        for key in ("inserted", "moved", "hidden", "numbers"):
            data[key] = tuple(tuple(_array(span)) for span in _array(data[key]))
        data["cells"] = tuple(_array(data["cells"]))
        data["marks"] = tuple(Mark(**item) for item in _array(data["marks"]))
        references = _array(data["references"])
        if any("custom" not in item for item in references):
            raise DocumentWireError
        data["references"] = tuple(Reference(**item) for item in references)
        if "uncomputed" not in data:
            raise DocumentWireError
        block = Block(**data)
        _check_block(block)
        return block
    elif kind == StoryEnd.kind:
        data["empty_notes"] = tuple(_array(data["empty_notes"]))
        end = StoryEnd(**data)
        if (
            all(_natural(value) for key, value in data.items() if key != "empty_notes")
            and all(_positive(note) for note in end.empty_notes)
            and len(set(end.empty_notes)) == len(end.empty_notes)
        ):
            return end
    elif (
        kind == Closing.kind and data.keys() == {item.name for item in fields(Closing)}
        and all(_natural(value) for value in data.values())
    ):
        return Closing(**data)
    raise DocumentWireError


def _records(source: BinaryIO, ceiling_bytes: int) -> Iterator[Record]:
    budget = _Budget(ceiling_bytes)
    while line := source.readline(ceiling_bytes - budget.wire_bytes + 1):
        budget.charge_wire(len(line))
        if not line.endswith(b"\n"):
            raise DocumentWireError
        try:
            record = _decode(line)
            budget.charge_text(record)
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
            raise DocumentWireError from None
        yield record


def _check_order(form: str, previous: Story | None, story: Story) -> None:
    if form == "document":
        if story.name not in STORIES:
            raise DocumentWireError
        if previous and STORIES.index(story.name) <= STORIES.index(previous.name):
            raise DocumentWireError
        return
    if previous and previous.name == "furniture":
        raise DocumentWireError
    if story.name == "furniture":
        return
    position = previous.position if previous else 0
    if story.name == "slide":
        if position is None or story.position != position + 1:
            raise DocumentWireError
    elif (
        previous is None or story.position != position
        or _SLIDE_STORIES.index(story.name) <= _SLIDE_STORIES.index(previous.name)
    ):
        raise DocumentWireError


def _check_presentation_block(story: Story, block: Block, index: int) -> None:
    if block.inserted or block.moved or block.textbox or block.numbered or block.outline_only:
        raise DocumentWireError
    if block.marks and story.name != "comments":
        raise DocumentWireError
    if story.name == "comments" and (
        index or block.type != "paragraph" or block.text or not block.marks
        or any(mark.kind != "comment" or mark.offset or mark.end is not None or mark.unreferenced
               for mark in block.marks)
    ):
        raise DocumentWireError


def assemble(source: BinaryIO, ceiling_bytes: int) -> Document:
    """Check story order, block shapes, note references and closing sums for the form."""
    records = _records(source, ceiling_bytes)
    header = next(records, None)
    if not isinstance(header, Header):
        raise DocumentWireError
    totals = _Totals()
    stories: list[StoryBlocks] = []
    pending: set[tuple[str, int]] = set()
    previous = None
    for record in records:
        if isinstance(record, Closing):
            if pending or record != Closing(**totals.counts) or next(records, None) is not None:
                raise DocumentWireError
            return Document(tuple(stories), record, header.form, header.first_slide_number)
        if not isinstance(record, Story):
            raise DocumentWireError
        _check_order(header.form, previous, record)
        previous = record
        totals.add(record)
        blocks: list[Block] = []
        for line in records:
            if isinstance(line, StoryEnd):
                if record.name == "comments" and not blocks:
                    raise DocumentWireError
                if not blocks and record.name not in ("slide", "notes") and line == StoryEnd():
                    raise DocumentWireError
                if line.empty_notes and record.name not in _NOTE_STORIES:
                    raise DocumentWireError
                if totals.notes.intersection(line.empty_notes):
                    raise DocumentWireError
                for ordinal in line.empty_notes:
                    pending.discard((record.name, ordinal))
                totals.add(line)
                stories.append(StoryBlocks(record.name, tuple(blocks), line, record.position, record.hidden))
                break
            if not isinstance(line, Block):
                raise DocumentWireError
            if header.form == "presentation":
                _check_presentation_block(record, line, len(blocks))
            if record.name in _NOTE_STORIES:
                if not _positive(line.ordinal):
                    raise DocumentWireError
                pending.discard((record.name, line.ordinal))
            elif line.ordinal is not None:
                raise DocumentWireError
            if line.references and record.name != "body":
                raise DocumentWireError
            pending.update((ref.story, ref.ordinal) for ref in line.references)
            totals.add(line)
            blocks.append(line)
        else:
            raise DocumentWireError
    raise DocumentWireError
