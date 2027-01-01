"""The layout wire's framing, page coverage, table cuts, counts and byte ceiling."""

import json
from dataclasses import asdict, replace
from hashlib import sha256
from io import BytesIO
from typing import Any
from unittest import TestCase

from gideon.parse.layoutwire import (
    CELL_RULE,
    LAYOUT_RULE,
    LAYOUT_WIRE_VERSION,
    Closing,
    Header,
    Layout,
    LayoutWireError,
    LayoutWriter,
    Page,
    Part,
    Record,
    Region,
    assemble,
)
from gideon.parse.limits import PDF_OUTPUT_BYTES, LimitExceeded
from gideon.parse.pagewire import page_text

_TEXT = page_text(("Plum 8 kg", "Stock", "Pear", "Total"))
_HEADER = Header(1)
_TABLE = Region("table", rows=((Part(0, 0, 4), Part(0, 5, 6), Part(0, 7, 9)), (2,)))
_PAGE = Page(1, "read", 4, sha256(_TEXT.encode()).hexdigest(), (
    Region("heading", (1,)), _TABLE, Region("body", (3,)),
))
_END = Closing(1, 1, 3, 1, 2)
_CELLS = Header(1, cells=CELL_RULE)
_GRID = (((Part(0, 0, 4), Part(2, 0, 4)), (Part(0, 5, 9),)),)


def _write(*records: Record) -> bytes:
    output = BytesIO()
    writer = LayoutWriter(output)
    for record in records:
        writer.write(record)
    return output.getvalue()


class LayoutRecords(TestCase):
    def test_order_types_states_and_counts(self) -> None:
        header = Header(4)
        pages = (
            _PAGE,
            Page(2, "empty", 0, sha256(b"").hexdigest()),
            Page(3, "model", 4, _PAGE.digest),
            Page(4, "timeout", 4, _PAGE.digest),
        )
        counts = replace(_END, pages=len(pages))
        wire = _write(header, *pages, counts)
        self.assertEqual(assemble(BytesIO(wire)), Layout(header, pages, counts))
        self.assertNotIn(b"Plum", wire)
        self.assertEqual([json.loads(line) for line in wire.splitlines()], [
            {"kind": "header", "pages": 4, "version": LAYOUT_WIRE_VERSION,
             "rule": LAYOUT_RULE, "cells": 0},
            {"kind": "page", "number": 1, "state": "read", "lines": 4, "digest": _PAGE.digest,
             "regions": [
                 {"type": "heading", "lines": [1]},
                 {"type": "table", "rows": [[
                     {"line": 0, "start": 0, "end": 4}, {"line": 0, "start": 5, "end": 6},
                     {"line": 0, "start": 7, "end": 9},
                 ], [2]]},
                 {"type": "body", "lines": [3]},
             ]},
            *({"kind": "page", "number": page.number, "state": page.state,
               "lines": page.lines, "digest": page.digest} for page in pages[1:]),
            {"kind": "closing", **asdict(counts)},
        ])

    def test_cells_and_kept_tables_share_a_page(self) -> None:
        for cause in ("empty", "unplaced", "unsplit"):
            with self.subTest(cause=cause):
                page = replace(_PAGE, regions=(
                    replace(_TABLE, grid=_GRID), Region("table", rows=((1, 3),), kept=cause),
                ))
                counts = Closing(1, 1, 2, 2, 3, grids=1, kept=1)
                wire = _write(_CELLS, page, counts)
                self.assertEqual(assemble(BytesIO(wire)), Layout(_CELLS, (page,), counts))
                header, body, closing = map(json.loads, wire.splitlines())
                self.assertEqual(header["cells"], CELL_RULE)
                first, second = body["regions"]
                self.assertEqual(first["grid"], [[[
                    {"line": 0, "start": 0, "end": 4}, {"line": 2, "start": 0, "end": 4},
                ], [{"line": 0, "start": 5, "end": 9}]]])
                self.assertNotIn("kept", first)
                self.assertEqual(second, {"type": "table", "rows": [[1, 3]], "kept": cause})
                self.assertEqual(closing, {"kind": "closing", **asdict(counts)})

    def test_grid_coverage_is_the_workers_check(self) -> None:
        part = Part(0, 0, 4)
        for grid in ((((part,),),), (((part,), (part,)), ((Part(2, 0, 4),), ()))):
            with self.subTest(grid=grid):
                page = replace(_PAGE, regions=(
                    Region("body", (1, 3)), replace(_TABLE, grid=grid),
                ))
                counts = replace(_END, regions=2, grids=1)
                wire = _write(_CELLS, page, counts)
                self.assertEqual(assemble(BytesIO(wire)), Layout(_CELLS, (page,), counts))

    def test_regions_can_reorder_lines_and_tables_can_share_a_page(self) -> None:
        page = replace(_PAGE, regions=(
            Region("unknown", (3,)), Region("table", rows=((1,),)),
            Region("caption", (0,)), Region("table", rows=((2,),)),
        ))
        counts = Closing(1, 1, 4, 2, 2)
        self.assertEqual(assemble(BytesIO(_write(_HEADER, page, counts))).pages, (page,))


class Refusals(TestCase):
    def refused(self, wire: bytes) -> None:
        with self.assertRaises(LayoutWireError) as raised:
            assemble(BytesIO(wire))
        self.assertEqual(raised.exception.args, ())

    def reject(self, *records: Record) -> None:
        output = BytesIO()
        writer = LayoutWriter(output)
        for record in records[:-1]:
            writer.write(record)
        prefix = output.getvalue()
        bad = records[-1]
        with self.assertRaises(LayoutWireError) as raised:
            writer.write(bad)
        self.assertEqual(raised.exception.args, ())
        self.assertEqual(output.getvalue(), prefix)
        data = asdict(bad)
        suffix = b""
        if isinstance(bad, Header):
            suffix = _write(_HEADER, _PAGE, _END).split(b"\n", 1)[1]
        elif isinstance(bad, Page):
            counts = replace(_END, grids=sum(r.grid is not None for r in bad.regions),
                             kept=sum(r.kept is not None for r in bad.regions))
            suffix = json.dumps({"kind": "closing", **asdict(counts)}).encode() + b"\n"
            for region in data["regions"]:
                for key in ("grid", "kept"):
                    if region[key] is None:
                        del region[key]
                if not region["lines"] or not region["rows"]:
                    del region["lines" if region["type"] == "table" else "rows"]
        line = json.dumps({"kind": bad.kind, **data}).encode() + b"\n"
        self.refused(prefix + line + suffix)

    def test_framing(self) -> None:
        wire = _write(_HEADER, _PAGE, _END)
        header, page, closing = wire.splitlines(keepends=True)
        for case in (
            b"", wire[:-1], wire + b"\n", wire + closing, header + page, b"\xff\n", b"[]\n",
            b"null\n", b"private\n", b'{"kind":"other"}\n',
            b'{"kind":"header",' + header[1:] + page + closing,
            wire.replace(b'"line":0', b'"line":1,"line":0'),
        ):
            with self.subTest(case=case):
                self.refused(case)

    def test_fields_and_shapes(self) -> None:
        wire = _write(_HEADER, _PAGE, _END)
        for index, key in (
            (0, "version"), (0, "rule"), (0, "cells"), (1, "regions"),
            (2, "tables"), (2, "grids"), (2, "kept"),
        ):
            for extra in (False, True):
                with self.subTest(index=index, extra=extra):
                    records = [json.loads(line) for line in wire.splitlines()]
                    if extra:
                        records[index]["extra"] = "private"
                    else:
                        del records[index][key]
                    self.refused(b"".join(json.dumps(row).encode() + b"\n" for row in records))
        for old, new in (
            (b'"regions":[', b'"regions":null,"extra":['),
            (b'"lines":[1]', b'"lines":[1],"rows":[]'), (b'"rows":[', b'"lines":[],"rows":['),
            (b'"lines":[1]', b'"lines":"1"'), (b'"rows":[', b'"rows":null,"extra":['),
            (b'"start":0,', b''), (b'"end":4', b'"end":4,"text":"private"'),
            (b'"rows":[[', b'"rows":[null,['), (b'"lines":[3]', b'"lines":[{}]'),
        ):
            with self.subTest(new=new):
                self.assertIn(old, wire)
                self.refused(wire.replace(old, new))
        fallback = _write(_HEADER, replace(_PAGE, state="model", regions=()), Closing(1, 0, 0, 0, 0))
        self.refused(fallback.replace(b'"state":', b'"regions":[],"state":'))

    def test_grid_and_cause_fields(self) -> None:
        gridded = replace(_TABLE, grid=_GRID)
        for header, heading, table in (
            (_HEADER, _PAGE.regions[0], gridded),
            (_HEADER, _PAGE.regions[0], replace(_TABLE, kept="empty")),
            (_CELLS, Region("heading", (1,), grid=_GRID), gridded),
            (_CELLS, Region("heading", (1,), kept="empty"), gridded),
            (_CELLS, _PAGE.regions[0], _TABLE),
            (_CELLS, _PAGE.regions[0], replace(gridded, kept="empty")),
            (_CELLS, _PAGE.regions[0], replace(_TABLE, kept="mismatch")),
        ):
            with self.subTest(header=header, heading=heading, table=table):
                self.reject(header, replace(_PAGE, regions=(heading, table, _PAGE.regions[2])))
        page = replace(_PAGE, regions=(_PAGE.regions[0], gridded, _PAGE.regions[2]))
        wire = _write(_CELLS, page, replace(_END, grids=1))
        changes: tuple[dict[str, object], ...] = (
            {"extra": 0}, {"kept": None}, {"grid": None}, {"grid": [{}]},
            {"grid": [[{}]]}, {"grid": [[[{"line": 0, "start": 0, "end": 1, "text": "x"}]]]},
        )
        for change in changes:
            with self.subTest(change=change):
                records = [json.loads(line) for line in wire.splitlines()]
                records[1]["regions"][1].update(change)
                self.refused(b"".join(json.dumps(row).encode() + b"\n" for row in records))

    def test_grid_shape(self) -> None:
        part = Part(0, 0, 4)
        grid: Any
        for grid in (
            (), ((),), (((), ()),), (((), (part,)), ((part,),)), ((0,),), (((0,),),),
            *((((bad,),),) for bad in (
                Part(-1, 0, 1), Part(_PAGE.lines, 0, 1), Part(False, 0, 1),
                Part(0, -1, 1), Part(0, False, 1), Part(0, 0, True),
                Part(0, 1, 1), Part(0, 2, 1),
            )),
        ):
            with self.subTest(grid=grid):
                table = replace(_TABLE, grid=grid)
                self.reject(_CELLS, replace(_PAGE, regions=(
                    _PAGE.regions[0], table, _PAGE.regions[2],
                )))

    def test_order_versions_and_counts(self) -> None:
        for records in (
            (_PAGE,), (_HEADER, _HEADER), (_HEADER, _END), (_HEADER, _PAGE, _PAGE),
            (Header(2), _PAGE, _END), (_HEADER, _PAGE, _END, _END),
            (Header(0),), (Header(True),), (Header(1, version=True),), (Header(1, rule=True),),
            (Header(1, version=1),), (Header(1, cells=True),), (Header(1, cells=CELL_RULE + 1),),
            (Header(1, version=LAYOUT_WIRE_VERSION + 1),), (Header(1, rule=LAYOUT_RULE + 1),),
        ):
            with self.subTest(records=records):
                self.reject(*records)
        value: Any
        for key, count in asdict(_END).items():
            for value in (count + 1, True, float(count)):
                with self.subTest(key=key, value=value):
                    self.reject(_HEADER, _PAGE, replace(_END, **{key: value}))

    def test_page_fields_and_states(self) -> None:
        for page in (
            replace(_PAGE, number=0), replace(_PAGE, number=True), replace(_PAGE, number=2),
            replace(_PAGE, lines=-1), replace(_PAGE, lines=True), replace(_PAGE, state="private"),
            replace(_PAGE, digest="x" * 64), replace(_PAGE, digest=_PAGE.digest[:-1]),
            replace(_PAGE, regions=()), replace(_PAGE, lines=0, regions=()),
            replace(_PAGE, state="model"), replace(_PAGE, state="empty", regions=()),
            replace(_PAGE, state="timeout", lines=0, regions=()),
        ):
            with self.subTest(page=page):
                self.reject(_HEADER, page)

    def test_region_types_shapes_and_coverage(self) -> None:
        for region in (
            Region("private", (0, 1, 2, 3)), Region("body"), Region("table"),
            Region("table", (0, 1, 2, 3)), Region("body", rows=((0, 1, 2, 3),)),
            Region("table", (0,), ((1, 2, 3),)), Region("body", (0, 1, 2, 3), ((1,),)),
            Region("body", (0, 1, 2)), Region("body", (0, 1, 2, 4)),
            Region("body", (-1, 1, 2, 3)), Region("body", (0, True, 2, 3)),
            Region("body", (0, 1, 2, 3, 3)), Region("table", rows=((), (0, 1, 2, 3))),
            Region("table", rows=((0, 1, 2, 3, 0),)), Region("table", rows=((0, True, 2, 3),)),
        ):
            with self.subTest(region=region):
                self.reject(_HEADER, replace(_PAGE, regions=(region,)))
        for regions in ((_TABLE, Region("body", (0, 1, 3))), (Region("body", (1, 2, 3)), _TABLE)):
            self.reject(_HEADER, replace(_PAGE, regions=regions))

    def test_parts_are_one_nonempty_run_per_line_in_one_row(self) -> None:
        first = Part(0, 0, 2)
        second = Part(0, 3, 5)
        rows: Any
        for rows in (
            ((first, 1), (second, 2, 3)), ((first, 1, second, 2, 3),),
            ((first, Part(1, 0, 1), second, 2, 3),),
            ((first, 0, 1, 2, 3),), ((0, first, 1, 2, 3),),
            ((second, first, 1, 2, 3),), ((first, Part(0, 2, 5), 1, 2, 3),),
            ((first, Part(0, 4, 5), 1, 2, 3),), ((Part(0, 0, 0), 1, 2, 3),),
            ((first, Part(0, 3, 2), 1, 2, 3),), ((Part(False, 0, 1), 1, 2, 3),),
            ((Part(0, False, 1), 1, 2, 3),), ((Part(0, 0, True), 1, 2, 3),),
            ((Part(0, -1, 1), 1, 2, 3),), ((None, 1, 2, 3),),
        ):
            with self.subTest(rows=rows):
                self.reject(_HEADER, replace(_PAGE, regions=(Region("table", rows=rows),)))


class Ceiling(TestCase):
    def test_each_line_charged_before_write_and_during_assembly(self) -> None:
        records: tuple[Record, ...] = (_HEADER, _PAGE, _END)
        wire = _write(*records)
        self.assertLess(len(wire), PDF_OUTPUT_BYTES)
        self.assertEqual(assemble(BytesIO(wire), len(wire)).counts, _END)
        for index, record in enumerate(records):
            with self.subTest(record=record):
                size = len(_write(*records[:index + 1])) - 1
                output = BytesIO()
                writer = LayoutWriter(output, size)
                for earlier in records[:index]:
                    writer.write(earlier)
                with self.assertRaises(LimitExceeded) as raised:
                    writer.write(record)
                self.assertEqual(raised.exception.reason, "written")
                self.assertEqual(output.getvalue(), _write(*records[:index]))
                with self.assertRaises(LimitExceeded) as raised:
                    assemble(BytesIO(wire), size)
                self.assertEqual(raised.exception.reason, "written")
