"""PDF text-layer reading, its refusals, and the page bound before any decode."""

import os
import sys
from contextlib import chdir
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, Mock, call, patch

from gideon.parse import pageclass, pagewire, pdf
from gideon.parse.limits import PDF_OUTPUT_BYTES, LimitExceeded, Limits, ReaderRefusal


def _item(text: str, left: int, bottom: int, right: int, top: int) -> SimpleNamespace:
    box = SimpleNamespace(l=left, b=bottom, r=right, t=top)
    return SimpleNamespace(text=text, rect=SimpleNamespace(to_bounding_box=lambda: box))


class PdfiumError(RuntimeError):
    def __init__(self, message: str, err_code: int | None = None) -> None:
        super().__init__(message)
        self.err_code = err_code


class PdfLoadError(RuntimeError):
    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        self.category = category


class PdfPasswordError(PdfLoadError):
    pass


class PdfPages(TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.source = root / "invented.pdf"
        self.output = root / "output"
        self.message = f"{self.source}: fictitious library detail"
        self.enterContext(patch.dict(os.environ, {"OMP_NUM_THREADS": "2"}, clear=True))
        self.raw = Mock()
        self.raw.FPDF_ERR_FORMAT = 3
        self.raw.FPDF_ERR_PASSWORD = 4
        self.raw.FPDF_GetSecurityHandlerRevision.return_value = -1
        self.raw.FPDF_DocumentHasValidCrossReferenceTable.return_value = 1
        self.pdfium = MagicMock(raw=self.raw, PdfiumError=PdfiumError)
        self.pdf = self.pdfium.PdfDocument.return_value
        self.pdf.__len__.return_value = 2
        self.parser = Mock()
        self.parser.PdfLoadError = PdfLoadError
        self.parser.PdfPasswordError = PdfPasswordError
        self.parser.DecodeConfig.side_effect = SimpleNamespace
        self.parser.ContentConfig.side_effect = SimpleNamespace
        self.load = self.parser.DoclingPdfParser.return_value.load
        self.document = self.load.return_value
        self.document.number_of_pages.return_value = 2
        self.pages = [
            SimpleNamespace(
                # The crop box away from the origin; rectangles come relative to its corner.
                dimension=SimpleNamespace(width=100, height=100, rect=_item("", 40, 60, 140, 160).rect),
                textline_cells=[_item(text, 0, 0, 10, 10) for text in lines],
                bitmap_resources=[], shapes=[],
            )
            for lines in (["Cafe\u0301\tA", "\u2003", "end"], ["Last page"])
        ]
        self.document.get_page.side_effect = self.pages
        self.editor = Mock()
        self.invisible = self.editor.return_value.get_invisible_text_cells
        self.invisible.return_value = []
        self.strict = Mock()
        self.enterContext(patch.dict(sys.modules, {
            "pypdfium2": self.pdfium,
            "pypdfium2.raw": self.raw,
            "docling_parse": SimpleNamespace(pdf_parser=self.parser),
            "docling_parse.pdf_parser": self.parser,
            "docling_parse.pdf_editor": SimpleNamespace(PdfEditor=self.editor),
            "docling_parse.pdf_reader": SimpleNamespace(PdfReader=self.strict),
        }))

    def read(self) -> pagewire.Pages:
        pdf.read_path(self.source, self.output, Limits(pages=2))
        with self.output.open("rb") as source:
            return pagewire.assemble(source, PDF_OUTPUT_BYTES)

    def assert_refused(self, reason: str) -> None:
        with self.assertRaises(ReaderRefusal) as raised:
            self.read()
        self.assertEqual(raised.exception.reason, reason)
        self.assertEqual(raised.exception.args, (reason,))
        self.assertIsNone(raised.exception.__context__)
        self.assertIsNone(raised.exception.__cause__)

    def assert_reader_failure(self) -> None:
        with self.assertRaises(RuntimeError) as raised:
            self.read()
        self.assertEqual(raised.exception.args, ())
        self.assertIsNone(raised.exception.__context__)
        self.assertIsNone(raised.exception.__cause__)

    def test_shared_open_yields_checked_handles_until_the_caller_exits(self) -> None:
        """Keep both documents and the editor live through the caller's work."""
        self.raw.FPDF_GetSecurityHandlerRevision.return_value = 0
        self.load.side_effect = self.logged_load
        with (
            self.assertRaisesRegex(RuntimeError, "invented stop"),
            pdf._native_log() as log,
            pdf.open_pdf(self.source, Limits(pages=2), log) as opened,
        ):
            probe, document, editor, header = opened
            self.assertIs(probe, self.pdf)
            self.assertIs(document, self.document)
            self.assertIs(editor, self.editor.return_value)
            self.assertEqual(header, pagewire.Header(2, encrypted=True, repaired=True))
            self.strict.return_value.close.assert_called_once_with()
            probe.get_page.assert_not_called()
            document.get_page.assert_not_called()
            probe.close.assert_not_called()
            document.unload.assert_not_called()
            editor.close.assert_not_called()
            raise RuntimeError("invented stop")
        self.editor.return_value.close.assert_called_once_with()
        self.document.unload.assert_called_once_with()
        self.pdf.close.assert_called_once_with()

    def test_shared_open_refuses_before_yielding_or_loading_a_page(self) -> None:
        """Apply the same open refusals and page limit to either reader."""
        for pdf_error, load_error, count, parsed, reason in (
            (PdfiumError(self.message, self.raw.FPDF_ERR_PASSWORD), None, 2, 2, "encrypted"),
            (PdfiumError(self.message, self.raw.FPDF_ERR_FORMAT), None, 2, 2, "damaged"),
            (None, PdfPasswordError("password", self.message), 2, 2, "encrypted"),
            (None, PdfLoadError("damaged", self.message), 2, 2, "damaged"),
            (None, None, 2, 1, "damaged"),
            (None, None, 0, 0, "empty"),
            (None, None, 3, 3, "pages"),
        ):
            with self.subTest(reason=reason, count=count, parsed=parsed):
                self.pdf.close.reset_mock()
                self.document.unload.reset_mock()
                self.pdfium.PdfDocument.side_effect = pdf_error
                self.load.side_effect = load_error
                self.pdf.__len__.return_value = count
                self.document.number_of_pages.return_value = parsed
                error = LimitExceeded if reason == "pages" else ReaderRefusal
                with (
                    self.assertRaises(error) as raised,
                    pdf._native_log() as log,
                    pdf.open_pdf(self.source, Limits(pages=2), log),
                ):
                    self.fail("unexpected open")
                assert isinstance(raised.exception, (ReaderRefusal, LimitExceeded))
                self.assertEqual(raised.exception.reason, reason)
                self.editor.assert_not_called()
                self.pdf.get_page.assert_not_called()
                self.document.get_page.assert_not_called()
                self.assertEqual(self.pdf.close.called, pdf_error is None)
                self.assertEqual(self.document.unload.called, pdf_error is None and load_error is None)

    def test_decode_returns_the_kept_lines_and_matching_rectangles(self) -> None:
        """Keep normalised text and native boxes paired across a skipped cell."""
        self.pages[0].textline_cells[-1] = _item("end", 20, 30, 40, 50)
        with pdf._native_log() as log, pdf.open_pdf(self.source, Limits(), log) as opened:
            probe, document, editor, header = opened
            record, lines, boxes = pdf.decode_page(1, probe, document, editor, header.repaired, log)
            self.assertEqual(lines, ["Café A", "end"])
            self.assertEqual(boxes, [(0, 0, 10, 10), (20, 30, 40, 50)])
            signals = pagewire.Signals(8, 0, 50, 0, 0, 0, 0)
            self.assertEqual(record, pagewire.Page(1, signals, warned=False, text="Café A\nend"))
            document.unload_pages.assert_not_called()
            document.unload_pages((1, 2))

    def test_failed_decodes_leave_no_partial_lines_or_boxes(self) -> None:
        """Discard even materialised lines when the invisible glyph read fails."""
        self.pdf.get_page.side_effect = [PdfiumError(self.message), Mock()]
        self.invisible.side_effect = RuntimeError(self.message)
        empty = pagewire.Signals(0, 0, 0, 0, 0, 0, 0)
        with pdf._native_log() as log, pdf.open_pdf(self.source, Limits(), log) as opened:
            probe, document, editor, header = opened
            for number, cause in enumerate(("load", "decode"), start=1):
                result = pdf.decode_page(number, probe, document, editor, header.repaired, log)
                self.assertEqual(result, (pagewire.Page(number, empty, warned=False, cause=cause), [], []))
                document.unload_pages((number, number + 1))

    def test_pdf_key_keeps_the_original_wire_bytes(self) -> None:
        """Compare the invented document with the text reader's original output."""
        self.read()
        expected = (
            '{"kind":"header","pages":2,"encrypted":false,"repaired":false,"version":1}\n'
            '{"kind":"page","number":1,"signals":{"painted":8,"hidden":0,"text_share":10,'
            '"hidden_share":0,"image_share":0,"images":0,"shapes":0},"warned":false,"text":"Café A\\nend"}\n'
            '{"kind":"page","number":2,"signals":{"painted":8,"hidden":0,"text_share":10,'
            '"hidden_share":0,"image_share":0,"images":0,"shapes":0},"warned":false,"text":"Last page"}\n'
            '{"kind":"closing","pages":2,"unread":0,"characters":21}\n'
        ).encode()
        self.assertEqual(self.output.read_bytes(), expected)

    def test_pdfium_refuses_only_password_and_format_by_code(self) -> None:
        for code, reason in ((4, "encrypted"), (3, "damaged"), (2, None), (None, None)):
            with self.subTest(code=code):
                self.pdfium.PdfDocument.side_effect = PdfiumError(self.message, code)
                if reason is None:
                    self.assert_reader_failure()
                else:
                    self.assert_refused(reason)
                self.load.assert_not_called()
                self.assertFalse(self.output.exists())

    def test_parser_refuses_password_and_damage_without_library_details(self) -> None:
        for error, reason in (
            (PdfPasswordError("password", self.message), "encrypted"),
            (PdfLoadError("damaged", self.message), "damaged"),
            (PdfLoadError("unsupported", self.message), None),
            (PdfLoadError("io", self.message), None),
            (PdfLoadError("unknown", self.message), None),
            (RuntimeError(self.message), None),
        ):
            with self.subTest(error=type(error).__name__, reason=reason):
                self.load.side_effect = error
                if reason is None:
                    self.assert_reader_failure()
                else:
                    self.assert_refused(reason)
                self.strict.assert_not_called()
                self.assertFalse(self.output.exists())

    def test_editor_open_failure_is_a_bare_reader_failure(self) -> None:
        self.editor.side_effect = RuntimeError(self.message)
        self.assert_reader_failure()
        self.document.unload.assert_called_once_with()
        self.pdf.close.assert_called_once_with()
        self.assertFalse(self.output.exists())

    def test_opens_and_decode_options(self) -> None:
        self.read()
        self.assertEqual(os.environ["OMP_NUM_THREADS"], "2")
        self.assertEqual(os.environ["OPENBLAS_NUM_THREADS"], "1")
        self.assertEqual(os.environ["MKL_NUM_THREADS"], "1")
        self.pdfium.PdfDocument.assert_called_once_with(self.source, password=None)
        self.raw.FPDF_GetSecurityHandlerRevision.assert_called_once_with(self.pdf)
        self.raw.FPDF_DocumentHasValidCrossReferenceTable.assert_called_once_with(self.pdf)
        self.parser.DoclingPdfParser.assert_called_once_with(loglevel="error")
        level = self.parser.ContentLevel
        self.load.assert_called_once_with(
            self.source, boundary_type=self.parser.PdfPageBoundaryType.CROP_BOX, password=None,
            decode_config=SimpleNamespace(
                do_char_normalization=False, release_native_memory_every_n_pages=pdf.PAGE_WINDOW,
            ),
            content_config=SimpleNamespace(
                char_cells_content_level=level.SKIP,
                word_cells_content_level=level.SKIP,
                line_cells_content_level=level.COMPUTE_AND_MATERIALIZE,
                shapes_content_level=level.COMPUTE_AND_MATERIALIZE,
                bitmaps_content_level=level.COMPUTE_AND_MATERIALIZE,
                include_bitmap_bytes=False,
            ),
        )
        self.strict.assert_called_once_with(self.source, strict=True)
        self.strict.return_value.close.assert_called_once_with()
        self.editor.assert_called_once_with(source=self.source)
        self.assertEqual(self.invisible.call_args_list, [
            call(page_no=1, unit="char"), call(page_no=2, unit="char"),
        ])
        self.editor.return_value.close.assert_called_once_with()
        self.document.unload.assert_called_once_with()
        self.pdf.close.assert_called_once_with()

    def test_pages_in_file_order_unloaded_before_the_next_decode(self) -> None:
        result = self.read()
        self.assertEqual(self.pdf.get_page.call_args_list, [call(0), call(1)])
        self.assertEqual(self.pdf.get_page.return_value.close.call_count, 2)
        self.assertEqual(self.document.method_calls, [
            call.number_of_pages(),
            call.get_page(1), call.unload_pages((1, 2)),
            call.get_page(2), call.unload_pages((2, 3)), call.unload(),
        ])
        self.assertEqual(result.header, pagewire.Header(2, encrypted=False, repaired=False))
        self.assertEqual(result.text, "Café A\nend\nLast page\n")
        self.assertEqual(result.counts, pagewire.Closing(2, 0, len(result.text)))
        for page in result.pages:
            self.assertFalse(page.warned)
            self.assertIsNone(page.cause)
            text = result.text[page.char_start:page.char_end]
            painted = len("".join(text.split()))
            self.assertEqual(page.signals, pagewire.Signals(painted, 0, 10, 0, 0, 0, 0))

    def test_hidden_words_stay_in_text_and_only_nonspaces_are_subtracted(self) -> None:
        words = "Invented short layer"
        first, second = self.pages
        first.textline_cells = [
            _item(words, 0, 0, 60, 10), _item("\u2003", 0, 10, 100, 100),
        ]
        first.bitmap_resources = [_item("", 0, 0, 60, 100), _item("", 40, 0, 80, 100)]
        first.shapes = [object(), object()]
        second.textline_cells = [_item("New", 0, 0, 50, 20), _item("file", 25, 0, 75, 20)]
        self.invisible.side_effect = [
            [_item(char, i, 0, i + 1, 10) for i, char in enumerate(words)],
            [_item("fi", 0, 0, 10, 10), _item("l", 5, 0, 15, 10), _item("\t", 0, 0, 0, 0)],
        ]
        result = self.read()
        self.assertEqual(result.text, words + "\nNew\nfile\n")
        layer, mixed = result.pages
        self.assertEqual(layer.signals, pagewire.Signals(
            0, len("".join(words.split())), 60, len(words), 800, 2, 2,
        ))
        self.assertEqual(pageclass.classify(layer), "scan-no-text-layer")
        self.assertEqual(mixed.signals, pagewire.Signals(4, 3, 150, 15, 0, 0, 0))

    def test_hidden_count_above_the_kept_total_cannot_make_painted_negative(self) -> None:
        self.invisible.return_value = [_item("invented excess glyphs", 0, 0, 0, 0)]
        result = self.read()
        for page in result.pages:
            self.assertEqual(page.signals.painted, 0)
            self.assertEqual(page.signals.hidden, len("inventedexcessglyphs"))

    def test_empty_password_and_repair_flags(self) -> None:
        self.raw.FPDF_GetSecurityHandlerRevision.return_value = 0
        self.raw.FPDF_DocumentHasValidCrossReferenceTable.return_value = 0
        self.assertEqual(self.read().header, pagewire.Header(2, encrypted=True, repaired=True))

    def test_strict_open_warning_marks_repair(self) -> None:
        self.strict.side_effect = RuntimeError("invented warning")
        self.assertTrue(self.read().header.repaired)

    def test_disagreement_or_zero_pages_refuses_before_decode(self) -> None:
        for pdfium, parser in ((2, 1), (1, 2), (0, 0), (0, 1), (1, 0)):
            with self.subTest(pdfium=pdfium, parser=parser):
                self.pdf.__len__.return_value = pdfium
                self.document.number_of_pages.return_value = parser
                self.assert_refused("damaged" if pdfium != parser else "empty")
                self.editor.assert_not_called()
                self.pdf.get_page.assert_not_called()
                self.document.get_page.assert_not_called()
                self.assertFalse(self.output.exists())

    def test_page_limit_before_either_reader_loads_a_page(self) -> None:
        with self.assertRaises(LimitExceeded) as raised:
            pdf.read_path(self.source, self.output, Limits(pages=1))
        self.assertEqual(raised.exception.reason, "pages")
        self.editor.assert_not_called()
        self.pdf.get_page.assert_not_called()
        self.document.get_page.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_output_bound_stops_the_loop_and_unloads_the_current_page(self) -> None:
        header = pagewire.Header(2, encrypted=False, repaired=False)
        output = BytesIO()
        pagewire.PageWriter(output, PDF_OUTPUT_BYTES).write(header)
        prefix = output.getvalue()
        with (
            patch.object(pdf, "PDF_OUTPUT_BYTES", len(prefix)),
            self.assertRaises(LimitExceeded) as raised,
        ):
            self.read()
        self.assertEqual(raised.exception.reason, "written")
        self.document.unload_pages.assert_called_once_with((1, 2))
        self.assertEqual(self.output.read_bytes(), prefix)

    def test_load_failure_keeps_the_page_number_and_skips_its_decode(self) -> None:
        self.pdf.get_page.side_effect = [PdfiumError(self.message), Mock()]
        self.document.get_page.side_effect = [self.pages[1]]
        result = self.read()
        self.assertEqual(result.text, "\nLast page\n")
        self.assertEqual(result.counts, pagewire.Closing(2, 1, len(result.text)))
        self.assertEqual([(span.number, span.cause) for span in result.pages], [(1, "load"), (2, None)])
        self.document.get_page.assert_called_once_with(2)
        self.invisible.assert_called_once_with(page_no=2, unit="char")
        self.assertEqual(self.document.unload_pages.call_args_list, [call((1, 2)), call((2, 3))])

    def test_decode_failure_unloads_and_continues_without_library_details(self) -> None:
        self.document.get_page.side_effect = [RuntimeError(self.message), self.pages[1]]
        result = self.read()
        self.assertEqual(result.text, "\nLast page\n")
        self.assertEqual(result.counts, pagewire.Closing(2, 1, len(result.text)))
        self.assertEqual([span.cause for span in result.pages], ["decode", None])
        self.assertNotIn(self.message.encode(), self.output.read_bytes())
        self.assertEqual(self.document.unload_pages.call_args_list, [call((1, 2)), call((2, 3))])
        self.editor.return_value.close.assert_called_once_with()
        self.document.unload.assert_called_once_with()
        self.pdf.close.assert_called_once_with()

    def test_hidden_glyph_decode_failure_discards_the_partial_text(self) -> None:
        self.invisible.side_effect = [[], RuntimeError(self.message)]
        result = self.read()
        self.assertEqual(result.text, "Café A\nend\n\n")
        self.assertEqual(result.pages[1].cause, "decode")
        self.assertEqual(self.document.unload_pages.call_args_list, [call((1, 2)), call((2, 3))])

    def logged_load(self, *args: object, **kwargs: object) -> Mock:
        os.write(2, self.message.encode())
        return self.document

    def logged_first_page(self, number: int) -> SimpleNamespace:
        if number == 1:
            os.write(2, self.message.encode())
        return self.pages[number - 1]

    def test_load_and_page_logs_are_independent_and_never_reach_the_wire(self) -> None:
        before = os.fstat(2)
        sizes = []

        def glyphs(*args: object, **kwargs: object) -> list[SimpleNamespace]:
            sizes.append(os.fstat(2).st_size)
            return []

        self.load.side_effect = self.logged_load
        self.document.get_page.side_effect = self.logged_first_page
        self.invisible.side_effect = glyphs
        result = self.read()
        self.assertTrue(result.header.repaired)
        self.assertEqual(sizes, [len(self.message.encode()), 0])
        self.assertEqual([span.warned for span in result.pages], [True, False])
        self.assertEqual(result.text, "Café A\nend\nLast page\n")
        self.assertNotIn(self.message.encode(), self.output.read_bytes())
        self.assertTrue(os.path.samestat(before, os.fstat(2)))
        self.assertEqual(list(Path.cwd().iterdir()), [self.output])

    def test_decode_log_alone_marks_only_the_page_and_preserves_text(self) -> None:
        def decode(number: int) -> SimpleNamespace:
            if number == 2:
                os.write(2, self.message.encode())
            return self.pages[number - 1]

        self.document.get_page.side_effect = decode
        result = self.read()
        self.assertFalse(result.header.repaired)
        self.assertEqual([span.warned for span in result.pages], [False, True])
        self.assertEqual(result.text, "Café A\nend\nLast page\n")
        self.assertEqual(result.counts.unread, 0)

    def test_logged_textless_page_is_doubt_even_with_a_surviving_drawing(self) -> None:
        self.pages[0].textline_cells = []
        self.pages[0].shapes = [object()]
        self.pages[0].bitmap_resources = [_item("", 0, 0, 100, 100)]
        self.document.get_page.side_effect = self.logged_first_page
        result = self.read()
        self.assertFalse(result.header.repaired)
        first, last = result.pages
        self.assertEqual((first.cause, first.warned), ("doubt", True))
        self.assertEqual((first.signals.images, first.signals.shapes), (1, 1))
        self.assertEqual((last.cause, last.warned), (None, False))
        self.assertEqual(result.text, "\nLast page\n")
        self.assertEqual(result.counts.unread, 1)

    def test_an_unmarked_blank_requires_all_three_clean_open_checks(self) -> None:
        self.pages[0].textline_cells = []
        for dirty in ("none", "strict", "xref", "log"):
            with self.subTest(dirty=dirty):
                self.document.get_page.side_effect = self.pages
                self.strict.side_effect = RuntimeError(self.message) if dirty == "strict" else None
                self.raw.FPDF_DocumentHasValidCrossReferenceTable.return_value = int(dirty != "xref")
                self.load.side_effect = self.logged_load if dirty == "log" else None
                result = self.read()
                self.assertEqual(result.header.repaired, dirty != "none")
                blank, typed = result.pages
                self.assertEqual(blank.cause, "doubt" if dirty != "none" else None)
                self.assertFalse(blank.warned)
                self.assertFalse(typed.warned)
                self.assertEqual(result.counts.unread, int(dirty != "none"))

    def test_file_repair_alone_does_not_discredit_an_image_or_a_shape(self) -> None:
        self.strict.side_effect = RuntimeError(self.message)
        for image in (False, True):
            with self.subTest(image=image):
                self.document.get_page.side_effect = self.pages
                self.pages[0].textline_cells = []
                self.pages[0].bitmap_resources = [_item("", 0, 0, 30, 30)] if image else []
                self.pages[0].shapes = [] if image else [object()]
                result = self.read()
                self.assertTrue(result.header.repaired)
                self.assertEqual(result.counts.unread, 0)
                self.assertEqual(pageclass.classify(result.pages[0]), "scan-no-text-layer")

    def test_shares_are_measured_in_the_crop_box_frame(self) -> None:
        self.pages[0].bitmap_resources = [_item("", 0, 0, 100, 100)]
        page = self.read().pages[0]
        self.assertEqual(page.signals.image_share, 1000)
        self.assertEqual(page.signals.text_share, 10)

    def test_no_text_is_empty_unless_any_page_was_unread(self) -> None:
        for page in self.pages:
            page.textline_cells = []
        self.pages[0].bitmap_resources = [_item("", 0, 0, 100, 100)]
        self.assert_refused("empty")
        self.document.get_page.side_effect = [self.pages[0], RuntimeError(self.message)]
        self.assert_refused("damaged")
        self.assertEqual(self.document.unload_pages.call_args_list, [call((1, 2)), call((2, 3))] * 2)
