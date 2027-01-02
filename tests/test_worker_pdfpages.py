"""PDF page anchors over canonical text."""

import json
from hashlib import sha256
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

from gideon.parse import layoutwire, limits, ocrlines, pageclass, pagewire
from gideon.parse.client import ParseFailure
from gideon.worker import documents, pdfpages, sections
from gideon.worker.documents import JSONValue
from gideon.worker.pipeline import PIPELINE_VERSION, PIPELINES

_TYPED = pagewire.Signals(12, 0, 40, 0, 0, 0, 0)
_BLANK = pagewire.Signals(0, 0, 0, 0, 0, 0, 0)
_SCAN = pagewire.Signals(0, 0, 0, 0, pageclass.SCAN_IMAGE_SHARE, 1, 0)
_STAMP = pagewire.Signals(3, 0, 12, 0, pageclass.SCAN_IMAGE_SHARE, 1, 0)


def _wire(*pages: pagewire.Page) -> BytesIO:
    source = BytesIO()
    writer = pagewire.PageWriter(source, limits.PDF_OUTPUT_BYTES)
    states = [page.ocr.state for page in pages if page.ocr is not None]
    version = pagewire.OCR_WIRE_VERSION if states else pagewire.PAGE_WIRE_VERSION
    writer.write(pagewire.Header(len(pages), encrypted=False, repaired=False, version=version))
    for page in pages:
        writer.write(page)
    writer.write(pagewire.Closing(
        len(pages), sum(page.cause is not None for page in pages),
        sum(len(page.text or "") + 1 for page in pages),
        states.count("read"), states.count("no-text"), states.count("unread"),
    ))
    source.seek(0)
    return source


class OCRPages(TestCase):
    def test_ocr_owed_checks_the_whole_wire_under_the_builder_ceiling(self) -> None:
        """Route candidates by class and reject a bad closing even after a scan."""
        typed = pagewire.Page(1, _TYPED, False, text="Invented first")
        blank = pagewire.Page(2, _BLANK, False, text="")
        self.assertFalse(pdfpages.ocr_owed(_wire(typed, blank)))
        for candidate in (
            pagewire.Page(2, _SCAN, False, text=""),
            pagewire.Page(2, _STAMP, False, text="Ink"),
            pagewire.Page(2, _BLANK, False, cause="decode"),
        ):
            with self.subTest(candidate=candidate):
                wire = _wire(typed, candidate).getvalue()
                self.assertTrue(pdfpages.ocr_owed(BytesIO(wire)))
                with self.assertRaises(pagewire.PageWireError):
                    pdfpages.ocr_owed(BytesIO(wire[:-1]))
                with (
                    patch.object(limits, "PDF_OUTPUT_BYTES", len(wire) - 1),
                    self.assertRaises(limits.LimitExceeded) as raised,
                ):
                    pdfpages.ocr_owed(BytesIO(wire))
                self.assertEqual(raised.exception.reason, "written")

    def test_only_ocr_facts_reach_anchors_and_zero_is_a_score(self) -> None:
        """Preserve the original decode cause alongside OCR and keep geometry private."""
        line = pagewire.OCRLine((10, 20, 440, 90), 0)
        read = pagewire.OCR("read", None, 0, 2, (line,))
        no_text = pagewire.OCR("no-text", None, None, 1, ())
        unread = pagewire.OCR("unread", "budget", None, 0, ())
        wire = _wire(
            pagewire.Page(1, _BLANK, False, text="Invented scan", cause="decode", ocr=read),
            pagewire.Page(2, _SCAN, False, text="", ocr=no_text),
            pagewire.Page(3, _SCAN, False, text="", ocr=unread),
            pagewire.Page(4, _TYPED, False, text="Native"),
        )
        assembled = pagewire.assemble(wire, limits.PDF_OUTPUT_BYTES)
        wire.seek(0)
        text, _, anchors, counts = pdfpages.build(wire, PIPELINES[PIPELINE_VERSION], len)
        self.assertEqual(text, "Invented scan\n\n\nNative\n")
        self.assertEqual(anchors[0].attrs["cause"], "decode")
        self.assertEqual(anchors[0].attrs["layout"], "empty")
        rule = ocrlines.OCR_RULE
        extras: tuple[dict[str, JSONValue], ...] = (
            {
                "ocr": "read", "ocr_rule": rule, "ocr_confidence": read.confidence,
                "ocr_mark_rule": ocrlines.OCR_MARK_RULE, "ocr_lines": 1, "ocr_low": [line.score], "ocr_mark": True,
            },
            {"ocr": "no-text", "ocr_rule": rule},
            {"ocr": "unread", "ocr_rule": rule, "ocr_cause": unread.cause},
            {},
        )
        for span, item, extra in zip(assembled.pages, anchors, extras, strict=True):
            plain = pdfpages.anchor(span, False, str(item.attrs["layout"]))
            self.assertFalse(any(key.startswith("ocr") for key in plain.attrs))
            self.assertEqual(item.attrs, {**plain.attrs, **extra})
        self.assertEqual(dict(counts)["unread"], 1)
        self.assertEqual(dict(counts)["ocr_read"], 1)
        self.assertEqual(dict(counts)["ocr_no_text"], 1)
        self.assertEqual(dict(counts)["ocr_unread"], 1)
        self.assertEqual(dict(counts)["ocr_marked"], 1)

    def test_low_margin_and_low_lines_throughout_mark_the_page(self) -> None:
        high = 990
        low = ocrlines.OCR_MARK_CUTOFF - 1
        pages = []
        readings: tuple[list[int | None], ...] = (
            [high, None, high, high, high, high, low],
            [low, low, low],
            [high, high],
        )
        for number, scores in enumerate(readings, 1):
            lines = tuple(pagewire.OCRLine((10, y, 990, y + 10), score) for y, score in enumerate(scores, 1))
            read = pagewire.OCR("read", None, scores[0], 0, lines)
            text = "\n".join(f"Fictional line {i}" for i in range(len(lines)))
            pages.append(pagewire.Page(number, _SCAN, False, text=text, ocr=read))
        _, _, anchors, counts = pdfpages.build(_wire(*pages), PIPELINES[PIPELINE_VERSION], len)
        margin, throughout, clean = anchors
        self.assertEqual(margin.attrs["ocr_lines"], 6)
        self.assertEqual(margin.attrs["ocr_low"], [low] + [high] * (ocrlines.OCR_MARK_KEEP - 1))
        self.assertIs(margin.attrs["ocr_mark"], True)
        self.assertIs(throughout.attrs["ocr_mark"], True)
        self.assertNotIn("ocr_mark", clean.attrs)
        self.assertEqual(clean.attrs["ocr_mark_rule"], ocrlines.OCR_MARK_RULE)
        self.assertEqual(clean.attrs["ocr_lines"], 2)
        self.assertEqual(clean.attrs["ocr_low"], [high, high])
        for item in anchors:
            self.assertNotIn("Fictional", json.dumps(dict(item.attrs)))
        self.assertEqual(dict(counts)["ocr_marked"], 2)

    def test_fallback_marks_only_candidates_and_preserves_the_original_decode(self) -> None:
        """Count a missing pass on scans, stamps and unread pages alone."""
        wire = _wire(
            pagewire.Page(1, _TYPED, False, text="Native"),
            pagewire.Page(2, _SCAN, False, text=""),
            pagewire.Page(3, _STAMP, False, text="Ink"),
            pagewire.Page(4, _BLANK, False, cause="load"),
            pagewire.Page(5, _BLANK, False, text=""),
        )
        assembled = pagewire.assemble(wire, limits.PDF_OUTPUT_BYTES)
        wire.seek(0)
        text, _, anchors, counts = pdfpages.build(wire, PIPELINES[PIPELINE_VERSION], len, ocr_fallback="reader")
        self.assertEqual(text, assembled.text)
        for span, item in zip(assembled.pages, anchors, strict=True):
            expected = dict(pdfpages.anchor(span, False).attrs)
            if span.number in (2, 3, 4):
                expected.update(ocr="unread", ocr_rule=ocrlines.OCR_RULE, ocr_cause="reader")
            self.assertEqual(item.attrs, expected)
        self.assertEqual(dict(counts)["ocr_unread"], 3)
        self.assertEqual(dict(counts)["ocr_marked"], 0)
        self.assertEqual(dict(counts)["ocr_read"], 0)
        self.assertEqual(dict(counts)["ocr_no_text"], 0)
        self.assertEqual(dict(counts)["unread"], 1)

    def test_without_text_either_reader_can_make_the_file_damaged(self) -> None:
        """Count just the page separators as empty unless a read failed."""
        blank = pagewire.Page(1, _BLANK, False, text="")
        scan = pagewire.Page(2, _SCAN, False, text="")
        for page, fallback, reason in (
            (pagewire.Page(2, _SCAN, False, text="", ocr=pagewire.OCR("no-text", None, None, 0, ())),
             None, "empty"),
            (pagewire.Page(2, _BLANK, False, cause="load"), None, "damaged"),
            (pagewire.Page(2, _SCAN, False, text="", ocr=pagewire.OCR("unread", "engine", None, 0, ())),
             None, "damaged"),
            (scan, "reader", "damaged"),
        ):
            with self.subTest(page=page, fallback=fallback), self.assertRaises(ParseFailure) as raised:
                pdfpages.build(_wire(blank, page), PIPELINES[PIPELINE_VERSION], len, ocr_fallback=fallback)
            self.assertEqual(raised.exception.reason, reason)


class PageAnchors(TestCase):
    def test_model_failure_and_timeout_keep_the_unmodified_text_under_each_anchor(self) -> None:
        parts = ("Fictitious café\nTwo spaces  here", "Invented timeout 📄\nLast line")
        expected = "".join(part + "\n" for part in parts)
        signals = pagewire.Signals(23, 0, 0, 0, 0, 0, 0)
        source = BytesIO()
        pages = pagewire.PageWriter(source, limits.PDF_OUTPUT_BYTES)
        pages.write(pagewire.Header(len(parts), encrypted=False, repaired=False))
        layout = BytesIO()
        writer = layoutwire.LayoutWriter(layout)
        writer.write(layoutwire.Header(len(parts)))
        states = ("model", "timeout")
        for number, (part, state) in enumerate(zip(parts, states, strict=True), 1):
            pages.write(pagewire.Page(number, signals, False, text=part))
            writer.write(layoutwire.Page(number, state, len(part.split("\n")), sha256(part.encode()).hexdigest()))
        pages.write(pagewire.Closing(len(parts), 0, len(expected)))
        writer.write(layoutwire.Closing(len(parts), 0, 0, 0, 0))
        source.seek(0)
        layout.seek(0)
        text, spans, anchors, counts = pdfpages.build(source, PIPELINES[PIPELINE_VERSION], len, layout)
        self.assertEqual(text, expected)
        self.assertEqual(spans, (sections.Section("unknown", "none", 0, len(expected), None, None, None),))
        for anchor, part, state in zip(anchors, parts, states, strict=True):
            self.assertEqual(text[anchor.char_start:anchor.char_end], part + "\n")
            self.assertEqual(anchor.attrs["layout"], state)
            self.assertEqual(dict(counts)[f"layout_{state}"], 1)

    def test_ranges_tile_typed_blank_and_unread_pages_without_copying_text(self) -> None:
        first = "Fictitious café\nInvented margin"
        last = "Fictitious last page 📄"
        parts = (first + "\n", "\n", "\n", last + "\n")
        expected = "".join(parts)
        signals = pagewire.Signals(7, 3, 101, 32, pageclass.PICTURE_IMAGE_SHARE, 2, 5)
        blank = pagewire.Signals(0, 0, 0, 0, 0, 0, 0)
        for repaired in (False, True):
            with self.subTest(repaired=repaired):
                wire = BytesIO()
                writer = pagewire.PageWriter(wire, limits.PDF_OUTPUT_BYTES)
                for record in (
                    pagewire.Header(len(parts), encrypted=False, repaired=repaired),
                    pagewire.Page(1, signals, True, text=first),
                    pagewire.Page(2, blank, False, text=""),
                    pagewire.Page(3, blank, False, cause="load"),
                    pagewire.Page(4, signals, False, text=last),
                    pagewire.Closing(len(parts), 1, len(expected)),
                ):
                    writer.write(record)
                wire.seek(0)
                pipeline = PIPELINES[PIPELINE_VERSION]
                text, spans, anchors, counts = pdfpages.build(wire, pipeline, len)
                self.assertEqual(text, expected)
                self.assertEqual(spans, (sections.Section("unknown", "none", 0, len(text), None, None, None),))
                self.assertEqual(counts, (
                    ("pages", len(parts)), ("unread", 1),
                    ("class_typed", 0), ("class_typed-picture", 2),
                    ("class_scan-text-layer", 0), ("class_scan-no-text-layer", 0),
                    ("class_stamp-only", 0), ("class_blank", 1), ("class_unread", 1),
                    ("ocr_read", 0), ("ocr_no_text", 0), ("ocr_unread", 0), ("ocr_marked", 0),
                    ("encrypted", 0), ("repaired", int(repaired)),
                    ("layout_read", 0), ("layout_empty", 0), ("layout_model", 0),
                    ("layout_timeout", 0), ("layout_mismatch", 0), ("layout_file", len(parts)),
                    ("tables", 0), ("rows", 0),
                    ("tables_cells", 0), ("tables_kept_empty", 0), ("tables_kept_unplaced", 0),
                    ("tables_kept_unsplit", 0), ("tables_kept_mismatch", 0),
                ))
                start = 0
                for number, (anchor, part) in enumerate(zip(anchors, parts, strict=True), 1):
                    self.assertEqual((anchor.kind, anchor.label), ("pdf_page", str(number)))
                    self.assertEqual(anchor.char_start, start)
                    self.assertEqual(text[start:anchor.char_end], part)
                    start = anchor.char_end
                self.assertEqual(start, len(text))
                attrs = {
                    "scheme": "file", "painted": 7, "hidden": 3, "text_share": 101,
                    "hidden_share": 32, "image_share": signals.image_share, "images": 2, "shapes": 5,
                }
                empty = dict.fromkeys(attrs, 0) | {"scheme": "file"}
                attrs.update({"class": "typed-picture", "rule": pageclass.PAGE_CLASS_RULE})
                empty.update({"class": "blank", "rule": pageclass.PAGE_CLASS_RULE})
                for expected_attrs in (attrs, empty):
                    expected_attrs.update({"layout": "file", "layout_rule": layoutwire.LAYOUT_RULE})
                if repaired:
                    attrs["repaired"] = True
                    empty["repaired"] = True
                self.assertEqual([item.attrs for item in anchors], [
                    {**attrs, "warned": True}, empty,
                    {**empty, "class": "unread", "cause": "load"}, attrs,
                ])
                rows = documents.anchor_rows("invented-document", pipeline.version, anchors)
                for row in rows:
                    self.assertNotIn("Fictitious", json.dumps(dict(row.attrs)))
                    self.assertNotIn("Invented", json.dumps(dict(row.attrs)))

    def test_layout_offsets_tile_reordered_plain_and_table_pages(self) -> None:
        first = "Fictitious café\nInvented heading"
        middle = "Fictitious text layer"
        last = "Peach 🍑\nTotal"
        signals = pagewire.Signals(12, 0, 300, 0, 0, 0, 0)
        source = BytesIO()
        pages = pagewire.PageWriter(source, limits.PDF_OUTPUT_BYTES)
        pages.write(pagewire.Header(3, encrypted=True, repaired=True))
        for number, text in enumerate((first, middle, last), 1):
            pages.write(pagewire.Page(number, signals, False, text=text))
        pages.write(pagewire.Closing(3, 0, len(first + middle + last) + 3))
        source.seek(0)
        layout = BytesIO()
        writer = layoutwire.LayoutWriter(layout)
        writer.write(layoutwire.Header(3))
        writer.write(layoutwire.Page(1, "read", 2, sha256(first.encode()).hexdigest(), (
            layoutwire.Region("heading", (1,)), layoutwire.Region("body", (0,)),
        )))
        writer.write(layoutwire.Page(2, "empty", 0, sha256(b"").hexdigest()))
        writer.write(layoutwire.Page(3, "read", 2, sha256(last.encode()).hexdigest(), (
            layoutwire.Region("table", rows=((0,), (1,))),
        )))
        writer.write(layoutwire.Closing(3, 2, 3, 1, 2))
        layout.seek(0)
        pipeline = PIPELINES[PIPELINE_VERSION]
        text, spans, anchors, counts = pdfpages.build(source, pipeline, len, layout)
        parts = ("Invented heading\n\nFictitious café\n\n", middle + "\n", "Peach 🍑\n\nTotal\n\n")
        self.assertEqual(text, "".join(parts))
        start = 0
        for number, (item, part, span, state, kind) in enumerate(zip(
            anchors, parts, spans, ("read", "mismatch", "read"), ("body", "unknown", "table"), strict=True,
        ), 1):
            end = start + len(part)
            self.assertEqual((item.kind, item.label, item.char_start, item.char_end),
                             ("pdf_page", str(number), start, end))
            self.assertEqual(text[start:end], part)
            self.assertEqual(item.attrs["layout"], state)
            self.assertEqual(item.attrs["layout_rule"], layoutwire.LAYOUT_RULE)
            self.assertEqual(item.attrs["scheme"], "file")
            self.assertEqual(item.attrs["class"], "typed")
            self.assertIs(item.attrs["repaired"], True)
            self.assertEqual(span, sections.Section(
                kind, "none" if state == "mismatch" else "layout", start, end, None, None, None,
            ))
            start = end
        self.assertEqual(start, len(text))
        self.assertEqual(counts[-15:], (
            ("encrypted", 1), ("repaired", 1), ("layout_read", 2), ("layout_empty", 0),
            ("layout_model", 0), ("layout_timeout", 0), ("layout_mismatch", 1), ("layout_file", 0),
            ("tables", 1), ("rows", 2),
            ("tables_cells", 0), ("tables_kept_empty", 0), ("tables_kept_unplaced", 0),
            ("tables_kept_unsplit", 0), ("tables_kept_mismatch", 0),
        ))

        with patch.object(limits, "PDF_OUTPUT_BYTES", len(layout.getvalue()) - 1):
            source.seek(0)
            layout.seek(0)
            with self.assertRaises(limits.LimitExceeded) as raised:
                pdfpages.build(source, pipeline, len, layout)
            self.assertEqual(raised.exception.reason, "written")
