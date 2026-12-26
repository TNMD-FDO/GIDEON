"""PDF page text, the page wire, and the page ranges it assembles."""

import json
from dataclasses import asdict, replace
from io import BytesIO
from typing import Any
from unittest import TestCase

from gideon.parse.limits import LimitExceeded
from gideon.parse.pagewire import (
    PAGE_WIRE_VERSION,
    Closing,
    Header,
    Page,
    PageWireError,
    PageWriter,
    Record,
    Signals,
    _Stream,
    assemble,
    page_text,
)

# Invented pages and bounds.
_HEADER = Header(1, encrypted=False, repaired=True)
_SIGNALS = Signals(2, 3, 1000, 13, 0, 0, 4)
_PAGE = Page(1, _SIGNALS, warned=True, text="Café\nΩ")
_END = Closing(1, 0, len("Café\nΩ\n"))


def _write(*records: Record) -> bytes:
    output = BytesIO()
    writer = PageWriter(output, 10000)
    for record in records:
        writer.write(record)
    return output.getvalue()


class PageText(TestCase):
    def test_cells_keep_order_and_spacing_after_controls_and_nfc(self) -> None:
        self.assertEqual(
            page_text(["  Z\t\n\rX\x00", "\u2003", "e\u0301\u2028Y\u2029\x85!", ""]),
            "  Z   X \né Y  !",
        )
        self.assertEqual(page_text(["", " \t", "\u2029"]), "")

    def test_ranges_tile_in_characters_including_blank_and_unread_pages(self) -> None:
        header = Header(6, encrypted=True, repaired=True)
        empty = Signals(0, 0, 0, 0, 0, 0, 0)
        records = (
            header, _PAGE, Page(2, empty, False, text=""),
            Page(3, empty, False, cause="load"), Page(4, empty, True, cause="doubt"),
            Page(5, _SIGNALS, False, text="📄"), Page(6, empty, False, cause="decode"),
        )
        expected = "Café\nΩ\n\n\n\n📄\n\n"
        closing = Closing(header.pages, 3, len(expected))
        wire = _write(*records, closing)
        result = assemble(BytesIO(wire), len(wire))
        self.assertEqual(result.header, header)
        self.assertEqual(result.counts, closing)
        self.assertEqual(result.text, expected)
        self.assertNotIn("Café", repr(result))
        self.assertNotIn("Café", repr(_PAGE))
        start = 0
        for span, page in zip(result.pages, records[1:], strict=True):
            with self.subTest(page=page.number):
                self.assertEqual(span.char_start, start)
                self.assertEqual(result.text[start:span.char_end], (page.text or "") + "\n")
                self.assertEqual(span.number, page.number)
                self.assertEqual(span.signals, page.signals)
                self.assertEqual(span.warned, page.warned)
                self.assertEqual(span.cause, page.cause)
                start = span.char_end
        self.assertEqual(start, len(result.text))

    def test_one_json_value_per_line_with_text_or_cause(self) -> None:
        header = replace(_HEADER, pages=2)
        unread = Page(2, _SIGNALS, False, cause="decode")
        closing = Closing(2, 1, _END.characters + 1)
        wire = _write(header, _PAGE, unread, closing)
        self.assertTrue(wire.endswith(b"\n"))
        self.assertEqual([json.loads(line) for line in wire.splitlines()], [
            {"kind": "header", "version": PAGE_WIRE_VERSION, "pages": 2,
             "encrypted": False, "repaired": True},
            {"kind": "page", "number": 1, "signals": asdict(_SIGNALS),
             "warned": True, "text": _PAGE.text},
            {"kind": "page", "number": 2, "signals": asdict(_SIGNALS),
             "warned": False, "cause": "decode"},
            {"kind": "closing", "pages": 2, "unread": 1, "characters": closing.characters},
        ])


class Refusals(TestCase):
    def refused(self, wire: bytes) -> None:
        with self.assertRaises(PageWireError) as raised:
            assemble(BytesIO(wire), len(wire))
        self.assertEqual(raised.exception.args, ())

    def test_framing_and_structure(self) -> None:
        wire = _write(_HEADER, _PAGE, _END)
        header, page, closing = wire.splitlines(keepends=True)
        for case in (
            b"", wire[:-1], wire + b"\n", wire + closing, page + closing,
            header + header + page + closing, header + closing, header + page,
            header + page + page + closing, header + b"\xff\n", b"private\n", b"[]\n",
            b'{"kind":"header","kind":"header",' + header[1:] + page + closing,
            b'{"kind":"unknown"}\n', b"null\n",
        ):
            with self.subTest(case=case):
                self.refused(case)

    def test_missing_extra_and_null_fields(self) -> None:
        wire = _write(_HEADER, _PAGE, _END)
        for index, key in enumerate(("version", "warned", "characters")):
            for extra in (False, True):
                with self.subTest(index=index, extra=extra):
                    rows = [json.loads(line) for line in wire.splitlines()]
                    if extra:
                        rows[index]["extra"] = "private"
                    else:
                        del rows[index][key]
                    self.refused(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
        header, page, closing = wire.splitlines(keepends=True)
        prefix = page.split(b'"text":')[0]
        for fragment in (
            b'', b'"text":null,', b'"cause":null,', b'"cause":"load","text":null,',
            b'"text":"Caf\\u00e9\\n\\u03a9","cause":null,', b'"text":"\\ud800",',
        ):
            self.refused(header + (prefix + fragment).rstrip(b",") + b"}\n" + closing)

    def reject_record(self, record: Record) -> None:
        header, page, closing = _write(_HEADER, _PAGE, _END).splitlines(keepends=True)
        output = BytesIO()
        writer = PageWriter(output, 10000)
        data = asdict(record)
        if isinstance(record, Header):
            prefix, suffix = b"", page + closing
        else:
            writer.write(_HEADER)
            if isinstance(record, Page):
                prefix, suffix = header, closing
                if record.text is None:
                    del data["text"]
                elif record.cause is None:
                    del data["cause"]
            else:
                writer.write(_PAGE)
                prefix, suffix = header + page, b""
        with self.assertRaises(PageWireError) as raised:
            writer.write(record)
        self.assertEqual(raised.exception.args, ())
        self.assertEqual(output.getvalue(), prefix)
        line = json.dumps({"kind": record.kind, **data}).encode() + b"\n"
        self.refused(prefix + line + suffix)

    def test_version_flags_order_and_counts(self) -> None:
        header = replace(_HEADER, pages=2)
        self.refused(_write(header) + _write(_HEADER, _PAGE, _END).split(b"\n", 1)[1])
        writer = PageWriter(BytesIO(), 10000)
        writer.write(header)
        writer.write(_PAGE)
        with self.assertRaises(PageWireError):
            writer.write(_END)
        for record in (
            replace(_HEADER, version=PAGE_WIRE_VERSION + 1), replace(_HEADER, version=True),
            replace(_HEADER, pages=True), replace(_HEADER, pages=0),
            replace(_HEADER, encrypted=0), replace(_HEADER, repaired=1),  # type: ignore[arg-type]
            replace(_PAGE, number=True), replace(_PAGE, number=0), replace(_PAGE, number=2),
            replace(_PAGE, warned=1),  # type: ignore[arg-type]
            replace(_END, pages=True), replace(_END, pages=2),
            replace(_END, unread=False), replace(_END, unread=1),
            replace(_END, characters=_END.characters - 1),
            replace(_END, characters=float(_END.characters)),  # type: ignore[arg-type]
        ):
            with self.subTest(record=record):
                self.reject_record(record)

    def test_text_and_cause(self) -> None:
        value: Any
        cause: Any
        for value in ("Cafe\u0301\nΩ", "\nabcde", "abcde\n", "a\n\nbcd", "a\n \nbc",
                      "a\tbcde", "a\u2028bcde", "a\u2029bcde", "a\x7fbcde", 123):
            with self.subTest(text=value):
                self.reject_record(replace(_PAGE, text=value))
        for cause in (None, "private", "", []):
            with self.subTest(cause=cause):
                self.reject_record(replace(_PAGE, text=None, cause=cause))
        self.reject_record(replace(_PAGE, cause="load"))

    def test_signal_types_and_ranges(self) -> None:
        value: Any
        for name in asdict(_SIGNALS):
            for value in (-1, False, 1.5, "1", None, 1001):
                if value == 1001 and not name.endswith("_share"):
                    continue
                with self.subTest(name=name, value=value):
                    signals = replace(_SIGNALS, **{name: value})
                    self.reject_record(replace(_PAGE, signals=signals))


class Ceilings(TestCase):
    """The ceiling bounds both UTF-8 outputs, including their final line feeds."""

    def test_wire_bytes_before_write_and_during_assembly(self) -> None:
        wire = _write(_HEADER, _PAGE, _END)
        prefix = _write(_HEADER)
        for record, size in ((_PAGE, len(_write(_HEADER, _PAGE))), (_END, len(wire))):
            with self.subTest(record=record):
                output = BytesIO()
                writer = PageWriter(output, size - 1)
                writer.write(_HEADER)
                if record == _END:
                    writer.write(_PAGE)
                    prefix = output.getvalue()
                with self.assertRaises(LimitExceeded) as raised:
                    writer.write(record)
                self.assertEqual(raised.exception.reason, "written")
                self.assertEqual(output.getvalue(), prefix)
                with self.assertRaises(LimitExceeded) as raised:
                    assemble(BytesIO(wire), size - 1)
                self.assertEqual(raised.exception.reason, "written")
        self.assertEqual(assemble(BytesIO(wire), len(wire)).counts, _END)

    def test_text_charges_utf8_and_one_feed_even_without_text(self) -> None:
        # JSON framing always costs more, so exercise the shared text bound in isolation.
        size = len("Café\nΩ\n\n".encode())
        for ceiling in (size, size - 1):
            with self.subTest(ceiling=ceiling):
                stream = _Stream(ceiling)
                stream.accept(replace(_HEADER, pages=2))
                stream.accept(_PAGE)
                blank = Page(2, _SIGNALS, False, text="")
                if ceiling == size:
                    stream.accept(blank)
                else:
                    with self.assertRaises(LimitExceeded) as raised:
                        stream.accept(blank)
                    self.assertEqual(raised.exception.reason, "written")
