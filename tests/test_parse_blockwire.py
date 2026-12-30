"""Web page text, block wire round trips, refusals and byte ceilings."""

import json
import unittest
from dataclasses import asdict, fields
from io import BytesIO
from unittest.mock import patch

from gideon.parse import blockwire, textwire
from gideon.parse.blockwire import (
    BlockWireError,
    BlockWriter,
    Closing,
    Header,
    Heading,
    Paragraph,
    Record,
    Row,
    assemble,
    block_text,
)
from gideon.parse.limits import LimitExceeded

_FACTS = textwire.EncodingFacts("windows-1252", True, 2)
_BLOCKS = (
    Heading("Invented café", 0),
    Heading("Harbour\nplan", 2),
    Paragraph("North dock\nSouth dock"),
    Paragraph("  east\n    west", preformatted=True),
    Row(("", "A 🐈", "B", "")),
)
_REPORT = {
    "scripts": 1, "styles": 2, "images": 3, "frames": 4, "links": 5,
    "addresses_written": 6, "layout_tables": 7,
}
_COUNTS = Closing(headings=2, paragraphs=2, rows=1, **_REPORT)
_RECORDS: tuple[Record, ...] = (Header(_FACTS), *_BLOCKS, _COUNTS)


def _write(records: tuple[Record, ...], ceiling: int = 100_000) -> bytes:
    output = BytesIO()
    writer = BlockWriter(output, ceiling)
    for record in records:
        writer.write(record)
    return output.getvalue()


def _lines() -> list[dict[str, object]]:
    return [json.loads(line) for line in _write(_RECORDS).splitlines()]


def _wire(lines: list[dict[str, object]]) -> bytes:
    return b"".join(json.dumps(line).encode() + b"\n" for line in lines)


def _read(wire: bytes) -> blockwire.Page:
    return assemble(BytesIO(wire), len(wire))


class TextRule(unittest.TestCase):
    def test_source_whitespace_folds_and_break_elements_end_lines(self) -> None:
        self.assertEqual(block_text(" \tNorth\r\n dock\n  east \u00a0"), "North dock east \u00a0")
        self.assertEqual(block_text("North\u00a0\u00a0dock\x0beast\x01"), "North\u00a0\u00a0dock east")
        self.assertEqual(block_text("  North\x0b\tdock\x01 ", preformatted=True), "  North  dock")
        runs = ["  North \t dock ", " \r\n", "", " Cafe\u0301\n  west  "]
        self.assertEqual(block_text(runs), "North dock\nCafé west")
        self.assertEqual(block_text(runs, cell=True), "North dock Café west")
        self.assertEqual(block_text(" \n \t "), "")

    def test_pre_keeps_indentation_and_internal_spaces_and_drops_empty_lines(self) -> None:
        runs = ["\r\n  North  dock\t \r\t \n\t\tCafe\u0301 \r\n", "", "\tEast\tgate \u2003"]
        self.assertEqual(block_text(runs, preformatted=True), "  North  dock\n  Café\n East gate \u2003")
        self.assertEqual(block_text(" \t\r\n \t", preformatted=True), "")

    def test_breaks_in_a_cell_fold_together_with_adjacent_spaces(self) -> None:
        self.assertEqual(block_text(["  A ", " B\t \n C ", "", " D "], cell=True), "A B C D")
        self.assertEqual(block_text(["", "\t", ""], cell=True), "")


class Wire(unittest.TestCase):
    def refuse(self, wire: bytes) -> None:
        with self.assertRaises(BlockWireError) as raised:
            _read(wire)
        self.assertEqual(raised.exception.args, ())
        self.assertIsNone(raised.exception.__cause__)

    def test_writer_and_assembler_agree_on_each_line_and_the_counts(self) -> None:
        output = BytesIO()
        writer = BlockWriter(output, 100_000)
        for record in _RECORDS[:-1]:
            writer.write(record)
        self.assertEqual(writer.closing(**_REPORT), _COUNTS)
        writer.write(writer.closing(**_REPORT))
        wire = output.getvalue()
        self.assertIn("café".encode(), wire)
        self.assertTrue(wire.endswith(b"\n"))
        self.assertEqual([json.loads(line) for line in wire.splitlines()], [
            {"kind": "header", "version": blockwire.BLOCK_WIRE_VERSION, "rule": blockwire.WEB_PAGE_RULE,
             "facts": textwire.facts_object(_FACTS)},
            {"kind": "heading", "level": 0, "text": "Invented café"},
            {"kind": "heading", "level": 2, "text": "Harbour\nplan"},
            {"kind": "paragraph", "text": "North dock\nSouth dock", "preformatted": False},
            {"kind": "paragraph", "text": "  east\n    west", "preformatted": True},
            {"kind": "row", "cells": ["", "A 🐈", "B", ""]},
            {"kind": "closing", **asdict(_COUNTS)},
        ])
        self.assertEqual(_read(wire), blockwire.Page(_FACTS, _BLOCKS, _COUNTS))
        self.assertNotIn("dock", repr(_read(wire)))
        self.assertNotIn("café", repr(_read(wire)))

    def test_writer_omits_empty_blocks_and_keeps_empty_cells_in_a_valued_row(self) -> None:
        empty = (Heading("", 0), Paragraph("  "), Paragraph("\n", True), Row(()), Row(("", "")))
        row = Row(("", "invented", ""))
        wire = _write((Header(_FACTS), *empty, row, Closing(rows=1)))
        self.assertEqual(_read(wire).blocks, (row,))

    def test_every_heading_level(self) -> None:
        levels = tuple(Heading(f"Invented {level}", level) for level in range(7))
        wire = _write((Header(_FACTS), *levels, Closing(headings=len(levels))))
        self.assertEqual(_read(wire).blocks, levels)

    def test_record_order_and_title_position(self) -> None:
        lines = _lines()
        for invalid in (
            [], lines[1:], lines[:-1], [lines[-1], *lines[:-1]], [lines[0], *lines],
            [*lines, lines[-1]], [*lines, lines[1]], [lines[0], lines[2], lines[1], *lines[3:]],
            [*lines[:2], dict(lines[2], level=0), *lines[3:]],
        ):
            with self.subTest(invalid=invalid):
                self.refuse(_wire(invalid))

    def test_malformed_json_utf8_and_record_shapes(self) -> None:
        wire = _write(_RECORDS)
        for invalid in (
            wire[:-1], b"\n" + wire, b"[]\n", b"null\n", b"{}\n", b"\xff\n", b"[" * 2000 + b"\n",
            wire.replace(b'"kind"', b'"kind":"unknown","kind"', 1),
            wire.replace(b'"word"', b'"word":"invented","word"', 1),
            wire.replace(b"North", rb"\ud800"), wire.replace(b"North", b"\xff"),
        ):
            with self.subTest(invalid=invalid[:50]):
                self.refuse(invalid)
        for index, line in enumerate(_lines()):
            for key in line:
                with self.subTest(index=index, missing=key):
                    lines = _lines()
                    del lines[index][key]
                    self.refuse(_wire(lines))
            for change in ({"kind": "invented"}, {"unexpected": "invented"}):
                with self.subTest(index=index, change=change):
                    lines = _lines()
                    lines[index].update(change)
                    self.refuse(_wire(lines))

    def test_wire_and_rule_must_be_the_current_integers_and_facts_must_be_checked(self) -> None:
        lines = _lines()
        for key in ("version", "rule"):
            version = lines[0][key]
            assert isinstance(version, int)
            for value in (version - 1, version + 1, True, float(version), str(version), None):
                with self.subTest(key=key, value=value):
                    self.refuse(_wire([dict(lines[0], **{key: value}), *lines[1:]]))
        facts = textwire.facts_object(_FACTS)
        for bad in (None, {}, facts | {"word": "invented"}, facts | {"assumed": 1}, facts | {"replaced": -1}):
            with self.subTest(bad=bad):
                self.refuse(_wire([dict(lines[0], facts=bad), *lines[1:]]))

    def test_level_and_preformatted_flag_are_strictly_typed(self) -> None:
        for index, key, invalid in (
            (1, "level", (-1, 7, True, False, 1.0, "2", None)),
            (3, "preformatted", (0, 1, 1.0, "false", None)),
        ):
            for value in invalid:
                with self.subTest(key=key, value=value):
                    lines = _lines()
                    lines[index][key] = value
                    self.refuse(_wire(lines))

    def test_text_is_already_canonical_in_every_block_and_cell(self) -> None:
        for value in (
            None, 4, False, "", " ", "\n", "\nA", "A\n", "A\n\nB", "A\tB", "A\rB",
            "A \nB", "A ", "Cafe\u0301",
        ):
            for index in (1, 3, 4, 5):
                with self.subTest(index=index, value=value):
                    lines = _lines()
                    if index == 5:
                        lines[index]["cells"] = [value]
                    else:
                        lines[index]["text"] = value
                    self.refuse(_wire(lines))
        for value in (" A", "A  B", "A\n B"):
            for index in (1, 3):
                with self.subTest(index=index, value=value):
                    lines = _lines()
                    lines[index]["text"] = value
                    self.refuse(_wire(lines))

    def test_cells_are_a_nonempty_array_of_single_lines_with_some_text(self) -> None:
        invalid: tuple[object, ...] = (
            "invented", {}, None, [], ["", ""], ["A", None], [["A"]], ["A\nB"], ["A  B"], [" A"],
        )
        for cells in invalid:
            with self.subTest(cells=cells):
                lines = _lines()
                lines[-2]["cells"] = cells
                self.refuse(_wire(lines))

    def test_block_counts_are_recomputed_and_reports_are_carried(self) -> None:
        lines = _lines()
        counted = {"headings", "paragraphs", "rows"}
        self.assertEqual({item.name for item in fields(Closing)}, counted | _REPORT.keys())
        for key in counted:
            for difference in (-1, 1):
                with self.subTest(key=key, difference=difference):
                    self.refuse(_wire([*lines[:-1], dict(lines[-1], **{key: getattr(_COUNTS, key) + difference})]))
        for key in _REPORT:
            for value in (0, 123):
                with self.subTest(key=key, value=value):
                    wire = _wire([*lines[:-1], dict(lines[-1], **{key: value})])
                    self.assertEqual(getattr(_read(wire).counts, key), value)
        for key in counted | _REPORT.keys():
            for invalid in (-1, 1.5, True, False, "1", None):
                with self.subTest(key=key, invalid=invalid):
                    self.refuse(_wire([*lines[:-1], dict(lines[-1], **{key: invalid})]))


class Ceilings(unittest.TestCase):
    def test_wire_includes_every_terminator_and_stops_before_writing_the_overflow(self) -> None:
        wire = _write(_RECORDS)
        self.assertEqual(_write(_RECORDS, len(wire)), wire)
        self.assertEqual(_read(wire).counts, _COUNTS)
        for index in (0, 2, len(_RECORDS) - 1):
            with self.subTest(index=index):
                before = _write(_RECORDS[:index])
                ceiling = len(_write(_RECORDS[:index + 1])) - 1
                output = BytesIO()
                writer = BlockWriter(output, ceiling)
                for record in _RECORDS[:index]:
                    writer.write(record)
                with self.assertRaisesRegex(LimitExceeded, "^written$"):
                    writer.write(_RECORDS[index])
                self.assertEqual(output.getvalue(), before)
                with self.assertRaisesRegex(LimitExceeded, "^written$"):
                    assemble(BytesIO(wire), ceiling)

    def test_utf8_bytes_accumulate_across_all_texts_without_block_or_cell_separators(self) -> None:
        # The JSON always costs more than its text. Seed the text total to exercise it independently.
        wire = _write(_RECORDS)
        texts = [text for block in _BLOCKS for text in (block.cells if isinstance(block, Row) else (block.text,))]
        size = sum(len(text.encode()) for text in texts)
        budget = blockwire._Budget

        def seeded(ceiling: int) -> blockwire._Budget:
            return budget(ceiling, text_bytes=len(wire) - size)

        with patch.object(blockwire, "_Budget", seeded):
            self.assertEqual(_write(_RECORDS, len(wire)), wire)
            self.assertEqual(_read(wire).counts, _COUNTS)
            output = BytesIO()
            writer = BlockWriter(output, len(wire) - 1)
            for record in _RECORDS[:-2]:
                writer.write(record)
            before = output.getvalue()
            with self.assertRaisesRegex(LimitExceeded, "^written$"):
                writer.write(_RECORDS[-2])
            self.assertEqual(output.getvalue(), before)
            with self.assertRaisesRegex(LimitExceeded, "^written$"):
                assemble(BytesIO(wire), len(wire) - 1)
