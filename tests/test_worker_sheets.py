"""Spreadsheet sections, chunks and row anchors over fictitious workbooks."""

import json
import tempfile
import unittest
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import openpyxl

from gideon.parse import sheet, table
from gideon.parse.limits import SHEET_OUTPUT_BYTES, Limits
from gideon.worker import chunker, documents, sections, sheets
from gideon.worker.pipeline import PIPELINE_VERSION, PIPELINES

_PIPELINE = PIPELINES[PIPELINE_VERSION]
_DOC_ID = "fictitious-sheet-document"


def _assemble(*records: table.Record) -> table.Table:
    wire = BytesIO()
    writer = table.TableWriter(wire, SHEET_OUTPUT_BYTES)
    for record in records:
        writer.write(record)
    wire.seek(0)
    return table.assemble(wire, SHEET_OUTPUT_BYTES)


def _workbook() -> table.Table:
    return _assemble(
        table.Header(),
        table.Sheet(1, "Invented café", "hidden", True),
        table.Row(2, True, (
            table.Cell(2, "invented bowl", "text"), table.Cell(4, "73.125", "number", True),
        )),
        table.Row(4, False, (
            table.Cell(1, "other invented", "text"), table.Cell(3, "FALSE", "boolean"),
        )),
        table.Row(7, False, (
            table.Cell(1, "another item", "text"), table.Cell(2, "#VALUE!", "error"),
        )),
        table.SheetEnd(("B2:C2",), (4,)),
        table.Sheet(2, "Fictitious chart", "visible", False),
        table.SheetEnd(),
        table.Sheet(3, "Fictitious ledger", "very_hidden", True),
        table.Row(1, False, (
            table.Cell(1, "2027-04-05", "date"), table.Cell(2, "00:07:08.125", "time"),
        )),
        table.SheetEnd(),
        table.Closing(3, 4, 8, 0, 1, 0, 0),
    )


class SheetSections(unittest.TestCase):
    def assert_tiles(self, text: str, spans: tuple[sections.Section, ...]) -> None:
        self.assertEqual(spans[0].char_start, 0)
        self.assertEqual(spans[-1].char_end, len(text))
        self.assertEqual([span.char_end for span in spans[:-1]], [span.char_start for span in spans[1:]])
        self.assertTrue(all(span.char_start < span.char_end for span in spans))
        self.assertTrue(all(span.typed_by == "element" for span in spans))
        self.assertTrue(all((span.label, span.ref_offset, span.parent) == (None, None, None) for span in spans))
        self.assertEqual("".join(text[span.char_start:span.char_end] for span in spans), text)
        rows = documents.section_rows(_DOC_ID, _PIPELINE.version, spans)
        self.assertEqual([row.section_type for row in rows], [span.section_type for span in spans])
        self.assertEqual([row.ordinal for row in rows], list(range(len(rows))))

    def test_opening_grows_by_whole_rows_to_the_target_and_sections_tile(self) -> None:
        assembled = _workbook()
        expected_opening = "Invented café\n\n\tinvented bowl\t\t73.125\n\nother invented\t\tFALSE\n\n"
        pipeline = replace(_PIPELINE, chunk_target=len(expected_opening))
        text, spans, _ = sheets.build(assembled, pipeline, len)
        self.assertEqual(text, assembled.text)
        self.assert_tiles(text, spans)
        self.assertEqual([span.section_type for span in spans], ["heading", "table", "heading", "heading"])
        self.assertEqual([text[span.char_start:span.char_end] for span in spans], [
            expected_opening,
            "another item\t#VALUE!\n\n",
            "Fictitious chart\n\n",
            "Fictitious ledger\n\n2027-04-05\t00:07:08.125",
        ])
        self.assertEqual(len(text[spans[0].char_start:spans[0].char_end]), pipeline.chunk_target)
        self.assertGreater(len(text[:spans[1].char_end]), pipeline.chunk_target)
        self.assertEqual(set(sheets.UPLOAD_SECTION_TYPES), {"heading", "table"})
        self.assertTrue(set(sheets.UPLOAD_SECTION_TYPES).isdisjoint(sections.SECTION_TYPES))

    def test_opening_always_contains_name_and_first_row_even_past_target(self) -> None:
        assembled = _workbook()
        pipeline = replace(_PIPELINE, chunk_target=1)
        text, spans, _ = sheets.build(assembled, pipeline, len)
        self.assert_tiles(text, spans)
        self.assertEqual([text[span.char_start:span.char_end] for span in spans], [
            "Invented café\n\n\tinvented bowl\t\t73.125\n\n",
            "other invented\t\tFALSE\n\nanother item\t#VALUE!\n\n",
            "Fictitious chart\n\n",
            "Fictitious ledger\n\n2027-04-05\t00:07:08.125",
        ])
        self.assertGreater(spans[0].char_end, pipeline.chunk_target)

    def test_sheet_whose_rows_all_fit_has_one_heading_section(self) -> None:
        assembled = _workbook()
        text, spans, _ = sheets.build(assembled, replace(_PIPELINE, chunk_target=len(assembled.text)), len)
        self.assert_tiles(text, spans)
        self.assertEqual([span.section_type for span in spans], ["heading"] * len(assembled.sheets))
        self.assertEqual([text[span.char_start:span.char_end].split("\n\n", 1)[0] for span in spans], [
            "Invented café", "Fictitious chart", "Fictitious ledger",
        ])

    def test_delimited_sheet_starts_with_its_first_row_including_leading_tabs(self) -> None:
        assembled = _assemble(
            table.Header(), table.Sheet(1, None, "visible", True),
            table.Row(4, False, (table.Cell(3, "invented first", "text"),)),
            table.Row(9, False, (table.Cell(1, "invented next", "text"),)),
            table.SheetEnd(), table.Closing(1, 2, 2, 0, 0, 0, 0),
        )
        text, spans, anchors = sheets.build(assembled, replace(_PIPELINE, chunk_target=1), len)
        self.assert_tiles(text, spans)
        self.assertEqual([span.section_type for span in spans], ["heading", "table"])
        self.assertEqual(text[:spans[0].char_end], "\t\tinvented first\n\n")
        self.assertEqual(text[spans[1].char_start:], "invented next")
        self.assertEqual([anchor.label for anchor in anchors], ["4", "9"])
        self.assertEqual(text[anchors[0].char_start:anchors[0].char_end], "invented first")
        for anchor in anchors:
            self.assertEqual(set(anchor.attrs), {"scheme", "cells"})
            self.assertEqual(anchor.attrs["scheme"], "1")


class SheetAnchors(unittest.TestCase):
    def test_anchors_and_cell_ranges_slice_to_values_and_only_hold_metadata(self) -> None:
        assembled = _workbook()
        text, _, anchors = sheets.build(assembled, _PIPELINE, len)
        names = ("Invented café", "Fictitious chart", "Fictitious ledger")
        expected: tuple[
            tuple[int, str, str, bool, str, tuple[tuple[int, str, str, dict[str, documents.JSONValue]], ...]],
            ...,
        ] = (
            (1, "2", "hidden", True, "invented bowl\t\t73.125", (
                (2, "invented bowl", "text", {"merged": "B2:C2"}),
                (4, "73.125", "number", {"formula": True, "hidden": True}),
            )),
            (1, "4", "hidden", False, "other invented\t\tFALSE", (
                (1, "other invented", "text", {}), (3, "FALSE", "boolean", {}),
            )),
            (1, "7", "hidden", False, "another item\t#VALUE!", (
                (1, "another item", "text", {}), (2, "#VALUE!", "error", {}),
            )),
            (3, "1", "very_hidden", False, "2027-04-05\t00:07:08.125", (
                (1, "2027-04-05", "date", {}), (2, "00:07:08.125", "time", {}),
            )),
        )
        values = [cell[1] for *_, cells in expected for cell in cells]
        for anchor, (position, label, state, hidden, row_text, cells) in zip(anchors, expected, strict=True):
            with self.subTest(position=position, row=label):
                self.assertEqual((anchor.kind, anchor.label), ("sheet_row", label))
                self.assertEqual(text[anchor.char_start:anchor.char_end], row_text)
                self.assertEqual(anchor.char_start, text.index(cells[0][1]))
                self.assertEqual(anchor.char_end, text.index(cells[-1][1]) + len(cells[-1][1]))
                name = names[position - 1]
                start = text.index(name)
                attrs: dict[str, documents.JSONValue] = {
                    "scheme": str(position), "name": [start, start + len(name)], "state": state,
                    "cells": [],
                }
                if hidden:
                    attrs["hidden"] = True
                cell_attrs = anchor.attrs["cells"]
                assert isinstance(cell_attrs, list)
                expected_cell_attrs: list[documents.JSONValue] = []
                for actual, (column, value, kind, flags) in zip(cell_attrs, cells, strict=True):
                    assert isinstance(actual, dict)
                    start, end = actual["start"], actual["end"]
                    assert isinstance(start, int) and isinstance(end, int)
                    self.assertEqual(text[start:end], value)
                    self.assertGreaterEqual(start, anchor.char_start)
                    self.assertLessEqual(end, anchor.char_end)
                    expected_cell_attrs.append({
                        "column": column, "start": text.index(value), "end": text.index(value) + len(value),
                        "type": kind, **flags,
                    })
                attrs["cells"] = expected_cell_attrs
                self.assertEqual(anchor.attrs, attrs)
                serialized = json.dumps(dict(anchor.attrs))
                for value in (*names, *values):
                    self.assertNotIn(value, serialized)

    def test_formatted_anchor_has_only_the_flag_and_shown_offsets(self) -> None:
        """The stored number stays off the row anchor; only a flag marks the cell."""
        assembled = _assemble(
            table.Header(), table.Sheet(1, None, "visible", True),
            table.Row(1, False, (
                table.Cell(1, "1,234.50", "number", stored="1234.501"),
                table.Cell(2, "7", "number"),
            )),
            table.SheetEnd(), table.Closing(1, 1, 2, 0, 0, 0, 0),
        )
        text, _, anchors = sheets.build(assembled, _PIPELINE, len)
        anchor, = anchors
        self.assertEqual(text, "1,234.50\t7")
        self.assertEqual(anchor.attrs["cells"], [
            {"column": 1, "start": 0, "end": 8, "type": "number", "formatted": True},
            {"column": 2, "start": 9, "end": 10, "type": "number"},
        ])
        self.assertNotIn("1234.501", json.dumps(dict(anchor.attrs)))

    def test_shared_document_writer_keeps_nested_json_and_anchor_ids(self) -> None:
        _, _, anchors = sheets.build(_workbook(), _PIPELINE, len)
        rows = documents.anchor_rows(_DOC_ID, _PIPELINE.version, anchors)
        statements = documents.anchor_statements(_DOC_ID, _PIPELINE.version, rows)
        self.assertEqual(len(rows), len(anchors))
        for anchor, row, statement in zip(anchors, rows, statements, strict=True):
            scheme = anchor.attrs["scheme"]
            assert isinstance(scheme, str)
            self.assertEqual(row.anchor_id, documents.anchor_id(
                _DOC_ID, _PIPELINE.version, anchor.kind, scheme, anchor.char_start, anchor.char_end,
            ))
            self.assertEqual(row.attrs, anchor.attrs)
            self.assertEqual((row.kind, row.label, row.char_start, row.char_end),
                             (anchor.kind, anchor.label, anchor.char_start, anchor.char_end))
            self.assertEqual(statement[0], documents.ANCHOR_SQL)
            payload = statement[1][-1]
            assert isinstance(payload, str)
            self.assertEqual(json.loads(payload), dict(anchor.attrs))


class SheetRecords(unittest.TestCase):
    def read(
        self, workbook: openpyxl.Workbook,
    ) -> tuple[str, tuple[chunker.NewChunk, ...], tuple[documents.NewAnchor, ...]]:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "invented.xlsx"
            output = Path(directory) / "output"
            workbook.save(source)
            workbook.close()
            sheet.read_path(source, output, Limits())
            with output.open("rb") as wire:
                assembled = table.assemble(wire, SHEET_OUTPUT_BYTES)
        text, spans, anchors = sheets.build(assembled, _PIPELINE, len)
        section_rows = documents.section_rows(_DOC_ID, _PIPELINE.version, spans)
        anchor_rows = documents.anchor_rows(_DOC_ID, _PIPELINE.version, anchors)
        chunks = documents.chunk_rows(_DOC_ID, _PIPELINE, text, section_rows, (), len)
        return text, chunks, anchor_rows

    def test_number_in_chunk_and_intersecting_row_anchor(self) -> None:
        workbook = openpyxl.Workbook()
        workbook.active.title = "Invented first sheet"
        workbook.active.append(["Invented item", 12.5])
        name = "Invented café ledger"
        ledger = workbook.create_sheet(name)
        ledger.append(["Item", "Amount"])
        number = 73.125
        ledger["B7"] = "Invented second item"
        ledger["D7"] = number
        ledger["E7"] = "Invented note"
        text, chunks, anchors = self.read(workbook)

        value = str(number)
        self.assertEqual(text.count(value), 1)
        start = text.index(value)
        end = start + len(value)
        chunk, = [row for row in chunks if row.char_start <= start and end <= row.char_end]
        self.assertIn(value, text[chunk.char_start:chunk.char_end])
        anchor, = [row for row in anchors if row.char_start <= start and end <= row.char_end]
        self.assertLess(max(chunk.char_start, anchor.char_start), min(chunk.char_end, anchor.char_end))
        self.assertEqual((anchor.kind, anchor.label), ("sheet_row", "7"))
        self.assertEqual(anchor.attrs["scheme"], "2")
        offsets = anchor.attrs["name"]
        assert isinstance(offsets, list)
        name_start, name_end = offsets
        assert isinstance(name_start, int) and isinstance(name_end, int)
        self.assertEqual(text[name_start:name_end], name)
        cells = anchor.attrs["cells"]
        assert isinstance(cells, list)
        cell, = [item for item in cells if isinstance(item, dict) and item["column"] == 4]
        self.assertEqual(cell, {"column": 4, "start": start, "end": end, "type": "number"})
        cell_start, cell_end = cell["start"], cell["end"]
        assert isinstance(cell_start, int) and isinstance(cell_end, int)
        self.assertEqual(text[cell_start:cell_end], value)

    def test_row_over_chunk_maximum_splits_at_sentence_boundary_under_one_anchor(self) -> None:
        workbook = openpyxl.Workbook()
        worksheet = workbook.active
        worksheet.title = "Invented long row"
        phrase = "invented content "
        repetitions = _PIPELINE.chunk_maximum // (2 * len(phrase)) + 1
        first = "First " + phrase * repetitions + "sentence."
        second = "Second " + phrase * repetitions + "sentence."
        worksheet["A3"] = first
        worksheet["C3"] = second
        expected = first + "\t\t" + second
        self.assertGreater(len(expected), _PIPELINE.chunk_maximum)
        text, chunks, anchors = self.read(workbook)

        anchor, = anchors
        self.assertEqual((anchor.kind, anchor.label, anchor.attrs["scheme"]), ("sheet_row", "3", "1"))
        self.assertEqual(text[anchor.char_start:anchor.char_end], expected)
        overlapping = [
            row for row in chunks if row.char_start < anchor.char_end and anchor.char_start < row.char_end
        ]
        left, right = overlapping
        boundary = anchor.char_start + len(first) + len("\t\t")
        self.assertEqual(left.char_end, boundary)
        self.assertEqual(right.char_start, boundary)
        self.assertLessEqual(left.char_start, anchor.char_start)
        self.assertGreaterEqual(right.char_end, anchor.char_end)
        self.assertEqual(
            "".join(text[max(row.char_start, anchor.char_start):min(row.char_end, anchor.char_end)]
                    for row in overlapping),
            expected,
        )
        for row in chunks:
            self.assertEqual(row.token_count, len(text[row.char_start:row.char_end]))
            self.assertLessEqual(row.token_count, _PIPELINE.chunk_maximum)
