"""Assign the PDF reader's lines to offline layout regions in document reading order."""

import os
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from hashlib import sha256
from itertools import pairwise
from pathlib import Path
from typing import Any, Final

from . import pdf
from .converter import ConverterError, load_converter, make_view
from .layoutwire import (
    CELL_RULE,
    Cell,
    Closing,
    Grid,
    Header,
    LayoutWriter,
    Page,
    Part,
    Region,
)
from .limits import LAYOUT_SECONDS, LAYOUT_THREADS, LimitExceeded, Limits, ReaderRefusal
from .pageclass import Rectangle
from .pagewire import page_text
from .settings import (
    HUB_OFFLINE_ENV,
    HUB_OFFLINE_VALUE,
    MODEL_SNAPSHOTS_ENV,
    read_model_snapshots,
)

# E90 starting value: Docling's cell assignment floor in thousandths of the line's area.
LINE_SHARE_FLOOR: Final = 200
# E90 starting value: Docling's nesting threshold in thousandths of the inner box.
NESTED_SHARE: Final = 800
# E90 starting value: about three ordinary spaces, in thousandths of the line's height.
CELL_GAP: Final = 1_000
# E90 starting value: minimum run of punctuation that marks a leader.
LEADER_MIN: Final = 3
# exempt: the punctuation admitted in a printed leader.
_LEADER_CHARS: Final = frozenset(".…_-·")
# exempt: a word belongs to a line the line covers the greater part of, in thousandths.
_WORD_SHARE: Final = 500

# exempt: the closed translation from Docling labels to upload section types.
_TYPES: Final = {
    "section_header": "heading", "title": "heading",
    "text": "body", "list_item": "body", "code": "body", "formula": "body",
    "checkbox_selected": "body", "checkbox_unselected": "body", "paragraph": "body",
    "reference": "body", "table": "table", "document_index": "table",
    "caption": "caption", "footnote": "footnote",
    "page_header": "unknown", "page_footer": "unknown", "picture": "unknown", "chart": "unknown",
}


@dataclass(frozen=True, slots=True)
class _Word:
    box: Rectangle
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class _Lines:
    digest: str
    boxes: list[Rectangle]
    lengths: list[int]
    cuts: list[tuple[int, ...]]
    words: list[tuple[_Word, ...]] | None


@dataclass(frozen=True, slots=True)
class _Structure:
    rows: int
    columns: int
    boxes: dict[tuple[int, int], Rectangle]

    def locate(self, word: Rectangle) -> tuple[int, int] | None:
        """Boxes are in row order. Only a greater overlap displaces the first."""

        best = 0.0
        target = None
        for position, box in self.boxes.items():
            share = _share(word, box)
            if share > best:
                best = share
                target = position
        return target


@dataclass(frozen=True, slots=True)
class _Place:
    label: str
    box: Rectangle
    structure: _Structure | None = None

    @property
    def picture(self) -> bool:
        return self.label in {"picture", "chart"}

    @property
    def graphic(self) -> bool:
        return self.picture or _TYPES.get(self.label) == "table"


def _decode(document: Any, number: int, cells: bool) -> _Lines:
    try:
        page = document.get_page(number)
        lines, boxes = pdf.kept_lines(page)
        words = [(pdf._bounds(word), page_text((word.text,))) for word in page.word_cells]
    except MemoryError:
        raise
    except Exception:  # noqa: BLE001 - a failed decode of the page or its cells leaves this page empty.
        return _Lines(sha256(b"").hexdigest(), [], [], [], [] if cells else None)
    # A word more than half inside a line must have its vertical centre inside it.
    words.sort(key=_word_middle)
    cuts = []
    kept: list[tuple[_Word, ...]] | None = [] if cells else None
    for line, box in zip(lines, boxes, strict=True):
        ranges: Iterable[_Word] = _line_words(line, box, words)
        if kept is not None:
            ranges = tuple(ranges)
            kept.append(ranges)
        cuts.append(_cuts(line, box, ranges))
    return _Lines(sha256(page_text(lines).encode()).hexdigest(), boxes, [len(line) for line in lines], cuts, kept)


def _lines(input_path: Path, limits: Limits, log: int, cells: bool) -> list[_Lines]:
    document = pdf._load(input_path, log, word_cells=True)
    try:
        count = document.number_of_pages()
        if count > limits.pages:
            raise LimitExceeded("pages")
        pages = []
        for number in range(1, count + 1):
            try:
                pages.append(_decode(document, number, cells))
            finally:
                document.unload_pages((number, number + 1))
        return pages
    finally:
        document.unload()


def _share(inner: Rectangle, outer: Rectangle) -> float:
    """Thousandths of the inner box covered, without rounding away a tie-break."""

    left, bottom, right, top = inner
    if right <= left or top <= bottom:
        return 0.0
    width = max(0.0, min(right, outer[2]) - max(left, outer[0]))
    height = max(0.0, min(top, outer[3]) - max(bottom, outer[1]))
    return 1000 * width * height / ((right - left) * (top - bottom))


def _word_middle(word: tuple[Rectangle, str]) -> float:
    box, _ = word
    return (box[1] + box[3]) / 2


def _line_words(line: str, box: Rectangle, words: list[tuple[Rectangle, str]]) -> Iterator[_Word]:
    """Yield ranges only when the words reconstruct the entire line.

    A word belongs only when the line covers strictly more than half its area.
    The offsets count characters in the normalized line, not bytes or glyphs.
    """

    bottom, top = box[1], box[3]
    first = bisect_right(words, bottom, key=_word_middle)
    stop = bisect_left(words, top, key=_word_middle)
    inside = sorted(
        ((bounds, text) for bounds, text in words[first:stop] if _share(bounds, box) > _WORD_SHARE),
        key=lambda word: word[0][0],
    )
    if not all(text for _, text in inside) or " ".join(text for _, text in inside) != line:
        return

    position = 0
    for bounds, text in inside:
        end = position + len(text)
        yield _Word(bounds, position, end)
        position = end + 1


def _cuts(line: str, box: Rectangle, words: Iterable[_Word]) -> tuple[int, ...]:
    """Find the single spaces that can become tabs in code's rows."""

    cuts = []
    for word, following in pairwise(words):
        gap = following.box[0] - word.box[2]
        text = line[word.start:word.end]
        leader = len(text) >= LEADER_MIN and _LEADER_CHARS.issuperset(text)
        if leader or 1000 * gap > CELL_GAP * (box[3] - box[1]):
            cuts.append(word.end)
    return tuple(cuts)


def _settle(places: list[_Place]) -> list[_Place]:
    """Resolve competing graphics before absorbing their interior text regions."""

    kept: dict[int, _Place] = {}
    for index, place in enumerate(places):
        if not place.graphic:
            continue
        displaced = []
        for earlier, other in kept.items():
            inside = _share(place.box, other.box) > NESTED_SHARE
            contains = _share(other.box, place.box) > NESTED_SHARE
            if inside and contains:
                # On a near-duplicate box only a picture can replace an earlier table.
                if other.picture or not place.picture:
                    break
            elif inside:
                break
            if contains:
                displaced.append(earlier)
        else:
            # Displace earlier boxes only if the candidate itself survives.
            for earlier in displaced:
                del kept[earlier]
            kept[index] = place

    visible = []
    for index, place in enumerate(places):
        if place.graphic:
            if index not in kept:
                continue
        elif any(_share(place.box, graphic.box) > NESTED_SHARE for graphic in kept.values()):
            continue
        visible.append(place)
    # Stable within each band, even for an item continued from the preceding page.
    return sorted(visible, key=lambda place: (place.label != "page_header", place.label == "page_footer"))


def _bands(lines: _Lines, numbers: list[int]) -> list[list[int]]:
    """Group by the first line's vertical band before ordering a row left to right."""

    rows: list[list[int]] = []
    # Crop-box coordinates increase upwards. A stable sort keeps parser order on a tie.
    for number in sorted(numbers, key=lambda n: lines.boxes[n][3], reverse=True):
        _, bottom, _, top = lines.boxes[number]
        if rows:
            first = lines.boxes[rows[-1][0]]
            if first[1] < (bottom + top) / 2 < first[3]:
                rows[-1].append(number)
                continue
        rows.append([number])
    return rows


def _rows(lines: _Lines, bands: list[list[int]]) -> tuple[tuple[Cell, ...], ...]:
    result = []
    for row in bands:
        cells: list[Cell] = []
        for number in sorted(row, key=lambda n: lines.boxes[n][0]):
            if not lines.cuts[number]:
                cells.append(number)
                continue
            start = 0
            for end in lines.cuts[number]:
                cells.append(Part(number, start, end))
                start = end + 1
            cells.append(Part(number, start, lines.lengths[number]))
        result.append(tuple(cells))
    return tuple(result)


def _grid(
    structure: _Structure | None, bands: list[list[int]], words: list[tuple[_Word, ...]],
) -> Grid | str:
    """Bind only PDF words, using predicted boxes in row order to break ties."""

    if structure is None:
        return "empty"
    if any(not words[number] for band in bands for number in band):
        return "unsplit"

    filled: dict[tuple[int, int], list[Part]] = {}
    for band in bands:
        # The parser can deliver the right-hand line first on a shared baseline.
        runs: list[tuple[float, tuple[int, int], Part]] = []
        for number in band:
            previous = None
            for word in words[number]:
                target = structure.locate(word.box)
                if target is None:
                    return "unplaced"
                if target == previous:
                    left, _, first = runs[-1]
                    runs[-1] = (left, target, Part(number, first.start, word.end))
                else:
                    runs.append((word.box[0], target, Part(number, word.start, word.end)))
                previous = target
        for _, position, part in sorted(runs, key=lambda run: run[0]):
            filled.setdefault(position, []).append(part)

    # A span contributes only at its start. Skip rows covered entirely by spans.
    used = sorted({row for row, _ in filled})
    if not used:
        return "empty"
    return tuple(
        tuple(tuple(filled.get((row, column), ())) for column in range(structure.columns))
        for row in used
    )


def _regions(lines: _Lines, places: list[_Place]) -> tuple[Region, ...]:
    ordered = _settle(places)
    assigned: list[list[int]] = [[] for _ in ordered]
    orphans: list[int] = []
    for number, line in enumerate(lines.boxes):
        best = float(LINE_SHARE_FLOOR)
        target = orphans
        for place, bucket in zip(ordered, assigned, strict=True):
            share = _share(line, place.box)
            if share > best:
                best = share
                target = bucket
        target.append(number)

    regions = []
    for place, numbers in zip(ordered, assigned, strict=True):
        if not numbers:
            continue
        kind = _TYPES.get(place.label, "unknown")
        if kind == "table":
            bands = _bands(lines, numbers)
            rows = _rows(lines, bands)
            if lines.words is None:
                regions.append(Region(kind, rows=rows))
            else:
                result = _grid(place.structure, bands, lines.words)
                if isinstance(result, str):
                    regions.append(Region(kind, rows=rows, kept=result))
                else:
                    regions.append(Region(kind, rows=rows, grid=result))
        else:
            regions.append(Region(kind, tuple(numbers)))
    if orphans:
        regions.append(Region("unknown", tuple(orphans)))
    return tuple(regions)


def _structure(item: Any, document: Any, number: int) -> _Structure | None:
    """Read only the start positions and crop-box geometry of predicted cells."""

    data = getattr(item, "data", None)
    if data is None or not getattr(data, "table_cells", None):
        return None
    if data.num_rows == 1 and data.num_cols == 1:
        return None
    boxes: dict[tuple[int, int], Rectangle] = {}
    for cell in data.table_cells:
        row, column = cell.start_row_offset_idx, cell.start_col_offset_idx
        box = getattr(cell, "bbox", None)
        if (
            box is None or not (0 <= row < data.num_rows and 0 <= column < data.num_cols)
            or (row, column) in boxes
        ):
            return None
        origin = getattr(box, "coord_origin", None)
        origin = getattr(origin, "value", origin)
        if origin == "TOPLEFT":
            height = document.pages[number].size.height
            bounds = (box.l, height - box.b, box.r, height - box.t)
        elif origin == "BOTTOMLEFT":
            bounds = (box.l, box.b, box.r, box.t)
        else:
            return None
        boxes[row, column] = bounds
    return _Structure(data.num_rows, data.num_cols, dict(sorted(boxes.items())))


def _places(document: Any, cells: bool) -> dict[int, list[_Place]]:
    from docling_core.types.doc import ContentLayer  # type: ignore[import-not-found]

    pages: dict[int, list[_Place]] = {}
    for item, _ in document.iterate_items(
        included_content_layers=set(ContentLayer), traverse_pictures=True,
    ):
        for location in item.prov:
            # Both provenance and pdf._bounds use bottom-left crop-box points.
            box = location.bbox
            structure = None
            if cells and _TYPES.get(item.label) == "table":
                structure = _structure(item, document, location.page_no)
            pages.setdefault(location.page_no, []).append(
                _Place(item.label, (box.l, box.b, box.r, box.t), structure),
            )
    return pages


def _write(output_path: Path, pages: list[_Lines], result: Any, cells: bool) -> None:
    available = {page.page_no for page in result.pages}
    failures = {
        error.page_no: "timeout" if error.category == "timeout" else "model"
        for error in result.errors if error.page_no is not None
    }
    places = _places(result.document, cells)
    read = regions = tables = rows = grids = kept = 0
    with output_path.open("wb") as output:
        writer = LayoutWriter(output)
        writer.write(Header(len(pages), cells=CELL_RULE if cells else 0))
        for number, lines in enumerate(pages, start=1):
            assigned: tuple[Region, ...] = ()
            if not lines.boxes:
                state = "empty"
            elif number in failures or number not in available:
                state = failures.get(number, "model")
            else:
                state = "read"
                assigned = _regions(lines, places.get(number, []))
                read += 1
                regions += len(assigned)
                tables += sum(region.type == "table" for region in assigned)
                rows += sum(len(region.rows) for region in assigned)
                grids += sum(region.grid is not None for region in assigned)
                kept += sum(region.kept is not None for region in assigned)
            writer.write(Page(number, state, len(lines.boxes), lines.digest, assigned))
        writer.write(Closing(len(pages), read, regions, tables, rows, grids, kept))


def _read(input_path: Path, output_path: Path, limits: Limits, *, cells: bool) -> None:
    """Set thread pools before either native parser or model imports in the child."""

    os.environ.setdefault("OMP_NUM_THREADS", str(LAYOUT_THREADS))
    for variable in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(variable, "1")
    try:
        with pdf._native_log() as log:
            if os.environ.get(HUB_OFFLINE_ENV) != HUB_OFFLINE_VALUE:
                raise ConverterError("offline")
            snapshots = os.environ.get(MODEL_SNAPSHOTS_ENV)
            if snapshots is None:
                raise ConverterError("snapshots")
            pages = _lines(input_path, limits, log, cells)
            view = Path.cwd()
            make_view(read_model_snapshots(snapshots), view)
            converter, _, _ = load_converter(view, table_model=cells, budget=LAYOUT_SECONDS)
            result = converter.convert(input_path, raises_on_error=False)
            _write(output_path, pages, result, cells)
    except LimitExceeded:
        raise
    except ConverterError as exc:
        # Leave the view entry and any library exception behind in the child.
        if exc.kind in {"snapshots", "folder", "file", "link", "offline", "load", "ocr"}:
            failure: Exception = ReaderRefusal("models")
        else:
            failure = RuntimeError()
    except Exception:  # noqa: BLE001 - drop paths and library diagnostics, including their context.
        failure = RuntimeError()
    else:
        return
    raise failure


def read_path(input_path: Path, output_path: Path, limits: Limits) -> None:
    """Read layout with code's table rows alone."""

    _read(input_path, output_path, limits, cells=False)


def read_cells_path(input_path: Path, output_path: Path, limits: Limits) -> None:
    """Read layout and bind the page's words to predicted table cells."""

    _read(input_path, output_path, limits, cells=True)
