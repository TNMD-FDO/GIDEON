"""Text-free PDF layout records and their checked, byte-bounded JSON stream."""

import json
import re
from dataclasses import asdict, dataclass
from typing import BinaryIO, ClassVar, Final

from .limits import PDF_OUTPUT_BYTES, LimitExceeded

# exempt: identifies the record format shared by the reader and worker.
LAYOUT_WIRE_VERSION: Final = 2
# E90 starting value: identifies the region assignment and table splitting rule.
LAYOUT_RULE: Final = 1
# E90 starting value: identifies the rule binding words to predicted table cells.
CELL_RULE: Final = 1
# exempt: closed reasons the reader keeps code's rows.
KEEP_CAUSES: Final = frozenset({"empty", "unplaced", "unsplit"})
# exempt: closed page states and section types of the layout wire.
STATES: Final = frozenset({"read", "empty", "model", "timeout"})
# exempt: section types admitted by the upload layout contract.
REGION_TYPES: Final = frozenset({"heading", "body", "table", "caption", "footnote", "unknown"})


class LayoutWireError(ValueError):
    """The layout wire is invalid."""


@dataclass(frozen=True, slots=True)
class Header:
    kind: ClassVar[str] = "header"
    pages: int
    version: int = LAYOUT_WIRE_VERSION
    rule: int = LAYOUT_RULE
    cells: int = 0


@dataclass(frozen=True, slots=True)
class Part:
    """A half-open character range within one kept line."""

    line: int
    start: int
    end: int


Cell = int | Part
Grid = tuple[tuple[tuple[Part, ...], ...], ...]


@dataclass(frozen=True, slots=True)
class Region:
    type: str
    lines: tuple[int, ...] = ()
    rows: tuple[tuple[Cell, ...], ...] = ()
    grid: Grid | None = None
    kept: str | None = None


@dataclass(frozen=True, slots=True)
class Page:
    kind: ClassVar[str] = "page"
    number: int
    state: str
    lines: int
    digest: str
    regions: tuple[Region, ...] = ()


@dataclass(frozen=True, slots=True)
class Closing:
    kind: ClassVar[str] = "closing"
    pages: int
    read: int
    regions: int
    tables: int
    rows: int
    grids: int = 0
    kept: int = 0


Record = Header | Page | Closing


@dataclass(frozen=True, slots=True)
class Layout:
    header: Header
    pages: tuple[Page, ...]
    counts: Closing


def _natural(value: object) -> bool:
    return type(value) is int and value >= 0


def _validate_part(part: Part) -> None:
    if not all(_natural(value) for value in (part.line, part.start, part.end)):
        raise LayoutWireError
    if part.end <= part.start:
        raise LayoutWireError


def _row(cells: tuple[Cell, ...], seen: set[int]) -> None:
    if not isinstance(cells, tuple) or not cells:
        raise LayoutWireError
    previous: Part | None = None
    for cell in cells:
        if isinstance(cell, Part):
            _validate_part(cell)
            if previous is not None and previous.line == cell.line:
                if cell.start != previous.end + 1:
                    raise LayoutWireError
            elif cell.start or cell.line in seen:
                raise LayoutWireError
            seen.add(cell.line)
            previous = cell
        else:
            if not _natural(cell) or cell in seen:
                raise LayoutWireError
            seen.add(cell)
            previous = None


def _validate_grid(grid: Grid, lines: int) -> None:
    if not isinstance(grid, tuple) or not grid:
        raise LayoutWireError
    for row in grid:
        if not isinstance(row, tuple) or not any(row) or len(row) != len(grid[0]):
            raise LayoutWireError
        for cell in row:
            if not isinstance(cell, tuple):
                raise LayoutWireError
            for part in cell:
                if not isinstance(part, Part):
                    raise LayoutWireError
                _validate_part(part)
                if part.line >= lines:
                    raise LayoutWireError


def _validate_page(page: Page, cells: int) -> None:
    if (
        not _natural(page.lines) or not isinstance(page.state, str) or page.state not in STATES
        or not isinstance(page.digest, str) or not re.fullmatch("[0-9a-f]{64}", page.digest)
        or not isinstance(page.regions, tuple)
    ):
        raise LayoutWireError
    if page.state != "read":
        if page.regions or (page.state == "empty") != (page.lines == 0):
            raise LayoutWireError
        return
    if not page.regions:
        raise LayoutWireError
    seen: set[int] = set()
    for region in page.regions:
        if (
            not isinstance(region, Region) or not isinstance(region.type, str)
            or region.type not in REGION_TYPES
            or not isinstance(region.lines, tuple) or not isinstance(region.rows, tuple)
        ):
            raise LayoutWireError
        if cells and region.type == "table":
            if (region.grid is None) == (region.kept is None):
                raise LayoutWireError
            if region.grid is not None:
                _validate_grid(region.grid, page.lines)
            elif not isinstance(region.kept, str) or region.kept not in KEEP_CAUSES:
                raise LayoutWireError
        elif region.grid is not None or region.kept is not None:
            raise LayoutWireError
        if region.type == "table":
            if region.lines or not region.rows:
                raise LayoutWireError
            for row in region.rows:
                _row(row, seen)
        else:
            if region.rows or not region.lines:
                raise LayoutWireError
            for line in region.lines:
                if not _natural(line) or line in seen:
                    raise LayoutWireError
                seen.add(line)
    # Distinct natural numbers below the count cover exactly the page's lines.
    if len(seen) != page.lines or max(seen) >= page.lines:
        raise LayoutWireError


@dataclass(slots=True)
class _Stream:
    remaining: int
    header: Header | None = None
    counts: Closing = Closing(0, 0, 0, 0, 0)
    closed: bool = False

    def charge(self, size: int) -> None:
        if size > self.remaining:
            raise LimitExceeded("written")
        self.remaining -= size

    def accept(self, record: Record) -> None:
        if self.closed:
            raise LayoutWireError
        if self.header is None:
            if (
                not isinstance(record, Header) or not _natural(record.pages) or not record.pages
                or not _natural(record.version) or record.version != LAYOUT_WIRE_VERSION
                or not _natural(record.rule) or record.rule != LAYOUT_RULE
                or not _natural(record.cells) or record.cells not in (0, CELL_RULE)
            ):
                raise LayoutWireError
            self.header = record
        elif isinstance(record, Page):
            counts = self.counts
            if (
                not _natural(record.number) or record.number != counts.pages + 1
                or record.number > self.header.pages
            ):
                raise LayoutWireError
            _validate_page(record, self.header.cells)
            self.counts = Closing(
                record.number, counts.read + int(record.state == "read"),
                counts.regions + len(record.regions),
                counts.tables + sum(region.type == "table" for region in record.regions),
                counts.rows + sum(len(region.rows) for region in record.regions),
                counts.grids + sum(region.grid is not None for region in record.regions),
                counts.kept + sum(region.kept is not None for region in record.regions),
            )
        elif (
            isinstance(record, Closing) and record.pages == self.header.pages
            and all(_natural(value) for value in asdict(record).values())
            and record == self.counts
        ):
            self.closed = True
        else:
            raise LayoutWireError


class LayoutWriter:
    """Check each record and charge its complete line before writing."""

    def __init__(self, output: BinaryIO, ceiling_bytes: int = PDF_OUTPUT_BYTES) -> None:
        self._output = output
        self._stream = _Stream(ceiling_bytes)

    def write(self, record: Record) -> None:
        self._stream.accept(record)
        data = asdict(record)
        if isinstance(record, Page):
            if record.state != "read":
                del data["regions"]
            else:
                for region in data["regions"]:
                    del region["lines" if region["type"] == "table" else "rows"]
                    for key in ("grid", "kept"):
                        if region[key] is None:
                            del region[key]
        line = json.dumps({"kind": record.kind, **data}, separators=(",", ":")).encode() + b"\n"
        self._stream.charge(len(line))
        self._output.write(line)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise LayoutWireError
    return data


def _grid(data: object) -> Grid:
    if not isinstance(data, list):
        raise LayoutWireError
    rows = []
    for row in data:
        if not isinstance(row, list):
            raise LayoutWireError
        cells = []
        for cell in row:
            if not isinstance(cell, list):
                raise LayoutWireError
            cells.append(tuple(Part(**part) for part in cell))
        rows.append(tuple(cells))
    return tuple(rows)


def _region(data: dict[str, object]) -> Region:
    kind = data["type"]
    if kind == "table" and isinstance(data["rows"], list):
        if data.keys() - {"type", "rows", "grid", "kept"}:
            raise LayoutWireError
        kept = None
        if "kept" in data:
            if not isinstance(data["kept"], str):
                raise LayoutWireError
            kept = data["kept"]
        rows = []
        for row in data["rows"]:
            if not isinstance(row, list):
                raise LayoutWireError
            rows.append(tuple(Part(**cell) if isinstance(cell, dict) else cell for cell in row))
        grid = _grid(data["grid"]) if "grid" in data else None
        return Region(kind, rows=tuple(rows), grid=grid, kept=kept)
    if (
        isinstance(kind, str) and kind != "table" and data.keys() == {"type", "lines"}
        and isinstance(data["lines"], list)
    ):
        return Region(kind, lines=tuple(data["lines"]))
    raise LayoutWireError


def _decode(line: bytes) -> Record:
    try:
        data = json.loads(line.decode("utf-8"), object_pairs_hook=_unique)
        kind = data.pop("kind")
        if kind == Header.kind and {"version", "rule", "cells"} <= data.keys():
            return Header(**data)
        if kind == Page.kind and ("regions" in data) == (data["state"] == "read"):
            if "regions" in data:
                if not isinstance(data["regions"], list):
                    raise LayoutWireError
                data["regions"] = tuple(_region(region) for region in data["regions"])
            return Page(**data)
        if kind == Closing.kind and {"grids", "kept"} <= data.keys():
            return Closing(**data)
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise LayoutWireError from None
    raise LayoutWireError


def assemble(source: BinaryIO, ceiling_bytes: int = PDF_OUTPUT_BYTES) -> Layout:
    """Validate a complete layout before exposing any page."""

    stream = _Stream(ceiling_bytes)
    pages: list[Page] = []
    while line := source.readline(stream.remaining + 1):
        stream.charge(len(line))
        if not line.endswith(b"\n"):
            raise LayoutWireError
        record = _decode(line)
        stream.accept(record)
        if isinstance(record, Page):
            pages.append(record)
        elif isinstance(record, Closing):
            if stream.header is None or source.read(1):
                raise LayoutWireError
            return Layout(stream.header, tuple(pages), record)
    raise LayoutWireError
