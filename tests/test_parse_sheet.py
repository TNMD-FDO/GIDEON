"""Workbook package walking, hostile packages and cell values against a workbook reader."""

import json
import tempfile
import unittest
import warnings
import zipfile
from collections.abc import Iterable, Mapping
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from xml.parsers import expat
from xml.sax.saxutils import quoteattr

import openpyxl

from gideon.parse import package, sheet, table
from gideon.parse.limits import SHEET_OUTPUT_BYTES, LimitExceeded, Limits, ReaderRefusal
from gideon.parse.readers import READERS, load_reader
from gideon.turn import details, kinds

_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_STRICT_MAIN = "http://purl.oclc.org/ooxml/spreadsheetml/main"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_STRICT_REL = "http://purl.oclc.org/ooxml/officeDocument/relationships"
_PACKAGE_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_MACRO_REL = "http://schemas.microsoft.com/office/2006/relationships"
_SHEET = "xl/worksheets/sheet1.xml"


def _rels(*entries: tuple[str, str, str], strict: bool = False) -> str:
    prefix = _STRICT_REL if strict else _REL
    relationships = []
    for identifier, kind, target in entries:
        namespace = _MACRO_REL if kind in ("xlMacrosheet", "xlIntlMacrosheet") else prefix
        relationships.append(
            f'<Relationship Id={quoteattr(identifier)} Type={quoteattr(namespace + "/" + kind)} Target={quoteattr(target)}/>'
        )
    return f'<Relationships xmlns="{_PACKAGE_REL}">{"".join(relationships)}</Relationships>'


def _book(
    *entries: tuple[str, str, str], strict: bool = False,
    conformance: str | None = None, date1904: str | None = None,
) -> str:
    main, rel = (_STRICT_MAIN, _STRICT_REL) if strict else (_MAIN, _REL)
    sheets = "".join(
        f'<sheet name={quoteattr(name)} sheetId="{position + 10}" r:id={quoteattr(identifier)} state={quoteattr(state)}/>'
        for position, (name, identifier, state) in enumerate(entries, 1)
    )
    declared = f' conformance={quoteattr(conformance)}' if conformance is not None else ""
    properties = f'<workbookPr date1904={quoteattr(date1904)}/>' if date1904 is not None else ""
    return f'<workbook xmlns="{main}" xmlns:r="{rel}"{declared}>{properties}<sheets>{sheets}</sheets></workbook>'


def _worksheet(rows: str, *, before: str = "", after: str = "", strict: bool = False) -> str:
    main = _STRICT_MAIN if strict else _MAIN
    return f'<worksheet xmlns="{main}">{before}<sheetData>{rows}</sheetData>{after}</worksheet>'


def _parts(
    rows: str, *, shared: str | None = None, styles: str | None = None,
    before: str = "", after: str = "", name: str = "Invented", state: str = "visible",
    strict: bool = False, conformance: str | None = None, date1904: str | None = None,
) -> dict[str, str]:
    entries = [("sheet1", "worksheet", "worksheets/sheet1.xml")]
    parts = {
        "[Content_Types].xml": "<Types/>",
        "_rels/.rels": _rels(("book", "officeDocument", "xl/workbook.xml"), strict=strict),
        "xl/workbook.xml": _book((name, "sheet1", state), strict=strict, conformance=conformance, date1904=date1904),
        _SHEET: _worksheet(rows, before=before, after=after, strict=strict),
    }
    if shared is not None:
        entries.append(("shared", "sharedStrings", "sharedStrings.xml"))
        parts["xl/sharedStrings.xml"] = shared
    if styles is not None:
        entries.append(("styles", "styles", "styles.xml"))
        parts["xl/styles.xml"] = styles
    parts["xl/_rels/workbook.xml.rels"] = _rels(*entries, strict=strict)
    return parts


def _cells(assembled: table.Table, row: table.RowSpan) -> list[tuple[int, str, str]]:
    return [(cell.column, assembled.text[cell.char_start:cell.char_end], cell.type) for cell in row.cells]


def _formats(*identifiers: int, custom: Mapping[int, str] | None = None) -> str:
    codes = "".join(f'<numFmt numFmtId="{identifier}" formatCode={quoteattr(code)}/>'
                    for identifier, code in (custom or {}).items())
    styles = "".join(f'<xf numFmtId="{identifier}"/>' for identifier in identifiers)
    return f"<styleSheet><numFmts>{codes}</numFmts><cellXfs>{styles}</cellXfs></styleSheet>"


def _oracle_value(value: object, data_type: str) -> tuple[str, str]:
    if data_type == "e":
        return str(value), "error"
    if isinstance(value, bool):
        return ("TRUE" if value else "FALSE"), "boolean"
    if isinstance(value, datetime):
        if value.time() == time.min:
            return value.date().isoformat(), "date"
        return value.isoformat(timespec="milliseconds" if value.microsecond else "seconds"), "datetime"
    if isinstance(value, date):
        return value.isoformat(), "date"
    if isinstance(value, time):
        return value.isoformat(timespec="milliseconds" if value.microsecond else "seconds"), "time"
    if isinstance(value, (int, float)):
        rendered = format(Decimal(format(value, ".15g")), "f")
        return (rendered.rstrip("0").rstrip(".") if "." in rendered else rendered), "number"
    if isinstance(value, str):
        return value, "text"
    raise AssertionError("unexpected oracle cell type")


class _WorkbookReader(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name) / "invented.txt"
        self.output = Path(directory.name) / "output"

    def read(self, parts: Mapping[str, str | bytes] | Iterable[tuple[str, str | bytes]]) -> table.Table:
        entries = parts.items() if isinstance(parts, Mapping) else parts
        with zipfile.ZipFile(self.source, "w") as archive:
            for name, content in entries:
                archive.writestr(zipfile.ZipInfo(name), content)
        return self.read_source()

    def read_source(self) -> table.Table:
        reader = load_reader(READERS["sheet"])
        self.assertIs(reader, sheet.read_path)
        try:
            reader(self.source, self.output, Limits())
        except BaseException:
            self.assertFalse(self.output.exists())
            raise
        with self.output.open("rb") as wire:
            return table.assemble(wire, SHEET_OUTPUT_BYTES)


class Workbook(_WorkbookReader):
    def test_round_trip_against_full_workbook_reader(self) -> None:
        self.source = self.source.with_suffix(".xlsx")
        workbook = openpyxl.Workbook()
        first = workbook.active
        first.title = "Invented café ledger"
        header = ["Item", "Amount", "Date", "Clock", "Recorded", "Flag", "Error", "Formula"]
        first.append(header)
        first.append([
            "Invented café\nitem", 1234567.891234567, date(2027, 3, 5),
            time(9, 10, 11, 125000), datetime.fromisoformat("2027-03-05T14:15:16.250"),
            True, "#DIV/0!", "=B2+1",
        ])
        first.append(header)
        first["B5"] = "Merged invented item"
        first.merge_cells("B5:D5")
        first.row_dimensions[2].hidden = True
        first.column_dimensions.group("C", "D", hidden=True)
        first["C6"] = 61
        first["C6"].number_format = "m/d/yy"
        first["E6"] = 61.5
        first["E6"].number_format = "yyyy-mm-dd hh:mm:ss.000"

        second = workbook.create_sheet("Invented continuation")
        second.append(header)
        second.append(["  More invented data  ", -0.0001234567891234567, None, None, None, False])
        second["H4"] = "=B2*2"
        second["A5"] = "Another merged item"
        second.merge_cells("A5:A6")

        hidden = workbook.create_sheet("Invented hidden")
        hidden.sheet_state = "hidden"
        hidden["D4"] = 1200
        hidden["E5"] = "=D4"
        hidden.row_dimensions[4].hidden = True
        hidden.column_dimensions["D"].hidden = True
        workbook.save(self.source)
        workbook.close()

        # ingestion-spreadsheets.md section 8: the writer stores inline strings and no formula caches.
        oracle = openpyxl.load_workbook(self.source, read_only=False, data_only=True)
        formulas = openpyxl.load_workbook(self.source, read_only=False, data_only=False)
        self.addCleanup(oracle.close)
        self.addCleanup(formulas.close)
        assembled = self.read_source()
        self.assertIsNone(assembled.facts)
        total_rows = total_cells = total_uncached = 0
        uncached_per_sheet = []
        for position, (span, expected, formula_sheet) in enumerate(
            zip(assembled.sheets, oracle.worksheets, formulas.worksheets, strict=True), 1,
        ):
            with self.subTest(sheet=expected.title):
                self.assertEqual(span.position, position)
                assert span.name is not None
                self.assertEqual(assembled.text[slice(*span.name)], expected.title)
                self.assertEqual(span.state, expected.sheet_state)
                merges = {(r.min_row, r.min_col): str(r) for r in expected.merged_cells.ranges}
                valued_rows = [
                    [cell for cell in row if cell.value is not None]
                    for row in expected.iter_rows()
                ]
                valued_rows = [row for row in valued_rows if row]
                total_rows += len(valued_rows)
                for row, expected_cells in zip(span.rows, valued_rows, strict=True):
                    number = expected_cells[0].row
                    self.assertEqual(row.number, number)
                    dimension = expected.row_dimensions.get(number)
                    self.assertEqual(row.hidden, bool(dimension and dimension.hidden))
                    total_cells += len(expected_cells)
                    for cell, expected_cell in zip(row.cells, expected_cells, strict=True):
                        self.assertEqual(cell.column, expected_cell.column)
                        self.assertEqual(
                            (assembled.text[cell.char_start:cell.char_end], cell.type),
                            _oracle_value(expected_cell.value, expected_cell.data_type),
                        )
                        self.assertEqual(cell.hidden, any(
                            dim.hidden and dim.min <= expected_cell.column <= dim.max
                            for dim in expected.column_dimensions.values()
                        ))
                        self.assertEqual(cell.merged_range, merges.get((number, expected_cell.column)))
                        self.assertFalse(cell.formula)
                uncached = 0
                for formula_row in formula_sheet.iter_rows():
                    for formula_cell in formula_row:
                        if formula_cell.data_type == "f":
                            self.assertIsNone(expected[formula_cell.coordinate].value)
                            uncached += 1
                uncached_per_sheet.append(uncached)
                total_uncached += uncached
        self.assertGreater(total_uncached, 0)
        self.assertEqual(assembled.counts, table.Closing(
            len(oracle.worksheets), total_rows, total_cells, total_uncached, 0, 0, 0,
        ))
        records = [json.loads(line) for line in self.output.read_bytes().splitlines()]
        self.assertEqual(
            [record["formulas_without_cache"] for record in records if record["kind"] == table.SheetEnd.kind],
            uncached_per_sheet,
        )

    def test_relationships_find_an_unconventional_workbook_and_resolve_targets(self) -> None:
        # ingestion-spreadsheets.md section 1.1: the workbook and sheet targets are part references.
        parts = {
            "[Content_Types].xml": "<Types/>",
            "_rels/.rels": _rels(("book", "officeDocument", "/invented/books/book.xml")),
            "Invented/Books/Book.xml": _book(("First", "r1", "visible"), ("Second", "r2", "hidden")),
            "invented/books/_rels/book.xml.rels": _rels(
                ("r1", "worksheet", "../data/./a.xml"), ("r2", "worksheet", "/other/b.xml"),
            ),
            "invented/data/a.xml": _worksheet('<row><c><v>11</v></c></row>'),
            "other/b.xml": _worksheet('<row><c t="inlineStr"><is><t>invented value</t></is></c></row>'),
        }
        assembled = self.read(parts)
        self.assertEqual(assembled.text, "First\n\n11\n\nSecond\n\ninvented value")
        self.assertEqual([(s.position, s.state) for s in assembled.sheets], [(1, "visible"), (2, "hidden")])
        self.assertEqual(assembled.counts, table.Closing(2, 2, 2, 0, 0, 0, 0))

    def test_strict_namespaces_and_relationship_types(self) -> None:
        # ingestion-spreadsheets.md sections 6, 8: the oracle cannot read this conformance class.
        assembled = self.read(_parts('<row r="3"><c r="B3"><v>42.5</v></c></row>', strict=True))
        row, = assembled.sheets[0].rows
        self.assertEqual(row.number, 3)
        self.assertEqual(_cells(assembled, row), [(2, "42.5", "number")])

    def test_relationship_leaving_the_package_is_refused(self) -> None:
        for part, entries in (
            ("_rels/.rels", (("book", "officeDocument", "../invented.xml"),)),
            ("xl/_rels/workbook.xml.rels", (("sheet1", "worksheet", "../../invented.xml"),)),
            ("xl/_rels/workbook.xml.rels", (("sheet1", "worksheet", "/../invented.xml"),)),
            ("xl/_rels/workbook.xml.rels", (("sheet1", "worksheet", "%2e%2e/%2e%2e/invented.xml"),)),
        ):
            with self.subTest(part=part, entries=entries):
                parts = _parts('<row><c><v>1</v></c></row>')
                parts[part] = _rels(*entries)
                with self.assertRaises(sheet.WorkbookError):
                    self.read(parts)

    def test_duplicate_and_ascii_case_equal_names_are_refused(self) -> None:
        parts = _parts('<row><c><v>1</v></c></row>')
        for name in ("xl/workbook.xml", "XL/WORKBOOK.XML"):
            with self.subTest(name=name), warnings.catch_warnings():
                warnings.filterwarnings("ignore", message="Duplicate name:.*", category=UserWarning)
                with self.assertRaises(sheet.WorkbookError):
                    self.read([*parts.items(), (name, parts["xl/workbook.xml"])])

    def test_declarations_refused_whole_and_in_small_blocks_in_every_read_part(self) -> None:
        # ingestion-spreadsheets.md section 7.3: the declaration handler must fire even across block boundaries.
        parts = _parts('<row><c t="s"><v>0</v></c></row>',
                       shared="<sst><si><t>invented value</t></si></sst>",
                       styles='<styleSheet><cellXfs><xf numFmtId="0"/></cellXfs></styleSheet>')
        for part in parts.keys() - {"[Content_Types].xml"}:
            for block in (package.XML_BLOCK_BYTES, 3, 7):
                with self.subTest(part=part, block=block), patch.object(package, "XML_BLOCK_BYTES", block):
                    corrupt = dict(parts)
                    corrupt[part] = '<!DOCTYPE invented [<!ENTITY invented "invented text">]>' + parts[part]
                    with self.assertRaises(sheet.WorkbookError):
                        self.read(corrupt)
        corrupted: dict[str, str | bytes] = dict(parts)
        corrupted[_SHEET] = ('<!DOCTYPE worksheet>' + parts[_SHEET]).encode("utf-16")
        with patch.object(package, "XML_BLOCK_BYTES", 3), self.assertRaises(sheet.WorkbookError):
            self.read(corrupted)

    def test_missing_listed_worksheet_and_missing_relationship_refuse_the_entire_workbook(self) -> None:
        parts = _parts('<row><c><v>1</v></c></row>')
        parts["xl/workbook.xml"] = _book(("First", "sheet1", "visible"), ("Missing", "sheet2", "visible"))
        with self.assertRaises(sheet.WorkbookError):
            self.read(parts)
        parts["xl/_rels/workbook.xml.rels"] = _rels(
            ("sheet1", "worksheet", "worksheets/sheet1.xml"), ("sheet2", "worksheet", "worksheets/missing.xml"),
        )
        with self.assertRaises(sheet.WorkbookError):
            self.read(parts)

    def test_bad_zip_and_xml_are_ordinary_failures_without_output(self) -> None:
        self.source.write_bytes(b"PK\x03\x04invented invalid package")
        with self.assertRaises(zipfile.BadZipFile):
            sheet.read_path(self.source, self.output, Limits())
        self.assertFalse(self.output.exists())
        parts = _parts('<row><c><v>1</v></c></row>')
        parts[_SHEET] = "<worksheet><sheetData>"
        with self.assertRaises(expat.ExpatError):
            self.read(parts)

    def test_member_data_outrunning_declared_size_is_refused(self) -> None:
        # ingestion-spreadsheets.md section 7.4: zipfile checks CRC even when the declared size truncates the data.
        parts = _parts('<row><c><v>1</v></c></row>')
        declared = len(parts[_SHEET].encode())
        parts[_SHEET] += " " * 64
        with zipfile.ZipFile(self.source, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(_SHEET, parts[_SHEET])
            for name, content in parts.items():
                if name != _SHEET:
                    archive.writestr(name, content)
        package = bytearray(self.source.read_bytes())
        end = package.rindex(b"PK\x05\x06")
        central = int.from_bytes(package[end + 16:end + 20], "little")
        self.assertEqual(package[central:central + 4], b"PK\x01\x02")
        self.assertEqual(package[central + 46:central + 46 + len(_SHEET)], _SHEET.encode())
        self.assertEqual(int.from_bytes(package[central + 24:central + 28], "little"), len(parts[_SHEET].encode()))
        package[central + 24:central + 28] = declared.to_bytes(4, "little")
        self.source.write_bytes(package)
        with zipfile.ZipFile(self.source) as archive:
            self.assertEqual(archive.getinfo(_SHEET).file_size, declared)
        with self.assertRaises(zipfile.BadZipFile):
            self.read_source()

    def test_sparse_row_crossing_canonical_text_ceiling_is_refused_written(self) -> None:
        parts = _parts('<row><c r="XFD1" t="inlineStr"><is><t>x</t></is></c></row>')
        assembled = self.read(parts)
        ceiling = self.output.stat().st_size
        self.assertGreater(len(assembled.text.encode()), ceiling)
        with patch.object(sheet, "SHEET_OUTPUT_BYTES", ceiling), self.assertRaises(LimitExceeded) as raised:
            self.read(parts)
        self.assertEqual(raised.exception.reason, "written")

    def test_dense_row_crossing_wire_ceiling_is_refused_written(self) -> None:
        parts = _parts('<row>' + '<c t="inlineStr"><is><t>x</t></is></c>' * 100 + '</row>')
        assembled = self.read(parts)
        lines = self.output.read_bytes().splitlines(keepends=True)
        ceiling = max(len(assembled.text.encode()), sum(map(len, lines[:2])))
        self.assertGreater(sum(map(len, lines[:3])), ceiling)
        with patch.object(sheet, "SHEET_OUTPUT_BYTES", ceiling), self.assertRaises(LimitExceeded) as raised:
            self.read(parts)
        self.assertEqual(raised.exception.reason, "written")

    def test_empty_workbook_refuses_empty(self) -> None:
        with self.assertRaises(ReaderRefusal) as raised:
            self.read(_parts('<row><c/><c t="inlineStr"><is><t> </t></is></c></row>'))
        self.assertEqual(raised.exception.reason, "empty")

    def test_shared_and_inline_strings_rich_runs_phonetics_and_escapes(self) -> None:
        # ingestion-spreadsheets.md sections 2.2–2.4, 10: decode Xstrings (the oracle does not) and omit phonetic runs.
        shared = (
            '<sst count="999" uniqueCount="998">'
            '<si><t>Shared value</t></si>'
            '<si><t>Rich </t><r><rPr><b/></rPr><t>kanji</t></r><rPh sb="0" eb="5"><t>PHONETIC</t></rPh></si>'
            '<si/>'
            '<si><t>a_x000D_b_x0008_c_x005F_x0041_d_x0041_</t></si>'
            '</sst>'
        )
        rows = (
            '<row><c t="s"><v>0</v></c><c t="s"><v>1</v></c><c t="s"><v>2</v></c><c t="s"><v>3</v></c>'
            '<c t="inlineStr"><is><t xml:space="preserve">  pad  </t></is></c>'
            '<c t="inlineStr"><is><r><t>Inline </t></r><r><t>rich_x000D_new</t></r>'
            '<rPh sb="0" eb="2"><t>PHONETIC</t></rPh></is></c></row>'
        )
        assembled = self.read(_parts(rows, shared=shared, name="Cafe\u0301_x0020__x0041_"))
        span = assembled.sheets[0]
        assert span.name is not None
        self.assertEqual(assembled.text[slice(*span.name)], "Café A")
        row, = span.rows
        self.assertEqual(_cells(assembled, row), [
            (1, "Shared value", "text"), (2, "Rich kanji", "text"),
            (4, "a\nb c_x0041_dA", "text"), (5, "  pad  ", "text"), (6, "Inline rich\nnew", "text"),
        ])
        self.assertNotIn("PHONETIC", assembled.text)

    def test_absent_positions_follow_previous_coordinates_and_cells_are_sorted(self) -> None:
        # ingestion-spreadsheets.md section 2.5: implied rows and columns advance from the previous position.
        rows = (
            '<row r="5"><c><v>10</v></c><c><v>11</v></c><c r="E5"><v>15</v></c>'
            '<c><v>16</v></c><c r="C5"><v>13</v></c><c><v>14</v></c></row>'
            '<row><c r="D6"><v>24</v></c><c><v>25</v></c></row>'
        )
        assembled = self.read(_parts(rows, before='<dimension ref="A1:B2"/>'))
        first, second = assembled.sheets[0].rows
        self.assertEqual((first.number, second.number), (5, 6))
        self.assertEqual(_cells(assembled, first), [(i, value, "number") for i, value in enumerate(("10", "11", "13", "14", "15", "16"), 1)])
        self.assertEqual(_cells(assembled, second), [(4, "24", "number"), (5, "25", "number")])
        first_implied = self.read(_parts('<row><c><v>1</v></c></row>'))
        self.assertEqual(first_implied.sheets[0].rows[0].number, 1)

    def test_repeated_or_decreasing_row_numbers_and_duplicate_cells_are_refused(self) -> None:
        for rows in (
            '<row r="2"/><row r="2"><c><v>1</v></c></row>',
            '<row r="2"/><row r="1"><c><v>1</v></c></row>',
            '<row><c r="B1"/><c r="B1"><v>1</v></c></row>',
            '<row><c r="A2"><v>1</v></c></row>',
        ):
            with self.subTest(rows=rows), self.assertRaises(sheet.WorkbookError):
                self.read(_parts(rows))

    def test_numbers_use_plain_decimal_at_fifteen_significant_digits(self) -> None:
        # ingestion-spreadsheets.md section 4.1: an ASCII double's stored text can have more than 15 digits.
        values = (
            ("+5", "5", "number"), ("1.", "1", "number"), (".5", "0.5", "number"),
            ("-1E4", "-10000", "number"), ("12.78e-2", "0.1278", "number"), ("-0", "0", "number"),
            ("1.230000e2", "123", "number"), ("672.68336574300008", "672.683365743", "number"),
            ("123456789012345678", "123456789012346000", "number"), ("1e-7", "0.0000001", "number"),
            ("1e400", "#NUM!", "error"), ("-1e400", "#NUM!", "error"),
            ("1.7976931348623158e308", "#NUM!", "error"), ("1e-400", "0", "number"),
        )
        rows = "<row>" + "".join(f"<c><v>{raw}</v></c>" for raw, _, _ in values) + "</row>"
        assembled = self.read(_parts(rows))
        row, = assembled.sheets[0].rows
        self.assertEqual(_cells(assembled, row), [(col, value, kind) for col, (_, value, kind) in enumerate(values, 1)])

    def test_nonstandard_number_grammar_is_refused(self) -> None:
        for value in ("NaN", "INF", "-inf", "1_0", "１２", "٣", " 5", "5 ", "1e", "1.2.3", "+."):
            with self.subTest(value=value), self.assertRaises(sheet.WorkbookError):
                self.read(_parts(f"<row><c><v>{value}</v></c></row>"))

    def test_booleans_and_unknown_error_codes(self) -> None:
        rows = '<row><c t="b"><v>1</v></c><c t="b"><v>0</v></c><c t="b"><v>true</v></c><c t="e"><v>#INVENTED!</v></c></row>'
        assembled = self.read(_parts(rows))
        self.assertEqual(_cells(assembled, assembled.sheets[0].rows[0]), [
            (1, "TRUE", "boolean"), (2, "FALSE", "boolean"), (3, "TRUE", "boolean"), (4, "#INVENTED!", "error"),
        ])

    def test_chart_dialog_and_macro_sheets_are_counted_without_reading_the_parts(self) -> None:
        # ingestion-spreadsheets.md sections 1.2, 8: the oracle cannot load an empty chart sheet.
        kinds = ("chartsheet", "dialogsheet", "xlMacrosheet", "xlIntlMacrosheet")
        sheets = [("Valued", "sheet1", "visible")]
        rels = [("sheet1", "worksheet", "worksheets/sheet1.xml")]
        parts = _parts('<row><c><v>12</v></c></row>', after='<drawing r:id="drawing" xmlns:r="' + _REL + '"/>')
        for number, kind in enumerate(kinds, 2):
            identifier = f"sheet{number}"
            sheets.append((kind, identifier, "veryHidden" if number == 2 else "hidden"))
            rels.append((identifier, kind, f"unread/{identifier}.xml"))
            parts[f"xl/unread/{identifier}.xml"] = f'<chartsheet xmlns="{_MAIN}"/>' if kind == "chartsheet" else "not XML"
        parts["xl/workbook.xml"] = _book(*sheets)
        parts["xl/_rels/workbook.xml.rels"] = _rels(*rels)
        assembled = self.read(parts)
        self.assertEqual(assembled.counts, table.Closing(len(sheets), 1, 1, 0, len(kinds), 1, 0))
        self.assertEqual([s.state for s in assembled.sheets], ["visible", "very_hidden", "hidden", "hidden", "hidden"])
        self.assertTrue(all(not s.rows for s in assembled.sheets[1:]))
        for span, kind in zip(assembled.sheets[1:], kinds, strict=True):
            assert span.name is not None
            self.assertEqual(assembled.text[slice(*span.name)], kind)

    def test_hidden_rows_columns_and_sheet_and_merged_range_other_value(self) -> None:
        # ingestion-spreadsheets.md sections 5, 8: the oracle drops a value inside a merged range outside its first cell.
        assembled = self.read(_parts(
            '<row r="3" hidden="1"><c r="A3"><v>10</v></c><c r="B3"><v>20</v></c>'
            '<c r="D3"><v>40</v></c></row><row><c r="C4"><v>30</v></c></row>',
            before='<cols><col min="2" max="4" hidden="1"/></cols>',
            after='<mergeCells><mergeCell ref="A3:B3"/></mergeCells>', state="hidden",
        ))
        span, = assembled.sheets
        first, second = span.rows
        self.assertEqual(span.state, "hidden")
        self.assertTrue(first.hidden)
        self.assertFalse(second.hidden)
        self.assertEqual(_cells(assembled, first), [(1, "10", "number"), (2, "20", "number"), (4, "40", "number")])
        self.assertEqual([cell.hidden for cell in first.cells], [False, True, True])
        self.assertEqual([cell.merged_range for cell in first.cells], ["A3:B3", None, None])
        self.assertTrue(second.cells[0].hidden)

    def test_hidden_column_ranges_stop_at_the_last_valued_column(self) -> None:
        assembled = self.read(_parts(
            '<row r="1"><c r="A1"><v>1</v></c><c r="C1"><v>3</v></c><c r="E1"><v>5</v></c></row>',
            before='<cols><col min="2" max="3" hidden="1"/><col min="3" max="4000000000" hidden="1"/>'
                   '<col min="1" max="1" hidden="0"/></cols>',
        ))
        row, = assembled.sheets[0].rows
        self.assertEqual([cell.hidden for cell in row.cells], [False, True, True])
        self.assertLess(self.output.stat().st_size, 1_000)

    def test_custom_and_builtin_styles_keep_stored_numbers_at_their_coordinates(self) -> None:
        """A quotation reads the shown text, and code can still recover the stored amount."""
        # spreadsheet-number-formats.md sections 1.2, 5.3: the file can supply a code even for a built-in id.
        styles = _formats(201, 4, 0, custom={201: "#,##0.00", 4: "0000.0"})
        parts = _parts(
            '<row r="7"><c r="B7" s="0"><v>-1234.506</v></c>'
            '<c r="D7" s="1"><f>3+4</f><v>7</v></c><c r="E7" s="2"><v>7</v></c></row>',
            styles=styles,
        )
        assembled = self.read(parts)
        self.assertEqual(assembled.text, "Invented\n\n\t-1,234.51\t\t0007.0\t7")
        sheet_span, = assembled.sheets
        row, = sheet_span.rows
        self.assertEqual((sheet_span.position, row.number), (1, 7))
        self.assertEqual(_cells(assembled, row), [
            (2, "-1,234.51", "number"), (4, "0007.0", "number"), (5, "7", "number"),
        ])
        stored = {(book.position, line.number, cell.column): cell.stored
                  for book in assembled.sheets for line in book.rows for cell in line.cells}
        self.assertEqual(stored, {(1, 7, 2): "-1234.506", (1, 7, 4): "7", (1, 7, 5): None})
        self.assertTrue(row.cells[1].formula)
        self.assertEqual(assembled.counts, table.Closing(1, 1, 3, 0, 0, 0, 0))

    def test_unknown_format_counts_only_number_cells_per_sheet_and_in_total(self) -> None:
        parts = _parts(
            '<row><c s="1"><v>1234.50</v></c><c s="1" t="str"><v>invented</v></c></row>',
            styles=_formats(0, 213, custom={213: "0.00E+00"}),
        )
        parts["xl/workbook.xml"] = _book(("First", "sheet1", "visible"), ("Second", "sheet2", "visible"))
        parts["xl/_rels/workbook.xml.rels"] = _rels(
            ("sheet1", "worksheet", "worksheets/sheet1.xml"), ("sheet2", "worksheet", "worksheets/sheet2.xml"),
            ("styles", "styles", "styles.xml"),
        )
        parts["xl/worksheets/sheet2.xml"] = _worksheet(
            '<row><c s="1"><v>8</v></c><c s="1"><f>2-2</f><v>0</v></c><c><v>9</v></c></row>'
        )
        assembled = self.read(parts)
        self.assertEqual(assembled.text, "First\n\n1234.5\tinvented\n\nSecond\n\n8\t0\t9")
        self.assertTrue(all(cell.stored is None for span in assembled.sheets for row in span.rows for cell in row.cells))
        wire = [json.loads(line) for line in self.output.read_bytes().splitlines()]
        self.assertEqual([line["formats_not_rendered"] for line in wire if line["kind"] == "sheet_end"], [1, 2])
        self.assertEqual(assembled.counts, table.Closing(2, 2, 5, 0, 0, 0, 3))

    def test_shown_text_emptied_by_the_cell_rule_keeps_the_number_and_counts_once(self) -> None:
        # The optional digit disappears on zero. The quoted OOXML escape leaves a control alone.
        parts = _parts('<row><c s="1"><v>0</v></c></row>', styles=_formats(0, 201, custom={201: '#"_x0001_"'}))
        assembled = self.read(parts)
        row, = assembled.sheets[0].rows
        self.assertEqual(_cells(assembled, row), [(1, "0", "number")])
        self.assertIsNone(row.cells[0].stored)
        self.assertEqual(assembled.counts.formats_not_rendered, 1)

    def test_builtin_number_formats_include_locale_dates_and_exclude_elapsed_time(self) -> None:
        # ingestion-spreadsheets.md sections 4.2, 10: the oracle reads locale-bound date ids as numbers.
        date_ids = (*range(14, 23), *range(27, 37), 45, 47, *range(50, 59), *range(71, 82))
        cases = [(identifier, "61", "1900-03-01", "date") for identifier in date_ids]
        cases.extend((
            (0, "61", "61", "number"), (46, "1.25", "1.25", "number"),
            (18, ".5", "12:00:00", "time"), (45, ".25", "06:00:00", "time"),
            (22, "61.5", "1900-03-01T12:00:00", "datetime"),
        ))
        rows = "<row>" + "".join(f'<c s="{index}"><v>{raw}</v></c>'
                                    for index, (_, raw, _, _) in enumerate(cases)) + "</row>"
        assembled = self.read(_parts(rows, styles=_formats(*(identifier for identifier, *_ in cases))))
        self.assertEqual(_cells(assembled, assembled.sheets[0].rows[0]), [
            (column, value, kind) for column, (_, _, value, kind) in enumerate(cases, 1)
        ])

    def test_custom_first_section_format_rule_and_escaped_letters(self) -> None:
        # ingestion-spreadsheets.md section 4.2: the rule ignores quoted text, bracket groups and escaped letters.
        formats = (
            ("yyyy-mm-dd;@", "1900-03-01", "date"),
            ("[$-409]d-mmm-yy", "1900-03-01", "date"),
            ("[Red]d/m", "1900-03-01", "date"),
            ("[>=100]d;0", "1900-03-01", "date"),
            ("Standard", "1900-03-01", "date"),
            ('0.0 "m"', "61.0 m", "number"),
            (r"0\m", "61m", "number"),
            ("0_m", "61", "number"),
            ("[Red]0", "61", "number"),
            ("0.00;d", "61", "number"),
            ("[h]:mm:ss", "61", "number"),
            ("[Red][mm]:ss", "61", "number"),
            ("[ss]", "61", "number"),
            ("+[h]:mm;-[h]:mm", "61", "number"),
            ('"elapsed "[h]:mm', "61", "number"),
        )
        custom = {200 + index: code for index, (code, _, _) in enumerate(formats)}
        # The default cell style points to the first number format even without c/@s.
        rows = '<row><c><v>61</v></c>' + "".join(f'<c s="{index}"><v>61</v></c>'
                                               for index in range(1, len(formats))) + "</row>"
        assembled = self.read(_parts(rows, styles=_formats(*custom, custom=custom)))
        self.assertEqual(_cells(assembled, assembled.sheets[0].rows[0]), [
            (column, value, kind) for column, (_, value, kind) in enumerate(formats, 1)
        ])

    def test_date_systems_and_phantom_day(self) -> None:
        # ingestion-spreadsheets.md sections 4.3, 8: the strict system has no phantom day and the 1904 setting takes precedence.
        rows = '<row>' + ''.join(f'<c><v>{value}</v></c>' for value in (1, 59, 60, 61)) + '</row>'
        compatibility = ("1900-01-01", "1900-02-28", "60", "1900-03-01")
        strict_dates = ("1899-12-31", "1900-02-27", "1900-02-28", "1900-03-01")
        mac_dates = ("1904-01-02", "1904-02-29", "1904-03-01", "1904-03-02")
        for strict, conformance, date1904, expected in (
            (False, None, None, compatibility),
            (True, None, "false", compatibility),
            (True, "strict", "0", strict_dates),
            (False, None, "1", mac_dates),
            (True, "strict", "true", mac_dates),
        ):
            with self.subTest(conformance=conformance, date1904=date1904):
                assembled = self.read(_parts(rows, styles=_formats(14), strict=strict,
                                             conformance=conformance, date1904=date1904))
                self.assertEqual(_cells(assembled, assembled.sheets[0].rows[0]), [
                    (column, value, "number" if value == "60" else "date") for column, value in enumerate(expected, 1)
                ])

    def test_negative_phantom_fraction_and_out_of_range_serials_remain_numbers(self) -> None:
        # ingestion-spreadsheets.md section 4.3: the last whole date is 9999-12-31 and 60 is fictional.
        for epoch, date1904 in ((date(1899, 12, 30), None), (date(1904, 1, 1), "1")):
            with self.subTest(date1904=date1904):
                last_serial = (date.max - epoch).days
                cases = [('-1.5', '-1.5', 'number'), (str(last_serial), date.max.isoformat(), 'date'),
                         (str(last_serial + 1), str(last_serial + 1), 'number')]
                if date1904 is None:
                    cases.append(("60.5", "60.5", "number"))
                rows = "<row>" + "".join(f"<c><v>{raw}</v></c>" for raw, _, _ in cases) + "</row>"
                assembled = self.read(_parts(rows, styles=_formats(14), date1904=date1904))
                self.assertEqual(_cells(assembled, assembled.sheets[0].rows[0]), [
                    (column, value, kind) for column, (_, value, kind) in enumerate(cases, 1)
                ])

    def test_times_preserve_eighth_seconds_and_round_without_invalid_days(self) -> None:
        # ingestion-spreadsheets.md section 4.3: fractions are times of day, except serial 60 in compatibility.
        last_serial = (date.max - date(1899, 12, 30)).days
        cases = (
            ("0", "00:00:00", "time"),
            ("0.00000144675925925926", "00:00:00.125", "time"),
            ("0.00000289351851851852", "00:00:00.250", "time"),
            ("61.0000014467592593", "1900-03-01T00:00:00.125", "datetime"),
            ("61.0000028935185185", "1900-03-01T00:00:00.250", "datetime"),
            ("0.99999999999", "00:00:00", "time"),
            ("61.99999999999", "1900-03-02T00:00:00", "datetime"),
            ("59.99999999999", "1900-02-28T23:59:59.999", "datetime"),
            (f"{last_serial}.99999999999", "9999-12-31T23:59:59.999", "datetime"),
        )
        rows = "<row>" + "".join(f"<c><v>{raw}</v></c>" for raw, _, _ in cases) + "</row>"
        assembled = self.read(_parts(rows, styles=_formats(22)))
        self.assertEqual(_cells(assembled, assembled.sheets[0].rows[0]), [
            (column, value, kind) for column, (_, value, kind) in enumerate(cases, 1)
        ])

    def test_iso_typed_cells_preserve_date_time_and_invalid_text(self) -> None:
        # ingestion-spreadsheets.md sections 4.3, 8: the accepted ISO forms in Office are only partly documented.
        values = (
            ("2027-03-05", "date"), ("2027-03-05T12:34", "datetime"),
            ("2027-03-05T12:34:56.125Z", "datetime"), ("13:45:00", "time"),
            ("2027-03-05T12:34:56+05:30", "datetime"),
            ("20270305", "date"), ("20270305T123456", "datetime"), ("134500", "time"),
            ("2027-02-30", "text"), ("25:00:00", "text"), ("PT30H", "text"),
            ("invented", "text"), ("2027-03-05X12:34:56", "text"), ("13:45:00+01:99", "text"),
        )
        rows = "<row>" + "".join(f'<c t="d"><v>{value}</v></c>' for value, _ in values) + "</row>"
        assembled = self.read(_parts(rows, strict=True, conformance="strict"))
        self.assertEqual(_cells(assembled, assembled.sheets[0].rows[0]), [
            (column, value, kind) for column, (value, kind) in enumerate(values, 1)
        ])

    def test_formula_holds_the_cached_value_by_type_and_omits_its_expression(self) -> None:
        # ingestion-spreadsheets.md sections 3.1, 8: cached-value fixtures are written by hand.
        marker = "FICTITIOUS_FORMULA_SENTINEL"
        formula = f'<f>{marker}</f>'
        rows = (
            f'<row><c>{formula}<v>2</v></c><c t="n">{formula}<v>3.25</v></c>'
            f'<c t="str">{formula}<v>invented cached</v></c><c t="s">{formula}<v>0</v></c>'
            f'<c t="b">{formula}<v>1</v></c><c t="e">{formula}<v>#INVENTED!</v></c>'
            f'<c t="d">{formula}<v>2027-03-05</v></c><c s="1">{formula}<v>61.5</v></c>'
            f'<c t="inlineStr">{formula}<is><t>inline cache</t></is></c></row>'
        )
        assembled = self.read(_parts(rows, shared="<sst><si><t>shared cache</t></si></sst>",
                                     styles=_formats(0, 22), strict=True, conformance="strict"))
        row, = assembled.sheets[0].rows
        self.assertEqual(_cells(assembled, row), [
            (1, "2", "number"), (2, "3.25", "number"), (3, "invented cached", "text"),
            (4, "shared cache", "text"), (5, "TRUE", "boolean"), (6, "#INVENTED!", "error"),
            (7, "2027-03-05", "date"), (8, "1900-03-01T12:00:00", "datetime"), (9, "inline cache", "text"),
        ])
        self.assertTrue(all(cell.formula for cell in row.cells))
        self.assertEqual(assembled.counts.formulas_without_cache, 0)
        self.assertNotIn(marker, assembled.text)
        self.assertNotIn(marker.encode(), self.output.read_bytes())

    def test_missing_formula_caches_are_omitted_and_counts_sum_across_sheets(self) -> None:
        rows = ('<row><c><f>invented</f></c><c t="str"><f>invented</f><v/></c>'
                '<c t="s"><f>invented</f><v>0</v></c><c><v>7</v></c></row>')
        parts = _parts(rows, shared="<sst><si/></sst>")
        parts["xl/workbook.xml"] = _book(("First", "sheet1", "visible"), ("Second", "sheet2", "visible"))
        parts["xl/_rels/workbook.xml.rels"] = _rels(
            ("sheet1", "worksheet", "worksheets/sheet1.xml"), ("sheet2", "worksheet", "worksheets/sheet2.xml"),
            ("shared", "sharedStrings", "sharedStrings.xml"),
        )
        parts["xl/worksheets/sheet2.xml"] = _worksheet('<row><c><v>8</v></c><c><f>invented</f><v/></c></row>')
        assembled = self.read(parts)
        first, second = assembled.sheets
        self.assertEqual(_cells(assembled, first.rows[0]), [(4, "7", "number")])
        self.assertEqual(_cells(assembled, second.rows[0]), [(1, "8", "number")])
        self.assertEqual(assembled.counts, table.Closing(2, 2, 2, 3, 0, 0, 0))
        wire = [json.loads(line) for line in self.output.read_bytes().splitlines()]
        self.assertEqual([record["formulas_without_cache"] for record in wire if record["kind"] == "sheet_end"], [2, 1])

    def test_shared_formula_dependent_is_flagged_without_an_expression(self) -> None:
        # ingestion-spreadsheets.md section 3.2: the dependent has its own formula element, without text.
        assembled = self.read(_parts(
            '<row r="1"><c r="A1"><f t="shared" si="0" ref="A1:A2">invented</f><v>4</v></c></row>'
            '<row r="2"><c r="A2"><f t="shared" si="0"/><v>5</v></c><c r="B2"><v>6</v></c></row>',
        ))
        first, second = assembled.sheets[0].rows
        self.assertEqual(_cells(assembled, first), [(1, "4", "number")])
        self.assertEqual(_cells(assembled, second), [(1, "5", "number"), (2, "6", "number")])
        self.assertTrue(first.cells[0].formula)
        self.assertEqual([cell.formula for cell in second.cells], [True, False])

    def test_array_and_data_table_ranges_flag_valued_cells_without_expanding(self) -> None:
        # ingestion-spreadsheets.md section 3.2: the range's other cells need no formula element.
        assembled = self.read(_parts(
            '<row r="1"><c r="B1"><v>2</v></c>'
            '<c r="A1"><f t="array" ref="A1:B4000000000">invented</f><v>1</v></c>'
            '<c r="C1"><v>3</v></c></row>'
            '<row r="2"><c r="B2"><v>5</v></c><c r="C2"><f t="dataTable" ref="C2:D3"/><v>6</v></c>'
            '<c r="D2"><v>7</v></c><c r="E2"><v>8</v></c></row>'
            '<row r="3"><c r="D3"><v>9</v></c></row>'
            '<row r="4"><c r="A4"><v>10</v></c><c r="D4"><v>11</v></c></row>',
        ))
        self.assertEqual([[cell.formula for cell in row.cells] for row in assembled.sheets[0].rows], [
            [True, True, False], [True, True, True, False], [True], [True, False],
        ])
        self.assertEqual(assembled.counts, table.Closing(1, 4, 10, 0, 0, 0, 0))
        self.assertLess(self.output.stat().st_size, 2_000)


class ShownFigures(_WorkbookReader):
    """The details check holds a sentence against the reader's canonical workbook text."""

    def test_shown_figure_passes_and_a_different_figure_is_held(self) -> None:
        for code, stored, shown, faithful, changed in (
            # spreadsheet-number-formats.md section 6: currency symbol and currency code.
            ('"$"#,##0.00', "1234.5", "$1,234.50", "The fee was $1,234.50.", "The fee was $1,243.50."),
            ("[$USD] #,##0.00", "5678.9", "USD 5,678.90", "The fee was USD 5,678.90.", "The fee was USD 5,678.91."),
            # spreadsheet-number-formats.md section 4: the quoted rate is the scaled percent.
            ("0.0%", "0.125", "12.5%", "The rate was 12.5%.", "The rate was 12.6%."),
            # spreadsheet-number-formats.md section 1.2: grouped, fixed decimals.
            ("#,##0.00", "12345.678", "12,345.68", "The total was 12,345.68.", "The total was 12,345.67."),
            # spreadsheet-number-formats.md section 2: compare magnitudes only; the check's sign reading is open.
            ("0.00;(0.00)", "-312.6", "(312.60)", "The loss was 312.60.", "The loss was 312.61."),
        ):
            with self.subTest(code=code):
                parts = _parts(f'<row><c s="1"><v>{stored}</v></c></row>', styles=_formats(0, 201, custom={201: code}))
                assembled = self.read(parts)
                self.assertEqual(assembled.text, f"Invented\n\n{shown}")
                source = details.read_source(assembled.text)
                for sentence, expected in ((faithful, True), (changed, False)):
                    with self.subTest(sentence=sentence):
                        figure, = kinds.read_figures(sentence, False)
                        self.assertTrue(figure.values)
                        self.assertEqual(details.holds_figure(figure.values, source), expected)
