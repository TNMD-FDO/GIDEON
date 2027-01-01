"""PDF reading order, page checks, section boundaries and row-safe chunks."""

from collections import Counter
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from unittest import TestCase

from gideon.parse import layoutwire, pagewire
from gideon.parse.layoutwire import Part, Region
from gideon.parse.limits import PDF_OUTPUT_BYTES
from gideon.worker import documents, pdflayout, sections
from gideon.worker.pipeline import PIPELINE_VERSION, PIPELINES


def _pages(*texts: str) -> pagewire.Pages:
    source = BytesIO()
    writer = pagewire.PageWriter(source, PDF_OUTPUT_BYTES)
    writer.write(pagewire.Header(len(texts), encrypted=False, repaired=False))
    signals = pagewire.Signals(0, 0, 0, 0, 0, 0, 0)
    for number, text in enumerate(texts, 1):
        writer.write(pagewire.Page(number, signals, False, text=text))
    writer.write(pagewire.Closing(len(texts), 0, sum(len(text) + 1 for text in texts)))
    source.seek(0)
    return pagewire.assemble(source, PDF_OUTPUT_BYTES)


def _record(number: int, text: str, *regions: Region, state: str = "read") -> layoutwire.Page:
    return layoutwire.Page(
        number, state, len(text.split("\n")) if text else 0, sha256(text.encode()).hexdigest(), regions,
    )


def _layout(*pages: layoutwire.Page, cells: int = 0) -> layoutwire.Layout:
    source = BytesIO()
    writer = layoutwire.LayoutWriter(source)
    writer.write(layoutwire.Header(len(pages), cells=cells))
    for page in pages:
        writer.write(page)
    regions = [region for page in pages for region in page.regions]
    tables = [region for region in regions if region.type == "table"]
    writer.write(layoutwire.Closing(
        len(pages), sum(page.state == "read" for page in pages), len(regions), len(tables),
        sum(len(table.rows) for table in tables),
        sum(table.grid is not None for table in tables),
        sum(table.kept is not None for table in tables),
    ))
    source.seek(0)
    return layoutwire.assemble(source)


class LayoutSections(TestCase):
    def test_pdf_vocabulary_agrees_with_the_wire_and_stays_out_of_opinion_types(self) -> None:
        self.assertCountEqual(pdflayout.PDF_SECTION_TYPES, layoutwire.REGION_TYPES)
        self.assertEqual(set(pdflayout.PDF_SECTION_TYPES) & set(sections.SECTION_TYPES), {"unknown", "footnote"})

    def test_heading_runs_margins_footnote_and_all_characters_in_reading_order(self) -> None:
        plain = "2. Notes\nPlüm\nRunning head\n📄 Index\nOrchard\nFig. 1\nLate harvest\n* Fruit\nFresh"
        record = _record(
            1, plain, Region("unknown", (2,)), Region("heading", (3,)), Region("heading", (4,)),
            Region("body", (1, 8)), Region("body", (6,)), Region("heading", (0,)),
            Region("caption", (5,)), Region("footnote", (7,)),
        )
        text, _, spans, _ = pdflayout.build(_pages(plain), _layout(record))
        expected = (
            ("unknown", "Running head\n\n"),
            ("body", "📄 Index\n\nOrchard\n\nPlüm\nFresh\n\nLate harvest\n\n"),
            ("heading", "2. Notes\n\n"), ("caption", "Fig. 1\n\n"), ("footnote", "* Fruit\n\n"),
        )
        self.assertEqual(text, "".join(value for _, value in expected))
        self.assertEqual(Counter(text.replace("\n", "")), Counter(plain.replace("\n", "")))
        start = 0
        for span, (kind, value) in zip(spans, expected, strict=True):
            end = start + len(value)
            self.assertEqual(span, sections.Section(kind, "layout", start, end, None, None, None))
            start = end
        self.assertEqual(start, len(text))

    def test_heading_alone_and_textless_pages_belong_to_the_previous_section(self) -> None:
        heading = "Proposed findings"
        caption = "Fig. 2"
        pages = _pages("", heading, "", caption, "")
        records = _layout(
            _record(1, "", state="empty"), _record(2, heading, Region("heading", (0,))),
            _record(3, "", state="empty"), _record(4, caption, Region("caption", (0,))),
            _record(5, "", state="empty"),
        )
        text, _, spans, counts = pdflayout.build(pages, records)
        self.assertEqual(text, "\nProposed findings\n\n\nFig. 2\n\n\n")
        split = text.index(caption)
        self.assertEqual(spans, (
            sections.Section("heading", "layout", 0, split, None, None, None),
            sections.Section("caption", "layout", split, len(text), None, None, None),
        ))
        self.assertEqual(dict(counts)["layout_empty"], 3)

    def test_heading_across_pages_opens_the_body_it_heads_apart_from_the_body_before(self) -> None:
        pages = _pages("Before\nQuarter", "Receipts\nAfter")
        records = _layout(
            _record(1, "Before\nQuarter", Region("body", (0,)), Region("heading", (1,))),
            _record(2, "Receipts\nAfter", Region("heading", (0,)), Region("body", (1,))),
        )
        text, _, spans, _ = pdflayout.build(pages, records)
        self.assertEqual(text, "Before\n\nQuarter\n\nReceipts\n\nAfter\n\n")
        heading = text.index("Quarter")
        self.assertEqual(spans, (
            sections.Section("body", "layout", 0, heading, None, None, None),
            sections.Section("body", "layout", heading, len(text), None, None, None),
        ))

    def test_parts_turn_only_their_single_spaces_into_tabs(self) -> None:
        plain = "café 7 🍑\n12 kg\nBox"
        first = ("café", "7", "🍑")
        start = 0
        cells = []
        for value in first:
            cells.append(Part(0, start, start + len(value)))
            start += len(value) + 1
        table = Region("table", rows=(tuple(cells), (2, 1)))
        text, _, spans, counts = pdflayout.build(_pages(plain), _layout(_record(1, plain, table)))
        self.assertEqual(text, "café\t7\t🍑\n\nBox\t12 kg\n\n")
        self.assertEqual(Counter(text.split()), Counter(plain.split()))
        self.assertEqual(spans, (sections.Section("table", "layout", 0, len(text), None, None, None),))
        self.assertEqual(dict(counts)["tables"], 1)
        self.assertEqual(dict(counts)["rows"], len(table.rows))

    def test_two_page_table_rows_bound_real_chunks_with_and_without_margins(self) -> None:
        pipeline = replace(PIPELINES[PIPELINE_VERSION], chunk_target=15, chunk_maximum=26, chunk_minimum=1)
        rows = ("Pear\t8 kg", "Kiwi\t4 kg", "Apple\t11 kg", "Cherry\t2 kg")
        table = Region("table", rows=((0, 1), (2, 3)))
        for margins in (False, True):
            with self.subTest(margins=margins):
                first = "Pear\n8 kg\nKiwi\n4 kg\nStock"
                last = "Apple\n11 kg\nCherry\n2 kg"
                before = [Region("heading", (4,)), table]
                after = [table]
                if margins:
                    first += "\nPage one"
                    last += "\nPage two"
                    before.append(Region("unknown", (5,)))
                    after.insert(0, Region("unknown", (4,)))
                text, pages, spans, counts = pdflayout.build(
                    _pages(first, last), _layout(_record(1, first, *before), _record(2, last, *after)),
                )
                left = "Stock\n\n" + "\n\n".join(rows[:2]) + "\n\n"
                right = "\n\n".join(rows[2:]) + "\n\n"
                margin = "Page one\n\nPage two\n\n" if margins else ""
                self.assertEqual(text, left + margin + right)
                self.assertEqual(pages[0].span.char_end, len(left + ("Page one\n\n" if margins else "")))
                self.assertEqual(dict(counts)["tables"], len(pages))
                self.assertEqual(dict(counts)["rows"], len(rows))
                if margins:
                    self.assertEqual(spans, (
                        sections.Section("table", "layout", 0, len(left), None, None, None),
                        sections.Section("unknown", "layout", len(left), len(left + margin), None, None, None),
                        sections.Section("table", "layout", len(left + margin), len(text), None, None, None),
                    ))
                else:
                    self.assertEqual(spans, (sections.Section("table", "layout", 0, len(text), None, None, None),))

                doc_id = "fictitious-stock-ledger"
                stored = documents.section_rows(doc_id, pipeline.version, spans)
                chunks = documents.chunk_rows(doc_id, pipeline, text, stored, (), len)
                self.assertGreater(len(chunks), len(spans))
                self.assertEqual("".join(text[item.char_start:item.char_end] for item in chunks), text)
                for row in rows:
                    start = text.index(row)
                    end = start + len(row)
                    chunk, = [item for item in chunks if item.char_start <= start and end <= item.char_end]
                    self.assertEqual(chunk.section_type, "table")
                    self.assertIn(row, text[chunk.char_start:chunk.char_end])


class TableCells(TestCase):
    def test_reader_causes_and_worker_mismatch_in_count_order(self) -> None:
        self.assertCountEqual(pdflayout.KEEP_CAUSES[:-1], layoutwire.KEEP_CAUSES)
        self.assertEqual(pdflayout.KEEP_CAUSES[-1], "mismatch")
        plain = "Plum 7\nPear 8\nApple 9"
        tables = tuple(
            Region("table", rows=((line,),), kept=cause)
            for line, cause in enumerate(("empty", "unplaced", "unsplit"))
        )
        layout = _layout(_record(1, plain, *tables), cells=layoutwire.CELL_RULE)
        text, pages, _, counts = pdflayout.build(_pages(plain), layout)
        self.assertEqual(text, "Plum 7\n\nPear 8\n\nApple 9\n\n")
        self.assertEqual(pages[0].state, "read")
        self.assertEqual(counts[-7:], (
            ("tables", len(tables)), ("rows", len(tables)), ("tables_cells", 0),
            ("tables_kept_empty", 1), ("tables_kept_unplaced", 1),
            ("tables_kept_unsplit", 1), ("tables_kept_mismatch", 0),
        ))

    def test_grid_coverage_is_local_to_each_table(self) -> None:
        plain = "Plum 7\nBox\nPear 8"
        plum = Part(0, 0, 4)
        seven = Part(0, 5, 6)
        box = Part(1, 0, 3)
        pear = Part(2, 0, 4)
        eight = Part(2, 5, 6)
        good = Region("table", rows=((2,),), grid=(((pear,), (eight,)),))
        for parts in (
            (plum, plum, seven, box), (plum, seven), (plum, seven, pear),
            (plum, seven, box, pear), (Part(0, 1, 4), seven, box),
            (Part(0, 0, 5), seven, box), (Part(0, 0, 3), seven, box),
            (plum, Part(0, 5, 7), box), (plum, box),
        ):
            with self.subTest(parts=parts):
                bad = Region("table", rows=((0, 1),), grid=((parts,),))
                layout = _layout(_record(1, plain, bad, good), cells=layoutwire.CELL_RULE)
                text, pages, _, counts = pdflayout.build(_pages(plain), layout)
                self.assertEqual(text, "Plum 7\tBox\n\nPear\t8\n\n")
                self.assertEqual(pages[0].state, "read")
                self.assertEqual(counts[-7:], (
                    ("tables", 2), ("rows", 2), ("tables_cells", 1),
                    ("tables_kept_empty", 0), ("tables_kept_unplaced", 0),
                    ("tables_kept_unsplit", 0), ("tables_kept_mismatch", 1),
                ))

    def test_grid_cannot_skip_punctuation(self) -> None:
        plain = "Plum-7"
        table = Region("table", rows=((0,),), grid=(((Part(0, 0, 4),), (Part(0, 5, 6),)),))
        layout = _layout(_record(1, plain, table), cells=layoutwire.CELL_RULE)
        text, pages, _, counts = pdflayout.build(_pages(plain), layout)
        self.assertEqual(text, plain + "\n\n")
        self.assertEqual(pages[0].state, "read")
        self.assertEqual(dict(counts)["tables_kept_mismatch"], 1)

    def test_grid_rows_bound_real_chunks(self) -> None:
        plain = "Red 7\nPlüm\nGreen 4\nKiwi\nBlue 11\nFig"
        grid = (
            ((Part(0, 0, 3), Part(1, 0, 4)), (Part(0, 4, 5),)),
            ((Part(2, 0, 5), Part(3, 0, 4)), (Part(2, 6, 7),)),
            ((Part(4, 0, 4), Part(5, 0, 3)), (Part(4, 5, 7),)),
        )
        table = Region("table", rows=tuple((line,) for line in range(6)), grid=grid)
        text, _, spans, counts = pdflayout.build(
            _pages(plain), _layout(_record(1, plain, table), cells=layoutwire.CELL_RULE),
        )
        rows = ("Red Plüm\t7", "Green Kiwi\t4", "Blue Fig\t11")
        self.assertEqual(text, "\n\n".join(rows) + "\n\n")
        self.assertEqual(dict(counts)["tables_cells"], 1)
        pipeline = replace(PIPELINES[PIPELINE_VERSION], chunk_target=14, chunk_maximum=26, chunk_minimum=1)
        stored = documents.section_rows("fictitious-dye-ledger", pipeline.version, spans)
        chunks = documents.chunk_rows("fictitious-dye-ledger", pipeline, text, stored, (), len)
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(text[item.char_start:item.char_end] for item in chunks), text)
        for row in rows:
            start = text.index(row)
            self.assertEqual(
                len([item for item in chunks if item.char_start <= start and start + len(row) <= item.char_end]), 1,
            )

    def test_wrapped_cells_empty_positions_and_chunk_break_before_a_leading_tab(self) -> None:
        plain = "Red 7\nPlüm\nEight boxes\n12 kg"
        grid = (
            ((Part(0, 0, 3), Part(1, 0, 4)), (Part(0, 4, 5),)),
            ((), (Part(2, 0, 11),)),
            ((Part(3, 3, 5),), (Part(3, 0, 2),)),
        )
        table = Region("table", rows=((0,), (1,), (2,), (3,)), grid=grid)
        layout = _layout(_record(1, plain, table), cells=layoutwire.CELL_RULE)
        text, pages, spans, counts = pdflayout.build(_pages(plain), layout)
        self.assertEqual(text, "Red Plüm\t7\n\n\tEight boxes\n\nkg\t12\n\n")
        self.assertEqual(pages[0].span.char_end, len(text))
        self.assertEqual(dict(counts)["rows"], len(grid))
        self.assertEqual(dict(counts)["tables_cells"], 1)
        pipeline = replace(PIPELINES[PIPELINE_VERSION], chunk_target=12, chunk_maximum=15, chunk_minimum=1)
        doc_id = "fictitious-fruit-manifest"
        stored = documents.section_rows(doc_id, pipeline.version, spans)
        chunks = documents.chunk_rows(doc_id, pipeline, text, stored, (), len)
        self.assertEqual([text[item.char_start:item.char_end] for item in chunks], [
            "Red Plüm\t7\n\n\t", "Eight boxes\n\n", "kg\t12\n\n",
        ])


class PageChecks(TestCase):
    def test_only_recognised_text_skips_a_matching_layout(self) -> None:
        """Keep the recognised lines in order between two verified native pages."""
        first, scan, last = "Fig. A", "Blue\nRed", "Invented note"
        source = _pages(first, scan, last)
        native = pagewire.OCRLine((10, 10, 90, 30), None)
        scored = pagewire.OCRLine((10, 60, 90, 90), 700)
        facts = (
            pagewire.OCR("no-text", None, None, 0, (native,)),
            pagewire.OCR("read", None, scored.score, 0, (native, scored)),
            pagewire.OCR("unread", "budget", None, 0, (native,)),
        )
        pages = replace(
            source, header=replace(source.header, version=pagewire.OCR_WIRE_VERSION),
            pages=tuple(replace(span, ocr=ocr) for span, ocr in zip(source.pages, facts, strict=True)),
            counts=replace(source.counts, ocr_read=1, ocr_no_text=1, ocr_unread=1),
        )
        layout = _layout(
            _record(1, first, Region("caption", (0,))),
            _record(2, scan, Region("body", (1, 0))),
            _record(3, last, Region("body", (0,))),
        )
        text, laid, spans, counts = pdflayout.build(pages, layout)
        self.assertEqual(text, "Fig. A\n\nBlue\nRed\nInvented note\n\n")
        self.assertEqual([page.state for page in laid], ["read", "empty", "read"])
        self.assertEqual(dict(counts)["layout_empty"], 1)
        self.assertEqual(dict(counts)["layout_read"], 2)
        self.assertEqual(dict(counts)["layout_mismatch"], 0)
        middle = text.index(scan)
        end = text.index(last)
        self.assertEqual(spans, (
            sections.Section("caption", "layout", 0, middle, None, None, None),
            sections.Section("unknown", "none", middle, end, None, None, None),
            sections.Section("body", "layout", end, len(text), None, None, None),
        ))
        self.assertEqual(laid[1].span, replace(pages.pages[1], char_start=middle, char_end=end))
        for refused in (True, False):
            with self.subTest(refused=refused):
                plain, fallback, _, _ = pdflayout.build(pages, None, layout_refused=refused)
                self.assertEqual(plain, pages.text)
                self.assertEqual(fallback[1].state, "empty")

    def test_plain_pages_agree_before_state_and_never_join_layout_unknown(self) -> None:
        texts = ("Top", "Model\npage", "Later", "Bottom")
        records = _layout(
            _record(1, texts[0], Region("unknown", (0,))),
            _record(2, texts[1], state="model"), _record(3, texts[2], state="timeout"),
            _record(4, texts[3], Region("unknown", (0,))),
        )
        text, pages, spans, counts = pdflayout.build(_pages(*texts), records)
        self.assertEqual([page.state for page in pages], ["read", "model", "timeout", "read"])
        self.assertEqual(text, "Top\n\nModel\npage\nLater\nBottom\n\n")
        middle = text.index("Model")
        last = text.index("Bottom")
        self.assertEqual(spans, (
            sections.Section("unknown", "layout", 0, middle, None, None, None),
            sections.Section("unknown", "none", middle, last, None, None, None),
            sections.Section("unknown", "layout", last, len(text), None, None, None),
        ))
        self.assertEqual(dict(counts)["layout_model"], 1)
        self.assertEqual(dict(counts)["layout_timeout"], 1)

    def test_digest_or_line_count_mismatch_only_affects_its_page_even_for_fallback_records(self) -> None:
        plain = "One\nTwo"
        pages = _pages(plain, plain, plain, plain)
        good = _record(1, plain, Region("body", (1, 0)))
        records = _layout(
            good, replace(good, number=2, digest=sha256(b"Other").hexdigest()),
            replace(_record(3, plain, state="timeout"), lines=1),
            _record(4, "Changed\nText", state="model"),
        )
        text, spans, _, counts = pdflayout.build(pages, records)
        self.assertEqual(text, "Two\nOne\n\n" + (plain + "\n") * 3)
        self.assertEqual([page.state for page in spans], ["read", "mismatch", "mismatch", "mismatch"])
        self.assertEqual(dict(counts)["layout_mismatch"], len(spans) - 1)

    def test_header_disagreement_keeps_the_entire_file_plain(self) -> None:
        pages = _pages("Same", "Other")
        single = _layout(_record(1, "Same", Region("body", (0,))))
        text, spans, sections_, _ = pdflayout.build(pages, single)
        self.assertEqual(text, pages.text)
        self.assertEqual([page.state for page in spans], ["mismatch", "mismatch"])
        self.assertEqual(sections_, (sections.Section("unknown", "none", 0, len(text), None, None, None),))

    def test_parts_must_end_on_the_line_and_skip_only_a_space(self) -> None:
        for line, row in (
            ("Plum 9", (Part(1, 0, 4),)),
            ("Plum 9", (Part(1, 0, 4), Part(1, 5, 7))),
            ("Plum-9", (Part(1, 0, 4), Part(1, 5, 6))),
            ("Plum 9", (Part(1, 0, 4), Part(1, 5, 1_000_000))),
        ):
            with self.subTest(line=line, row=row):
                plain = "Printed first\n" + line
                cut = Region("table", rows=(row,))
                record = _record(1, plain, Region("heading", (0,)), cut)
                text, pages, spans, counts = pdflayout.build(_pages(plain), _layout(record))
                self.assertEqual(text, plain + "\n")
                self.assertEqual(pages[0].state, "mismatch")
                self.assertEqual(spans, (sections.Section("unknown", "none", 0, len(text), None, None, None),))
                self.assertEqual(dict(counts)["tables"], 0)
                self.assertEqual(dict(counts)["rows"], 0)
