"""Read scanned PDF pages offline, keeping native lines and recording OCR by page.

With all three paths supplied, the pinned Docling 2.159.1 RapidOcrModel
adapter gives RapidOCR 3.10.1 the CPU ONNX Runtime settings in build_engine.
Explicit files leave language, version and size unset for Det, Cls and Rec.
Global.use_cls defaults to true. The measured direct arm runs no orientation step.
"""

import math
import os
import time
from collections import Counter
from contextlib import closing
from dataclasses import replace
from itertools import repeat
from numbers import Real
from pathlib import Path
from typing import Any, Final

from . import ocrlines, pageclass, pagewire, pdf, settings
from .limits import (
    OCR_SECONDS,
    OCR_THREADS,
    PDF_OUTPUT_BYTES,
    LimitExceeded,
    Limits,
    ReaderRefusal,
)

# E99 starting value: 216 dpi, Docling's OCR scale and the one the engine was measured at.
OCR_SCALE: Final = 3
# E99 starting value: bound the area of the raster passed to the engine.
OCR_PIXELS: Final = 20_000_000
# exempt: the render passes this view folder to the isolated child.
ENGINE_FOLDER: Final = "RapidAI--RapidOCR"
# exempt: the render passes the detector, recogniser and classifier files in this order.
ENGINE_FILES: Final = (
    "PP-OCRv6_det_small.onnx",
    "PP-OCRv6_rec_small.onnx",
    "ch_ppocr_mobile_v2.0_cls_mobile.onnx",
)


def _paths() -> tuple[Path, ...]:
    if os.environ.get(settings.HUB_OFFLINE_ENV) != settings.HUB_OFFLINE_VALUE:
        raise ReaderRefusal("models")
    try:
        snapshots = settings.read_model_snapshots(os.environ[settings.MODEL_SNAPSHOTS_ENV])
        entry = next(snapshot for snapshot in snapshots if snapshot.folder == ENGINE_FOLDER)
        paths = tuple(Path(entry.path) / name for name in ENGINE_FILES)
        if all(path.is_file() and os.access(path, os.R_OK) for path in paths):
            return paths
    except (KeyError, StopIteration, OSError, settings.ParseSettingsError):
        pass
    raise ReaderRefusal("models")


def build_engine(paths: tuple[Path, ...]) -> Any:
    """Construct and load the offline engine for the reader or the parity check."""
    try:
        from rapidocr import EngineType, RapidOCR  # type: ignore[import-not-found]

        detector, recogniser, classifier = paths
        engine = RapidOCR(params={
            "Global.text_score": 0.5,
            "Global.font_path": None,
            "Global.log_level": "warning",
            "EngineConfig.onnxruntime.intra_op_num_threads": OCR_THREADS,
            "EngineConfig.onnxruntime.use_cuda": False,
            "Det.model_path": str(detector),
            "Cls.model_path": str(classifier),
            "Rec.model_path": str(recogniser),
            "Rec.rec_keys_path": None,
            "Det.engine_type": EngineType.ONNXRUNTIME,
            "Cls.engine_type": EngineType.ONNXRUNTIME,
            "Rec.engine_type": EngineType.ONNXRUNTIME,
        })
        # RapidOCR loads lazily. Force all three as in the measured arm so a
        # broken model refuses the file before recognition can fail one page.
        engine._load_det_model()
        engine._load_rec_model()
        engine._load_cls_model()
    except Exception:  # noqa: BLE001 - imports, construction and model loads share one refusal.
        pass
    else:
        return engine
    raise ReaderRefusal("models")


def read_image(engine: Any, image: Any) -> list[ocrlines.Item]:
    """Recognise one RGB array and bound each quadrilateral in image pixels."""
    result = engine(image)
    if result is None or result.boxes is None or len(result.boxes) == 0:
        return []
    items = []
    scores = result.scores if result.scores is not None else repeat(None, len(result.boxes))
    for points, text, score in zip(result.boxes, result.txts, scores, strict=True):
        xs, ys = zip(*points, strict=True)
        box = float(min(xs)), float(min(ys)), float(max(xs)), float(max(ys))
        # Some backends return numpy scalars. Keep a missing or malformed
        # score unscored so the page can count it among the omissions.
        value = float(score) if isinstance(score, Real) and not isinstance(score, bool) else None
        items.append(ocrlines.Item(text, box, value))
    return items


def _scale(width: float, height: float) -> float:
    """Fit PDFium's two independently rounded-up pixel dimensions."""
    scale = min(OCR_SCALE, math.sqrt(OCR_PIXELS / (width * height)))
    across, down = math.ceil(width * scale), math.ceil(height * scale)
    if across * down <= OCR_PIXELS:
        return scale
    # At least one dimension must lose a pixel. Try each edge as the fixed one.
    return max(
        min(across / width, (OCR_PIXELS // across) / height),
        min(down / height, (OCR_PIXELS // down) / width),
        min((across - 1) / width, (down - 1) / height),
    )


def _draw(document: Any, number: int) -> tuple[Any, float, float]:
    import numpy  # type: ignore[import-not-found]

    with closing(document.get_page(number - 1)) as page:
        width, height = page.get_size()
        with closing(page.render(scale=_scale(width, height))) as bitmap:
            image = numpy.asarray(bitmap.to_pil().convert("RGB"))
    return image, width, height


def _line(box: tuple[int, int, int, int], score: float | None) -> pagewire.OCRLine:
    # A very small native line can round to a single edge in thousandths.
    left, top, right, bottom = box
    if left == right:
        left = min(left, 1000 - 1)
        right = left + 1
    if top == bottom:
        top = min(top, 1000 - 1)
        bottom = top + 1
    return pagewire.OCRLine((left, top, right, bottom), None if score is None else round(1000 * score))


def _native(
    record: pagewire.Page, boxes: list[pageclass.Rectangle], document: Any,
    cause: str | None, omitted: int = 0,
) -> pagewire.Page:
    lines: tuple[pagewire.OCRLine, ...] = ()
    if boxes:
        # The native page stays loaded even when PDFium cannot draw it.
        size = document.get_page(record.number).dimension
        lines = tuple(_line(ocrlines.pdf_box(box, size.width, size.height), None) for box in boxes)
    state = "unread" if cause else "no-text"
    return replace(record, ocr=pagewire.OCR(state, cause, None, omitted, lines))


def _recognise(
    engine: Any, probe: Any, document: Any, record: pagewire.Page,
    lines: list[str], boxes: list[pageclass.Rectangle],
) -> pagewire.Page:
    try:
        image, width, height = _draw(probe, record.number)
    except ImportError:
        raise ReaderRefusal("models") from None
    except Exception:  # noqa: BLE001 - PDFium and bitmap conversion can fail independently.
        return _native(record, boxes, document, "render")
    try:
        items = read_image(engine, image)
    except Exception:  # noqa: BLE001 - only recognition after the checked build failed.
        return _native(record, boxes, document, "engine")

    rows, columns = image.shape[:2]
    # Use the actual raster dimensions: PDFium rounds each edge to a pixel.
    own = [
        (left * columns / width, (height - top) * rows / height,
         right * columns / width, (height - bottom) * rows / height)
        for left, bottom, right, top in boxes
    ]
    kept = ocrlines.keep_recognised((item for item in items if pagewire.page_text((item.text,))), own)
    weighted, _, omitted = ocrlines.confidence(kept)
    if omitted:
        kept = [item for item in kept if item.score is not None and 0 <= item.score <= 1]
    if weighted is None:
        return _native(record, boxes, document, None, omitted)

    native = [ocrlines.Item(text, box) for text, box in zip(lines, own, strict=True)]
    assembled = ocrlines.assemble([*native, *kept])
    text = pagewire.page_text(line.text for line in assembled)
    scored = tuple(_line(ocrlines.pixel_box(line.box, columns, rows), line.score) for line in assembled)
    return replace(record, text=text, ocr=pagewire.OCR("read", None, round(1000 * weighted), omitted, scored))


def _write_pages(
    output_path: Path, probe: Any, document: Any, editor: Any, header: pagewire.Header,
    log: int, paths: tuple[Path, ...], started: float,
) -> None:
    engine = None
    characters = unread = 0
    counts: Counter[str] = Counter()
    with output_path.open("wb") as output:
        writer = pagewire.PageWriter(output, PDF_OUTPUT_BYTES)
        writer.write(replace(header, version=pagewire.OCR_WIRE_VERSION))
        for number in range(1, header.pages + 1):
            try:
                record, lines, boxes = pdf.decode_page(number, probe, document, editor, header.repaired, log)
                span = pagewire.PageSpan(
                    number, characters, characters + len(record.text or "") + 1,
                    record.signals, record.warned, record.cause,
                )
                if pageclass.classify(span) in pageclass.OCR_CLASSES and record.cause != "load":
                    if time.monotonic() - started >= OCR_SECONDS:
                        record = _native(record, boxes, document, "budget")
                    else:
                        if engine is None:
                            engine = build_engine(paths)
                        record = _recognise(engine, probe, document, record, lines, boxes)
                writer.write(record)
                characters += len(record.text or "") + 1
                unread += int(record.cause is not None)
                if record.ocr is not None:
                    counts[record.ocr.state] += 1
            finally:
                document.unload_pages((number, number + 1))
        writer.write(pagewire.Closing(
            header.pages, unread, characters, counts["read"], counts["no-text"], counts["unread"],
        ))


def read_path(input_path: Path, output_path: Path, limits: Limits) -> None:
    """Read candidate PDF pages under the child thread, time and output bounds."""
    started = time.monotonic()
    for variable in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS"):
        os.environ[variable] = str(OCR_THREADS)
    try:
        with pdf._native_log() as log, pdf.open_pdf(input_path, limits, log) as opened:
            probe, document, editor, header = opened
            paths = _paths()
            _write_pages(output_path, probe, document, editor, header, log, paths, started)
    except ReaderRefusal as exc:
        failure: Exception = ReaderRefusal(exc.reason)
    except LimitExceeded:
        raise
    except Exception:  # noqa: BLE001 - discard path, document content and library context.
        failure = RuntimeError()
    else:
        return
    raise failure
