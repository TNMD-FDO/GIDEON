"""Declare, export, and read workbooks for a person's file step.

Columns are fixed (export only), text (stripped on import), or list (closed
values with a dropdown). Lists normalize by stripping and case-folding before
the optional caller normalizer; blank is accepted only with allow_blank.
A list's baseline names a fixed column: changed cells become bold red. Tab
fills map list values to colours; start names a list column and its continuation
value, with every other nonblank value filling the row blue. A wrapped column
splits long text into rows whose id and editable cells remain empty. Literal-text
columns keep their entire cell in one row, format the column and its cells as
text, and refuse non-string edits.

Import never writes. Imported rows are keyed by worksheet row number and hold
the id and editable columns, with fixed-cell reading available to callers
that compare whole tables. Findings hold coordinates and kinds alone:
not-in-list, not-literal-text, continuation-edited, column-missing, tab-missing,
and index-missing. Fixed-cell reading also reports repeated headings and formula
cells. A missing heading uses the header row; a missing tab or index uses row 0
and the id column's name. Explicit tab declarations select which tabs to read;
without them, index ids select tabs for existence checks in the ordinary mode.
"""

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Literal

import openpyxl
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

HEADER_ROW = 4
CHUNK = 2500
TEXT_WIDTH = 110
START_FILL = "DDEBF7"
UNKNOWN_FILL = "FCE4D6"
BOLD = Font(bold=True)
LINK = Font(color="0563C1", underline="single")
WRAP = Alignment(wrap_text=True, vertical="top")
TOP = Alignment(vertical="top")
CHANGED_FONT = Font(bold=True, color="C00000")

NOT_IN_LIST = "not-in-list"
NOT_LITERAL_TEXT = "not-literal-text"
CONTINUATION_EDITED = "continuation-edited"
TAB_MISSING = "tab-missing"
INDEX_MISSING = "index-missing"
COLUMN_MISSING = "column-missing"
COLUMN_REPEATED = "column-repeated"
FORMULA_CELL = "formula-cell"


@dataclass(frozen=True)
class Column:
    """One table column and its export and import rules."""

    name: str
    kind: Literal["fixed", "text", "list"] = "fixed"
    values: Sequence[str] = ()
    baseline: str | None = None
    width: float | None = None
    wrap: bool = False
    number_format: str | None = None
    allow_blank: bool = False
    normalizer: Callable[[str], str] | None = None
    font_color: str | None = None
    error_title: str | None = None
    error: str | None = None
    literal_text: bool = False


@dataclass(frozen=True)
class Cell:
    """A preamble cell, optionally bold or linked."""

    row: int
    column: int
    value: object
    hyperlink: str | None = None
    bold: bool = False


@dataclass(frozen=True)
class Tab:
    """One unit's preamble, table, and conditional row colours."""

    title: str
    columns: Sequence[Column]
    id_column: str
    preamble: Sequence[Cell] = ()
    rows: Sequence[Sequence[object]] = ()
    fills: Mapping[str, str] = field(default_factory=dict)
    fill_column: str | None = None
    start: tuple[str, str] | None = None
    start_fill: str = START_FILL


@dataclass(frozen=True)
class Index:
    """The index table, with unit links and optional external link labels."""

    title: str
    columns: Sequence[Column]
    id_column: str
    rows: Sequence[Sequence[object]] = ()
    hyperlinks: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Book:
    """A guide, index, and unit tabs, or the same shape without data rows."""

    guide_title: str
    guide_lines: Sequence[str]
    index: Index
    tabs: Sequence[Tab] = ()
    header_row: int = HEADER_ROW
    chunk_size: int = CHUNK
    guide_headings: Sequence[str] = ()


@dataclass(frozen=True)
class Finding:
    """A content-free cell location and rule to correct."""

    tab: str
    row: int
    column: str
    kind: str


@dataclass(frozen=True)
class Imported:
    """Editable values by worksheet row, and all validation findings."""

    index_rows: Mapping[int, Mapping[str, object]] = field(repr=False)
    tab_rows: Mapping[str, Mapping[int, Mapping[str, object]]] = field(repr=False)
    findings: tuple[Finding, ...]


class WorkbookError(Exception):
    """An export refusal with its correction."""

    def __init__(self, problem: str, fix: str) -> None:
        super().__init__(problem)
        self.problem = problem
        self.fix = fix


def _put(cell: openpyxl.cell.cell.Cell, value: object, *, literal_text: bool = False) -> None:
    if literal_text:
        if value is not None and (
            not isinstance(value, str) or len(value) > 32767 or ILLEGAL_CHARACTERS_RE.search(value)
        ):
            raise WorkbookError("literal text cannot be written", "Provide a string that fits in one spreadsheet cell.")
        cell.number_format = "@"
    if isinstance(value, str):
        cell.value = ILLEGAL_CHARACTERS_RE.sub(" ", value)
        cell.data_type = "s"
    else:
        cell.value = value


def _headings(tab: openpyxl.worksheet.worksheet.Worksheet,
              columns: Sequence[Column], row: int) -> None:
    for position, column in enumerate(columns, 1):
        cell = tab.cell(row, position)
        _put(cell, column.name, literal_text=column.literal_text)
        cell.font = BOLD
        width = column.width if column.width is not None else TEXT_WIDTH if column.wrap else None
        if width is not None:
            tab.column_dimensions[get_column_letter(position)].width = width
        if column.literal_text:
            tab.column_dimensions[get_column_letter(position)].number_format = "@"


def _validations(tab: openpyxl.worksheet.worksheet.Worksheet,
                 columns: Sequence[Column]) -> dict[int, openpyxl.worksheet.datavalidation.DataValidation]:
    validations = {}
    for position, column in enumerate(columns, 1):
        if column.kind != "list":
            continue
        validation = openpyxl.worksheet.datavalidation.DataValidation(
            type="list", formula1='"' + ",".join(column.values) + '"',
            allow_blank=column.allow_blank,
        )
        if column.error_title is not None:
            validation.showErrorMessage = True
            validation.errorTitle = column.error_title
            validation.error = column.error
        tab.add_data_validation(validation)
        validations[position] = validation
    return validations


def _chunks(text: str, size: int) -> list[str]:
    parts = []
    while len(text) > size:
        cut = text.rfind(" ", 0, size)
        cut = cut if cut > size // 2 else size
        parts.append(text[:cut])
        text = text[cut:].lstrip()
    parts.append(text)
    return parts


def _conditions(tab: openpyxl.worksheet.worksheet.Worksheet, shape: Tab,
                first: int, last: int) -> None:
    if last < first:
        return
    positions = {column.name: get_column_letter(i) for i, column in enumerate(shape.columns, 1)}
    span = f"A{first}:{get_column_letter(len(shape.columns))}{last}"
    fill_column = shape.fill_column or (shape.start[0] if shape.start else next(
        (column.name for column in shape.columns if column.kind == "list"), None,
    ))
    for value, colour in shape.fills.items():
        assert fill_column is not None
        escaped = value.replace('"', '""')
        tab.conditional_formatting.add(span, FormulaRule(
            formula=[f'${positions[fill_column]}{first}="{escaped}"'],
            fill=PatternFill("solid", start_color=colour),
        ))
    if shape.start:
        name, continuation = shape.start
        cell = f"${positions[name]}{first}"
        escaped = continuation.replace('"', '""')
        tab.conditional_formatting.add(span, FormulaRule(
            formula=[f'AND({cell}<>"",{cell}<>"{escaped}")'],
            fill=PatternFill("solid", start_color=shape.start_fill),
        ))
    for column in shape.columns:
        if column.kind == "list" and column.baseline:
            letter = positions[column.name]
            tab.conditional_formatting.add(f"{letter}{first}:{letter}{last}", FormulaRule(
                formula=[f'AND(${positions[shape.id_column]}{first}<>"",'
                         f'${letter}{first}<>${positions[column.baseline]}{first})'],
                font=CHANGED_FONT,
            ))


def export(book: Book, out: Path, *, checkout: Path) -> tuple[int, int]:
    """Write an absent file outside checkout; return unit-tab and logical-row counts."""
    if out.exists() or out.is_symlink():
        raise WorkbookError("output exists", "Choose another name so a checked workbook is never overwritten.")
    if out.resolve().is_relative_to(checkout.resolve()):
        raise WorkbookError("output is inside the checkout", "Choose a path outside the checkout.")

    written = openpyxl.Workbook()
    try:
        guide = written.active
        guide.title = book.guide_title
        guide.column_dimensions["A"].width = 130
        for row, text in enumerate(book.guide_lines, 1):
            cell = guide.cell(row, 1)
            _put(cell, text)
            cell.font = BOLD if text in book.guide_headings else Font()

        index = written.create_sheet(book.index.title)
        _headings(index, book.index.columns, 1)
        index.freeze_panes = "A2"
        validations = _validations(index, book.index.columns)
        for row, values in enumerate(book.index.rows, 2):
            for position, (column, value) in enumerate(zip(book.index.columns, values, strict=True), 1):
                cell = index.cell(row, position)
                _put(cell, value, literal_text=column.literal_text)
                if column.name == book.index.id_column:
                    title = str(value).replace("'", "''")
                    cell.hyperlink = f"#'{title}'!A1"
                    cell.font = LINK
                elif column.name in book.index.hyperlinks and value:
                    _put(cell, book.index.hyperlinks[column.name])
                    cell.hyperlink = str(value)
                    cell.font = LINK
                if position in validations:
                    validations[position].add(cell)
        index.auto_filter.ref = f"A1:{get_column_letter(len(book.index.columns))}{len(book.index.rows) + 1}"

        for shape in book.tabs:
            tab = written.create_sheet(shape.title)
            for item in shape.preamble:
                cell = tab.cell(item.row, item.column)
                _put(cell, item.value)
                if item.hyperlink:
                    cell.hyperlink = item.hyperlink
                    cell.font = LINK
                elif item.bold:
                    cell.font = BOLD
            _headings(tab, shape.columns, book.header_row)
            tab.freeze_panes = tab.cell(book.header_row + 1, 2)
            validations = _validations(tab, shape.columns)
            row = book.header_row + 1
            for values in shape.rows:
                height = 1
                for position, (column, value) in enumerate(zip(shape.columns, values, strict=True), 1):
                    cell = tab.cell(row, position)
                    if column.wrap:
                        parts = [value] if column.literal_text else _chunks("" if value is None else str(value), book.chunk_size)
                        height = max(height, len(parts))
                        width = column.width if column.width is not None else TEXT_WIDTH
                        for offset, part in enumerate(parts):
                            wrapped = tab.cell(row + offset, position)
                            _put(wrapped, part if offset == 0 else "… " + str(part), literal_text=column.literal_text)
                            wrapped.alignment = WRAP
                            text = "" if part is None else str(part)
                            lines = sum(max(1, math.ceil(len(line) / (width * 0.95)))
                                        for line in (text.split("\n") if column.literal_text else (text,)))
                            dimension = tab.row_dimensions[row + offset]
                            dimension.height = max(dimension.height or 0, min(409.0, 15.0 * lines + 2))
                    else:
                        _put(cell, value, literal_text=column.literal_text)
                        cell.alignment = TOP
                    if column.number_format and not column.literal_text:
                        cell.number_format = column.number_format
                    if column.font_color:
                        cell.font = Font(color=column.font_color)
                    if position in validations:
                        validations[position].add(cell)
                for position, column in enumerate(shape.columns, 1):
                    if column.literal_text:
                        for offset in range(1, height):
                            tab.cell(row + offset, position).number_format = "@"
                row += height
            _conditions(tab, shape, book.header_row + 1, row - 1)
        written.active = 0
        with out.open("xb") as stream:
            try:
                written.save(stream)
            except BaseException:
                out.unlink()
                raise
    finally:
        written.close()
    return len(book.tabs), sum(len(tab.rows) for tab in book.tabs)


def _read_rows(tab: openpyxl.worksheet.worksheet.Worksheet, columns: Sequence[Column],
               id_column: str, header: int, findings: list[Finding],
               formulas: openpyxl.worksheet.worksheet.Worksheet | None = None, *,
               read_fixed: bool = False) -> dict[int, Mapping[str, object]]:
    positions = {cell.value: cell.column for cell in tab[header]}
    rows: dict[int, Mapping[str, object]] = {}
    missing = [column.name for column in columns
               if column.name not in positions and (read_fixed or column.kind != "fixed" or column.name == id_column)]
    if missing:
        findings.extend(Finding(tab.title, header, name, COLUMN_MISSING) for name in missing)
        if not read_fixed:
            return rows
    if read_fixed:
        headings = [cell.value for cell in tab[header]]
        findings.extend(Finding(tab.title, header, column.name, COLUMN_REPEATED)
                        for column in columns if headings.count(column.name) > 1)
    for row in range(header + 1, tab.max_row + 1):
        identity = tab.cell(row, positions[id_column]).value if id_column in positions else None
        continuation = id_column in positions and (identity is None or str(identity).strip() == "")
        if read_fixed and not any(cell.value not in (None, "") for cell in tab[row]) and (
            formulas is None or not any(cell.data_type == "f" for cell in formulas[row])
        ):
            continue
        values: dict[str, object] = {id_column: identity} if id_column in positions else {}
        for column in columns:
            if column.name not in positions or (column.kind == "fixed" and not read_fixed):
                continue
            position = positions[column.name]
            cell = tab.cell(row, position)
            value = cell.value
            formula = formulas is not None and formulas.cell(row, position).data_type == "f"
            if column.literal_text:
                # The cached value of a formula can be a string or blank, and an
                # error cell reads as its code's text; text typed as text is kept.
                if formula or cell.data_type == "e" or (value is not None and not isinstance(value, str)):
                    findings.append(Finding(tab.title, row, column.name, NOT_LITERAL_TEXT))
                    continue
            elif read_fixed and formula:
                findings.append(Finding(tab.title, row, column.name, FORMULA_CELL))
                continue
            if column.kind == "fixed":
                values[column.name] = value
                continue
            if continuation:
                if value is not None and value != "":
                    findings.append(Finding(tab.title, row, column.name, CONTINUATION_EDITED))
                if not read_fixed:
                    continue
            text = "" if value is None else str(value).strip()
            if column.kind == "list":
                text = text.casefold()
                if column.normalizer:
                    text = column.normalizer(text)
                if text not in column.values and not (column.allow_blank and text == ""):
                    findings.append(Finding(tab.title, row, column.name, NOT_IN_LIST))
            values[column.name] = text
        if read_fixed or not continuation:
            rows[row] = values
    return rows


def import_(path: Path | bytes, shape: Book, *, read_fixed: bool = False) -> Imported:
    """Read cached values and collect every located, content-free finding.

    For literal-text columns, also open the same bytes with formulas visible,
    so a formula with a cached string, number or no cached value is refused.
    Fixed-cell reading also refuses formulas and returns fixed values. With
    this option only explicitly named tabs are read.
    """
    findings: list[Finding] = []
    literal = any(column.literal_text for columns in (shape.index.columns, *(tab.columns for tab in shape.tabs))
                  for column in columns if column.kind != "fixed")
    data = path if isinstance(path, bytes) else path.read_bytes() if literal or read_fixed else None
    read = openpyxl.load_workbook(BytesIO(data) if data is not None else path, data_only=True)
    formulas = None
    try:
        if data is not None and (literal or read_fixed):
            formulas = openpyxl.load_workbook(BytesIO(data), data_only=False)
        if shape.index.title not in read.sheetnames:
            return Imported({}, {}, (Finding(shape.index.title, 0, shape.index.id_column, INDEX_MISSING),))
        index_rows = _read_rows(read[shape.index.title], shape.index.columns, shape.index.id_column, 1, findings,
                                formulas[shape.index.title] if formulas is not None else None,
                                read_fixed=read_fixed)
        tab_rows: dict[str, Mapping[int, Mapping[str, object]]] = {}
        tabs = shape.tabs if read_fixed else shape.tabs or tuple(Tab(str(row[shape.index.id_column]), (), shape.index.id_column)
                                                                for row in index_rows.values())
        for tab in tabs:
            if tab.title not in read.sheetnames:
                findings.append(Finding(tab.title, 0, tab.id_column, TAB_MISSING))
            elif tab.columns:
                tab_rows[tab.title] = _read_rows(read[tab.title], tab.columns, tab.id_column, shape.header_row, findings,
                                                formulas[tab.title] if formulas is not None else None, read_fixed=read_fixed)
            else:
                tab_rows[tab.title] = {}
        return Imported(index_rows, tab_rows, tuple(findings))
    finally:
        if formulas is not None:
            formulas.close()
        read.close()
