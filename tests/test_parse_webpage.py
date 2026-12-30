"""Read invented saved pages through the registered reader and check the assembled blocks."""

import codecs
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from gideon.parse import blockwire, encoding, limits, webpage
from gideon.parse.blockwire import Closing, Heading, Paragraph, Row
from gideon.parse.limits import LimitExceeded, Limits, ReaderRefusal
from gideon.parse.readers import READERS, load_reader


class WebPage(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name) / "invented.csv"
        self.output = self.source.with_name("wire")
        self.reader = load_reader(READERS["html"])
        self.assertIs(self.reader, webpage.read_path)

    def read(self, source: str | bytes) -> blockwire.Page:
        self.source.write_bytes(source.encode() if isinstance(source, str) else source)
        self.reader(self.source, self.output, Limits())
        with self.output.open("rb") as wire:
            return blockwire.assemble(wire, limits.HTML_OUTPUT_BYTES)

    def test_each_reading_carries_its_facts_and_the_declaration_binds_only_when_it_fits(self) -> None:
        markup = "<html><p>Invented café</p></html>"
        data = markup.encode()
        for original, expected in (
            (data, "Invented café"),
            (codecs.BOM_UTF8 + data, "Invented café"),
            (codecs.BOM_UTF16_LE + markup.encode("utf-16-le"), "Invented café"),
            (codecs.BOM_UTF16_BE + markup.encode("utf-16-be"), "Invented café"),
            (markup.encode("windows-1252"), "Invented café"),
            (b"<meta charset=windows-1252>" + data, "Invented cafÃ©"),
            (b"<meta charset=unknown>" + data, "Invented café"),
            (b"<meta charset=utf-8>" + markup.encode("windows-1252"), "Invented café"),
            (b"<html><p>Invented \x81</p></html>", "Invented \ufffd"),
        ):
            with self.subTest(original=original):
                page = self.read(original)
                self.assertEqual(page.blocks, (Paragraph(expected),))
                self.assertEqual(page.facts, encoding.settle(original, encoding.declared_label(original)).facts)

    def test_head_keeps_only_title_and_dropped_elements_are_never_words(self) -> None:
        page = self.read("""
            <!doctype html><?invented processing?>
            <html><head>
              <noscript>private</noscript><base href="https://base.invalid/"><meta http-equiv="refresh" content="0;url=https://meta.invalid/">
              <link rel="alternate stylesheet" href="https://sheet.invalid/">
              <style>private</style><script src="https://script.invalid/">private</script>
              <title> North &amp; South </title>
            </head><body>
              <!-- private --><script>private <p>never</p></script>
              <template>private <template><p>concealed</p></template> private</template>
              <iframe src="https://frame.invalid/">private <b>again</b></iframe>
              <noembed>private</noembed><noframes>private</noframes><xmp>private</xmp>
              <frame src="https://other.invalid/">
              <p>Only this</p>
            </body></html>
        """)
        self.assertEqual(page.blocks, (Heading("North & South", 0), Paragraph("Only this")))
        self.assertEqual(page.counts, Closing(headings=1, paragraphs=1, scripts=2, styles=2, frames=2))

    def test_a_head_ends_where_a_browser_ends_it(self) -> None:
        for markup, expected in (
            ("<head><title>Invented</title><p>Body text", (Heading("Invented", 0), Paragraph("Body text"))),
            ("<head><title>Invented</title><div>Body", (Heading("Invented", 0), Paragraph("Body"))),
            ("<head><title>Invented</title>Loose text", (Heading("Invented", 0), Paragraph("Loose text"))),
            ("<head><meta charset=utf-8> \n <noscript>private</noscript></head><p>Body", (Paragraph("Body"),)),
        ):
            with self.subTest(markup=markup):
                self.assertEqual(self.read(markup).blocks, expected)

    def test_never_inserts_load_addresses_or_form_values_and_keeps_hidden_text(self) -> None:
        page = self.read("""
            <div hidden>North</div><p style="display:none">South</p>
            <a name="invented">Here</a><input value="private">
            <video src="https://video.invalid/" poster="private"><source src="https://source.invalid/"></video>
            <audio src="https://audio.invalid/"></audio><object data="https://object.invalid/">fallback</object>
            <embed src="https://embed.invalid/"><link href="https://other.invalid/" rel="alternate">
        """)
        self.assertEqual(page.blocks, (Paragraph("North"), Paragraph("South"), Paragraph("Here fallback")))
        self.assertEqual(page.counts, Closing(paragraphs=3))

    def test_block_elements_list_items_and_heading_levels(self) -> None:
        page = self.read("""
            <title>Map</title><body>North<div>Hill<p>Lake</p>Port</div>East
            <ul><li>Top<li>Bottom</ul><ol><li>Next</li></ol>
            <section>West<hr>South</section>
            <h1>A</h1><h2>B</h2><h3>C</h3><h4>D</h4><h5>E</h5><h6>F</h6>End
        """)
        self.assertEqual(page.blocks, (
            Heading("Map", 0),
            *(Paragraph(word) for word in ("North", "Hill", "Lake", "Port", "East", "Top",
                                         "Bottom", "Next", "West", "South")),
            *(Heading(letter, level) for level, letter in enumerate("ABCDEF", 1)),
            Paragraph("End"),
        ))
        self.assertEqual(page.counts, Closing(headings=7, paragraphs=11))

    def test_breaks_source_lines_references_and_preformatted_indentation(self) -> None:
        page = self.read(
            "<p>  North \t dock <br> <br/> Cafe&#x301;   west </p>"
            "<p>  North\r\n  dock\n east </p>"
            "<pre>\r\n  North  dock\t \r\t \n\t\tCafe\u0301 \r\n<br>  East\tgate  </pre>"
            "<table><tr><td>  North<br>  dock\n west </td><td>A &amp; B</td></tr></table>"
        )
        self.assertEqual(page.blocks, (
            Paragraph("North dock\nCafé west"),
            Paragraph("North dock east"),
            Paragraph("  North  dock\n  Café\n  East gate", True),
            Row(("North dock west", "A & B")),
        ))

    def test_only_html_space_folds_or_trims(self) -> None:
        page = self.read(
            "<p> &nbsp; </p><p> \u2003Dock\u00a0\u00a0east\u2003 </p>"
            "<pre>  North\t  dock \u2003   </pre><p>East\x01gate\x85end</p>"
            "<table><tr><td>&nbsp;</td><td></td></tr></table>"
        )
        self.assertEqual(page.blocks, (
            Paragraph("\u00a0"), Paragraph("\u2003Dock\u00a0\u00a0east\u2003"),
            Paragraph("  North   dock \u2003", True), Paragraph("East gate end"), Row(("\u00a0", "")),
        ))

    def test_inline_boundaries_do_not_split_words_and_image_alternatives_stay_in_place(self) -> None:
        page = self.read(
            '<p>Caf<b>e</b>&#769; at <img src="https://image.invalid/" alt="A &amp; B"> pier'
            '<img><img alt=""><img alt="!"></p>'
        )
        self.assertEqual(page.blocks, (Paragraph("Café at A & B pier!"),))
        self.assertEqual(page.counts, Closing(paragraphs=1, images=4))

    def test_link_words_then_allowed_addresses_once(self) -> None:
        page = self.read("""
            <a href=" https://north.invalid/?a=1&amp;b=2 ">North <em>dock</em></a>,
            <a href="HTTP://east.invalid">East</a> <a href="mailto:west@example.invalid">West</a>
            <a href="https://same.invalid"> https://<strong>same.invalid</strong> </a>
            <a href="mailto:box@example.invalid">mailto:box@example.invalid</a>
            <a href="https://pic.invalid"><img alt="Pier"></a>
        """)
        self.assertEqual(page.blocks, (Paragraph(
            "North dock <https://north.invalid/?a=1&b=2>, East <HTTP://east.invalid> "
            "West <mailto:west@example.invalid> https://same.invalid mailto:box@example.invalid Pier <https://pic.invalid>"
        ),))
        self.assertEqual(page.counts, Closing(paragraphs=1, links=6, addresses_written=4, images=1))

    def test_link_around_a_heading_and_unclosed_link_keep_the_address_after_the_words(self) -> None:
        page = self.read(
            '<a href="https://pier.invalid/">\n  <h2>Pier</h2></a>'
            '<p><a href="http://bay.invalid">Bay'
        )
        self.assertEqual(page.blocks, (
            Heading("Pier <https://pier.invalid/>", 2), Paragraph("Bay <http://bay.invalid>"),
        ))
        self.assertEqual(page.counts, Closing(headings=1, paragraphs=1, links=2, addresses_written=2))

    def test_other_addresses_leave_only_the_words(self) -> None:
        targets = (
            "local.html", "#fragment", "//host.invalid", "file:///invented", "javascript:invented()",
            "ftp://host.invalid", "data:text/plain,private", "\u00a0https://host.invalid/",
        )
        page = self.read(" ".join(f'<a href="{address}">Dock</a>' for address in targets))
        self.assertEqual(page.blocks, (Paragraph(" ".join(["Dock"] * len(targets))),))
        self.assertEqual(page.counts, Closing(paragraphs=1, links=len(targets)))

    def test_data_rows_keep_cell_positions_and_flatten_cell_blocks(self) -> None:
        page = self.read("""
            <table><caption>Inventory</caption>
              <thead><tr><th>Name<th>Count<th></tr></thead>
              <tbody><tr><td><p>Blue<br>dock</p><p>east</p><td>7<td>
              <tr><td> <td></td></tr><tr><td/><td>A&nbsp;B<td>9</table>
        """)
        self.assertEqual(page.blocks, (
            Paragraph("Inventory"), Row(("Name", "Count", "")),
            Row(("Blue dock east", "7", "")), Row(("", "A\u00a0B", "9")),
        ))
        self.assertEqual(page.counts, Closing(paragraphs=1, rows=3))

    def test_a_nested_table_turns_even_the_previous_rows_into_ordered_layout_blocks(self) -> None:
        page = self.read("""
            <table><tr><td><h3>Plan</h3>Prior<td>Right</tr>
              <tr><td>Before<table><tr><td>Item<td>7</table>After
              <td>Other<table><tr><td>More</table>End</table>
            <p>Outside</p>
        """)
        self.assertEqual(page.blocks, (
            Heading("Plan", 3), Paragraph("Prior"), Paragraph("Right"), Paragraph("Before"),
            Row(("Item", "7")), Paragraph("After"), Paragraph("Other"), Row(("More",)),
            Paragraph("End"), Paragraph("Outside"),
        ))
        self.assertEqual(page.counts, Closing(headings=1, paragraphs=7, rows=2, layout_tables=1))

    def test_open_tables_and_tags_are_read_up_to_the_end(self) -> None:
        for source, blocks in (
            ("<table><tr><th>North<th>East<tr><td>A<td>B", (Row(("North", "East")), Row(("A", "B")))),
            ("<table><tr><td>Start<table><tr><td>End", (Paragraph("Start"), Row(("End",)))),
            ("<html><body><p>One <i>two<p>Three &amp; four", (Paragraph("One two"), Paragraph("Three & four"))),
            ("<h4>North<div>East</bad>", (Heading("North", 4), Paragraph("East"))),
            ("<p>Visible<script>private", (Paragraph("Visible"),)),
            ("<p>Visible<!-- private", (Paragraph("Visible"),)),
        ):
            with self.subTest(source=source):
                self.assertEqual(self.read(source).blocks, blocks)

    def test_no_text_refuses_empty(self) -> None:
        for source in (
            b"", b"<html> \n\t </html>", b"<script>private</script>", b"<img src=private>",
            b"<head><title> </title><noscript>private</noscript></head>", b"<table><tr><td> \t<td></table>", b"<template>private</template>",
        ):
            with self.subTest(source=source), self.assertRaises(ReaderRefusal) as raised:
                self.read(source)
            self.assertEqual(raised.exception.reason, "empty")
            self.assertFalse(self.output.exists())

    def test_unsettled_bytes_refuse_without_content(self) -> None:
        for source in (b"private\x00", codecs.BOM_UTF8 + b"private\xff", codecs.BOM_UTF16_LE + b"x"):
            with self.subTest(source=source), self.assertRaises(ReaderRefusal) as raised:
                self.read(source)
            self.assertEqual(raised.exception.reason, "undecodable")
            self.assertNotIn("private", repr(raised.exception))
            self.assertFalse(self.output.exists())

    def test_the_last_byte_fits_and_overflow_removes_partial_output(self) -> None:
        self.read("<h1>Invented café</h1><p>Second</p>")
        wire = self.output.read_bytes()
        for ceiling in (len(wire), len(wire) - 1):
            with self.subTest(ceiling=ceiling):
                if ceiling == len(wire):
                    webpage.read_path(self.source, self.output, Limits(), ceiling_bytes=ceiling)
                    self.assertEqual(self.output.read_bytes(), wire)
                else:
                    with self.assertRaisesRegex(LimitExceeded, "^written$"):
                        webpage.read_path(self.source, self.output, Limits(), ceiling_bytes=ceiling)
                    self.assertFalse(self.output.exists())

    def test_open_table_text_is_bounded_before_the_table_closes(self) -> None:
        self.source.write_bytes(b"<table><tr><td>" + b"invented cell " * 200)
        with self.assertRaisesRegex(LimitExceeded, "^written$"):
            webpage.read_path(self.source, self.output, Limits(), ceiling_bytes=self.source.stat().st_size // 2)
        self.assertFalse(self.output.exists())
