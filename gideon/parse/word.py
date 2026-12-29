"""Stream WordprocessingML stories from an Office Open XML package into the document wire."""

import zipfile
from dataclasses import dataclass, field, replace
from itertools import accumulate, groupby
from pathlib import Path
from typing import Final, Literal

from . import docwire, table, word_styles
from .limits import WORD_OUTPUT_BYTES, Limits, ReaderRefusal
from .package import ElementPath, Package, PackageError, related

# exempt: the two Office relationship namespaces and Word's four main part types.
_REL_NAMESPACES: Final = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "http://purl.oclc.org/ooxml/officeDocument/relationships",
)
_MAIN_TYPES: Final = frozenset({
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.template.main+xml",
    "application/vnd.ms-word.document.macroEnabled.main+xml",
    "application/vnd.ms-word.template.macroEnabledTemplate.main+xml",
})

# exempt: the markup compatibility and Office Math namespaces and the run separators.
_MC: Final = "http://schemas.openxmlformats.org/markup-compatibility/2006"
_MATH: Final = (
    "http://schemas.openxmlformats.org/officeDocument/2006/math",
    "http://purl.oclc.org/ooxml/officeDocument/math",
)
# exempt: Word's co-authoring and shape namespaces and the change elements' meanings.
_W14: Final = "http://schemas.microsoft.com/office/word/2010/wordml"
_WPS: Final = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
_UNDERSTOOD: Final = frozenset((*word_styles.WORD_NAMESPACES, *_MATH, _MC, _W14, _WPS))
_OLD_PROPERTIES: Final = frozenset({
    "pPrChange", "rPrChange", "sectPrChange", "tblPrChange", "tblPrExChange",
    "trPrChange", "tcPrChange", "tblGridChange",
})
_REVISIONS: Final = {"ins": "inserted", "moveTo": "moved", "del": "deleted", "moveFrom": "moved_from"}
_COMMENTS: Final = frozenset({"commentRangeStart", "commentRangeEnd", "commentReference"})
_NOTES: Final = {"footnoteReference": "footnotes", "endnoteReference": "endnotes"}
# The stories whose comment anchors are placed: the body and both notes stories.
_COMMENTED: Final = frozenset({"document", "footnotes", "endnotes"})
_SEPARATORS: Final = {"tab": " ", "ptab": " ", "br": "\n", "cr": "\n", "noBreakHyphen": "-"}


class _Stories:
    """Defer the opening line until a block or a reported omission needs it."""

    def __init__(self, writer: docwire.DocumentWriter) -> None:
        self.writer = writer
        self.pending: docwire.Story | None = None
        self.blocks = 0

    def write(self, record: docwire.Story | docwire.Block | docwire.StoryEnd) -> None:
        if isinstance(record, docwire.Story):
            self.pending = record
            return
        if self.pending is not None:
            opening, self.pending = self.pending, None
            if record == docwire.StoryEnd():
                return
            self.writer.write(opening)
        if isinstance(record, docwire.Block):
            self.blocks += 1
        self.writer.write(record)


def _line(value: str) -> str:
    return docwire.block_text(value)[0].replace("\n", " ")


@dataclass(frozen=True, slots=True)
class _Change:
    kind: str
    identifier: str | None = field(default=None, repr=False)
    author: str | None = field(default=None, repr=False)
    date: str | None = field(default=None, repr=False)

    @property
    def removed(self) -> bool:
        return self.kind in ("deleted", "moved_from")

    def mark(self, text: str, offset: int) -> docwire.Mark:
        return docwire.Mark("moved" if self.kind == "moved_from" else self.kind, _line(text), offset,
                            self.author, self.date)


@dataclass(frozen=True, slots=True)
class _Point:
    tag: str
    identifier: str = field(repr=False)
    offset: int = 0


@dataclass(frozen=True, slots=True)
class _Piece:
    text: str = field(repr=False)
    region: Literal["current", "result"] | _Change | _Point
    hidden: bool = False

    @property
    def current(self) -> str:
        return "" if isinstance(self.region, _Change) and self.region.removed else self.text


@dataclass(frozen=True, slots=True)
class _Content:
    """Text and its normalized, block-relative changes and reference points."""

    text: str = field(repr=False)
    inserted: tuple[tuple[int, int], ...] = ()
    moved: tuple[tuple[int, int], ...] = ()
    marks: tuple[docwire.Mark, ...] = ()
    points: tuple[_Point, ...] = ()
    hidden: tuple[tuple[int, int], ...] = ()


def _join(parts: list[_Content], separator: str) -> _Content:
    """Translate normalized paragraph ranges into a cell, or cells into a row."""
    pieces: list[str] = []
    inserted: list[tuple[int, int]] = []
    moved: list[tuple[int, int]] = []
    marks: list[docwire.Mark] = []
    points: list[_Point] = []
    hidden: list[tuple[int, int]] = []
    offset = 0
    for part in parts:
        # Empty cells occupy columns. A paragraph of marks alone adds no space.
        if pieces and (separator == "\t" or part.text):
            pieces.append(separator)
            offset += len(separator)
        inserted.extend((left + offset, right + offset) for left, right in part.inserted)
        hidden.extend((left + offset, right + offset) for left, right in part.hidden)
        moved.extend((left + offset, right + offset) for left, right in part.moved)
        marks.extend(replace(mark, offset=mark.offset + offset) for mark in part.marks)
        points.extend(replace(point, offset=point.offset + offset) for point in part.points)
        if part.text or separator == "\t":
            pieces.append(part.text)
            offset += len(part.text)
    return _Content("".join(pieces), tuple(inserted), tuple(moved), tuple(marks), tuple(points), tuple(hidden))


class _Runs:
    """Collect one paragraph at a time. A complex field can span many paragraphs."""

    def __init__(self) -> None:
        self.fields: list[Literal["instruction", "result"]] = []
        self.changes: list[tuple[int, _Change]] = []
        self.pieces: list[_Piece] = []
        self.hidden = False

    def boundary(self, kind: str) -> None:
        if kind == "begin":
            self.fields.append("instruction")
        elif self.fields and kind == "separate":
            # An inner result in an outer instruction is still instruction.
            if len(self.fields) == 1 or self.fields[-2] != "instruction":
                self.fields[-1] = "result"
        elif self.fields and kind == "end":
            self.fields.pop()

    def append(self, value: str, *, deleted: bool = False) -> None:
        region = self.fields[-1] if self.fields else "current"
        if region == "instruction":
            return
        change = self.changes[-1][1] if self.changes else None
        if deleted and (change is None or not change.removed):
            change = _Change("deleted")
        self.pieces.append(_Piece(value, change or region, self.hidden))

    def point(self, tag: str, identifier: str) -> None:
        if self.fields and self.fields[-1] == "instruction":
            return
        if self.changes and self.changes[-1][1].removed:
            return
        self.pieces.append(_Piece("", _Point(tag, identifier)))

    def compose(self) -> tuple[str, tuple[int, ...]]:
        """Carry the shared end and start between adjacent pieces through normalization."""
        boundaries = accumulate((len(piece.current) for piece in self.pieces), initial=0)
        return docwire.block_text("".join(piece.current for piece in self.pieces), boundaries)

    def content(self) -> _Content:
        text, boundaries = self.compose()
        hidden: list[tuple[int, int]] = []
        for index, piece in enumerate(self.pieces):
            left, right = boundaries[index], boundaries[index + 1]
            if piece.hidden and left < right:
                if hidden and hidden[-1][1] == left:
                    left, _ = hidden.pop()
                hidden.append((left, right))
        inserted: list[tuple[int, int]] = []
        moved: list[tuple[int, int]] = []
        marks: list[docwire.Mark] = []
        points: list[_Point] = []
        index = 0
        for region, pieces in groupby(self.pieces, key=lambda piece: piece.region):
            start = boundaries[index]
            group = list(pieces)
            index += len(group)
            if isinstance(region, _Point):
                points.append(replace(region, offset=start))
                continue
            if not isinstance(region, _Change):
                continue
            end = boundaries[index]
            if region.removed:
                # Removed white space alone leaves no words to label.
                mark = region.mark("".join(piece.text for piece in group), start)
                if mark.text:
                    marks.append(mark)
            elif start < end:
                spans = inserted if region.kind == "inserted" else moved
                spans.append((start, end))
        return _Content(text, tuple(inserted), tuple(moved), tuple(marks), tuple(points), tuple(hidden))


@dataclass(frozen=True, slots=True)
class _Counts:
    pictures: int = 0
    symbols: int = 0
    nested_tables: int = 0
    cell_changes: int = 0
    placeholders: int = 0
    parts_not_imported: int = 0

    def end(self, empty_notes: tuple[int, ...] = ()) -> docwire.StoryEnd:
        return docwire.StoryEnd(
            pictures=self.pictures, symbols=self.symbols, nested_tables=self.nested_tables,
            cell_changes=self.cell_changes, placeholders=self.placeholders,
            parts_not_imported=self.parts_not_imported, empty_notes=empty_notes,
        )

    def __add__(self, other: "_Counts") -> "_Counts":
        return _Counts(
            self.pictures + other.pictures,
            self.symbols + other.symbols,
            self.nested_tables + other.nested_tables,
            self.cell_changes + other.cell_changes,
            self.placeholders + other.placeholders,
            self.parts_not_imported + other.parts_not_imported,
        )


@dataclass(frozen=True, slots=True)
class _Note:
    blocks: tuple[docwire.Block, ...]
    skipped: _Counts


class _Links:
    """Place marks once per comment and number notes on first use, separately by story."""

    def __init__(self) -> None:
        self.comments: dict[str, docwire.Mark] = {}
        self.ordinals: dict[str, dict[str, int]] = {story: {} for story in _NOTES.values()}

    def place(self, block: docwire.Block, points: tuple[_Point, ...]) -> docwire.Block:
        if not points:
            return block
        starts = {point.identifier for point in points if point.tag == "commentRangeStart"}
        ends = {point.identifier: point.offset for point in points if point.tag == "commentRangeEnd"}
        marks = list(block.marks)
        references: list[docwire.Reference] = []
        for point in points:
            if point.tag in _NOTES:
                story = _NOTES[point.tag]
                order = self.ordinals[story]
                ordinal = order.setdefault(point.identifier, len(order) + 1)
                references.append(docwire.Reference(story, ordinal, point.offset))
            elif point.tag == "commentRangeStart" or (
                point.tag == "commentReference" and point.identifier not in starts
            ):
                mark = self.comments.pop(point.identifier, None)
                if mark is not None:
                    end = ends.get(point.identifier) if point.tag == "commentRangeStart" else None
                    marks.append(replace(mark, offset=point.offset, end=end))
        marks.sort(key=lambda mark: mark.offset)
        return replace(block, marks=tuple(marks), references=tuple(references))

    def finish(self, block: docwire.Block) -> docwire.Block:
        """Only after the last body block are all unreferenced comments known."""
        if not self.comments:
            return block
        offset = len("\t".join(block.cells)) if block.cells else len(block.text)
        extra = (replace(mark, offset=offset, unreferenced=True) for mark in self.comments.values())
        return replace(block, marks=(*block.marks, *extra))


class _Body:
    """Keep the active paragraph and, inside a table, the enclosing top-level row."""

    def __init__(self, writer: _Stories, styles: word_styles.Styles, *, root: str = "document") -> None:
        self.writer = writer
        self.styles = styles
        self.root = root
        self.element = "body" if root == "document" else root.removesuffix("s")
        self.furniture: dict[str, str] = {}
        self.boxes: list[docwire.Block] = []
        self.following: list[docwire.Block] = []
        self.has_box = self.has_picture = False
        self.numbered: bool | None = None
        self.row_numbered = False
        self.character: str | None = None
        self.inherited_hidden = False
        self.vanish: bool | None = None
        self.links = _Links()
        self.identifier = ""
        self.comment: _Change | None = None
        self.blocks: list[docwire.Block] = []
        self.notes: dict[str, _Note] = {}
        self.prefix = ""
        self.stack: list[str | None] = []
        self.started = False
        self.table = 0
        self.table_count = 0
        self.row = 0
        self.depth = 0
        self.cells: list[_Content] = []
        self.paragraphs: list[_Content] = []
        self.join_next = False
        self.row_change: tuple[int, _Change] | None = None
        self.former: list[str] = []
        self.last: docwire.Block | None = None
        self.deleted_rows: list[docwire.Mark] = []
        self.row_counts = _Counts()
        self.skipped = _Counts()
        self.paragraph_counts = _Counts()
        self.style: str | None = None
        self.outline: str | None = None
        self.runs = _Runs()
        self.range_starts: list[str] = []
        self.understood: set[str] = set()
        self.bindings: list[tuple[int, str, bool]] = []

    def namespace(self, prefix: str | None, uri: str | None) -> None:
        """Remember which required prefixes resolve to a supported namespace in this scope."""
        if prefix is None:
            return
        self.bindings.append((len(self.stack), prefix, prefix in self.understood))
        if uri in _UNDERSTOOD:
            self.understood.add(prefix)
        else:
            self.understood.discard(prefix)

    def start(self, path: ElementPath, attrs: dict[str, str]) -> None:
        if len(path) == 1:
            self.prefix = path[0].removesuffix(self.root)
            self.stack.append("body" if self.root in ("hdr", "ftr") else self.root)
            return
        self.stack.append(self._context(path[-1], attrs))

    def _context(self, name: str, attrs: dict[str, str]) -> str | None:
        parent = self.stack[-1]
        if parent is None:
            return None
        uri, _, tag = name.rpartition("}")
        if parent == "AlternateContent":
            required = attrs.get("Requires", "").split()
            supported = tag == "Choice" and bool(required) and self.understood.issuperset(required)
            if uri == _MC and (supported or tag == "Fallback"):
                # Consume this selection. All later siblings inherit the ignored context.
                self.stack[-1] = None
                return self.stack[-2]
            return None
        if uri == _MC and tag == "AlternateContent":
            return tag
        if parent == "drawing":
            if tag == "txbxContent":
                self.has_box = True
                return "box"
            if tag in ("pic", "imagedata", "blip", "chart", "relIds"):
                self.has_picture = True
            return parent
        if uri == _W14:
            if tag not in ("conflictIns", "conflictDel"):
                return None
            tag = "ins" if tag == "conflictIns" else "del"
        if uri == _W14 or name.startswith(self.prefix):
            if tag in _OLD_PROPERTIES:
                return None
            if tag in _REVISIONS and parent in ("body", "tc", "tbl", "tr", "p", "r", "math", "display"):
                change = self._change(_REVISIONS[tag], attrs)
                if self.runs.changes and self.runs.changes[-1][1].removed:
                    change = self.runs.changes[-1][1]
                self.runs.changes.append((len(self.stack), change))
                return parent
            return self._enter(parent, tag, attrs)
        if uri in _MATH:
            return self._math(parent, tag)
        return None

    def _math(self, parent: str, tag: str) -> str | None:
        if parent in ("body", "tc") and tag in ("oMathPara", "oMath"):
            self._begin_paragraph()
            return "display"
        if parent in ("p", "r", "display", "math"):
            return "t" if tag == "t" else "math"
        return None

    def _begin_paragraph(self) -> None:
        if not self.join_next:
            self.style = self.outline = None
            self.numbered = None
            self.inherited_hidden = self.styles.hidden(None, None)
            self.runs.pieces.clear()
            self.paragraph_counts = _Counts()
        self.runs.hidden = self.inherited_hidden
        self.join_next = False
        for identifier in self.range_starts:
            self.runs.point("commentRangeStart", identifier)
        self.range_starts.clear()

    def _change(self, kind: str, attrs: dict[str, str]) -> _Change:
        author = attrs.get(self.prefix + "author")
        date = attrs.get(self.prefix + "date")
        return _Change(
            kind, attrs.get(self.prefix + "id"), _line(author) if author else None, _line(date) if date else None,
        )

    def _enter(self, parent: str, tag: str, attrs: dict[str, str]) -> str | None:
        """Return the child context. An ignored subtree inherits None throughout."""
        if parent == self.root and tag == self.element:
            if tag == "body":
                if self.started:
                    raise PackageError("duplicate Word body")
                self.started = True
                self.writer.write(docwire.Story("body"))
            else:
                if tag != "comment" and attrs.get(self.prefix + "type", "normal") != "normal":
                    return None
                self.identifier = attrs[self.prefix + "id"]
                self.runs.fields.clear()
                if tag == "comment":
                    self.comment = self._change("comment", attrs)
            return "body"
        elif parent in ("body", "pPr") and tag == "sectPr":
            return tag
        elif parent == "sectPr" and tag in ("headerReference", "footerReference"):
            if self.root == "document":
                for uri in _REL_NAMESPACES:
                    identifier = attrs.get(uri + "}id")
                    if identifier is not None:
                        self.furniture.setdefault(identifier, tag.removesuffix("Reference"))
            return None
        elif tag in ("altChunk", "subDoc"):
            self.skipped += _Counts(parts_not_imported=1)
            return None
        elif parent == "sdtPr" and tag == "showingPlcHdr":
            if word_styles.enabled(attrs.get(self.prefix + "val")):
                self.stack[-2] = None
                self.skipped += _Counts(placeholders=1)
            return None
        elif parent == "sdt" and tag == "sdtPr":
            return tag
        elif parent == "sdt":
            return self.stack[-2] if tag == "sdtContent" else None
        elif tag in ("customXml", "smartTag"):
            return parent
        elif tag == "sdt":
            return tag
        elif parent in ("body", "tc") and tag == "tbl":
            self._finish_join()
            if self.depth:
                self.row_counts += _Counts(nested_tables=1)
            else:
                self.table_count += 1
                self.table = self.table_count
                self.row = 0
            self.depth += 1
        elif parent == "tbl" and tag == "tr":
            if self.depth == 1:
                self.row += 1
        elif parent == "tr" and tag == "tc":
            return tag
        elif parent in ("body", "tc") and tag == "p":
            self._begin_paragraph()
        elif parent == "p" and tag in ("hyperlink", "dir", "bdo", "fldSimple"):
            return parent
        elif parent == "p" and tag in ("pPr", "r"):
            if tag == "r":
                self.character = None
                self.vanish = None
                self.runs.hidden = self.inherited_hidden
            return tag
        elif parent == "rPr":
            if tag == "rStyle":
                self.character = attrs.get(self.prefix + "val")
            elif tag == "vanish":
                self.vanish = word_styles.enabled(attrs.get(self.prefix + "val"))
            return None
        elif parent == "pPr":
            if tag == "numPr":
                self.numbered = True
                return tag
            if tag == "pStyle":
                self.style = attrs[self.prefix + "val"]
            elif tag == "outlineLvl":
                self.outline = attrs[self.prefix + "val"]
            elif tag == "rPr":
                return "paragraphMark"
            return None
        elif parent == "numPr" and tag == "numId":
            self.numbered = attrs.get(self.prefix + "val") != "0"
            return None
        elif parent == "paragraphMark":
            if tag in ("del", "moveFrom"):
                self.join_next = True
            return None
        elif (parent, tag) in (("tr", "trPr"), ("tc", "tcPr")):
            return tag
        elif parent == "trPr" and tag == "del" and self.row_change is None:
            self.row_change = (self.depth, self._change("deleted", attrs))
            return None
        elif parent == "tcPr" and tag in ("cellDel", "cellIns", "cellMerge"):
            self.row_counts += _Counts(cell_changes=1)
            return None
        elif parent in ("body", "tc", "tbl", "tr") and tag == "commentRangeStart":
            # A range can open between paragraphs, before the next run collector starts.
            if self.root in _COMMENTED:
                self.range_starts.append(attrs[self.prefix + "id"])
            return None
        elif parent in ("p", "r") and (tag in _COMMENTS or tag in _NOTES):
            # A note may carry a comment; only the body refers to notes.
            if self.root == "document" or (tag in _COMMENTS and self.root in _COMMENTED):
                self.runs.point(tag, attrs[self.prefix + "id"])
            return None
        elif parent in ("p", "r") and tag in ("drawing", "pict"):
            self.has_box = self.has_picture = False
            return "drawing"
        elif parent in ("p", "r") and tag in ("object", "contentPart"):
            self.paragraph_counts += _Counts(pictures=1)
            return None
        elif parent == "r":
            if tag in ("t", "delText", "ruby", "rPr"):
                return tag
            if tag == "fldChar":
                self.runs.boundary(attrs[self.prefix + "fldCharType"])
            elif tag == "sym":
                self.paragraph_counts += _Counts(symbols=1)
            elif tag in _SEPARATORS:
                self.runs.append(_SEPARATORS[tag])
            return None
        elif parent == "ruby" and tag == "rubyBase":
            return "p"
        else:
            return None
        return tag

    def characters(self, path: ElementPath, value: str) -> None:
        context = self.stack[-1]
        if context in ("t", "delText"):
            self.runs.append(value, deleted=context == "delText")

    def end(self, path: ElementPath) -> None:
        context = self.stack.pop()
        if self.runs.changes and self.runs.changes[-1][0] == len(self.stack):
            self.runs.changes.pop()
        while self.bindings and self.bindings[-1][0] == len(self.stack):
            _, prefix, understood = self.bindings.pop()
            if understood:
                self.understood.add(prefix)
            else:
                self.understood.discard(prefix)
        if context == "drawing" and path[-1] in (self.prefix + "drawing", self.prefix + "pict"):
            if not self.has_box or self.has_picture:
                self.paragraph_counts += _Counts(pictures=1)
            return
        if context == "display" and path[-1].rpartition("}")[0] in _MATH:
            self._paragraph()
            return
        if context == "body" and (not self.stack or path[-1] == self.prefix + self.element):
            self._finish_story()
            return
        if context is None or path[-1] != self.prefix + context:
            return
        if context == "pPr":
            self.inherited_hidden = self.styles.hidden(self.style, None)
        elif context == "rPr":
            if self.vanish is not None:
                self.runs.hidden = self.vanish
            elif self.character is not None:
                self.runs.hidden = self.styles.hidden(self.style, self.character)
        elif context == "p":
            self._paragraph()
        elif context == "tc":
            self._finish_join()
            if self.depth == 1:
                cell = _join(self.paragraphs, " ")
                self.cells.append(replace(cell, text=table.cell_text(cell.text)))
                self.paragraphs.clear()
        elif context == "tr":
            if self.row_change is not None and self.depth == self.row_change[0]:
                self._deleted_row(self.row_change[1])
                self.row_change = None
                self.former.clear()
            elif self.depth == 1:
                self._row()
        elif context == "tbl":
            self.depth -= 1
            if not self.depth:
                self._attach_rows()

    def _finish_story(self) -> None:
        self._finish_join()
        if self.deleted_rows:
            self._write(docwire.Block("paragraph"))
        if self.root == "document":
            if self.following:
                # Keep the final box block available for unreferenced comments.
                tail = self.following.pop()
                self._flush()
                self.last = tail
            if self.last is not None or self.links.comments:
                self.writer.write(self.links.finish(self.last or docwire.Block("paragraph")))
            self.writer.write(self.skipped.end())
            return
        self._flush()
        if self.element in ("comment", "footnote", "endnote"):
            if self.comment is not None:
                text = " ".join(piece for block in self.blocks for piece in block.cells or (block.text,) if piece)
                mark = self.comment.mark(text, 0)
                if mark.text:
                    if self.identifier in self.links.comments:
                        raise PackageError("duplicate Word comment")
                    self.links.comments[self.identifier] = mark
            else:
                if self.identifier in self.notes:
                    raise PackageError("duplicate Word note")
                self.notes[self.identifier] = _Note(tuple(self.blocks), self.skipped)
            self.blocks.clear()
            self.skipped = _Counts()

    def _finish_join(self) -> None:
        """A final paragraph cannot join across a cell, table or story boundary."""
        if self.join_next:
            self.join_next = False
            self._paragraph()

    def _paragraph(self) -> None:
        if self.join_next:
            return
        if self.row_change is not None:
            former = _line("".join(piece.text for piece in self.runs.pieces))
            if former:
                self.former.append(former)
            self.row_counts += self.paragraph_counts
            return
        content = self.runs.content()
        numbered = self.styles.numbered(self.style) if self.numbered is None else self.numbered
        if self.depth:
            self.row_numbered |= numbered
            # A cell's counts ride its row, which settles them if it writes no block.
            self.row_counts += self.paragraph_counts
            if content.text or content.marks or content.points:
                self.paragraphs.append(content)
            return
        level, outline_only = self.styles.heading(self.style, self.outline)
        block = self.links.place(docwire.Block(
            "heading" if level is not None else "paragraph", content.text, level=level, outline_only=outline_only,
            numbered=numbered,
            inserted=content.inserted, moved=content.moved, hidden=content.hidden, marks=content.marks,
            pictures=self.paragraph_counts.pictures, symbols=self.paragraph_counts.symbols,
        ), content.points)
        self._anchor(block, self.paragraph_counts)

    def _anchor(self, block: docwire.Block, counts: _Counts) -> None:
        if block.text or any(block.cells) or block.marks:
            self._write(block)
            self.following, self.boxes = self.boxes, []
        else:
            self.skipped += counts
            for box in self.boxes:
                self._write(box)
            self.boxes.clear()

    def _attach_rows(self) -> None:
        if self.deleted_rows and self.last is not None and self.last.table == self.table:
            self.last = replace(self.last, marks=(*self.last.marks, *self.deleted_rows))
            self.deleted_rows.clear()

    def _flush(self) -> None:
        if self.last is None:
            return
        if self.root in ("document", "hdr", "ftr"):
            self.writer.write(self.last)
            for block in self.following:
                self.writer.write(block)
        else:
            self.blocks.append(self.last)
            self.blocks.extend(self.following)
        self.last = None
        self.following.clear()

    def _write(self, block: docwire.Block) -> None:
        self._attach_rows()
        self._flush()
        if self.deleted_rows:
            # A table that starts with deleted rows has no preceding row to receive them.
            block = replace(block, marks=(*self.deleted_rows, *block.marks))
            self.deleted_rows.clear()
        self.last = block

    def _deleted_row(self, change: _Change) -> None:
        former = " ".join(self.former)
        if self.depth > 1:
            # A nested row is part of the holding cell, so keep the mark there too.
            if former:
                self.paragraphs.append(_Content("", marks=(change.mark(former, 0),)))
            return
        offset = len("\t".join(self.last.cells)) if self.last and self.last.table == self.table else 0
        if former:
            self.deleted_rows.append(change.mark(former, offset))
        self.skipped += self.row_counts
        self.row_counts = _Counts()
        self.row_numbered = False
        self.cells.clear()

    def _row(self) -> None:
        cells = tuple(cell.text for cell in self.cells)
        content = _join(self.cells, "\t")
        block = self.links.place(docwire.Block(
            "row", cells=cells, table=self.table, row=self.row,
            inserted=content.inserted, moved=content.moved, hidden=content.hidden, marks=content.marks,
            numbered=self.row_numbered, nested_tables=self.row_counts.nested_tables,
            pictures=self.row_counts.pictures, symbols=self.row_counts.symbols,
            cell_changes=self.row_counts.cell_changes,
        ), content.points)
        self._anchor(block, self.row_counts)
        self.row_counts = _Counts()
        self.row_numbered = False
        self.cells.clear()


def _read_part(package: Package, part: str, reader: _Body) -> None:
    roots = tuple(uri + "}" + reader.root for uri in word_styles.WORD_NAMESPACES)
    # Suspend the anchoring paragraph or row while collecting a box's independent blocks.
    readers = [reader]

    def start(path: ElementPath, attrs: dict[str, str]) -> None:
        active = readers[-1]
        active.start(path, attrs)
        if active.stack[-1] == "box":
            box = _Body(reader.writer, reader.styles, root="txbxContent")
            box.prefix = active.prefix
            box.understood = active.understood.copy()
            box.stack.append("body")
            box.table_count = active.table_count
            if active.runs.changes:
                # A box inside a tracked change is changed with it; depth 0 holds to the box's end.
                box.runs.changes.append((0, active.runs.changes[-1][1]))
            readers.append(box)

    def end(path: ElementPath) -> None:
        active = readers[-1]
        if len(readers) > 1 and len(active.stack) == 1:
            active.end(path)
            readers.pop()
            parent = readers[-1]
            parent.table_count = active.table_count
            parent.skipped += active.skipped
            parent.boxes.extend(replace(block, textbox=True) for block in active.blocks)
            active = parent
        active.end(path)

    def characters(path: ElementPath, value: str) -> None:
        readers[-1].characters(path, value)

    def namespace(prefix: str | None, uri: str | None) -> None:
        readers[-1].namespace(prefix, uri)

    package.namespaced_xml(part, roots, start=start, end=end, characters=characters, namespace=namespace)


def _write_notes(writer: _Stories, story: str, order: dict[str, int], notes: dict[str, _Note]) -> None:
    """Emit referenced notes first, then the rest in part order, counting even empty notes."""
    if not order.keys() <= notes.keys():
        raise PackageError("missing Word note")
    for identifier in notes:
        order.setdefault(identifier, len(order) + 1)
    writer.write(docwire.Story(story))
    empty: list[int] = []
    skipped = _Counts()
    for identifier, ordinal in order.items():
        note = notes.pop(identifier)
        skipped += note.skipped
        if not note.blocks:
            empty.append(ordinal)
        for block in note.blocks:
            writer.write(replace(block, ordinal=ordinal))
    writer.write(skipped.end(tuple(empty)))


def _document(package: Package, writer: _Stories) -> None:
    main = related(package.relationships(""), "officeDocument", namespaces=_REL_NAMESPACES)
    if main is None:
        raise PackageError("missing main document relationship")
    if package.content_type(main) not in _MAIN_TYPES:
        raise ReaderRefusal("unlisted")
    relationships = package.relationships(main, optional=True)
    part = related(relationships, "styles", namespaces=_REL_NAMESPACES)
    styles = word_styles.read(package, part) if part is not None else word_styles.Styles()
    body = _Body(writer, styles)
    comments = related(relationships, "comments", namespaces=_REL_NAMESPACES)
    if comments is not None:
        reader = _Body(writer, styles, root="comments")
        _read_part(package, comments, reader)
        body.links.comments = reader.links.comments
    # Notes are read before the body, so a comment anchored in a note is placed there and
    # only the comments no story refers to reach the body's last block.
    notes: dict[str, dict[str, _Note] | None] = {}
    for story in body.links.ordinals:
        part = related(relationships, story, namespaces=_REL_NAMESPACES)
        if part is None:
            notes[story] = None
            continue
        reader = _Body(writer, styles, root=story)
        reader.links.comments = body.links.comments
        _read_part(package, part, reader)
        notes[story] = reader.notes
    _read_part(package, main, body)
    if not body.started:
        raise PackageError("missing Word body")
    for story, order in body.links.ordinals.items():
        held = notes[story]
        if held is None and not order:
            continue
        _write_notes(writer, story, order, held or {})

    if body.furniture:
        writer.write(docwire.Story("furniture"))
        table_count = 0
        seen: set[str] = set()
        skipped = _Counts()
        for identifier, kind in body.furniture.items():
            rel = relationships.get(identifier)
            if rel is None or rel.namespace not in _REL_NAMESPACES or rel.kind != kind:
                raise PackageError("invalid Word section relationship")
            if rel.target is None:
                continue
            key = rel.target.lower()
            if key in seen:
                continue
            seen.add(key)
            furniture = _Body(writer, styles, root="hdr" if kind == "header" else "ftr")
            furniture.table_count = table_count
            _read_part(package, rel.target, furniture)
            table_count = furniture.table_count
            skipped += furniture.skipped
        writer.write(skipped.end())


def read_path(
    input_path: Path, output_path: Path, limits: Limits,
    *, ceiling_bytes: int = WORD_OUTPUT_BYTES,
) -> None:
    """Write the document wire, removing partial output on any refusal."""
    # The child enforces process limits. The wire writer charges each record.
    del limits
    try:
        with zipfile.ZipFile(input_path) as archive, output_path.open("wb") as output:
            writer = docwire.DocumentWriter(output, ceiling_bytes)
            writer.write(docwire.Header())
            stories = _Stories(writer)
            _document(Package(archive), stories)
            if not stories.blocks:
                raise ReaderRefusal("empty")
            writer.write(writer.closing())
    except BaseException:
        output_path.unlink(missing_ok=True)
        raise
