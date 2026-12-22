"""Recognize rectangular delimited text and read its numbered rows."""

import csv
from collections.abc import Iterator
from io import StringIO
from typing import Final

from . import table

DELIMITED_RULE: Final = 1
_DELIMITERS: Final = ("\t", ",", ";", "|")


def _fields(text: str, delimiter: str) -> Iterator[list[str]]:
    return csv.reader(StringIO(text, newline=""), delimiter=delimiter, strict=True)


def _holds(text: str, delimiter: str) -> bool:
    width = count = 0
    try:
        for fields in _fields(text, delimiter):
            if not fields:
                continue
            if not count:
                width = len(fields)
            if len(fields) != width or width < 2:
                return False
            count += 1
    except csv.Error:
        return False
    return count >= 2


def _rows(text: str, delimiter: str) -> Iterator[table.Row]:
    for number, fields in enumerate(_fields(text, delimiter), 1):
        cells = tuple(
            table.Cell(column, value, "text")
            for column, field in enumerate(fields, 1)
            if (value := table.cell_text(field))
        )
        yield table.Row(number, False, cells)


def records(text: str) -> Iterator[table.Row] | None:
    """Return rows when exactly one delimiter holds over the entire decoded text."""
    candidates = [delimiter for delimiter in _DELIMITERS if _holds(text, delimiter)]
    if len(candidates) != 1:
        return None
    return _rows(text, candidates[0])
