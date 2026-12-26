"""PDF page anchors over canonical text."""

import json
from io import BytesIO
from unittest import TestCase

from gideon.parse import limits, pageclass, pagewire
from gideon.worker import documents, pdfpages, sections
from gideon.worker.pipeline import PIPELINE_VERSION, PIPELINES


class PageAnchors(TestCase):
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
