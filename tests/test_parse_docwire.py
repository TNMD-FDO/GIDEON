"""Document wire round trips, boundary mapping and refusals."""

import json
import unittest
from dataclasses import fields, replace
from io import BytesIO
from unittest.mock import patch

from gideon.parse import docwire, table
from gideon.parse.docwire import (
    Block,
    Closing,
    DocumentWireError,
    DocumentWriter,
    Header,
    Mark,
    Record,
    Reference,
    Story,
    StoryEnd,
    assemble,
    block_text,
)
from gideon.parse.limits import LimitExceeded

_BODY = Block(
    "paragraph", "Café 🐈", inserted=((0, 4),), moved=((5, 6),), hidden=((1, 2),),
    marks=(
        Mark("deleted", "former wording", 0, "A", "a date"),
        Mark("moved", "before", 2),
        Mark("comment", "check", 3, end=6),
        Mark("comment", "aside", 6, unreferenced=True),
    ),
    references=(Reference("footnotes", 1, 6), Reference("endnotes", 1, 0)),
    textbox=True, numbered=True, outline_only=True,
    pictures=1, symbols=2, nested_tables=3, cell_changes=4,
)
_ROW = Block("row", cells=("", "a", "b "), table=1, row=1, hidden=((3, 5),))
_END = StoryEnd(pictures=2, symbols=3, nested_tables=4, cell_changes=5, parts_not_imported=1)
_COUNTS = Closing(
    paragraphs=3, headings=1, tables=1, rows=2, footnotes=1, endnotes=1,
    comments=2, deletions=1, insertions=1, moves=1, hidden=2, textboxes=1,
    pictures=3, numbered=1, outline_only=1, placeholders=2, parts_not_imported=1,
    symbols=5, nested_tables=7, cell_changes=9, unreferenced_comments=1,
)
_RECORDS: tuple[Record, ...] = (
    Header(), Story("body"), Block("heading", "Title", level=0), _BODY,
    _ROW, replace(_ROW, row=2, hidden=()), _END,
    Story("footnotes"), Block("paragraph", "note", ordinal=1),
    Block("paragraph", "more", ordinal=1), StoryEnd(),
    Story("endnotes"), StoryEnd(empty_notes=(1,)),
    Story("furniture"), StoryEnd(placeholders=2), _COUNTS,
)


def _write(records: tuple[Record, ...]) -> bytes:
    output = BytesIO()
    writer = DocumentWriter(output, 1_000_000)
    for record in records:
        writer.write(record)
    return output.getvalue()


def _read(wire: bytes) -> docwire.Document:
    return assemble(BytesIO(wire), len(wire))


class TextRule(unittest.TestCase):
    def test_trim_composition_breaks_controls_and_unsorted_boundaries(self) -> None:
        raw = "  e\u0301x\r\n\f🐈\t!  "
        text, offsets = block_text(raw, (len(raw), 0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 4))
        self.assertEqual(text, "éx\n🐈 !")
        self.assertEqual(offsets, (6, 0, 0, 0, 0, 1, 2, 3, 3, 3, 4, 5, 6, 6, 6, 1))
        self.assertEqual(block_text(raw), (text, ()))
        self.assertEqual(block_text(" \t\r ", (0, 2, 4)), ("", (0, 0, 0)))
        self.assertEqual(block_text("a\fb\rc\x7fd"), ("a\nb\nc d", ()))

    def test_composition_without_combining_class_and_expansion(self) -> None:
        self.assertEqual(block_text("각", (0, 1, 2, 3)), ("각", (0, 0, 0, 1)))
        self.assertEqual(block_text("\u0344", (0, 1)), ("\u0308\u0301", (0, 2)))

    def test_invalid_boundaries(self) -> None:
        for offset in (-1, 2, True):
            with self.subTest(offset=offset), self.assertRaises(DocumentWireError):
                block_text("a", (offset,))


class Wire(unittest.TestCase):
    def refuse(self, *records: Record) -> None:
        with self.assertRaises(DocumentWireError) as raised:
            _read(_write(records))
        self.assertEqual(raised.exception.args, ())

    def test_round_trip_and_streamed_totals(self) -> None:
        output = BytesIO()
        writer = DocumentWriter(output, 1_000_000)
        for record in _RECORDS[:-1]:
            writer.write(record)
        self.assertEqual(writer.closing(), _COUNTS)
        writer.write(writer.closing())
        document = _read(output.getvalue())
        self.assertEqual(document.counts, _COUNTS)
        self.assertEqual(tuple(story.name for story in document.stories), docwire.STORIES)
        self.assertEqual(document.stories[0].blocks, _RECORDS[2:6])
        self.assertEqual(document.stories[0].end, _END)
        self.assertEqual(document.stories[1].blocks, _RECORDS[8:10])
        self.assertEqual(document.stories[2].end.empty_notes, (1,))
        self.assertEqual(document.stories[3].blocks, ())
        self.assertNotIn(_BODY.text, repr(document))
        self.assertNotIn(_BODY.marks[0].text, repr(document))

    def test_every_closing_count_checked_both_ways(self) -> None:
        for item in fields(Closing):
            for delta in (-1, 1):
                with self.subTest(count=item.name, delta=delta):
                    changed = replace(_COUNTS, **{item.name: getattr(_COUNTS, item.name) + delta})
                    self.refuse(*_RECORDS[:-1], changed)

    def test_stories_may_be_omitted_and_mark_alone_writes_a_block(self) -> None:
        only = Block("paragraph", marks=(Mark("deleted", "gone", 0),))
        records = (Header(), Story("body"), only, StoryEnd(), Closing(paragraphs=1, deletions=1))
        self.assertEqual(_read(_write(records)).stories[0].blocks, (only,))
        self.assertEqual(_read(_write((Header(), Closing()))).stories, ())

    def test_line_order_and_structure(self) -> None:
        start = Story("body")
        end = StoryEnd(pictures=1)
        close = Closing(pictures=1)
        valid = (Header(), start, end, close)
        self.assertEqual(_read(_write(valid)).counts, close)
        for records in (
            (), valid[1:], valid[:-1], (*valid, close), (Header(), Header(), close),
            (Header(version=Header().version + 1), Closing()),
            (Header(), start, close), (Header(), end, close),
            (Header(), start, StoryEnd(), Closing()),
            (Header(), start, start, end, close),
            (Header(), start, end, start, end, Closing(pictures=2)),
            (Header(), Story("furniture"), end, start, end, Closing(pictures=2)),
            (Header(), Story("other"), end, close),
            (Header(), Block("paragraph", "x"), Closing(paragraphs=1)),
            (Header(), start, Block("paragraph", "x")),
        ):
            with self.subTest(records=records):
                self.refuse(*records)

    def test_bad_json_shape_encoding_and_types(self) -> None:
        wire = _write(_RECORDS)
        for bad in (
            wire[:-1], b"\xff\n", b"{}\n", b"1\n", b"[]\n", b"bad\n",
            b'{"kind":"header"}\n', b'{"kind":"header","version":true}\n',
            b'{"kind":"other"}\n', b'{"kind":"closing"}\n',
            wire.replace(b'"marks":[]', b'"marks":{}', 1),
            wire.replace(b'"references":[]', b'"references":[1]', 1),
            wire.replace(b'"cells":[]', b'"cells":""', 1),
            wire.replace(b'"text":"Title"', b'"text":"\\ud800"', 1),
            wire.replace(b'"numbered":true', b'"numbered":1'),
            wire.replace(b'"tables":1', b'"tables":true'),
            wire.replace(b'"tables":1', b'"tables":1.0'),
            wire.replace(b'"pictures":0', b'"pictures":false', 1),
        ):
            with self.subTest(length=len(bad)), self.assertRaises(DocumentWireError):
                _read(bad)

    def test_block_shapes_and_text(self) -> None:
        for block in (
            Block("paragraph"), Block("other", "x"), Block("paragraph", "x", level=1),
            Block("heading", "x"), Block("heading", "x", level=True), Block("heading", "x", level=10),
            Block("paragraph", "x", table=1), Block("paragraph", "x", cells=("x",)),
            replace(_ROW, table=0), replace(_ROW, row=-1), replace(_ROW, text="x"),
            replace(_ROW, cells=("", "")), replace(_ROW, cells=("x\t",)),
            Block("paragraph", "x", ordinal=1), Block("paragraph", "x", pictures=-1),
        ):
            with self.subTest(block=block):
                counts = Closing(
                    paragraphs=int(block.type == "paragraph"), rows=int(block.type == "row"),
                    headings=int(block.type == "heading"), tables=int(block.table is not None),
                    hidden=len(block.hidden),
                )
                self.refuse(Header(), Story("body"), block, StoryEnd(), counts)
        for text in (" x", "x ", "a\rb", "a\fb", "a\n\nb", "e\u0301", "x\x00y"):
            with self.subTest(text=text):
                self.refuse(Header(), Story("body"), Block("paragraph", text), StoryEnd(), Closing(paragraphs=1))
        cells = tuple(map(table.cell_text, (" x ", "a\tb", "a\nb")))
        row = replace(_ROW, cells=cells, hidden=())
        records = (Header(), Story("body"), row, StoryEnd(), Closing(rows=1, tables=1))
        self.assertEqual(_read(_write(records)).stories[0].blocks, (row,))

    def test_ranges_marks_and_references_use_current_code_points(self) -> None:
        for key in ("inserted", "hidden", "moved"):
            for span in ((-1, 1), (1, 1), (2, 1), (0, 7), (False, 1), (0,), (1, 2, 3)):
                with self.subTest(key=key, span=span):
                    wire = _write(_RECORDS)
                    lines = wire.splitlines(keepends=True)
                    data = json.loads(lines[3])
                    data[key] = [span]
                    lines[3] = (json.dumps(data) + "\n").encode()
                    with self.assertRaises(DocumentWireError):
                        _read(b"".join(lines))
        self.refuse(*_RECORDS[:4], replace(_ROW, hidden=((0, 6),)), *_RECORDS[5:])
        comment = _BODY.marks[2]
        for mark in (
            replace(comment, kind="other"), replace(comment, offset=-1), replace(comment, offset=7),
            replace(comment, end=2), replace(comment, end=7), replace(comment, text="a\nb"),
            replace(comment, author="a\nb"), replace(comment, date=" x"),
            replace(comment, unreferenced=True), replace(comment, kind="deleted"),
            Mark("moved", "x", 0, unreferenced=True),
        ):
            with self.subTest(mark=mark):
                self.refuse(*_RECORDS[:3], replace(_BODY, marks=(*_BODY.marks[:2], mark, _BODY.marks[3])),
                            *_RECORDS[4:])
        for ref in (
            Reference("body", 1, 0), Reference("footnotes", 1, 7), Reference("footnotes", 0, 1),
            Reference("footnotes", 2, 1), Reference("endnotes", 2, 1),
        ):
            with self.subTest(ref=ref):
                self.refuse(*_RECORDS[:3], replace(_BODY, references=(ref,)), *_RECORDS[4:])

    def test_note_ordinals_and_story_end(self) -> None:
        for end in (StoryEnd(empty_notes=(0,)), StoryEnd(empty_notes=(1, 1)), StoryEnd(symbols=-1)):
            self.refuse(*_RECORDS[:12], end, *_RECORDS[13:])
        self.refuse(*_RECORDS[:10], StoryEnd(empty_notes=(1,)), *_RECORDS[11:-1], replace(_COUNTS, footnotes=2))
        self.refuse(*_RECORDS[:6], replace(_END, empty_notes=(1,)), *_RECORDS[7:])
        self.refuse(*_RECORDS[:8], Block("paragraph", "x"), *_RECORDS[9:])
        self.refuse(*_RECORDS[:8], Block("paragraph", "x", ordinal=1, references=_BODY.references), *_RECORDS[9:])
        self.refuse(*_RECORDS[:11], *_RECORDS[13:-1], replace(_COUNTS, endnotes=0))
        self.refuse(*_RECORDS[:-2], StoryEnd(placeholders=-1), replace(_COUNTS, placeholders=-1))


class Ceilings(unittest.TestCase):
    def test_wire_at_limit_and_first_byte_past_it(self) -> None:
        wire = _write(_RECORDS)
        self.assertEqual(assemble(BytesIO(wire), len(wire)).counts, _COUNTS)
        for index in (3, len(_RECORDS) - 1):
            before = _write(_RECORDS[:index])
            ceiling = len(_write(_RECORDS[:index + 1])) - 1
            output = BytesIO()
            writer = DocumentWriter(output, ceiling)
            for record in _RECORDS[:index]:
                writer.write(record)
            with self.assertRaisesRegex(LimitExceeded, "^written$"):
                writer.write(_RECORDS[index])
            self.assertEqual(output.getvalue(), before)
            with self.assertRaisesRegex(LimitExceeded, "^written$"):
                assemble(BytesIO(wire), ceiling)

    def test_text_bytes_accumulate_across_records_before_write_and_on_read(self) -> None:
        # JSON costs more than its texts. Seed the text counter to reach its limit first.
        wire = _write(_RECORDS)
        texts = ["Title", _BODY.text, *(_ROW.cells * 2), "note", "more"]
        for mark in _BODY.marks:
            texts.extend((mark.text, mark.author or "", mark.date or ""))
        size = len("".join(texts).encode())
        budget = docwire._Budget

        def seeded(ceiling: int) -> docwire._Budget:
            return budget(ceiling, text_bytes=len(wire) - size)

        through_last_text = _write(_RECORDS[:10])
        with patch.object(docwire, "_Budget", seeded):
            self.assertEqual(assemble(BytesIO(wire), len(wire)).counts, _COUNTS)
            output = BytesIO()
            writer = DocumentWriter(output, len(wire) - 1)
            for record in _RECORDS[:9]:
                writer.write(record)
            before = output.getvalue()
            with self.assertRaisesRegex(LimitExceeded, "^written$"):
                writer.write(_RECORDS[9])
            self.assertEqual(output.getvalue(), before)
            with self.assertRaisesRegex(LimitExceeded, "^written$"):
                assemble(BytesIO(through_last_text), len(wire) - 1)
