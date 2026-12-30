"""Canonical web page text and typed section spans over invented blocks."""

import unittest
from dataclasses import asdict
from io import BytesIO

from gideon.parse import blockwire, encoding
from gideon.parse.blockwire import Block, Heading, Paragraph, Row
from gideon.parse.limits import HTML_OUTPUT_BYTES
from gideon.worker import webpages
from gideon.worker.pipeline import PIPELINE_VERSION, PIPELINES

_PIPELINE = PIPELINES[PIPELINE_VERSION]


def _page(*blocks: Block, **reported: int) -> blockwire.Page:
    wire = BytesIO()
    writer = blockwire.BlockWriter(wire, HTML_OUTPUT_BYTES)
    writer.write(blockwire.Header(encoding.settle(b"Invented caf\xe9\x81").facts))
    for block in blocks:
        writer.write(block)
    writer.write(writer.closing(**reported))
    wire.seek(0)
    return blockwire.assemble(wire, HTML_OUTPUT_BYTES)


class WebPages(unittest.TestCase):
    def assert_sections(self, page: blockwire.Page, expected: tuple[tuple[str, str], ...]) -> None:
        text, sections, anchors, counts, protected, facts = webpages.build(
            page, _PIPELINE, len, ceiling_bytes=HTML_OUTPUT_BYTES,
        )
        self.assertEqual(text, "".join(part for _, part in expected))
        self.assertEqual(len(sections), len(expected))
        offset = 0
        for section, (kind, part) in zip(sections, expected, strict=True):
            end = offset + len(part)
            self.assertEqual((section.section_type, section.typed_by), (kind, "element"))
            self.assertEqual((section.char_start, section.char_end), (offset, end))
            self.assertEqual(text[section.char_start:section.char_end], part)
            self.assertEqual((section.label, section.ref_offset, section.parent), (None, None, None))
            offset = end
        self.assertEqual(offset, len(text))
        self.assertEqual(anchors, ())
        self.assertEqual(protected, ())
        self.assertEqual(facts, page.facts)
        self.assertEqual(counts, tuple(asdict(page.counts).items()))
        self.assertTrue(all(type(value) is int for _, value in counts))

    def test_each_heading_run_starts_its_own_body_and_like_neighbours_merge(self) -> None:
        page = _page(
            Heading("Harbour", 0), Heading("North", 1),
            Paragraph("Café 🐈\nEast gate"), Paragraph("  007\n  west", preformatted=True),
            Heading("South", 1), Paragraph("Invented dock."),
            scripts=2, styles=3, images=5, frames=7, links=11, addresses_written=8, layout_tables=1,
        )
        self.assert_sections(page, (
            ("body", "Harbour\n\nNorth\n\nCafé 🐈\nEast gate\n\n  007\n  west\n\n"),
            ("body", "South\n\nInvented dock."),
        ))

    def test_only_the_final_run_without_following_text_is_a_heading_section(self) -> None:
        page = _page(Paragraph("Lead"), Heading("Index", 1), Heading("Last", 2))
        self.assert_sections(page, (("body", "Lead\n\n"), ("heading", "Index\n\nLast")))

    def test_a_heading_introduces_its_table_and_rows_keep_empty_cells(self) -> None:
        page = _page(
            Paragraph("Before"), Heading("Ledger", 1), Row(("Item", "", "Total")), Row(("", "Crème", "7")),
            Heading("Annex", 2), Row(("Port", "")), Paragraph("End"),
        )
        self.assert_sections(page, (
            ("body", "Before\n\n"), ("table", "Ledger\n\nItem\t\tTotal\n\n\tCrème\t7\n\n"),
            ("table", "Annex\n\nPort\t\n\n"), ("body", "End"),
        ))

    def test_ceiling_includes_utf8_bytes_tabs_and_each_line_feed(self) -> None:
        for blocks, text in (
            ((Paragraph("Invented é"),), "Invented é"),
            ((Row(("Invented", "")),), "Invented\t"),
            ((Heading("Dock", 1), Paragraph("7")), "Dock\n\n7"),
        ):
            page = _page(*blocks)
            size = len(text.encode("utf-8"))
            with self.subTest(text=text):
                self.assertEqual(webpages.build(page, _PIPELINE, len, ceiling_bytes=size)[0], text)
                with self.assertRaises(webpages.WebPageOutputError) as raised:
                    webpages.build(page, _PIPELINE, len, ceiling_bytes=size - 1)
                self.assertEqual(raised.exception.args, ())
