"""Table wire records, canonical offsets, refusals and the two output bounds."""

import json
import unittest
from collections.abc import Iterable
from io import BytesIO
from typing import Any

from gideon.parse import textwire
from gideon.parse.limits import LimitExceeded
from gideon.parse.table import (
    TABLE_WIRE_VERSION,
    Cell,
    Closing,
    Header,
    Record,
    Row,
    Sheet,
    SheetEnd,
    TableError,
    TableWriter,
    assemble,
    cell_text,
)

# The values, coordinates, and ceilings in these cases are invented.
_CEILING = 100_000
_RECORDS: tuple[Record, ...] = (
    Header(),
    Sheet(1, "Invented café", "hidden", True),
    Row(3, True, (Cell(2, "éclair\nbox", "text"), Cell(4, "12.5", "number", True))),
    Row(5, False, (Cell(1, "2024-02-03", "date"), Cell(2, "01:23:45.125", "time"),
                   Cell(3, "2024-02-03T01:23:45", "datetime"), Cell(4, "TRUE", "boolean"),
                   Cell(5, "#NUM!", "error"))),
    SheetEnd(("B3:D4", "F5:G6"), (4,), 2, 1),
    Sheet(2, "Invented chart", "visible", False),
    SheetEnd(),
    Sheet(3, "Invented other sheet", "very_hidden", True),
    Row(1, False, (Cell(1, "more", "text"),)),
    SheetEnd(),
    Closing(3, 3, 8, 2, 1, 1, 0),
)


def _write(records: Iterable[Record], ceiling: int = _CEILING) -> bytes:
    output = BytesIO()
    writer = TableWriter(output, ceiling)
    for record in records:
        writer.write(record)
    return output.getvalue()


def _lines() -> list[dict[str, Any]]:
    return [json.loads(line) for line in _write(_RECORDS).splitlines()]


def _wire(lines: Iterable[object]) -> bytes:
    return b"".join((json.dumps(line, ensure_ascii=False) + "\n").encode() for line in lines)


class TableWire(unittest.TestCase):
    def test_writer_emits_one_utf8_json_record_per_line(self) -> None:
        output = BytesIO()
        writer = TableWriter(output, _CEILING)
        for index, record in enumerate(_RECORDS, 1):
            writer.write(record)
            self.assertEqual(len(output.getvalue().splitlines()), index)
        self.assertTrue(output.getvalue().endswith(b"\n"))
        self.assertIn("éclair".encode(), output.getvalue())
        lines = _lines()
        self.assertEqual(lines[0], {"kind": "header", "version": TABLE_WIRE_VERSION})
        self.assertEqual(lines[1], {"kind": "sheet", "position": 1, "name": "Invented café",
                                    "state": "hidden", "worksheet": True})
        self.assertEqual(lines[2], {"kind": "row", "number": 3, "hidden": True, "cells": [
            {"column": 2, "text": "éclair\nbox", "type": "text", "formula": False},
            {"column": 4, "text": "12.5", "type": "number", "formula": True},
        ]})
        self.assertEqual(lines[4], {"kind": "sheet_end", "merged_ranges": ["B3:D4", "F5:G6"],
                                    "hidden_columns": [4], "formulas_without_cache": 2,
                                    "drawings_not_read": 1, "formats_not_rendered": 0})
        self.assertEqual(lines[-1], {"kind": "closing", "sheets": 3, "rows": 3, "cells": 8,
                                     "formulas_without_cache": 2, "sheets_not_read": 1,
                                     "drawings_not_read": 1, "formats_not_rendered": 0})

    def test_optional_facts_survive_header_and_assembly(self) -> None:
        for facts in (None, textwire.EncodingFacts("windows-1252", True, 2)):
            with self.subTest(facts=facts):
                wire = _write((Header(facts=facts), *_RECORDS[1:]))
                header = json.loads(wire.split(b"\n", 1)[0])
                if facts is None:
                    self.assertNotIn("facts", header)
                else:
                    self.assertEqual(header["facts"], textwire.facts_object(facts))
                self.assertEqual(assemble(BytesIO(wire), _CEILING).facts, facts)

    def test_only_formatted_numbers_carry_the_stored_decimal_through_assembly(self) -> None:
        records = (
            Header(), Sheet(1, None, "visible", True),
            Row(1, False, (Cell(1, "-1,234.50", "number", stored="-1234.5"), Cell(2, "7", "number"))),
            SheetEnd(formats_not_rendered=1),
            Sheet(2, None, "visible", True),
            Row(1, False, (Cell(1, "0.00", "number", stored="0"), Cell(2, "0.75", "number"),
                           Cell(3, "8", "number"), Cell(4, "9", "number"))),
            SheetEnd(formats_not_rendered=2),
            Closing(2, 2, 6, 0, 0, 0, 3),
        )
        wire = _write(records)
        lines = [json.loads(line) for line in wire.splitlines()]
        shown, plain = lines[2]["cells"]
        self.assertEqual(shown["stored"], "-1234.5")
        self.assertNotIn("stored", plain)
        self.assertEqual(lines[-1]["formats_not_rendered"], 3)
        result = assemble(BytesIO(wire), _CEILING)
        self.assertEqual(result.counts.formats_not_rendered, 3)
        first, second = result.sheets
        formatted, general = first.rows[0].cells
        self.assertEqual(formatted.stored, "-1234.5")
        self.assertIsNone(general.stored)
        self.assertEqual(second.rows[0].cells[0].stored, "0")
        self.assertNotIn("-1234.5", repr(formatted))
        self.assertNotIn("-1234.5", repr(records))
        lines[-1]["formats_not_rendered"] = 2
        with self.assertRaises(TableError):
            assemble(BytesIO(_wire(lines)), _CEILING)

    def test_assemble_checks_text_and_absolute_code_point_spans(self) -> None:
        table = assemble(BytesIO(_write(_RECORDS)), _CEILING)
        self.assertEqual(table.text, "Invented café\n\n\téclair\nbox\t\t12.5\n\n"
                         "2024-02-03\t01:23:45.125\t2024-02-03T01:23:45\tTRUE\t#NUM!\n\n"
                         "Invented chart\n\nInvented other sheet\n\nmore")
        self.assertEqual(table.counts, _RECORDS[-1])
        expected_rows = iter((
            "\téclair\nbox\t\t12.5",
            "2024-02-03\t01:23:45.125\t2024-02-03T01:23:45\tTRUE\t#NUM!",
            "more",
        ))
        wire_sheets = [record for record in _RECORDS if isinstance(record, Sheet)]
        wire_rows = iter(record for record in _RECORDS if isinstance(record, Row))
        for sheet, original in zip(table.sheets, wire_sheets, strict=True):
            self.assertEqual((sheet.position, sheet.state), (original.position, original.state))
            assert sheet.name is not None
            self.assertEqual(table.text[slice(*sheet.name)], original.name)
            for row in sheet.rows:
                original_row = next(wire_rows)
                self.assertEqual((row.number, row.hidden), (original_row.number, original_row.hidden))
                self.assertEqual(table.text[row.char_start:row.char_end], next(expected_rows))
                previous = row.char_start
                for cell, original_cell in zip(row.cells, original_row.cells, strict=True):
                    self.assertGreaterEqual(cell.char_start, previous)
                    self.assertLessEqual(cell.char_end, row.char_end)
                    self.assertEqual(table.text[cell.char_start:cell.char_end], original_cell.text)
                    self.assertEqual((cell.column, cell.type, cell.formula),
                                     (original_cell.column, original_cell.type, original_cell.formula))
                    self.assertEqual(cell.hidden, sheet.position == 1 and cell.column == 4)
                    self.assertEqual(cell.merged_range,
                                     "B3:D4" if sheet.position == 1 and row.number == 3
                                     and cell.column == 2 else None)
                    previous = cell.char_end
        self.assertEqual(list(expected_rows), [])
        self.assertEqual(list(wire_rows), [])
        self.assertEqual(table.sheets[1].rows, ())

    def test_assemble_an_unnamed_sheet_from_handwritten_wire(self) -> None:
        wire = _wire([
            {"kind": "header", "version": TABLE_WIRE_VERSION},
            {"kind": "sheet", "position": 1, "name": None, "state": "visible", "worksheet": True},
            {"kind": "row", "number": 1, "hidden": False, "cells": []},
            {"kind": "row", "number": 4, "hidden": False, "cells": [
                {"column": 3, "text": "invented", "type": "text", "formula": False},
            ]},
            {"kind": "sheet_end", "merged_ranges": [], "hidden_columns": [],
             "formulas_without_cache": 0, "drawings_not_read": 0, "formats_not_rendered": 0},
            {"kind": "closing", "sheets": 1, "rows": 2, "cells": 1,
             "formulas_without_cache": 0, "sheets_not_read": 0, "drawings_not_read": 0, "formats_not_rendered": 0},
        ])
        table = assemble(BytesIO(wire), _CEILING)
        self.assertEqual(table.text, "\t\tinvented")
        self.assertIsNone(table.sheets[0].name)
        row, = table.sheets[0].rows
        self.assertEqual(row.number, 4)
        self.assertEqual((row.char_start, row.char_end), (0, len(table.text)))
        self.assertEqual((row.cells[0].char_start, row.cells[0].char_end), (2, len(table.text)))

    def test_sheet_name_offsets_read_the_canonical_name(self) -> None:
        records = (Header(), Sheet(1, "Café", "visible", True),
                   Row(1, False, (Cell(1, "invented", "text"),)), SheetEnd(),
                   Closing(1, 1, 1, 0, 0, 0, 0))
        result = assemble(BytesIO(_write(records)), _CEILING)
        self.assertEqual(result.text, "Café\n\ninvented")
        sheet, = result.sheets
        self.assertEqual(sheet.name, (0, len("Café")))
        row, = sheet.rows
        self.assertEqual(result.text[row.char_start:row.char_end], "invented")


class CellText(unittest.TestCase):
    def test_each_normalization_rule(self) -> None:
        for original, expected in (
            ("Cafe\u0301", "Café"),
            ("a\tb", "a b"),
            ("a\rb\r\nc", "a\nb\nc"),
            ("a\n\r\n\n\rb", "a\nb"),
            ("a\x00\x01\x0b\x0c\x1fb\x7f\x85\x9fc", "a     b   c"),
            (" \t\n\r\u2003", ""),
            ("", ""),
            ("  a\n b  ", "  a\n b  "),
        ):
            with self.subTest(original=original):
                self.assertEqual(cell_text(original), expected)
                self.assertEqual(cell_text(expected), expected)


class AssemblyChecks(unittest.TestCase):
    def assert_refused(self, wire: bytes) -> None:
        with self.assertRaises(TableError) as raised:
            assemble(BytesIO(wire), _CEILING)
        self.assertEqual(str(raised.exception), "")

    def test_present_facts_must_pass_the_shared_checks(self) -> None:
        lines = _lines()
        valid = textwire.facts_object(textwire.EncodingFacts("utf-8", False, 0))
        invalid: tuple[object, ...] = (
            None, [], {}, valid | {"replaced": True}, valid | {"assumed": True},
            valid | {"word": "fiction"},
        )
        for facts in invalid:
            with self.subTest(facts=facts):
                self.assert_refused(_wire([dict(lines[0], facts=facts), *lines[1:]]))

    def test_version_and_line_order(self) -> None:
        lines = _lines()
        for case in (
            [], lines[1:], lines[:-1], lines[:4],
            [dict(lines[0], version=TABLE_WIRE_VERSION - 1), *lines[1:]],
            [dict(lines[0], version=TABLE_WIRE_VERSION + 1), *lines[1:]],
            [{"kind": "header"}, *lines[1:]],
            [lines[0], lines[0], *lines[1:]],
            [lines[0], lines[2], *lines[1:]],
            [lines[0], lines[4], *lines[1:]],
            [*lines[:2], lines[5], *lines[2:]],
            [*lines[:4], lines[-1]],
            [*lines, lines[-1]],
            [*lines[:5], lines[2], *lines[5:]],
            [*lines[:6], lines[2], *lines[6:]],  # an unread sheet has no rows
            [lines[0], dict(lines[1], position=2), *lines[2:]],
            [*lines[:3], dict(lines[3], number=3), *lines[4:]],
            [*lines[:3], dict(lines[3], number=2), *lines[4:]],
        ):
            with self.subTest(case=case):
                self.assert_refused(_wire(case))

    def test_every_closing_count_is_checked(self) -> None:
        lines = _lines()
        for key, value in lines[-1].items():
            if key != "kind":
                with self.subTest(key=key):
                    self.assert_refused(_wire([*lines[:-1], dict(lines[-1], **{key: value + 1})]))

    def test_stored_requires_a_number_and_the_readers_plain_decimal_form(self) -> None:
        for value in (None, 7, True, "", "1e3", "+7", "-0", "01", ".5", "7.", "12.50",
                      " 7", "7\n", "1,234", "١", "NaN", "Infinity"):
            with self.subTest(stored=value):
                lines = _lines()
                lines[2]["cells"][1]["stored"] = value
                self.assert_refused(_wire(lines))
        lines = _lines()
        lines[2]["cells"][0]["stored"] = "12.5"
        self.assert_refused(_wire(lines))

    def test_sheet_count_is_bounded_by_its_own_numbers_without_stored_text(self) -> None:
        lines = _lines()
        lines[4]["formats_not_rendered"] = 1
        lines[-1]["formats_not_rendered"] = 1
        lines[2]["cells"][1]["stored"] = "12.5"
        self.assert_refused(_wire(lines))
        # Moving the count to a text-only sheet leaves the workbook sum unchanged.
        del lines[2]["cells"][1]["stored"]
        lines[4]["formats_not_rendered"] = 0
        lines[-2]["formats_not_rendered"] = 1
        self.assert_refused(_wire(lines))

    def test_invalid_sheet_name(self) -> None:
        for value in ("a\tb", "a\n\nb", "Cafe\u0301", " ", "", 7):
            with self.subTest(value=value):
                lines = _lines()
                lines[1]["name"] = value
                self.assert_refused(_wire(lines))

    def test_invalid_cell_text(self) -> None:
        for value in ("a\tb", "a\n\nb", "a\rb", "a\x00b", "a\x7fb", "a\x85b",
                      "Cafe\u0301", " \u2003", "", "a\x0cb"):
            with self.subTest(value=value):
                lines = _lines()
                lines[2]["cells"][0]["text"] = value
                self.assert_refused(_wire(lines))

    def test_bad_cell_coordinates_and_ranges(self) -> None:
        for columns in ((0, 4), (-1, 4), (2, 2), (4, 2)):
            with self.subTest(columns=columns):
                lines = _lines()
                for cell, column in zip(lines[2]["cells"], columns, strict=True):
                    cell["column"] = column
                self.assert_refused(_wire(lines))
        for value in ("invented", "B0:C1", "D3:B4", "B4:D3"):
            with self.subTest(value=value):
                lines = _lines()
                lines[4]["merged_ranges"] = [value]
                self.assert_refused(_wire(lines))

    def test_malformed_wire_is_content_free(self) -> None:
        for wire in (b"invented\n", b"\xff\n", b"null\n", b"[]\n",
                     b'{"kind":"invented"}\n', _write(_RECORDS)[:-1]):
            with self.subTest(wire=wire):
                self.assert_refused(wire)
        for line, key, value in ((1, "state", "invented"), (1, "worksheet", 1),
                                 (2, "hidden", "invented"), (2, "cells", "invented"),
                                 (4, "hidden_columns", [0]), (4, "drawings_not_read", -1)):
            with self.subTest(key=key):
                lines = _lines()
                lines[line][key] = value
                self.assert_refused(_wire(lines))
        for key, value in (("type", "invented"), ("formula", 1), ("column", True), ("text", 1)):
            with self.subTest(key=key):
                lines = _lines()
                lines[2]["cells"][0][key] = value
                self.assert_refused(_wire(lines))


class OutputCeiling(unittest.TestCase):
    def assert_written(self, records: tuple[Record, ...], ceiling: int, rejected: int) -> None:
        wire = _write(records)
        output = BytesIO()
        writer = TableWriter(output, ceiling)
        for record in records[:rejected]:
            writer.write(record)
        before = output.getvalue()
        with self.assertRaises(LimitExceeded) as raised:
            writer.write(records[rejected])
        self.assertEqual(raised.exception.reason, "written")
        self.assertEqual(output.getvalue(), before)
        with self.assertRaises(LimitExceeded) as raised:
            assemble(BytesIO(wire), ceiling)
        self.assertEqual(raised.exception.reason, "written")

    def test_sparse_row_charges_tabs_utf8_and_separators_before_assembly(self) -> None:
        header = Header()
        sheet = Sheet(1, "Café", "visible", True)
        row = Row(1, False, (Cell(4_096, "é", "text"),))
        records = (header, sheet, row, SheetEnd(), Closing(1, 1, 1, 0, 0, 0, 0))
        wire = _write(records)
        expected = "Café\n\n" + "\t" * (row.cells[-1].column - 1) + "é"
        ceiling = len(expected.encode()) - 1
        self.assertLess(len(wire), ceiling)
        self.assert_written(records, ceiling, 2)
        self.assertEqual(_write(records, ceiling + 1), wire)
        self.assertEqual(assemble(BytesIO(wire), ceiling + 1).text, expected)

    def test_dense_one_character_cells_charge_wire_bytes(self) -> None:
        header = Header()
        sheet = Sheet(1, None, "visible", True)
        row = Row(1, False, tuple(Cell(column, "x", "text") for column in range(1, 101)))
        records = (header, sheet, row, SheetEnd(), Closing(1, 1, len(row.cells), 0, 0, 0, 0))
        wire = _write(records)
        expected = "\t".join(cell.text for cell in row.cells)
        ceiling = len(_write(records[:3])) - 1
        self.assertLess(len(expected.encode()), ceiling)
        self.assert_written(records, ceiling, 2)
        self.assertEqual(_write(records, len(wire)), wire)
        self.assertEqual(assemble(BytesIO(wire), len(wire)).text, expected)
        # The final line also spends wire bytes.
        self.assert_written(records, len(wire) - 1, len(records) - 1)

    def test_sparse_row_cannot_allocate_its_tabs_before_refusal(self) -> None:
        row = Row(1, False, (Cell(10**15, "x", "text"),))
        records = (Header(), Sheet(1, None, "visible", True), row, SheetEnd(),
                   Closing(1, 1, 1, 0, 0, 0, 0))
        # Supply the wire independently, without asking the bounded writer to emit it.
        lines = _lines()
        lines[2]["cells"] = [{"column": row.cells[0].column, "text": "x", "type": "text"}]
        with self.assertRaises(LimitExceeded) as raised:
            assemble(BytesIO(_wire(lines)), _CEILING)
        self.assertEqual(raised.exception.reason, "written")
        writer = TableWriter(BytesIO(), _CEILING)
        writer.write(records[0])
        writer.write(records[1])
        with self.assertRaises(LimitExceeded) as raised:
            writer.write(row)
        self.assertEqual(raised.exception.reason, "written")
