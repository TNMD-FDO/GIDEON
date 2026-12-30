"""The versioned table wire and its assembly into canonical text and offsets."""

import json
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field, replace
from itertools import pairwise
from typing import BinaryIO, ClassVar, Final

from .limits import LimitExceeded
from .textwire import EncodingFacts, facts_object, read_facts

# exempt: identity of the table wire and the stored number's plain decimal grammar.
TABLE_WIRE_VERSION: Final = 3
_STORED: Final = re.compile(r"0|-?(?:[1-9][0-9]*(?:\.[0-9]*[1-9])?|0\.[0-9]*[1-9])")
CELL_TYPES: Final = frozenset({"text", "number", "date", "time", "datetime", "boolean", "error"})
SHEET_STATES: Final = frozenset({"visible", "hidden", "very_hidden"})
_RANGE: Final = re.compile(r"([A-Z]+)([1-9][0-9]*)(?::([A-Z]+)([1-9][0-9]*))?")
_SEPARATOR: Final = "\n\n"


class TableError(ValueError):
    """The table wire could not be assembled."""


@dataclass(frozen=True, slots=True)
class Header:
    kind: ClassVar[str] = "header"
    version: int = TABLE_WIRE_VERSION
    facts: EncodingFacts | None = None


@dataclass(frozen=True, slots=True)
class Sheet:
    kind: ClassVar[str] = "sheet"
    position: int
    name: str | None = field(repr=False)
    state: str
    worksheet: bool


@dataclass(frozen=True, slots=True)
class Cell:
    column: int
    text: str = field(repr=False)
    type: str
    formula: bool = False
    stored: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class Row:
    kind: ClassVar[str] = "row"
    number: int
    hidden: bool
    cells: tuple[Cell, ...]


@dataclass(frozen=True, slots=True)
class SheetEnd:
    kind: ClassVar[str] = "sheet_end"
    merged_ranges: tuple[str, ...] = ()
    hidden_columns: tuple[int, ...] = ()
    formulas_without_cache: int = 0
    drawings_not_read: int = 0
    formats_not_rendered: int = 0


@dataclass(frozen=True, slots=True)
class Closing:
    kind: ClassVar[str] = "closing"
    sheets: int
    rows: int
    cells: int
    formulas_without_cache: int
    sheets_not_read: int
    drawings_not_read: int
    formats_not_rendered: int


Record = Header | Sheet | Row | SheetEnd | Closing


@dataclass(frozen=True, slots=True)
class CellSpan:
    column: int
    char_start: int
    char_end: int
    type: str
    formula: bool
    hidden: bool = False
    merged_range: str | None = None
    stored: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class RowSpan:
    """A row paragraph, including its leading tabs, and its valued cell spans."""

    number: int
    hidden: bool
    char_start: int
    char_end: int
    cells: tuple[CellSpan, ...]


@dataclass(frozen=True, slots=True)
class SheetSpan:
    position: int
    name: tuple[int, int] | None
    state: str
    rows: tuple[RowSpan, ...]


@dataclass(frozen=True, slots=True)
class Table:
    text: str = field(repr=False)
    sheets: tuple[SheetSpan, ...]
    counts: Closing
    facts: EncodingFacts | None = None


def cell_text(text: str) -> str:
    """Normalize a cell's text, returning the empty string for an empty cell."""

    text = unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n"))
    text = "".join(
        " " if char != "\n" and unicodedata.category(char) == "Cc" else char
        for char in text
    )
    text = re.sub(r"\n+", "\n", text)
    return text if text.strip() else ""


def _paragraph_bytes(record: Record) -> int | None:
    if isinstance(record, Sheet) and record.name is not None:
        return len(record.name.encode("utf-8"))
    if isinstance(record, Row) and record.cells:
        return record.cells[-1].column - 1 + sum(
            len(cell.text.encode("utf-8")) for cell in record.cells
        )
    return None


@dataclass(slots=True)
class _Budget:
    ceiling_bytes: int
    wire_bytes: int = 0
    text_bytes: int = 0
    paragraphs: int = 0

    def charge_wire(self, size: int) -> None:
        self.wire_bytes += size
        if self.wire_bytes > self.ceiling_bytes:
            raise LimitExceeded("written")

    def charge_text(self, record: Record) -> None:
        size = _paragraph_bytes(record)
        if size is not None:
            self.text_bytes += size + (len(_SEPARATOR) if self.paragraphs else 0)
            if self.text_bytes > self.ceiling_bytes:
                raise LimitExceeded("written")
            self.paragraphs += 1


class TableWriter:
    """Write one record at a time, charging both output sizes before writing."""

    def __init__(self, output: BinaryIO, ceiling_bytes: int) -> None:
        self._output = output
        self._budget = _Budget(ceiling_bytes)

    def write(self, record: Record) -> None:
        if not isinstance(record, Header):
            data = asdict(record)
        else:
            data = {"version": record.version}
            if record.facts is not None:
                data["facts"] = facts_object(record.facts)
        if isinstance(record, Row):
            for cell in data["cells"]:
                if cell["stored"] is None:
                    del cell["stored"]
        line = (json.dumps(
            {"kind": record.kind, **data},
            ensure_ascii=False, separators=(",", ":"),
        ) + "\n").encode("utf-8")
        self._budget.charge_wire(len(line))
        self._budget.charge_text(record)
        self._output.write(line)


def _natural(value: object) -> bool:
    return type(value) is int and value >= 0


def _positive(value: object) -> bool:
    return type(value) is int and value > 0


def _canonical(text: object) -> bool:
    """A sheet's name and a cell's text are written already under the cell text rules."""

    return isinstance(text, str) and bool(text) and text == cell_text(text)


def _decode_cell(data: object) -> Cell:
    if not isinstance(data, dict):
        raise TableError
    if "stored" in data:
        stored = data["stored"]
        if data["type"] != "number" or not isinstance(stored, str) or not _STORED.fullmatch(stored):
            raise TableError
    cell = Cell(**data)
    if not (
        _positive(cell.column)
        and _canonical(cell.text)
        and isinstance(cell.type, str) and cell.type in CELL_TYPES
        and type(cell.formula) is bool
    ):
        raise TableError
    return cell


def _decode(line: bytes) -> Record:
    """Read a single record, with a content-free refusal for invalid fields."""

    try:
        data = json.loads(line.decode("utf-8"))
        kind = data.pop("kind")
        if kind == Header.kind:
            if "facts" in data:
                data["facts"] = read_facts(data["facts"])
            header = Header(**data)
            if (
                "version" in data and type(header.version) is int
                and header.version == TABLE_WIRE_VERSION
            ):
                return header
        elif kind == Sheet.kind:
            sheet = Sheet(**data)
            if (
                _positive(sheet.position)
                and (sheet.name is None or _canonical(sheet.name))
                and isinstance(sheet.state, str) and sheet.state in SHEET_STATES
                and type(sheet.worksheet) is bool
            ):
                return sheet
        elif kind == Row.kind:
            if not isinstance(data["cells"], list):
                raise TableError
            data["cells"] = tuple(_decode_cell(cell) for cell in data["cells"])
            row = Row(**data)
            if (
                _positive(row.number) and type(row.hidden) is bool
                and all(left.column < right.column for left, right in pairwise(row.cells))
            ):
                return row
        elif kind == SheetEnd.kind:
            for key in ("merged_ranges", "hidden_columns"):
                if not isinstance(data[key], list):
                    raise TableError
                data[key] = tuple(data[key])
            end = SheetEnd(**data)
            if (
                all(isinstance(value, str) for value in end.merged_ranges)
                and all(_positive(value) for value in end.hidden_columns)
                and _natural(end.formulas_without_cache) and _natural(end.drawings_not_read)
                and "formats_not_rendered" in data and _natural(end.formats_not_rendered)
            ):
                return end
        elif kind == Closing.kind:
            closing = Closing(**data)
            if all(_natural(value) for value in asdict(closing).values()):
                return closing
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise TableError from None
    raise TableError


def _records(source: BinaryIO, ceiling_bytes: int) -> Iterator[Record]:
    budget = _Budget(ceiling_bytes)
    while line := source.readline(ceiling_bytes - budget.wire_bytes + 1):
        budget.charge_wire(len(line))
        if not line.endswith(b"\n"):
            raise TableError
        record = _decode(line)
        try:
            budget.charge_text(record)
        except UnicodeError:
            raise TableError from None
        yield record


@dataclass(slots=True)
class _Text:
    parts: list[str] = field(default_factory=list)
    length: int = 0

    def paragraph(self, text: str) -> tuple[int, int]:
        if self.parts:
            self.length += len(_SEPARATOR)
        start = self.length
        self.parts.append(text)
        self.length += len(text)
        return start, self.length

    def row(self, row: Row) -> RowSpan:
        start = self.length + (len(_SEPARATOR) if self.parts else 0)
        position = start
        previous = 1
        pieces: list[str] = []
        cells: list[CellSpan] = []
        for cell in row.cells:
            tabs = cell.column - previous
            pieces.extend(("\t" * tabs, cell.text))
            position += tabs
            end = position + len(cell.text)
            cells.append(CellSpan(cell.column, position, end, cell.type, cell.formula, stored=cell.stored))
            position = end
            previous = cell.column
        row_start, row_end = self.paragraph("".join(pieces))
        if any(not row_start <= cell.char_start < cell.char_end <= row_end for cell in cells):
            raise TableError
        return RowSpan(row.number, row.hidden, row_start, row_end, tuple(cells))


def column_number(letters: str) -> int:
    """A column's number from its letters, A being 1."""

    column = 0
    for letter in letters:
        column = column * 26 + ord(letter) - ord("A") + 1
    return column


def cell_range(value: str) -> tuple[tuple[int, int], tuple[int, int]]:
    """Return a range's inclusive first and last row and column."""

    match = _RANGE.fullmatch(value)
    if match is None:
        raise TableError
    left, top, right, bottom = match.groups()
    try:
        start = (int(top), column_number(left))
        end = (int(bottom), column_number(right)) if right is not None else start
    except ValueError:
        raise TableError from None
    if start[0] > end[0] or start[1] > end[1]:
        raise TableError
    return start, end


def merge_openings(ranges: tuple[str, ...]) -> dict[tuple[int, int], str]:
    """Each merged range keyed by its first cell's row and column, refusing a malformed one."""

    openings: dict[tuple[int, int], str] = {}
    for value in ranges:
        start, _ = cell_range(value)
        if start in openings:
            raise TableError
        openings[start] = value
    return openings


def _layout(rows: list[RowSpan], end: SheetEnd) -> tuple[RowSpan, ...]:
    merges = merge_openings(end.merged_ranges)
    hidden = set(end.hidden_columns)
    if not merges and not hidden:
        return tuple(rows)
    return tuple(
        replace(row, cells=tuple(
            replace(cell, hidden=cell.column in hidden,
                    merged_range=merges.get((row.number, cell.column)))
            for cell in row.cells
        ))
        for row in rows
    )


def assemble(source: BinaryIO, ceiling_bytes: int) -> Table:
    """Validate the wire and assemble its paragraphs and absolute code-point offsets."""

    records = _records(source, ceiling_bytes)
    header = next(records, None)
    if not isinstance(header, Header):
        raise TableError
    text = _Text()
    sheets: list[SheetSpan] = []
    rows_read = cells_read = formulas_without_cache = sheets_not_read = drawings_not_read = 0
    formats_not_rendered = 0
    for record in records:
        if isinstance(record, Closing):
            expected = Closing(len(sheets), rows_read, cells_read,
                               formulas_without_cache, sheets_not_read, drawings_not_read, formats_not_rendered)
            if record != expected or next(records, None) is not None:
                raise TableError
            return Table(_SEPARATOR.join(text.parts), tuple(sheets), record, header.facts)
        if not isinstance(record, Sheet) or record.position != len(sheets) + 1:
            raise TableError
        name = None
        if record.name is not None:
            name = text.paragraph(record.name)
        rows: list[RowSpan] = []
        previous = 0
        unstored_numbers = 0
        for line in records:
            if isinstance(line, SheetEnd):
                if line.formats_not_rendered > unstored_numbers:
                    raise TableError
                formats_not_rendered += line.formats_not_rendered
                sheets.append(SheetSpan(record.position, name, record.state, _layout(rows, line)))
                formulas_without_cache += line.formulas_without_cache
                drawings_not_read += line.drawings_not_read
                sheets_not_read += int(not record.worksheet)
                break
            if not isinstance(line, Row) or not record.worksheet or line.number <= previous:
                raise TableError
            previous = line.number
            rows_read += 1
            cells_read += len(line.cells)
            unstored_numbers += sum(cell.type == "number" and cell.stored is None for cell in line.cells)
            if line.cells:
                rows.append(text.row(line))
        else:
            raise TableError
    raise TableError
