"""Compose a web page's ordered blocks into canonical text and typed sections."""

from dataclasses import fields

from gideon.parse import blockwire
from gideon.parse.encoding import EncodingFacts

from . import pdflayout
from .pipeline import Pipeline
from .sections import Section
from .tokens import Counter


class WebPageOutputError(ValueError):
    """The composed page would exceed its byte allowance."""


def build(
    page: blockwire.Page, pipeline: Pipeline, count: Counter, *, ceiling_bytes: int,
) -> tuple[str, tuple[Section, ...], tuple[()], tuple[tuple[str, int], ...], tuple[()], EncodingFacts]:
    """Tile the text by element, counting separators toward the byte ceiling."""

    del pipeline, count
    pieces: list[str] = []
    openings: list[tuple[int, str, str]] = []
    length = written = 0

    def append(piece: str) -> None:
        nonlocal length, written
        written += len(piece.encode("utf-8"))
        if written > ceiling_bytes:
            raise WebPageOutputError
        pieces.append(piece)
        length += len(piece)

    for index, block in enumerate(page.blocks):
        if index:
            append("\n\n")
        if isinstance(block, blockwire.Row):
            openings.append((length, "table", "element"))
            for column, cell in enumerate(block.cells):
                if column:
                    append("\t")
                append(cell)
        else:
            kind = "heading" if isinstance(block, blockwire.Heading) else "body"
            openings.append((length, kind, "element"))
            append(block.text)

    sections = pdflayout.heading_sections(openings, length)
    counts = tuple((item.name, getattr(page.counts, item.name)) for item in fields(page.counts))
    return "".join(pieces), sections, (), counts, (), page.facts
