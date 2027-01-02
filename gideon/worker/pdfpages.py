"""Build upload sections and file-order PDF anchors over the final page text."""

from __future__ import annotations

import collections
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, BinaryIO

from gideon.parse import layoutwire, limits, ocrlines, pageclass, pagewire
from gideon.parse.client import ParseFailure

from . import pdflayout
from .sections import Section

if TYPE_CHECKING:
    from .documents import JSONValue
    from .pipeline import Pipeline
    from .tokens import Counter


@dataclass(frozen=True, slots=True)
class PageAnchor:
    kind: str
    label: str
    char_start: int
    char_end: int
    attrs: Mapping[str, JSONValue]


def ocr_owed(source: BinaryIO) -> bool:
    """Check the complete page wire before routing a file to OCR."""

    assembled = pagewire.assemble(source, limits.PDF_OUTPUT_BYTES)
    return any(pageclass.classify(page) in pageclass.OCR_CLASSES for page in assembled.pages)


def anchor(
    page: pagewire.PageSpan, repaired: bool, state: str = "file", ocr: pagewire.OCR | None = None,
) -> PageAnchor:
    """Build the file-order anchor shared by the worker and the parse-image check."""

    signals = page.signals
    attrs: dict[str, JSONValue] = {
        "scheme": "file",
        "class": pageclass.classify(page),
        "rule": pageclass.PAGE_CLASS_RULE,
        "layout": state,
        "layout_rule": layoutwire.LAYOUT_RULE,
        "painted": signals.painted,
        "hidden": signals.hidden,
        "text_share": signals.text_share,
        "hidden_share": signals.hidden_share,
        "image_share": signals.image_share,
        "images": signals.images,
        "shapes": signals.shapes,
    }
    if page.warned:
        attrs["warned"] = True
    if repaired:
        attrs["repaired"] = True
    if page.cause is not None:
        attrs["cause"] = page.cause
    if ocr is not None:
        attrs["ocr"] = ocr.state
        attrs["ocr_rule"] = ocrlines.OCR_RULE
        if ocr.confidence is not None:
            attrs["ocr_confidence"] = ocr.confidence
        if ocr.state == "read":
            reduction = ocrlines.reduce_scores(line.score for line in ocr.lines)
            scored, low = reduction
            attrs["ocr_mark_rule"] = ocrlines.OCR_MARK_RULE
            attrs["ocr_lines"] = scored
            attrs["ocr_low"] = [*low]
            if ocrlines.mark(ocr.confidence, reduction):
                attrs["ocr_mark"] = True
        if ocr.state == "unread":
            attrs["ocr_cause"] = ocr.cause
    return PageAnchor("pdf_page", str(page.number), page.char_start, page.char_end, attrs)


def build(
    source: BinaryIO, pipeline: Pipeline, count: Counter, layout_source: BinaryIO | None = None,
    *, layout_refused: bool = False, ocr_fallback: str | None = None,
) -> tuple[str, tuple[Section, ...], tuple[PageAnchor, ...], tuple[tuple[str, int], ...]]:
    """Tile the document by page, including the line feed of every textless page."""

    del pipeline, count
    assembled = pagewire.assemble(source, limits.PDF_OUTPUT_BYTES)
    header = assembled.header
    fallback = (
        pagewire.OCR("unread", ocr_fallback, None, 0, ())
        if ocr_fallback is not None and header.version == pagewire.PAGE_WIRE_VERSION else None
    )
    facts = tuple(
        fallback if fallback is not None and pageclass.classify(page) in pageclass.OCR_CLASSES else page.ocr
        for page in assembled.pages
    )
    ocr_counts = collections.Counter(ocr.state for ocr in facts if ocr is not None)
    if assembled.counts.characters == header.pages:
        raise ParseFailure("damaged" if assembled.counts.unread or ocr_counts["unread"] else "empty")

    layout = layoutwire.assemble(layout_source, limits.PDF_OUTPUT_BYTES) if layout_source is not None else None
    text, pages, sections, layout_counts = pdflayout.build(assembled, layout, layout_refused=layout_refused)
    anchors = tuple(
        anchor(page.span, header.repaired, page.state, ocr) for page, ocr in zip(pages, facts, strict=True)
    )
    # Prefix the class fields because "unread" is also a wire count.
    class_counts = collections.Counter(item.attrs["class"] for item in anchors)
    counts = (
        ("pages", assembled.counts.pages),
        ("unread", assembled.counts.unread),
        *((f"class_{name}", class_counts[name]) for name in pageclass.PAGE_CLASSES),
        ("ocr_read", ocr_counts["read"]),
        ("ocr_no_text", ocr_counts["no-text"]),
        ("ocr_unread", ocr_counts["unread"]),
        ("ocr_marked", sum("ocr_mark" in item.attrs for item in anchors)),
        ("encrypted", int(header.encrypted)),
        ("repaired", int(header.repaired)),
        *layout_counts,
    )
    return text, sections, anchors, counts
