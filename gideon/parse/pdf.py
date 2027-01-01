"""Read the PDF text layer in file order, unloading each page after use."""

import os
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Final

from .limits import PDF_OUTPUT_BYTES, LimitExceeded, Limits, ReaderRefusal
from .pageclass import Rectangle, area_share
from .pagewire import Closing, Header, Page, PageWriter, Signals, page_text

# exempt: the parser's native memory release interval affects allocator reuse alone.
PAGE_WINDOW: Final = 128
_NO_SIGNALS: Final = Signals(0, 0, 0, 0, 0, 0, 0)


@contextmanager
def _native_log() -> Iterator[int]:
    """Keep native stderr in the child's counted scratch until the reader exits."""

    with NamedTemporaryFile(dir=Path.cwd()) as log:
        saved = os.dup(2)
        try:
            os.dup2(log.fileno(), 2)
            yield log.fileno()
        finally:
            os.dup2(saved, 2)
            os.close(saved)


def _logged(log: int) -> bool:
    """Take the presence of diagnostics alone and reset the shared write offset."""

    if not os.fstat(log).st_size:
        return False
    os.lseek(log, 0, os.SEEK_SET)
    os.ftruncate(log, 0)
    return True


def _bounds(item: Any) -> Rectangle:
    box = item.rect.to_bounding_box()
    return box.l, box.b, box.r, box.t


def kept_lines(page: Any) -> tuple[list[str], list[Rectangle]]:
    """Keep each nonblank normalised line with its crop-relative rectangle."""

    lines: list[str] = []
    rectangles: list[Rectangle] = []
    for cell in page.textline_cells:
        line = page_text((cell.text,))
        if line:
            lines.append(line)
            rectangles.append(_bounds(cell))
    return lines, rectangles


def _page(
    number: int, page: Any, glyphs: Any, warned: bool, repaired: bool,
) -> tuple[Page, list[str], list[Rectangle]]:
    lines, rectangles = kept_lines(page)
    text = "\n".join(lines)
    total = sum(not char.isspace() for char in text)
    hidden = sum(not char.isspace() for glyph in glyphs for char in glyph.text)
    # The parser places every rectangle relative to the crop box's own corner.
    boundary = (0.0, 0.0, page.dimension.width, page.dimension.height)
    images = page.bitmap_resources
    signals = Signals(
        painted=max(0, total - hidden),
        hidden=hidden,
        text_share=area_share(boundary, rectangles),
        hidden_share=area_share(boundary, (_bounds(glyph) for glyph in glyphs)),
        image_share=area_share(boundary, (_bounds(image) for image in images)),
        images=len(images),
        shapes=len(page.shapes),
    )
    if not text and (warned or (repaired and not signals.images and not signals.shapes)):
        record = Page(number, signals, warned=warned, cause="doubt")
    else:
        record = Page(number, signals, warned=warned, text=text)
    return record, lines, rectangles


def decode_page(
    number: int, pdf: Any, document: Any, editor: Any, repaired: bool, log: int,
) -> tuple[Page, list[str], list[Rectangle]]:
    """Return the record and native lines with their boxes. The caller unloads the page."""

    # PDFium indexes from zero. A load failure keeps its own place in the file.
    try:
        probe = pdf.get_page(number - 1)
    except Exception:  # noqa: BLE001 - only PDFium's load failed.
        _logged(log)
        return Page(number, _NO_SIGNALS, warned=False, cause="load"), [], []
    probe.close()
    # Exclude any lines from the strict open, editor open or preceding unload.
    _logged(log)
    try:
        page = document.get_page(number)
        glyphs = editor.get_invisible_text_cells(page_no=number, unit="char")
    except Exception:  # noqa: BLE001 - either of the two native page decodes can raise.
        return Page(number, _NO_SIGNALS, warned=_logged(log), cause="decode"), [], []
    return _page(number, page, glyphs, _logged(log), repaired)


def _write_pages(
    output_path: Path, pdf: Any, document: Any, editor: Any, header: Header, log: int,
) -> None:
    characters = 0
    unread = 0
    with output_path.open("wb") as output:
        writer = PageWriter(output, PDF_OUTPUT_BYTES)
        writer.write(header)
        for number in range(1, header.pages + 1):
            try:
                record, _, _ = decode_page(number, pdf, document, editor, header.repaired, log)
                writer.write(record)
                characters += len(record.text or "") + 1
                unread += int(record.cause is not None)
            finally:
                # Docling's page range is one-based, end exclusive.
                document.unload_pages((number, number + 1))
        if characters == header.pages:  # Only the line feed of each page remains.
            raise ReaderRefusal("damaged" if unread else "empty")
        writer.write(Closing(header.pages, unread=unread, characters=characters))


def _load(input_path: Path, log: int, *, word_cells: bool = False) -> Any:
    from docling_parse import pdf_parser  # type: ignore[import-not-found]

    parser = pdf_parser.DoclingPdfParser(loglevel="error")
    level = pdf_parser.ContentLevel
    _logged(log)
    try:
        return parser.load(
            input_path,
            boundary_type=pdf_parser.PdfPageBoundaryType.CROP_BOX,
            password=None,
            decode_config=pdf_parser.DecodeConfig(
                do_char_normalization=False, release_native_memory_every_n_pages=PAGE_WINDOW,
            ),
            content_config=pdf_parser.ContentConfig(
                char_cells_content_level=level.SKIP,
                word_cells_content_level=level.COMPUTE_AND_MATERIALIZE if word_cells else level.SKIP,
                line_cells_content_level=level.COMPUTE_AND_MATERIALIZE,
                shapes_content_level=level.COMPUTE_AND_MATERIALIZE,
                bitmaps_content_level=level.COMPUTE_AND_MATERIALIZE,
                include_bitmap_bytes=False,
            ),
        )
    except pdf_parser.PdfPasswordError:
        raise ReaderRefusal("encrypted") from None
    except pdf_parser.PdfLoadError as exc:
        if exc.category == "damaged":
            raise ReaderRefusal("damaged") from None
        raise


@contextmanager
def open_pdf(input_path: Path, limits: Limits, log: int) -> Iterator[tuple[Any, Any, Any, Header]]:
    """Yield the PDFium document, Docling document, editor and checked header."""

    import pypdfium2  # type: ignore[import-not-found]
    import pypdfium2.raw  # type: ignore[import-not-found]
    from docling_parse.pdf_editor import PdfEditor  # type: ignore[import-not-found]
    from docling_parse.pdf_reader import PdfReader  # type: ignore[import-not-found]

    try:
        opened = pypdfium2.PdfDocument(input_path, password=None)
    except pypdfium2.PdfiumError as exc:
        if exc.err_code == pypdfium2.raw.FPDF_ERR_PASSWORD:
            raise ReaderRefusal("encrypted") from None
        if exc.err_code == pypdfium2.raw.FPDF_ERR_FORMAT:
            raise ReaderRefusal("damaged") from None
        raise
    with closing(opened) as pdf:
        count = len(pdf)
        encrypted = pypdfium2.raw.FPDF_GetSecurityHandlerRevision(pdf) >= 0
        valid = pypdfium2.raw.FPDF_DocumentHasValidCrossReferenceTable(pdf)
        document = _load(input_path, log)
        try:
            load_warned = _logged(log)
            try:
                strict = PdfReader(input_path, strict=True)
            except Exception:  # noqa: BLE001 - strict open alone can only mark a repair.
                repaired = True
            else:
                strict.close()
                repaired = not valid or load_warned
            if document.number_of_pages() != count:
                raise ReaderRefusal("damaged")
            if not count:
                raise ReaderRefusal("empty")
            if count > limits.pages:
                raise LimitExceeded("pages")
            with closing(PdfEditor(source=input_path)) as editor:
                yield pdf, document, editor, Header(count, encrypted, repaired)
        finally:
            document.unload()


def read_path(input_path: Path, output_path: Path, limits: Limits) -> None:
    """Bound thread pools before the parser imports numpy in the fresh child."""

    for variable in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS"):
        os.environ.setdefault(variable, "1")
    try:
        with _native_log() as log, open_pdf(input_path, limits, log) as (pdf, document, editor, header):
            _write_pages(output_path, pdf, document, editor, header, log)
    except ReaderRefusal as exc:
        # Leave the library exception's context behind as well as its message.
        failure: Exception = ReaderRefusal(exc.reason)
    except LimitExceeded:
        raise
    except Exception:  # noqa: BLE001 - library and I/O errors can include the document path.
        failure = RuntimeError()
    else:
        return
    raise failure
