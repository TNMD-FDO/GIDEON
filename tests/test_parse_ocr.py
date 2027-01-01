"""Offline OCR over invented PDF pages and stand-ins for the image libraries."""

import builtins
import math
import os
import sys
from importlib import import_module
from types import SimpleNamespace
from typing import Any
from unittest import TestCase
from unittest.mock import Mock, call, patch

import test_parse_pdf

from gideon.host.render import parse
from gideon.parse import ocr, ocrlines, pagewire, readers, settings
from gideon.parse.limits import (
    OCR_SECONDS,
    OCR_THREADS,
    PDF_OUTPUT_BYTES,
    LimitExceeded,
    Limits,
    ReaderRefusal,
)


def _sheet(text: str = "", *, scan: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        dimension=SimpleNamespace(width=100, height=200),
        textline_cells=[test_parse_pdf._item(text, 10, 160, 60, 180)] if text else [],
        bitmap_resources=[test_parse_pdf._item("", 0, 0, 100, 200)] if scan else [],
        shapes=[],
    )


def _result(*items: tuple[str, float | None, tuple[int, int, int, int]]) -> SimpleNamespace:
    return SimpleNamespace(
        boxes=[[(right, top), (left, bottom), (left, top), (right, bottom)]
               for _, _, (left, top, right, bottom) in items],
        txts=[text for text, _, _ in items],
        scores=[score for _, score, _ in items],
    )


class OCRReader(TestCase):
    def setUp(self) -> None:
        """Reuse the PDF reader's two native library stand-ins and scratch."""
        self.file = test_parse_pdf.PdfPages()
        self.addCleanup(self.file.doCleanups)
        self.file.setUp()
        self.root = self.file.source.parent
        self.paths = tuple(self.root / name for name in parse.OCR_MODEL_FILES)
        for path in self.paths:
            path.touch()
        snapshot = settings.ModelSnapshot(parse.OCR_MODEL_VIEW_FOLDER, str(self.root), parse.OCR_MODEL_FILES)
        os.environ[settings.HUB_OFFLINE_ENV] = settings.HUB_OFFLINE_VALUE
        os.environ[settings.MODEL_SNAPSHOTS_ENV] = settings.write_model_snapshots((
            settings.ModelSnapshot("invented--layout", "/invented/layout", ("weights",)), snapshot,
        ))
        self.factory = Mock()
        self.engine = self.factory.return_value
        self.engine.return_value = SimpleNamespace(boxes=None)
        self.backend = object()
        self.image = SimpleNamespace(shape=(600, 300, 3))
        self.numpy = Mock()
        self.numpy.asarray.return_value = self.image
        self.pil = Mock()
        self.bitmap = Mock()
        self.enterContext(patch.dict(sys.modules, {
            "numpy": self.numpy, "PIL": SimpleNamespace(Image=self.pil),
            "rapidocr": SimpleNamespace(
                RapidOCR=self.factory, EngineType=SimpleNamespace(ONNXRUNTIME=self.backend),
            ),
        }))
        self.bitmap.to_pil.side_effect = lambda: import_module("PIL").Image
        self.prepare(_sheet())

    def prepare(self, *pages: SimpleNamespace | Exception) -> None:
        """Give PDFium a fresh handle for each probe and render."""
        self.file.pdf.__len__.return_value = len(pages)
        self.file.document.number_of_pages.return_value = len(pages)

        def decoded(number: int) -> SimpleNamespace:
            page = pages[number - 1]
            if isinstance(page, Exception):
                raise page
            return page

        self.file.document.get_page.side_effect = decoded
        self.draws = [Mock() for _ in pages]
        for page in self.draws:
            page.get_size.return_value = (100, 200)
            page.render.return_value = self.bitmap
        self.file.pdf.get_page.side_effect = self.draws.__getitem__

    def read(self) -> pagewire.Pages:
        """Enter through the registry and check the resulting wire."""
        readers.load_reader(readers.READERS["ocr"])(self.file.source, self.file.output, Limits())
        with self.file.output.open("rb") as source:
            return pagewire.assemble(source, PDF_OUTPUT_BYTES)

    def assert_refused(self, reason: str) -> None:
        """Only the refusal word can escape the reader."""
        with self.assertRaises(ReaderRefusal) as raised:
            self.read()
        self.assertEqual(raised.exception.args, (reason,))
        self.assertIsNone(raised.exception.__context__)
        self.assertIsNone(raised.exception.__cause__)

    def test_engine_matches_the_render_and_loads_all_paths_once(self) -> None:
        """Keep the served filenames and the measured arm's constructor in sync."""
        self.assertEqual(ocr.ENGINE_FOLDER, parse.OCR_MODEL_VIEW_FOLDER)
        self.assertEqual(ocr.ENGINE_FILES, parse.OCR_MODEL_FILES)
        self.prepare(_sheet("Native", scan=False), _sheet(), _sheet())
        self.read()
        detector, recogniser, classifier = self.paths
        self.factory.assert_called_once_with(params={
            "Global.text_score": 0.5, "Global.font_path": None, "Global.log_level": "warning",
            "EngineConfig.onnxruntime.intra_op_num_threads": OCR_THREADS,
            "EngineConfig.onnxruntime.use_cuda": False,
            "Det.model_path": str(detector), "Cls.model_path": str(classifier),
            "Rec.model_path": str(recogniser), "Rec.rec_keys_path": None,
            "Det.engine_type": self.backend, "Rec.engine_type": self.backend, "Cls.engine_type": self.backend,
        })
        self.assertEqual(self.engine.method_calls, [
            call._load_det_model(), call._load_rec_model(), call._load_cls_model(),
        ])
        self.assertEqual(self.engine.call_args_list, [call(self.image), call(self.image)])
        self.draws[0].render.assert_not_called()
        self.draws[1].render.assert_called_once_with(scale=ocr.OCR_SCALE)
        self.pil.convert.assert_called_with("RGB")
        self.numpy.asarray.assert_called_with(self.pil.convert.return_value)
        self.assertEqual(self.bitmap.close.call_count, 2)
        self.assertEqual([page.close.call_count for page in self.draws], [1, 2, 2])
        self.assertEqual(self.file.document.unload_pages.call_args_list, [
            call((1, 2)), call((2, 3)), call((3, 4)),
        ])

    def test_threads_precede_imports_and_typed_pages_skip_engine_setup(self) -> None:
        """Even a pre-existing thread choice yields to the measured thread count."""
        self.prepare(_sheet("Invented", scan=False), _sheet(scan=False))
        original = builtins.__import__
        observations = []

        def observe(name: str, *args: Any, **kwargs: Any) -> Any:
            if name in ("pypdfium2", "docling_parse", "numpy", "rapidocr"):
                observations.append(tuple(os.environ.get(key) for key in (
                    "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS",
                )))
            return original(name, *args, **kwargs)

        with patch("builtins.__import__", observe):
            result = self.read()
        self.assertTrue(observations)
        self.assertEqual(set(observations), {(str(OCR_THREADS),) * 3})
        self.factory.assert_not_called()
        self.assertTrue(all(page.ocr is None for page in result.pages))
        self.assertEqual(result.text, "Invented\n\n")

    def test_routes_and_native_stamp_share_one_frame(self) -> None:
        """Retain the native stamp once and recover a failed decode with its cause."""
        self.prepare(_sheet(), _sheet("Seal"), RuntimeError(self.file.message), _sheet("Typed", scan=False))
        self.engine.side_effect = [
            _result(("Scan", 0.8, (0, 0, 300, 60))),
            _result(("Seal?", 0.9, (30, 60, 180, 120)), ("ink", 0.8, (0, 300, 120, 360)),
                    ("x", 0.4, (135, 300, 150, 360)), ("bad", float("nan"), (0, 400, 30, 450))),
            _result(("Recovered", 1, (0, 0, 300, 600))),
        ]
        result = self.read()
        self.assertEqual(result.header.version, pagewire.OCR_WIRE_VERSION)
        self.assertEqual(result.text, "Scan\nSeal\nink x\nRecovered\nTyped\n")
        self.assertEqual(result.counts, pagewire.Closing(4, 1, len(result.text), 3, 0, 0))
        scan, stamp, failed, typed = result.pages
        self.assertEqual(scan.ocr, pagewire.OCR("read", None, 800, 0, (
            pagewire.OCRLine((0, 0, 1000, 100), 800),
        )))
        self.assertEqual(stamp.ocr, pagewire.OCR("read", None, 700, 1, (
            pagewire.OCRLine((100, 100, 600, 200), None),
            pagewire.OCRLine((0, 500, 500, 600), 700),
        )))
        self.assertEqual(failed.cause, "decode")
        self.assertIsNotNone(failed.ocr)
        self.assertIsNone(typed.ocr)
        self.draws[-1].render.assert_not_called()

    def test_empty_recognition_and_bad_scores_keep_native_lines(self) -> None:
        """A page without a scored item preserves its text and has no confidence."""
        self.prepare(_sheet("Seal"), _sheet(), _sheet("Mark"))
        self.engine.side_effect = [
            _result(("duplicate", 1, (30, 60, 180, 120))), SimpleNamespace(boxes=None),
            _result(("unscored", None, (0, 300, 120, 360)), ("invalid", -1, (0, 420, 200, 480))),
        ]
        result = self.read()
        self.assertEqual(result.text, "Seal\n\nMark\n")
        native = (pagewire.OCRLine((100, 100, 600, 200), None),)
        self.assertEqual([span.ocr for span in result.pages], [
            pagewire.OCR("no-text", None, None, 0, native),
            pagewire.OCR("no-text", None, None, 0, ()),
            pagewire.OCR("no-text", None, None, 2, native),
        ])
        self.assertEqual(result.counts.ocr_no_text, len(result.pages))

    def test_missing_scores_and_whitespace_cannot_create_a_read_page(self) -> None:
        """Keep scoreless detections out of the text and count their omissions."""
        self.prepare(_sheet(), _sheet())
        missing = _result(("invented", None, (0, 0, 10, 10)))
        missing.scores = None
        self.engine.side_effect = [missing, _result((" \t", 1.0, (0, 0, 10, 10)))]
        result = self.read()
        self.assertEqual(result.pages[0].ocr, pagewire.OCR("no-text", None, None, 1, ()))
        self.assertEqual(result.pages[1].ocr, pagewire.OCR("no-text", None, None, 0, ()))

    def test_no_text_at_all_still_closes_and_a_load_failure_is_skipped(self) -> None:
        """Skip a PDFium load failure and accept an empty scan beside it."""
        self.prepare(_sheet(), _sheet())
        self.file.pdf.get_page.side_effect = [RuntimeError(self.file.message), self.draws[1], self.draws[1]]
        result = self.read()
        self.assertEqual(result.text, "\n\n")
        self.assertEqual(result.pages[0].cause, "load")
        self.assertIsNone(result.pages[0].ocr)
        self.assertEqual(result.counts, pagewire.Closing(2, 1, len(result.text), 0, 1, 0))
        self.engine.assert_called_once_with(self.image)

    def test_render_and_engine_failures_keep_stamps_and_continue(self) -> None:
        """Keep recognition failures local to the page after a successful build."""
        self.prepare(_sheet("First"), _sheet("Next"), _sheet())
        self.draws[0].render.side_effect = RuntimeError(self.file.message)
        self.engine.side_effect = [RuntimeError(self.file.message), _result(("OK", 0, (0, 0, 5, 10)))]
        result = self.read()
        self.assertEqual(result.text, "First\nNext\nOK\n")
        self.assertEqual(result.counts, pagewire.Closing(3, 0, len(result.text), 1, 0, 2))
        for span, cause in zip(result.pages[:2], ("render", "engine"), strict=True):
            self.assertEqual(span.ocr, pagewire.OCR("unread", cause, None, 0, (
                pagewire.OCRLine((100, 100, 600, 200), None),
            )))
        self.assertNotIn(self.file.message.encode(), self.file.output.read_bytes())
        self.assertEqual(self.draws[0].close.call_count, 2)

    def test_budget_stops_candidates_and_keeps_later_typed_text(self) -> None:
        """At the budget edge every later candidate keeps its native result."""
        self.prepare(_sheet(), _sheet("Seal"), _sheet("Native", scan=False), _sheet())
        with patch.object(ocr.time, "monotonic", side_effect=[0, 0, OCR_SECONDS, OCR_SECONDS + 1]):
            result = self.read()
        self.assertEqual(result.text, "\nSeal\nNative\n\n")
        self.assertEqual(result.counts, pagewire.Closing(4, 0, len(result.text), 0, 1, 2))
        self.assertEqual(result.pages[1].ocr, pagewire.OCR("unread", "budget", None, 0, (
            pagewire.OCRLine((100, 100, 600, 200), None),
        )))
        self.assertIsNone(result.pages[2].ocr)
        self.assertEqual(result.pages[3].ocr, pagewire.OCR("unread", "budget", None, 0, ()))
        self.engine.assert_called_once()

    def test_large_page_lowers_the_scale(self) -> None:
        """Scale a fictitious poster to the configured area ceiling."""
        width, height = 4000, 5000
        self.draws[0].get_size.return_value = width, height
        self.read()
        scale = self.draws[0].render.call_args.kwargs["scale"]
        self.assertLess(scale, ocr.OCR_SCALE)
        self.assertAlmostEqual(width * height * scale**2, ocr.OCR_PIXELS)

    def test_models_checked_after_open_and_before_decode(self) -> None:
        """Prefer PDF refusals and bounds even with the snapshot variable absent."""
        del os.environ[settings.MODEL_SNAPSHOTS_ENV]
        for code, reason in ((self.file.raw.FPDF_ERR_FORMAT, "damaged"),
                             (self.file.raw.FPDF_ERR_PASSWORD, "encrypted")):
            self.file.pdfium.PdfDocument.side_effect = test_parse_pdf.PdfiumError(self.file.message, code)
            self.assert_refused(reason)
        self.file.pdfium.PdfDocument.side_effect = None
        self.prepare()
        self.assert_refused("empty")
        self.prepare(_sheet())
        with self.assertRaises(LimitExceeded) as raised:
            ocr.read_path(self.file.source, self.file.output, Limits(pages=0))
        self.assertEqual(raised.exception.reason, "pages")
        self.assert_refused("models")
        self.file.document.get_page.assert_not_called()
        self.file.pdf.get_page.assert_not_called()
        self.assertFalse(self.file.output.exists())

    def test_offline_snapshot_and_regular_readable_files_required(self) -> None:
        """Check each rendered model even for a page that needs no OCR."""
        self.prepare(_sheet("Typed", scan=False))
        for value in ("private", settings.write_model_snapshots((
            settings.ModelSnapshot("fiction--other", str(self.root), ("config",)),
        ))):
            with patch.dict(os.environ, {settings.MODEL_SNAPSHOTS_ENV: value}):
                self.assert_refused("models")
        with patch.dict(os.environ, {settings.HUB_OFFLINE_ENV: "0"}):
            self.assert_refused("models")
        for path in self.paths:
            path.unlink()
            self.assert_refused("models")
            path.mkdir()
            self.assert_refused("models")
            path.rmdir()
            path.touch()
        with patch.object(ocr.os, "access", return_value=False):
            self.assert_refused("models")
        self.file.document.get_page.assert_not_called()

    def test_import_construction_and_each_lazy_load_refuse_models(self) -> None:
        """A broken model ends the read before any call to recognition."""
        imports = ("rapidocr", "numpy", "PIL")
        for module in imports:
            with self.subTest(module=module), patch.dict(sys.modules, {module: None}):
                self.assert_refused("models")
        stages = (self.factory, self.engine._load_det_model, self.engine._load_rec_model,
                  self.engine._load_cls_model)
        for stage in stages:
            with self.subTest(stage=stage), patch.object(stage, "side_effect", RuntimeError(self.file.message)):
                self.assert_refused("models")
        self.engine.assert_not_called()
        self.assertEqual(self.file.document.unload_pages.call_count, len(imports) + len(stages))

    def test_failed_rgb_conversion_closes_the_bitmap_and_the_page(self) -> None:
        """A conversion error releases both handles and leaves an unread page."""
        self.pil.convert.side_effect = RuntimeError(self.file.message)
        result = self.read()
        self.assertEqual(result.pages[0].ocr, pagewire.OCR("unread", "render", None, 0, ()))
        self.bitmap.close.assert_called_once_with()
        self.assertEqual(self.draws[0].close.call_count, 2)
        self.engine.assert_not_called()

    def test_zero_budget_never_constructs_the_engine(self) -> None:
        """An exhausted budget still writes all candidates without rendering."""
        with patch.object(ocr, "OCR_SECONDS", 0):
            result = self.read()
        self.assertEqual(result.pages[0].ocr, pagewire.OCR("unread", "budget", None, 0, ()))
        self.factory.assert_not_called()
        self.draws[0].render.assert_not_called()

    def test_output_ceiling_charges_metadata_and_unloads_the_page(self) -> None:
        """Bound the candidate's JSON even when its text is empty."""
        self.read()
        header, page, _ = self.file.output.read_bytes().splitlines(keepends=True)
        self.file.document.unload_pages.reset_mock()
        with (
            patch.object(ocr, "PDF_OUTPUT_BYTES", len(header + page) - 1),
            self.assertRaises(LimitExceeded) as raised,
        ):
            self.read()
        self.assertEqual(raised.exception.reason, "written")
        self.assertEqual(self.file.output.read_bytes(), header)
        self.file.document.unload_pages.assert_called_once_with((1, 2))

    def test_pdfium_pixel_rounding_stays_inside_the_area_bound(self) -> None:
        """Count the whole pixels PDFium allocates on both axes."""
        width, height = 3123, 4812
        self.draws[0].get_size.return_value = width, height
        self.read()
        scale = self.draws[0].render.call_args.kwargs["scale"]
        self.assertGreater(scale, 0)
        self.assertLessEqual(math.ceil(width * scale) * math.ceil(height * scale), ocr.OCR_PIXELS)

    def test_unknown_open_error_loses_message_path_and_context(self) -> None:
        """A library failure outside the named reasons stays content-free."""
        self.file.pdfium.PdfDocument.side_effect = RuntimeError(self.file.message)
        with self.assertRaises(RuntimeError) as raised:
            self.read()
        self.assertEqual(raised.exception.args, ())
        self.assertIsNone(raised.exception.__context__)
        self.assertIsNone(raised.exception.__cause__)

    def test_image_reader_bounds_all_four_points_without_a_pdf(self) -> None:
        """The parity call uses the direct engine over its supplied image."""
        self.engine.return_value = SimpleNamespace(
            boxes=[[(20, 4), (30, 5), (32, 10), (18, 9)]], txts=["ink"], scores=[0.7],
        )
        self.assertEqual(ocr.read_image(self.engine, self.image), [ocrlines.Item("ink", (18, 4, 32, 10), 0.7)])
