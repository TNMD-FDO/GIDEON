"""Inside the parse image, check page ranges against independently numbered renders."""

import json
import tempfile
from collections import Counter
from contextlib import chdir, closing
from pathlib import Path
from typing import Any

import pypdfium2  # type: ignore[import-not-found]

from gideon.parse import limits, pagewire, pdf
from gideon.worker import pdfpages


def _has_ink(page: Any, *, annotations: bool, crop: tuple[int, ...] = (0, 0, 0, 0)) -> bool:
    with closing(page.render(scale=1, grayscale=True, draw_annots=annotations, crop=crop)) as bitmap:
        # Ignore padding after the last grayscale pixel of each scan line.
        pixels = memoryview(bitmap.buffer).cast("B")
        return any(
            min(pixels[start:start + bitmap.width]) < 255
            for start in range(0, bitmap.height * bitmap.stride, bitmap.stride)
        )


def _check_page(
    page: Any, anchor: pdfpages.PageAnchor, text: str, expected: dict[str, Any],
) -> list[str]:
    failures = []
    content = expected["content"]
    annotation = expected["annotation"]
    if Counter(text.split()) != Counter(content + annotation):
        failures.append("anchor words")
    if anchor.attrs.get("warned", False) != expected["warned"] or anchor.attrs.get("cause") != expected["cause"]:
        failures.append("page flags")
    if anchor.attrs["class"] != expected["class"]:
        failures.append("anchor class")
    with closing(page.get_textpage()) as layer:
        if layer.get_text_bounded().split() != content:
            failures.append("PDFium words")
    if _has_ink(page, annotations=True) != expected["ink"]:
        failures.append("rendered ink")
    if annotation:
        # PDF Rect gives corners. PDFium takes margins from each edge.
        left, bottom, right, top = expected["annotation_rect"]
        crop = (left, bottom, int(page.get_width()) - right, int(page.get_height()) - top)
        if not _has_ink(page, annotations=True, crop=crop):
            failures.append("missing annotation ink")
        if _has_ink(page, annotations=False, crop=crop):
            failures.append("ink beneath annotation")
    return failures


def _log_signal(source: Path) -> dict[str, Any]:
    """Measure the native decoder directly, independently of the anchor flags."""

    logged_pages = []
    with pdf._native_log() as log:
        document = pdf._load(source, log)
        try:
            load = pdf._logged(log)
            for number in range(1, document.number_of_pages() + 1):
                try:
                    document.get_page(number)
                    if pdf._logged(log):
                        logged_pages.append(number)
                finally:
                    document.unload_pages((number, number + 1))
        finally:
            document.unload()
    return {"load": load, "pages": logged_pages}


def _check(
    source: Path, wire: Path, expected: dict[str, Any], bounds: limits.Limits,
) -> dict[str, Any]:
    failures: list[str] = []
    ranges: list[tuple[int, int]] = []
    row: dict[str, Any] = {"file": source.name, "end": "success", "ranges": ranges, "failures": failures}
    try:
        pdf.read_path(source, wire, bounds)
    except (limits.ReaderRefusal, limits.LimitExceeded) as exc:
        row["end"] = exc.reason
    if row["end"] != expected["end"]:
        failures.append("end")
        return row
    if row["end"] != "success":
        return row
    if "log_pages" in expected:
        row["log"] = _log_signal(source)
        if row["log"] != {"load": False, "pages": expected["log_pages"]}:
            failures.append("native log signal")

    with wire.open("rb") as stream:
        result = pagewire.assemble(stream, limits.PDF_OUTPUT_BYTES)
    if result.header.encrypted != expected["encrypted"] or result.header.repaired != expected["repaired"]:
        failures.append("document flags")
    if expected["repaired"]:
        row["repaired"] = result.header.repaired
    pages = expected["pages"]
    if result.counts.unread != sum(page["cause"] is not None for page in pages):
        failures.append("unread count")
    with closing(pypdfium2.PdfDocument(source)) as document:
        if len(document) != len(pages) or len(result.pages) != len(pages):
            failures.append("page count")
            return row
        start = 0
        for index, wanted in enumerate(pages):
            anchor = pdfpages.anchor(result.pages[index], result.header.repaired)
            if anchor.attrs.get("repaired", False) != expected["repaired"]:
                failures.append(f"page {index + 1}: repair flag")
            text = result.text[anchor.char_start:anchor.char_end]
            ranges.append((anchor.char_start, anchor.char_end))
            # Each invented line has single spaces. A blank page still owns its LF.
            end = start + len(" ".join(wanted["content"] + wanted["annotation"])) + 1
            if (
                anchor.label != str(index + 1) or (anchor.char_start, anchor.char_end) != (start, end)
                or not text.endswith("\n")
            ):
                failures.append(f"page {index + 1}: range")
            start = end
            # Index by manifest position, independently of the parser's page numbers.
            with closing(document.get_page(index)) as page:
                for problem in _check_page(page, anchor, text, wanted):
                    failures.append(f"page {index + 1}: {problem}")
        if start != len(result.text):
            failures.append("final offset")
    return row


def main(files: dict[str, bytes]) -> None:
    """Emit one result per file and one for the page bound at run time."""

    manifest = json.loads(files["manifest.json"])
    with tempfile.TemporaryDirectory() as directory, chdir(directory):
        root = Path(directory)
        wire = root / "pages.wire"
        for name, expected in manifest.items():
            source = root / name
            source.write_bytes(files[name])
            print(json.dumps(_check(source, wire, expected, limits.Limits())))

        # Exercise the actual pre-decode comparison one page past a small bound.
        ceiling = limits.Limits(pages=1)
        source = root / "past-ceiling.pdf"
        with closing(pypdfium2.PdfDocument.new()) as document:
            for _ in range(ceiling.pages + 1):
                document.new_page(360, 480).close()
            document.save(source)
        print(json.dumps(_check(source, wire, {"end": "pages"}, ceiling)))
