"""Offline layout conversion over fictitious parser lines and Docling provenance."""

import builtins
import os
import sys
from contextlib import chdir
from enum import Enum
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
from unittest import TestCase
from unittest.mock import Mock, call, patch

from gideon.parse import layout, layoutwire, readers, settings
from gideon.parse.converter import ConverterError
from gideon.parse.layoutwire import Closing, Layout, Page, Part, Region
from gideon.parse.limits import (
    LAYOUT_SECONDS,
    LAYOUT_THREADS,
    LimitExceeded,
    Limits,
    ReaderRefusal,
)
from gideon.parse.pageclass import Rectangle
from gideon.parse.pagewire import page_text


class Layer(Enum):
    BODY = "body"
    FURNITURE = "furniture"
    BACKGROUND = "background"


def _cell(text: str, box: Rectangle) -> SimpleNamespace:
    left, bottom, right, top = box
    bounds = SimpleNamespace(l=left, b=bottom, r=right, t=top)
    return SimpleNamespace(text=text, rect=SimpleNamespace(to_bounding_box=lambda: bounds))


def _page(*lines: tuple[str, Rectangle]) -> SimpleNamespace:
    return SimpleNamespace(
        textline_cells=[_cell(text, box) for text, box in lines], word_cells=[],
        dimension=SimpleNamespace(width=1200, height=1500),
    )


def _item(label: str, box: Rectangle, *numbers: int) -> SimpleNamespace:
    left, bottom, right, top = box
    bounds = SimpleNamespace(l=left, b=bottom, r=right, t=top)
    return SimpleNamespace(
        label=label, prov=[SimpleNamespace(page_no=n, bbox=bounds) for n in numbers],
        text="Fictitious model text",
    )


class PredictedCell:
    model_text = "Invented prediction absent from the PDF"

    def __init__(self, row: int, column: int, box: Rectangle, origin: str = "BOTTOMLEFT") -> None:
        self.start_row_offset_idx = row
        self.start_col_offset_idx = column
        left, bottom, right, top = box
        self.bbox: SimpleNamespace | None = SimpleNamespace(
            l=left, b=bottom, r=right, t=top, coord_origin=origin,
        )

    @property
    def text(self) -> str:
        raise AssertionError(self.model_text)


def _table(box: Rectangle, rows: int, columns: int, *cells: PredictedCell) -> SimpleNamespace:
    item = _item("table", box, 1)
    item.data = SimpleNamespace(num_rows=rows, num_cols=columns, table_cells=cells)
    return item


class LayoutReader(TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(self.root))
        self.source = self.root / "invented.pdf"
        self.output = self.root / "output"
        self.message = f"{self.source}: fictitious document detail"
        self.enterContext(patch.dict(os.environ, {
            settings.HUB_OFFLINE_ENV: settings.HUB_OFFLINE_VALUE,
            settings.MODEL_SNAPSHOTS_ENV: settings.write_model_snapshots((
                settings.ModelSnapshot("example--layout", "/invented/layout", ("weights",)),
                settings.ModelSnapshot("example--tables", "/invented/tables", ("config",)),
            )),
        }, clear=True))
        self.view = self.enterContext(patch.object(layout, "make_view"))
        self.parser = Mock()
        self.parser.ContentConfig.side_effect = SimpleNamespace
        self.parser.DecodeConfig.side_effect = SimpleNamespace
        self.load = self.parser.DoclingPdfParser.return_value.load
        self.document = self.load.return_value
        self.factory = Mock()
        self.converter = self.factory.return_value
        self.ocr = SimpleNamespace(enabled=False, _engine=None)
        self.converter.initialized_pipelines = {"pdf": SimpleNamespace(ocr_model=self.ocr)}
        self.items: list[SimpleNamespace] = []
        self.iterate = Mock(side_effect=lambda **kwargs: ((item, 1) for item in self.items))
        self.result = SimpleNamespace(
            pages=[], errors=[], document=SimpleNamespace(iterate_items=self.iterate),
        )
        self.converter.convert.return_value = self.result
        self.enterContext(patch.dict(sys.modules, {
            "docling_parse": SimpleNamespace(pdf_parser=self.parser),
            "docling.datamodel.accelerator_options": SimpleNamespace(
                AcceleratorDevice=SimpleNamespace(CPU="cpu"), AcceleratorOptions=SimpleNamespace,
            ),
            "docling.datamodel.base_models": SimpleNamespace(InputFormat=SimpleNamespace(PDF="pdf")),
            "docling.datamodel.pipeline_options": SimpleNamespace(PdfPipelineOptions=SimpleNamespace),
            "docling.document_converter": SimpleNamespace(
                DocumentConverter=self.factory, PdfFormatOption=SimpleNamespace,
            ),
            "docling_core.types.doc": SimpleNamespace(ContentLayer=Layer),
            "pypdfium2": None,
        }))
        self.line = ("Fictitious line", (10, 20, 90, 30))
        self.prepare(_page(self.line))

    def prepare(self, *pages: SimpleNamespace | Exception) -> None:
        self.document.number_of_pages.return_value = len(pages)
        self.document.get_page.side_effect = pages
        self.result.pages = [SimpleNamespace(page_no=n) for n in range(1, len(pages) + 1)]
        self.result.document.pages = {
            n: SimpleNamespace(size=page.dimension)
            for n, page in enumerate(pages, 1) if isinstance(page, SimpleNamespace)
        }

    def read(self, key: str = "layout") -> Layout:
        reader = readers.load_reader(readers.READERS[key])
        reader(self.source, self.output, Limits())
        wire = self.output.read_bytes()
        for value in (self.message, self.line[0], "Fictitious model text", PredictedCell.model_text):
            self.assertNotIn(value.encode(), wire)
        with self.output.open("rb") as source:
            return layoutwire.assemble(source)

    def test_cells_bind_wrapped_words_and_spans_in_both_coordinate_frames(self) -> None:
        page = _page(
            ("Stock", (0, 90, 80, 100)), ("Red plum 7", (0, 60, 80, 70)),
            ("large", (0, 40, 30, 50)), ("8", (70, 20, 80, 30)),
        )
        page.word_cells = [
            _cell("Stock", (0, 90, 80, 100)), _cell("Red", (0, 60, 12, 70)),
            _cell("plum", (14, 60, 32, 70)), _cell("7", (70, 60, 80, 70)),
            _cell("large", (0, 40, 30, 50)), _cell("8", (70, 20, 80, 30)),
        ]
        height = page.dimension.height
        table = _table(
            (0, 0, 80, 100), 4, 2,
            PredictedCell(0, 0, (0, height - 85, 80, height - 105), "TOPLEFT"),
            PredictedCell(1, 0, (0, height - 15, 40, height - 75), "TOPLEFT"),
            PredictedCell(1, 1, (60, 55, 80, 75)), PredictedCell(2, 1, (60, 15, 80, 35)),
        )
        self.items = [table]
        self.prepare(page)
        plain = self.read()
        self.assertEqual(plain.header.cells, 0)
        self.assertEqual(plain.counts, Closing(1, 1, 1, 1, 4))
        rows = ((0,), (Part(1, 0, 8), Part(1, 9, 10)), (2,), (3,))
        self.assertEqual(plain.pages[0].regions, (Region("table", rows=rows),))

        self.prepare(page)
        self.document.unload_pages.side_effect = lambda _: page.word_cells.clear()
        result = self.read("layout-cells")
        options = self.factory.call_args.kwargs["format_options"]["pdf"].pipeline_options
        self.assertIs(options.do_table_structure, True)
        self.assertEqual(options.document_timeout, LAYOUT_SECONDS)
        self.assertEqual(result.header.cells, layoutwire.CELL_RULE)
        self.assertEqual(result.counts, Closing(1, 1, 1, 1, len(rows), grids=1))
        self.assertEqual(result.pages[0].regions, (Region("table", rows=rows, grid=(
            ((Part(0, 0, 5),), ()),
            ((Part(1, 0, 8), Part(2, 0, 5)), (Part(1, 9, 10),)),
            ((), (Part(3, 0, 1),)),
        )),))
        self.assertNotIn(b"plum", self.output.read_bytes())

    def test_overlap_tie_uses_row_order_and_ranges_use_their_own_left_edges(self) -> None:
        box = (0, 10, 100, 20)
        page = _page(("Right", (70, 10, 100, 20)), ("A Left", (0, 10, 60, 20)))
        page.word_cells = [
            _cell("Right", (70, 10, 100, 20)), _cell("A", (0, 10, 10, 20)),
            _cell("Left", (40, 10, 60, 20)),
        ]
        self.prepare(page)
        self.items = [_table(
            box, 1, 2, PredictedCell(0, 1, box), PredictedCell(0, 0, (40, 10, 100, 20)),
        )]
        region, = self.read("layout-cells").pages[0].regions
        self.assertEqual(region.grid, (((Part(1, 2, 6), Part(0, 0, 5)), (Part(1, 0, 1),)),))

    def test_missing_or_discarded_structure_keeps_the_table(self) -> None:
        box = self.line[1]
        first = PredictedCell(0, 0, box)
        missing = PredictedCell(0, 1, box)
        missing.bbox = None
        for table in (
            _item("document_index", box, 1), _item("table", box, 1),
            _table(box, 1, 2), _table(box, 1, 1, first),
            _table(box, 1, 2, first, missing),
            _table(box, 1, 2, first, PredictedCell(1, 0, box)),
            _table(box, 1, 2, first, PredictedCell(0, -1, box)),
            _table(box, 1, 2, first, PredictedCell(0, 0, box)),
            _table(box, 1, 2, first, PredictedCell(0, 1, box, "OTHER")),
        ):
            with self.subTest(table=table):
                self.items = [table]
                self.prepare(_page(self.line))
                result = self.read("layout-cells")
                self.assertEqual(result.pages[0].regions, (Region("table", rows=((0,),), kept="empty"),))
                self.assertEqual(result.counts, Closing(1, 1, 1, 1, 1, kept=1))

    def test_unplaced_and_unsplit_keep_all_code_rows(self) -> None:
        box = (0, 0, 100, 40)
        self.items = [_table(
            box, 1, 2, PredictedCell(0, 0, (0, 0, 30, 40)), PredictedCell(0, 1, (80, 0, 100, 40)),
        )]
        for line, cause in (("Pear 9", "unplaced"), ("Pear  9", "unsplit")):
            with self.subTest(line=line):
                page = _page(("Top", (0, 20, 20, 30)), (line, (0, 0, 60, 10)))
                page.word_cells = [
                    _cell("Top", (0, 20, 20, 30)), _cell("Pear", (0, 0, 25, 10)),
                    _cell("9", (50, 0, 60, 10)),
                ]
                self.prepare(page)
                result = self.read("layout-cells")
                last = (Part(1, 0, 4), Part(1, 5, 6)) if cause == "unplaced" else (1,)
                self.assertEqual(result.pages[0].regions, (Region("table", rows=((0,), last), kept=cause),))
                self.assertEqual(result.counts, Closing(1, 1, 1, 1, 2, kept=1))

    def test_thread_defaults_precede_imports_and_an_existing_choice_stands(self) -> None:
        original = builtins.__import__
        imports = []
        defaults = {"OMP_NUM_THREADS": str(LAYOUT_THREADS), "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}

        def observe(name: str, *args: Any, **kwargs: Any) -> Any:
            if name.startswith("docling"):
                imports.append((name, {key: os.environ.get(key) for key in defaults}))
            return original(name, *args, **kwargs)

        for preset in ({}, {"OMP_NUM_THREADS": "7", "OPENBLAS_NUM_THREADS": "2", "MKL_NUM_THREADS": "3"}):
            with self.subTest(preset=preset), patch.dict(os.environ, preset):
                imports.clear()
                self.prepare(_page(self.line))
                with patch("builtins.__import__", side_effect=observe):
                    self.read()
                self.assertEqual(imports[0][0], "docling_parse")
                self.assertIn("docling.document_converter", [name for name, _ in imports])
                for name, variables in imports:
                    self.assertEqual(variables, defaults | preset, name)

    def test_shared_lines_word_cells_offline_view_and_single_conversion(self) -> None:
        self.prepare(_page(("Cafe\u0301\tX", self.line[1]), ("  ", self.line[1]), self.line))
        page, = self.read().pages
        text = page_text(("Cafe\u0301\tX", self.line[0]))
        self.assertEqual(page, Page(1, "read", 2, sha256(text.encode()).hexdigest(), (
            Region("unknown", (0, 1)),
        )))
        content = self.load.call_args.kwargs["content_config"]
        self.assertIs(content.word_cells_content_level, self.parser.ContentLevel.COMPUTE_AND_MATERIALIZE)
        self.assertIs(content.line_cells_content_level, content.word_cells_content_level)
        self.view.assert_called_once_with(
            settings.read_model_snapshots(os.environ[settings.MODEL_SNAPSHOTS_ENV]), self.root,
        )
        options = self.factory.call_args.kwargs["format_options"]["pdf"].pipeline_options
        self.assertIs(options.do_table_structure, False)
        self.assertEqual(options.document_timeout, LAYOUT_SECONDS)
        self.converter.convert.assert_called_once_with(self.source, raises_on_error=False)
        self.iterate.assert_called_once_with(included_content_layers=set(Layer), traverse_pictures=True)

    def test_decode_between_readable_pages_and_provenance_across_pages(self) -> None:
        self.prepare(_page(self.line), RuntimeError(self.message), _page(self.line))
        self.items = [_item("text", self.line[1], 1, 3)]
        result = self.read()
        self.assertEqual([page.state for page in result.pages], ["read", "empty", "read"])
        self.assertEqual(result.pages[1], Page(2, "empty", 0, sha256(b"").hexdigest()))
        for index in (0, 2):
            self.assertEqual(result.pages[index].regions, (Region("body", (0,)),))
        self.assertEqual(result.counts, Closing(3, 2, 2, 0, 0))
        self.assertEqual(self.document.unload_pages.call_args_list, [
            call((1, 2)), call((2, 3)), call((3, 4)),
        ])
        self.document.unload.assert_called_once_with()

    def test_a_page_whose_cells_fail_to_decode_alone_is_empty(self) -> None:
        broken = _page(self.line)
        broken.word_cells = Mock(__iter__=Mock(side_effect=RuntimeError(self.message)))
        self.prepare(_page(self.line), broken, _page(self.line))
        self.items = [_item("text", self.line[1], 1, 3)]
        result = self.read()
        self.assertEqual([page.state for page in result.pages], ["read", "empty", "read"])
        self.assertEqual(result.pages[1], Page(2, "empty", 0, sha256(b"").hexdigest()))
        self.assertEqual(self.document.unload_pages.call_args_list, [
            call((1, 2)), call((2, 3)), call((3, 4)),
        ])

    def test_a_cell_decode_out_of_memory_ends_the_parse(self) -> None:
        broken = _page(self.line)
        broken.word_cells = Mock(__iter__=Mock(side_effect=MemoryError()))
        self.prepare(_page(self.line), broken)
        with self.assertRaises(RuntimeError) as raised:
            readers.load_reader(readers.READERS["layout"])(self.source, self.output, Limits())
        self.assertEqual(raised.exception.args, ())
        self.assertFalse(self.output.exists())

    def test_error_pages_missing_pages_and_no_lines(self) -> None:
        self.prepare(*[_page(self.line) for _ in range(5)], _page((" ", self.line[1])))
        self.result.pages = [SimpleNamespace(page_no=n) for n in (1, 2, 3)]
        self.result.errors = [
            SimpleNamespace(page_no=2, category="inference_failure", error_message=self.message),
            SimpleNamespace(page_no=3, category="timeout"),
            SimpleNamespace(page_no=4, category="timeout"),
            SimpleNamespace(page_no=None, category="timeout"),
            SimpleNamespace(page_no=6, category="backend_failure"),
        ]
        pages = self.read().pages
        self.assertEqual([page.state for page in pages], ["read", "model", "timeout", "timeout", "model", "empty"])
        for page in pages[1:5]:
            self.assertEqual((page.lines, page.digest, page.regions), (1, pages[0].digest, ()))

    def test_margins_surround_continued_text_and_picture_child_in_document_order(self) -> None:
        head, body, foot, child = [(0, y, 30, y + 10) for y in (100, 70, 0, 40)]
        self.prepare(_page(self.line), _page(("Low", foot), ("Child", child), ("Middle", body), ("High", head)))
        self.items = [
            _item("text", body, 1, 2), _item("page_footer", foot, 2),
            _item("picture", (40, 40, 80, 50), 2), _item("caption", child, 2),
            _item("page_header", head, 2),
        ]
        self.assertEqual(self.read().pages[1].regions, (
            Region("unknown", (3,)), Region("body", (2,)), Region("caption", (1,)), Region("unknown", (0,)),
        ))

    def test_closed_label_table_and_fallback(self) -> None:
        for kind, labels in {
            "heading": ("title", "section_header"),
            "body": ("text", "list_item", "code", "formula", "checkbox_selected",
                     "checkbox_unselected", "paragraph", "reference"),
            "table": ("table", "document_index"),
            "caption": ("caption",), "footnote": ("footnote",),
            "unknown": ("picture", "chart", "page_header", "page_footer", "invented_label"),
        }.items():
            for label in labels:
                with self.subTest(label=label):
                    self.prepare(_page(self.line))
                    self.items = [_item(label, self.line[1], 1)]
                    region, = self.read().pages[0].regions
                    self.assertEqual(region.type, kind)

    def test_picture_wins_mutual_overlap_and_earlier_of_one_kind_keeps_its_place(self) -> None:
        for first, last, expected in (
            ("table", "picture", "unknown"), ("picture", "table", "unknown"),
            ("table", "table", "table"), ("picture", "picture", "unknown"),
        ):
            with self.subTest(first=first, last=last):
                caption = (10, 70, 90, 80)
                self.prepare(_page(self.line, ("Fig", caption)))
                self.items = [
                    _item(first, self.line[1], 1), _item("caption", caption, 1), _item(last, self.line[1], 1),
                ]
                regions = self.read().pages[0].regions
                winner = Region("table", rows=((0,),)) if expected == "table" else Region("unknown", (0,))
                label = Region("caption", (1,))
                if first == "table" and last == "picture":
                    self.assertEqual(regions, (label, winner))
                else:
                    self.assertEqual(regions, (winner, label))

    def test_outer_table_survives_a_picture_and_absorbs_nested_text(self) -> None:
        box = (0, 0, 100, 100)
        inset = (5, 5, 25, 25)
        for labels in (("picture", "table"), ("table", "picture")):
            with self.subTest(labels=labels):
                self.prepare(_page(self.line, ("Inset", inset)))
                boxes = {"table": box, "picture": inset}
                self.items = [_item(label, boxes[label], 1) for label in labels]
                self.items.insert(0, _item("section_header", inset, 1))
                result = self.read()
                self.assertEqual(result.pages[0].regions, (Region("table", rows=((0,), (1,))),))
                self.assertEqual(result.counts, Closing(1, 1, 1, 1, 2))

    def test_table_rows_use_the_first_line_band_then_left_edges_with_stable_ties(self) -> None:
        # The first two top edges tie. The taller line sets the band even though
        # it is rightmost. The fourth midpoint is exactly on its lower edge.
        self.prepare(_page(
            ("Low", (0, 10, 20, 20)), ("Right", (80, 90, 100, 100)),
            ("Middle", (40, 92, 60, 100)), ("Left", (0, 86, 20, 99)),
            ("New", (20, 84, 40, 96)), ("Same left", (20, 86, 40, 94)),
            ("Side", (150, 40, 180, 50)), ("Above", (150, 60, 180, 70)),
        ))
        self.items = [_item("table", (0, 0, 100, 100), 1), _item("table", (150, 0, 190, 100), 1)]
        result = self.read()
        self.assertEqual(result.pages[0].regions, (
            Region("table", rows=((3, 2, 1), (4, 5), (0,))),
            Region("table", rows=((7,), (6,))),
        ))
        self.assertEqual(result.counts, Closing(1, 1, 2, 2, 5))

    def test_only_a_gap_above_the_floor_cuts_and_offsets_use_normalised_characters(self) -> None:
        gap = layout.CELL_GAP
        left = "Café 🍑"
        right = "42"
        line = left + " " + right
        boundary = 20 + gap
        box = (0, 0, boundary * 2 + 30, 1000)
        page = _page((line, box), ("Whole", (box[2] + 1, 0, box[2] + 40, 1000)))
        page.word_cells = [
            _cell(right, (boundary + gap + 11, 0, boundary + gap + 20, 1000)),
            _cell("Ignored", (-5, 0, 5, 1000)),  # Exactly half inside.
            _cell("🍑", (boundary, 0, boundary + 10, 1000)),
            _cell("Cafe\u0301", (-9, 0, 20, 1000)),  # Mostly inside.
        ]
        self.prepare(page)
        self.document.unload_pages.side_effect = lambda _: page.word_cells.clear()
        self.items = [_item("table", (0, 0, box[2] + 40, 1000), 1)]
        result = self.read()
        self.assertFalse(page.word_cells)
        self.assertEqual(result.pages[0].regions, (Region("table", rows=((
            Part(0, 0, len(left)), Part(0, len(left) + 1, len(line)), 1,
        ),)),))
        self.assertEqual(result.counts, Closing(1, 1, 1, 1, 1))
        self.assertNotIn("Café".encode(), self.output.read_bytes())

    def test_leaders_finish_the_preceding_cell(self) -> None:
        for char in ".…_-·":
            leader = char * layout.LEADER_MIN
            with self.subTest(leader=leader):
                prefix = "Pear " + leader
                line = prefix + " 12"
                page = _page((line, (0, 0, 60, 10)))
                page.word_cells = [
                    _cell("Pear", (0, 0, 20, 10)), _cell(leader, (21, 0, 40, 10)),
                    _cell("12", (41, 0, 60, 10)),
                ]
                self.prepare(page)
                self.items = [_item("table", (0, 0, 60, 10), 1)]
                self.assertEqual(self.read().pages[0].regions, (Region("table", rows=((
                    Part(0, 0, len(prefix)), Part(0, len(prefix) + 1, len(line)),
                ),)),))

    def test_several_cuts_on_one_line_apply_only_inside_a_table(self) -> None:
        leader = "." * layout.LEADER_MIN + "·"
        prefix = "Apricot " + leader
        line = prefix + " 18 kg"
        page = _page((line, (0, 0, 80, 10)), (line, (0, 20, 80, 30)))
        page.word_cells = [
            _cell(text, (left, bottom, right, bottom + 10))
            for bottom in (0, 20)
            for text, left, right in (("Apricot", 0, 20), (leader, 21, 38), ("18", 39, 45), ("kg", 70, 80))
        ]
        self.prepare(page)
        self.items = [_item("table", (0, 0, 80, 10), 1), _item("text", (0, 20, 80, 30), 1)]
        parts = (
            Part(0, 0, len(prefix)), Part(0, len(prefix) + 1, len(prefix + " 18")),
            Part(0, line.index("kg"), len(line)),
        )
        self.assertEqual(self.read().pages[0].regions, (Region("table", rows=(parts,)), Region("body", (1,))))

    def test_short_or_mixed_text_and_a_leader_at_the_end_leave_no_extra_cell(self) -> None:
        for word in ("." * (layout.LEADER_MIN - 1), "a" + "." * layout.LEADER_MIN):
            with self.subTest(word=word):
                last = "_" * layout.LEADER_MIN
                page = _page((f"{word} {last}", (0, 0, 45, 10)))
                page.word_cells = [_cell(word, (0, 0, 20, 10)), _cell(last, (21, 0, 45, 10))]
                self.prepare(page)
                self.items = [_item("table", (0, 0, 45, 10), 1)]
                self.assertEqual(self.read().pages[0].regions, (Region("table", rows=((0,),)),))

    def test_wide_gap_never_cuts_a_line_the_words_do_not_rebuild_exactly(self) -> None:
        for line in ("Pear  9", "Pear 8", "Pear 9 ", "Pear 9 kg"):
            with self.subTest(line=line):
                page = _page((line, (0, 0, 200, 10)))
                page.word_cells = [_cell("Pear", (0, 0, 30, 10)), _cell("9", (190, 0, 200, 10))]
                self.prepare(page)
                self.items = [_item("table", (0, 0, 200, 10), 1)]
                self.assertEqual(self.read().pages[0].regions, (Region("table", rows=((0,),)),))

    def test_nesting_boundary_is_strict(self) -> None:
        width = layout.NESTED_SHARE
        self.prepare(_page(("Exact", (0, 0, 1000, 10)), ("Above", (0, 20, 1000, 30))))
        self.items = [
            _item("title", (0, 0, 1000, 10), 1), _item("text", (0, 20, 1000, 30), 1),
            _item("picture", (0, 0, width, 10), 1), _item("picture", (0, 20, width + 1, 30), 1),
        ]
        self.assertEqual(self.read().pages[0].regions, (Region("heading", (0,)), Region("unknown", (1,))))

    def test_best_share_first_tie_strict_floor_and_trailing_orphans_in_parser_order(self) -> None:
        floor = layout.LINE_SHARE_FLOOR
        self.prepare(_page(
            ("None", (0, 120, 1000, 130)), ("Tie", (0, 0, 1000, 10)),
            ("More", (0, 20, 1000, 30)), ("Exact", (0, 40, 1000, 50)),
            ("Above", (0, 60, 1000, 70)), ("Zero", (0, 80, 0, 90)), ("Again", (0, 0, 1000, 10)),
        ))
        self.items = [
            _item("title", (0, 0, 700, 30), 1), _item("text", (300, 0, 1000, 10), 1),
            _item("caption", (0, 20, 710, 30), 1), _item("footnote", (0, 40, floor, 50), 1),
            _item("text", (0, 60, floor + 1, 70), 1), _item("table", (0, 200, 200, 220), 1),
        ]
        self.assertEqual(self.read().pages[0].regions, (
            Region("heading", (1, 6)), Region("caption", (2,)), Region("body", (4,)),
            Region("unknown", (0, 3, 5)),
        ))

    def test_limit_before_decode_unloads_and_preserves_reason(self) -> None:
        with self.assertRaises(LimitExceeded) as raised:
            layout.read_path(self.source, self.output, Limits(pages=0))
        self.assertEqual(raised.exception.reason, "pages")
        self.document.get_page.assert_not_called()
        self.document.unload.assert_called_once_with()
        self.factory.assert_not_called()

    def test_no_library_message_path_or_context_leaves_the_reader(self) -> None:
        for target, error in (
            (self.load, RuntimeError(self.message)),
            (self.view, RuntimeError(self.message)),
            (self.converter.convert, ConverterError("conversion", self.message)),
            (self.converter.convert, RuntimeError(self.message)),
            (self.iterate, RuntimeError(self.message)),
        ):
            with self.subTest(target=target):
                self.prepare(_page(self.line))
                target.side_effect = error
                with self.assertRaises(RuntimeError) as raised:
                    self.read()
                self.assertEqual(raised.exception.args, ())
                self.assertIsNone(raised.exception.__cause__)
                self.assertIsNone(raised.exception.__context__)
                target.side_effect = None

    def test_view_load_and_ocr_failures_leave_only_the_models_refusal(self) -> None:
        for kind in ("snapshots", "folder", "file", "link", "load", "ocr"):
            with self.subTest(kind=kind):
                self.prepare(_page(self.line))
                if kind == "load":
                    self.factory.side_effect = RuntimeError(self.message)
                elif kind == "ocr":
                    self.ocr.enabled = True
                else:
                    self.view.side_effect = ConverterError(kind, self.message)
                with self.assertRaises(ReaderRefusal) as raised:
                    self.read()
                self.assertEqual(raised.exception.args, ("models",))
                self.assertIsNone(raised.exception.__cause__)
                self.assertIsNone(raised.exception.__context__)
                self.view.side_effect = self.factory.side_effect = None
        self.converter.convert.assert_not_called()

    def test_offline_and_snapshots_guards_precede_view_and_model_import(self) -> None:
        for key in (settings.HUB_OFFLINE_ENV, settings.MODEL_SNAPSHOTS_ENV):
            with self.subTest(key=key), patch.dict(os.environ):
                del os.environ[key]
                with self.assertRaises(ReaderRefusal) as raised:
                    self.read()
                self.assertEqual(raised.exception.args, ("models",))
                self.assertIsNone(raised.exception.__context__)
        self.view.assert_not_called()
        self.factory.assert_not_called()
