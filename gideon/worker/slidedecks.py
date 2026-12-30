"""Compose presentation stories into canonical text, sections and file-numbered slide anchors."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from itertools import groupby
from typing import Final

from gideon.parse import docwire

from . import pdflayout, worddocs
from .documents import JSONValue
from .pipeline import Pipeline
from .sections import Section
from .tokens import Counter

# exempt: identity of the file numbering rule and the deck's ready counts in log order.
SLIDE_RULE: Final = 1
_SKIPPED: Final = ("pictures", "media", "objects", "charts", "diagrams")
COUNT_NAMES: Final = (
    "slides", "hidden_slides", "slides_without_anchor", "notes_pages", "headings", "paragraphs",
    "tables", "rows", "comments", "hidden", *_SKIPPED, "placeholders",
)


@dataclass(frozen=True, slots=True)
class SlideAnchor:
    kind: str
    label: str
    char_start: int
    char_end: int
    attrs: Mapping[str, JSONValue]


def _compose_stories(
    stories: tuple[docwire.StoryBlocks, ...], text: worddocs.Text, protected: list[tuple[int, int]],
    maximum: int, count: Counter,
) -> tuple[list[tuple[int, str, str]], dict[str, JSONValue]]:
    """Write one position with local section openings and absolute anchor ranges."""
    start = text.length
    openings: list[tuple[int, str, str]] = []
    attrs: dict[str, JSONValue] = {}
    titles: list[JSONValue] = []
    rows: list[JSONValue] = []
    hidden: list[JSONValue] = []
    marks: list[JSONValue] = []
    for story in stories:
        if not story.blocks:
            continue
        if text.length > start:
            text.append("\n\n")
        story_start = text.length
        for index, block in enumerate(story.blocks):
            if index:
                text.append("\n\n")
            opening = text.length
            kind = {"heading": "heading", "row": "table", "paragraph": "body"}[block.type]
            openings.append((opening - start, kind, "element"))
            block_attrs = worddocs.compose(text, block, protected, maximum, count)
            if block.type == "heading":
                titles.append(block_attrs["text"])
            elif block.type == "row":
                rows.append({name: block_attrs[name] for name in ("table", "row", "cells")})
            ranges = block_attrs.get("hidden")
            if isinstance(ranges, list):
                hidden.extend(ranges)
            lines = block_attrs["marks"]
            if isinstance(lines, list):
                for line in lines:
                    if isinstance(line, Mapping):
                        marks.append({key: line[key] for key in ("kind", "range", "continued") if key in line})
        if story.name in ("slide", "notes"):
            attrs["text" if story.name == "slide" else "notes"] = [story_start, text.length]
    for key, values in (("titles", titles), ("rows", rows), ("hidden_text", hidden), ("marks", marks)):
        if values:
            attrs[key] = values
    return openings, attrs


def build(
    document: docwire.Document, pipeline: Pipeline, count: Counter, *, ceiling_bytes: int,
) -> tuple[
    str, tuple[Section, ...], tuple[SlideAnchor, ...], tuple[tuple[str, int], ...], tuple[tuple[int, int], ...],
]:
    """Compose each slide with its notes and comments, keeping sections within slide boundaries."""
    first = document.first_slide_number
    if document.form != "presentation" or first is None:
        raise docwire.DocumentWireError
    text = worddocs.Text(ceiling_bytes)
    sections: list[Section] = []
    anchors: list[SlideAnchor] = []
    protected: list[tuple[int, int]] = []
    # The wire keeps notes and comments next to their slide. Furniture alone has no position.
    groups = (tuple(group) for _, group in groupby(document.stories, key=lambda story: story.position))
    nonempty = [group for group in groups if any(story.blocks for story in group)]
    for index, stories in enumerate(nonempty):
        slide = stories[0]
        start = text.length
        openings, attrs = _compose_stories(stories, text, protected, pipeline.chunk_maximum, count)
        if slide.name == "furniture":
            sections.append(Section("unknown", "element", start, text.length, None, None, None))
            continue
        position = slide.position
        if position is None:
            raise docwire.DocumentWireError
        attrs.update(scheme="file", rule=SLIDE_RULE, position=position)
        if slide.hidden:
            attrs["hidden"] = True
        for name in _SKIPPED:
            skipped = sum(getattr(story.end, name) for story in stories)
            if name == "pictures":
                skipped += sum(block.pictures for story in stories for block in story.blocks)
            if skipped:
                attrs[name] = skipped
        anchors.append(SlideAnchor("slide", str(first + position - 1), start, text.length, attrs))
        if index + 1 < len(nonempty):
            text.append("\n\n")
        for section in pdflayout.heading_sections(openings, text.length - start):
            sections.append(replace(section, char_start=start + section.char_start, char_end=start + section.char_end))

    without_anchor = document.counts.slides - len(anchors)
    counts = tuple(
        (name, without_anchor if name == "slides_without_anchor" else getattr(document.counts, name))
        for name in COUNT_NAMES
    )
    return "".join(text.pieces), tuple(sections), tuple(anchors), counts, tuple(protected)
