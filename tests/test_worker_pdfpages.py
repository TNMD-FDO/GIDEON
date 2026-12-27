"""PDF page anchors over canonical text."""

import json
from hashlib import sha256
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

from gideon.parse import layoutwire, limits, pageclass, pagewire
from gideon.worker import documents, pdfpages, sections
from gideon.worker.pipeline import PIPELINE_VERSION, PIPELINES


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
                    ("encrypted", 0), ("repaired", int(repaired)),
                    ("layout_read", 0), ("layout_empty", 0), ("layout_model", 0),
                    ("layout_timeout", 0), ("layout_mismatch", 0), ("layout_file", len(parts)),
                    ("tables", 0), ("rows", 0),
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
        self.assertEqual(counts[-10:], (
            ("encrypted", 1), ("repaired", 1), ("layout_read", 2), ("layout_empty", 0),
            ("layout_model", 0), ("layout_timeout", 0), ("layout_mismatch", 1), ("layout_file", 0),
            ("tables", 1), ("rows", 2),
        ))

        with patch.object(limits, "PDF_OUTPUT_BYTES", len(layout.getvalue()) - 1):
            source.seek(0)
            layout.seek(0)
            with self.assertRaises(limits.LimitExceeded) as raised:
                pdfpages.build(source, pipeline, len, layout)
            self.assertEqual(raised.exception.reason, "written")
