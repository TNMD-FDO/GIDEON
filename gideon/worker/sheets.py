"""Derive sections and row anchors from an assembled spreadsheet."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from gideon.parse import table

from .documents import JSONValue
from .pipeline import Pipeline
from .sections import Section
from .tokens import Counter

UPLOAD_SECTION_TYPES: Final = ("heading", "table")


@dataclass(frozen=True, slots=True)
class SheetRowAnchor:
    """A valued row's offsets and the layout and types of its cells."""

    kind: str
    label: str
    char_start: int
    char_end: int
    attrs: Mapping[str, JSONValue]


def _cell_attrs(cell: table.CellSpan) -> dict[str, JSONValue]:
    attrs: dict[str, JSONValue] = {
        "column": cell.column, "start": cell.char_start, "end": cell.char_end,
        "type": cell.type,
    }
    if cell.formula:
        attrs["formula"] = True
    if cell.stored is not None:
        attrs["formatted"] = True
    if cell.hidden:
        attrs["hidden"] = True
    if cell.merged_range is not None:
        attrs["merged"] = cell.merged_range
    return attrs


def _anchor(sheet: table.SheetSpan, row: table.RowSpan) -> SheetRowAnchor:
    attrs: dict[str, JSONValue] = {
        "scheme": str(sheet.position),
        "cells": [_cell_attrs(cell) for cell in row.cells],
    }
    if sheet.name is not None:
        attrs["name"] = [sheet.name[0], sheet.name[1]]
    if sheet.state != "visible":
        attrs["state"] = sheet.state
    if row.hidden:
        attrs["hidden"] = True
    return SheetRowAnchor(
        "sheet_row", str(row.number), row.cells[0].char_start, row.cells[-1].char_end, attrs,
    )


def _start(sheet: table.SheetSpan) -> int | None:
    if sheet.name is not None:
        return sheet.name[0]
    if sheet.rows:
        return sheet.rows[0].char_start
    return None


def _opening_end(
    text: str, rows: tuple[table.RowSpan, ...], start: int, end: int,
    pipeline: Pipeline, count: Counter,
) -> int:
    # The first row always belongs to the opening. Separators stay with the
    # section before them, so count through the next section's start.
    for index in range(1, len(rows)):
        candidate_end = rows[index + 1].char_start if index + 1 < len(rows) else end
        if count(text[start:candidate_end]) > pipeline.chunk_target:
            return rows[index].char_start
    return end


def build(
    assembled: table.Table, pipeline: Pipeline, count: Counter,
) -> tuple[str, tuple[Section, ...], tuple[SheetRowAnchor, ...]]:
    """Tile the text by sheet openings and remaining rows; anchor the valued rows."""

    heading, table_type = UPLOAD_SECTION_TYPES
    sections: list[Section] = []
    anchors: list[SheetRowAnchor] = []
    starts = [(start, sheet) for sheet in assembled.sheets if (start := _start(sheet)) is not None]
    for index, (start, sheet) in enumerate(starts):
        end = starts[index + 1][0] if index + 1 < len(starts) else len(assembled.text)
        opening_end = _opening_end(assembled.text, sheet.rows, start, end, pipeline, count)
        sections.append(Section(heading, "element", start, opening_end, None, None, None))
        if opening_end < end:
            sections.append(Section(table_type, "element", opening_end, end, None, None, None))
        anchors.extend(_anchor(sheet, row) for row in sheet.rows)
    return assembled.text, tuple(sections), tuple(anchors)
