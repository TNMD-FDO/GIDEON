"""Check PDF layout against the page text and tile the result by page and section."""

from collections import Counter
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Final

from gideon.parse import layoutwire, pagewire

from .sections import Section

# exempt: the upload layout vocabulary is separate from opinion section types.
PDF_SECTION_TYPES: Final = ("heading", "body", "table", "caption", "footnote", "unknown")
# exempt: closed anchor states in the order used for upload counts.
LAYOUT_STATES: Final = ("read", "empty", "model", "timeout", "mismatch", "file")
# exempt: closed table outcomes in upload count order, with the worker's check last.
KEEP_CAUSES: Final = ("empty", "unplaced", "unsplit", "mismatch")


@dataclass(frozen=True, slots=True)
class LaidPage:
    span: pagewire.PageSpan
    state: str


def _parts_fit(lines: list[str], regions: tuple[layoutwire.Region, ...]) -> bool:
    """The wire proves consecutive ranges. Only the worker can check the skipped spaces and ends."""

    for region in regions:
        for row in region.rows:
            for index, cell in enumerate(row):
                if not isinstance(cell, layoutwire.Part):
                    continue
                line = lines[cell.line]
                following = row[index + 1] if index + 1 < len(row) else None
                if isinstance(following, layoutwire.Part) and following.line == cell.line:
                    if line[cell.end:following.start] != " ":
                        return False
                elif cell.end != len(line):
                    return False
    return True


def _grid_fits(region: layoutwire.Region, grid: layoutwire.Grid, lines: list[str]) -> bool:
    """Check coverage in source order, independent of the grid's reading order."""

    expected = {
        cell if isinstance(cell, int) else cell.line for row in region.rows for cell in row
    }
    ranges: dict[int, list[tuple[int, int]]] = {}
    for row in grid:
        for cell in row:
            for part in cell:
                ranges.setdefault(part.line, []).append((part.start, part.end))
    if ranges.keys() != expected:
        return False
    for number, spans in ranges.items():
        line = lines[number]
        previous = None
        for start, end in sorted(spans):
            if previous is None:
                if start != 0:
                    return False
            elif start != previous + 1 or line[previous:start] != " ":
                return False
            previous = end
        if previous != len(line):
            return False
    return True


def _check(
    text: str, layout: layoutwire.Layout | None, header: pagewire.Header, number: int,
    plain_state: str,
) -> tuple[str, tuple[layoutwire.Region, ...], list[str]]:
    if layout is None:
        return plain_state, (), []
    if layout.header.pages != header.pages:
        return "mismatch", (), []
    record = layout.pages[number - 1]
    lines = text.split("\n") if text else []
    if (
        record.lines != len(lines) or record.digest != sha256(text.encode()).hexdigest()
        or not _parts_fit(lines, record.regions)
    ):
        return "mismatch", (), []
    return record.state, record.regions, lines


def _render(region: layoutwire.Region, lines: list[str], grid: layoutwire.Grid | None) -> str:
    if region.type != "table":
        return "\n".join(lines[number] for number in region.lines)
    if grid is not None:
        return "\n\n".join(
            "\t".join(
                " ".join(lines[part.line][part.start:part.end] for part in cell)
                for cell in row
            )
            for row in grid
        )
    return "\n\n".join(
        "\t".join(
            lines[cell] if isinstance(cell, int) else lines[cell.line][cell.start:cell.end]
            for cell in row
        )
        for row in region.rows
    )


def heading_sections(openings: list[tuple[int, str, str]], end: int) -> tuple[Section, ...]:
    """Give a heading run to the body or table it introduces, then merge like neighbours."""

    starts: list[tuple[int, str, str]] = []
    for start, kind, source in openings:
        if kind in {"body", "table"} and starts and starts[-1][1] == "heading":
            # A heading opens its section, so it never merges into the one before it.
            starts[-1] = (starts[-1][0], kind, source)
        elif not starts or starts[-1][1:] != (kind, source):
            starts.append((start, kind, source))
    if not starts:
        return (Section("unknown", "none", 0, end, None, None, None),)
    sections = []
    for index, (start, kind, source) in enumerate(starts):
        stop = starts[index + 1][0] if index + 1 < len(starts) else end
        sections.append(Section(kind, source, start if index else 0, stop, None, None, None))
    return tuple(sections)


def build(
    pages: pagewire.Pages, layout: layoutwire.Layout | None, *, layout_refused: bool = False,
) -> tuple[str, tuple[LaidPage, ...], tuple[Section, ...], tuple[tuple[str, int], ...]]:
    """Use only verified page lines, retaining the original bytes on a plain page."""

    parts: list[str] = []
    spans: list[LaidPage] = []
    openings: list[tuple[int, str, str]] = []
    plain_state = "mismatch" if layout_refused else "file"
    offset = tables = rows = 0
    outcomes: Counter[str] = Counter()
    for page in pages.pages:
        start = offset
        plain = pages.text[page.char_start:page.char_end]
        if page.ocr is None or page.ocr.state != "read":
            state, verified, lines = _check(plain[:-1], layout, pages.header, page.number, plain_state)
        else:
            # The layout reader saw only the file's own lines.
            state, verified, lines = "empty", (), []
        if verified:
            for region in verified:
                openings.append((offset, region.type, "layout"))
                grid = region.grid
                if grid is not None:
                    if _grid_fits(region, grid, lines):
                        outcomes["cells"] += 1
                    else:
                        outcomes["mismatch"] += 1
                        grid = None
                elif region.kept is not None:
                    outcomes[region.kept] += 1
                text = _render(region, lines, grid)
                # Each region ends a paragraph, including the last one on the page.
                parts.extend((text, "\n\n"))
                offset += len(text) + 2
                if region.type == "table":
                    tables += 1
                    rows += len(grid if grid is not None else region.rows)
        else:
            if plain != "\n":
                openings.append((offset, "unknown", "none"))
            parts.append(plain)
            offset += len(plain)
        spans.append(LaidPage(replace(page, char_start=start, char_end=offset), state))

    counts = tuple((f"layout_{state}", sum(item.state == state for item in spans)) for state in LAYOUT_STATES)
    table_counts = (
        ("tables", tables), ("rows", rows), ("tables_cells", outcomes["cells"]),
        *((f"tables_kept_{cause}", outcomes[cause]) for cause in KEEP_CAUSES),
    )
    return "".join(parts), tuple(spans), heading_sections(openings, offset), counts + table_counts
