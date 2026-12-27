"""Build upload sections and file-order PDF anchors over the final page text."""

from __future__ import annotations

import collections
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, BinaryIO

from gideon.parse import layoutwire, limits, pageclass, pagewire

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


def anchor(page: pagewire.PageSpan, repaired: bool, state: str = "file") -> PageAnchor:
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
    return PageAnchor("pdf_page", str(page.number), page.char_start, page.char_end, attrs)


def build(
    source: BinaryIO, pipeline: Pipeline, count: Counter, layout_source: BinaryIO | None = None,
    *, layout_refused: bool = False,
) -> tuple[str, tuple[Section, ...], tuple[PageAnchor, ...], tuple[tuple[str, int], ...]]:
    """Tile the document by page, including the line feed of every textless page."""

    del pipeline, count
    assembled = pagewire.assemble(source, limits.PDF_OUTPUT_BYTES)
    layout = layoutwire.assemble(layout_source, limits.PDF_OUTPUT_BYTES) if layout_source is not None else None
    text, pages, sections, layout_counts = pdflayout.build(assembled, layout, layout_refused=layout_refused)
    header = assembled.header
    anchors = tuple(anchor(page.span, header.repaired, page.state) for page in pages)
    # Prefix the class fields because "unread" is also a wire count.
    class_counts = collections.Counter(item.attrs["class"] for item in anchors)
    counts = (
        ("pages", assembled.counts.pages),
        ("unread", assembled.counts.unread),
        *((f"class_{name}", class_counts[name]) for name in pageclass.PAGE_CLASSES),
        ("encrypted", int(header.encrypted)),
        ("repaired", int(header.repaired)),
        *layout_counts,
    )
    return text, sections, anchors, counts
