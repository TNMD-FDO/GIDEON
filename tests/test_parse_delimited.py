"""The delimited rule and its numbered, normalized text cells."""

import codecs
import csv
import tempfile
import unittest
from io import StringIO
from pathlib import Path

from gideon.parse import delimited, filetype, sheet, table
from gideon.parse.limits import SHEET_OUTPUT_BYTES, Limits, ReaderRefusal
from gideon.parse.readers import READERS, load_reader
from gideon.parse.textwire import EncodingFacts


class Delimited(unittest.TestCase):
    def rows(self, text: str) -> tuple[table.Row, ...]:
        result = delimited.records(text)
        assert result is not None
        return tuple(result)

    def test_each_candidate(self) -> None:
        for delimiter in ("\t", ",", ";", "|"):
            with self.subTest(delimiter=delimiter):
                text = f"Invented{delimiter}001\nWidget{delimiter}TRUE\n"
                self.assertEqual(self.rows(text), (
                    table.Row(1, False, (table.Cell(1, "Invented", "text"), table.Cell(2, "001", "text"))),
                    table.Row(2, False, (table.Cell(1, "Widget", "text"), table.Cell(2, "TRUE", "text"))),
                ))

    def test_quoted_field_preserves_delimiter_and_line_break(self) -> None:
        self.assertEqual(self.rows('"Last, First","Invented\nwords"\n"Other, Name",fictitious\n'), (
            table.Row(1, False, (table.Cell(1, "Last, First", "text"), table.Cell(2, "Invented\nwords", "text"))),
            table.Row(2, False, (table.Cell(1, "Other, Name", "text"), table.Cell(2, "fictitious", "text"))),
        ))

    def test_ragged_single_column_and_single_record_stay_text(self) -> None:
        for text in ("a,b\nc,d,e\n", "a\nb\n", "a,b\n", "\na,b\n\n", "\n\n"):
            with self.subTest(text=text):
                self.assertIsNone(delimited.records(text))

    def test_field_past_the_csv_limit_does_not_hold(self) -> None:
        previous = csv.field_size_limit(64)
        self.addCleanup(csv.field_size_limit, previous)
        field = "x" * (csv.field_size_limit() + 1)
        self.assertIsNone(delimited.records(f"{field},a\n{field},b\n"))

    def test_quoting_error_rules_out_only_that_candidate(self) -> None:
        text = '"Last, First"\tinvented\n"Other, Name"\tfictitious\n'
        with self.assertRaises(csv.Error):
            list(csv.reader(StringIO(text, newline=""), delimiter=",", strict=True))
        self.assertEqual(self.rows(text), (
            table.Row(1, False, (table.Cell(1, "Last, First", "text"), table.Cell(2, "invented", "text"))),
            table.Row(2, False, (table.Cell(1, "Other, Name", "text"), table.Cell(2, "fictitious", "text"))),
        ))

    def test_two_candidates_holding_stay_text(self) -> None:
        self.assertIsNone(delimited.records("A;1,25\nB;2,50\n"))

    def test_blank_lines_count_as_records_and_empty_cells_are_omitted(self) -> None:
        self.assertEqual(self.rows('"Cafe\u0301\n\nword", \n\n,"a\tb"\n'), (
            table.Row(1, False, (table.Cell(1, "Café\nword", "text"),)),
            table.Row(2, False, ()),
            table.Row(3, False, (table.Cell(2, "a b", "text"),)),
        ))


class DelimitedReader(unittest.TestCase):
    def test_registry_reader_agrees_with_type_check_and_writes_the_table(self) -> None:
        reader = load_reader(READERS["sheet"])
        self.assertIs(reader, sheet.read_path)
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "invented.txt"
            output = Path(directory) / "output"
            source.write_bytes(codecs.BOM_UTF8 + '\r\n,,\r\nCafe\u0301,"a\tb\r\n\r\nc", \r\n,,\r\n,,007'.encode())
            self.assertEqual(filetype.format_of(source), "delimited")
            reader(source, output, Limits())
            with output.open("rb") as wire:
                result = table.assemble(wire, SHEET_OUTPUT_BYTES)
            self.assertEqual(result.text, "Café\ta b\nc\n\n\t\t007")
            self.assertEqual(result.facts, EncodingFacts("utf-8", False, 0))
            self.assertEqual(result.counts, table.Closing(1, 2, 3, 0, 0, 0, 0))
            assembled, = result.sheets
            self.assertIsNone(assembled.name)
            self.assertEqual(assembled.state, "visible")
            self.assertEqual([row.number for row in assembled.rows], [3, 5])
            for row in assembled.rows:
                self.assertTrue(all(cell.type == "text" for cell in row.cells))

    def test_delimited_bytes_carry_their_encoding_through_assembly(self) -> None:
        csv_text = "Item,Cost\r\nCafé,€7\r\n"
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "invented.csv"
            output = Path(directory) / "output"
            for mark, codec, facts in (
                (b"", "windows-1252", EncodingFacts("windows-1252", True, 0)),
                (codecs.BOM_UTF16_LE, "utf-16-le", EncodingFacts("utf-16", False, 0)),
                (codecs.BOM_UTF16_BE, "utf-16-be", EncodingFacts("utf-16", False, 0)),
            ):
                with self.subTest(codec=codec):
                    source.write_bytes(mark + csv_text.encode(codec))
                    self.assertEqual(filetype.format_of(source), "delimited")
                    sheet.read_path(source, output, Limits())
                    with output.open("rb") as wire:
                        result = table.assemble(wire, SHEET_OUTPUT_BYTES)
                    self.assertEqual(result.text, "Item\tCost\n\nCafé\t€7")
                    self.assertEqual(result.facts, facts)

    def test_grouped_decimal_stays_literal_text_without_a_workbook_style(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "invented.csv"
            output = Path(directory) / "output"
            source.write_bytes(b'Item,Amount\nInvented,"1,234.50"\n')
            sheet.read_path(source, output, Limits())
            with output.open("rb") as wire:
                result = table.assemble(wire, SHEET_OUTPUT_BYTES)
        self.assertEqual(result.text, "Item\tAmount\n\nInvented\t1,234.50")
        amount = result.sheets[0].rows[1].cells[1]
        self.assertEqual(amount.type, "text")
        self.assertIsNone(amount.stored)
        self.assertEqual(result.counts.formats_not_rendered, 0)

    def test_empty_delimited_cells_refuse_empty(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "invented.csv"
            target = Path(directory) / "output"
            source.write_bytes(b" ,\n, \n")
            self.assertEqual(filetype.format_of(source), "delimited")
            with self.assertRaises(ReaderRefusal) as raised:
                sheet.read_path(source, target, Limits())
            self.assertEqual(raised.exception.reason, "empty")
            self.assertFalse(target.exists())

    def test_form_feed_inside_a_field_stays_one_cell(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "invented.txt"
            output = Path(directory) / "output"
            source.write_bytes(b"Invented,before\x0cafter\nFictitious,plain\n")
            self.assertEqual(filetype.format_of(source), "delimited")
            sheet.read_path(source, output, Limits())
            with output.open("rb") as wire:
                result = table.assemble(wire, SHEET_OUTPUT_BYTES)
            self.assertEqual(result.text, "Invented\tbefore after\n\nFictitious\tplain")
            self.assertEqual([row.number for row in result.sheets[0].rows], [1, 2])
