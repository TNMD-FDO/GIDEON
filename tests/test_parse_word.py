"""Stream hand-written Word parts through the registered reader and assemble the wire."""

import io
import json
import subprocess
import sys
import unittest
import zipfile
from dataclasses import asdict, astuple, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.parsers import expat

from parse_type_cases import zip_bytes
from test_parse_service import ROOT, TEST_LIMITS

from gideon.parse import child, docwire, package, word
from gideon.parse.limits import WORD_OUTPUT_BYTES, LimitExceeded, Limits, ReaderRefusal
from gideon.parse.readers import READERS, load_reader
from gideon.turn import citation
from gideon.worker import worddocs
from gideon.worker.pipeline import PIPELINE_VERSION, PIPELINES

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
_MATH = "http://schemas.openxmlformats.org/officeDocument/2006/math"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_MAIN = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"


def _parts(
    body: str, *, main: str = "word/document.xml", content_type: str = _MAIN, styles: str = "",
    namespace: str = _W, relationships: str = _REL, comments: str = "", footnotes: str = "", endnotes: str = "",
) -> dict[str, str]:
    parts = {
        "[Content_Types].xml": f'<Types><Override PartName="/{main}" ContentType="{content_type}"/></Types>',
        "_rels/.rels": f"""<Relationships><Relationship Id="main" Type="{relationships}/officeDocument"
                         Target="{main}"/></Relationships>""",
        main: f'<w:document xmlns:w="{namespace}"><w:body>{body}</w:body></w:document>',
    }
    links = []
    for kind, content in (("styles", styles), ("comments", comments), ("footnotes", footnotes), ("endnotes", endnotes)):
        if content:
            target = f"parts/{kind}-example.xml"
            parts[target] = f'<w:{kind} xmlns:w="{namespace}">{content}</w:{kind}>'
            links.append(f'<Relationship Id="{kind}" Type="{relationships}/{kind}" Target="../{target}"/>')
    if links:
        parent, _, name = main.rpartition("/")
        parts[f"{parent}/_rels/{name}.rels"] = f'<Relationships>{"".join(links)}</Relationships>'
    return parts


def _paragraph(text: str, properties: str = "") -> str:
    return f"<w:p><w:pPr>{properties}</w:pPr><w:r><w:t>{text}</w:t></w:r></w:p>"


def _styled(identifier: str) -> str:
    return _paragraph("Invented " + identifier, f'<w:pStyle w:val="{identifier}"/>')


@dataclass(frozen=True, slots=True)
class WordSentinel:
    author: str = "FICTITIOUS_WORD_AUTHOR_SENTINEL"
    comment: str = "FICTITIOUS_WORD_COMMENT_SENTINEL"
    deleted: str = "FICTITIOUS_WORD_DELETION_SENTINEL"
    style: str = "FICTITIOUS_WORD_STYLE_SENTINEL"
    heading: str = "FICTITIOUS_WORD_HEADING_SENTINEL"

    def payload(self, *, damaged: bool = False) -> bytes:
        styles = f"""<w:style w:type="paragraph" w:styleId="harbor"><w:name w:val="{self.style}"/>
            <w:basedOn w:val="topic"/></w:style>
            <w:style w:type="paragraph" w:styleId="topic"><w:name w:val="heading 1"/></w:style>"""
        body = _paragraph(self.heading, '<w:pStyle w:val="harbor"/>') + f"""
            <w:p><w:r><w:t>Invented pier</w:t></w:r>
              <w:del w:id="4" w:author="{self.author}"><w:r><w:delText>{self.deleted}</w:delText></w:r></w:del>
              <w:r><w:commentReference w:id="6"/></w:r></w:p>"""
        comments = f'<w:comment w:id="6" w:author="{self.author}">{_paragraph(self.comment)}</w:comment>'
        parts = _parts(body, styles=styles, comments=comments)
        if damaged:
            name = "parts/comments-example.xml"
            parts[name] = "<!DOCTYPE w:comments>" + parts[name]
        return zip_bytes(parts)

    def canonical(self) -> str:
        return (
            f"{self.heading}\n\nInvented pier\n[Deleted by {self.author}: {self.deleted}]"
            f"\n[Comment by {self.author}: {self.comment}]"
        )


class Word(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name) / "input"
        self.output = Path(directory.name) / "output"

    def read(self, parts: dict[str, str]) -> docwire.Document:
        self.source.write_bytes(zip_bytes(parts))
        reader = load_reader(READERS["word"])
        self.assertIs(reader, word.read_path)
        reader(self.source, self.output, Limits())
        with self.output.open("rb") as source:
            return docwire.assemble(source, WORD_OUTPUT_BYTES)

    def test_body_without_part_relationships_streams_text_across_runs(self) -> None:
        parts = _parts("""
            <w:p><w:r><w:t>  Cafe</w:t></w:r><w:r><w:t>́</w:t><w:tab/><w:t>invented</w:t>
            <w:br/><w:cr/><w:t>second</w:t><w:cr/><w:t>third  </w:t></w:r></w:p>
            <w:p/><w:p><w:r><w:br/></w:r></w:p>
            <w:p><w:r><w:t>Last.</w:t></w:r></w:p>""")
        with patch.object(package, "XML_BLOCK_BYTES", 3):
            document = self.read(parts)
        self.assertEqual(document.counts, docwire.Closing(paragraphs=2))
        self.assertEqual(document.stories[0].blocks, (
            docwire.Block("paragraph", "Café invented\nsecond\nthird"),
            docwire.Block("paragraph", "Last."),
        ))

    def test_run_elements_author_breaks_and_unwritten_content(self) -> None:
        parts = _parts("""
            <w:p><w:r><w:t>One</w:t><w:tab/><w:t>two</w:t><w:br/><w:t>three</w:t>
              <w:br w:type="page"/><w:t>four</w:t><w:cr/><w:t>non</w:t><w:noBreakHyphen/>
              <w:t>break</w:t><w:softHyphen/><w:t>ing</w:t><w:lastRenderedPageBreak/>
              <w:sym w:font="Invented" w:char="F041"/><w:dayShort/><w:dayLong/><w:monthShort/>
              <w:monthLong/><w:yearShort/><w:yearLong/><w:pgNum/><w:t>!</w:t></w:r></w:p>""")
        document = self.read(parts)
        self.assertEqual(document.stories[0].blocks, (
            docwire.Block("paragraph", "One two\nthree\nfour\nnon-breaking!", symbols=1),
        ))
        self.assertEqual(document.counts, docwire.Closing(paragraphs=1, symbols=1))

    def test_ruby_base_math_and_paragraph_wrappers_stay_in_place(self) -> None:
        document = self.read(_parts(f"""
            <w:p xmlns:m="{_MATH}">
              <w:hyperlink><w:dir><w:bdo><w:r><w:t>Link</w:t></w:r></w:bdo></w:dir></w:hyperlink>
              <w:r><w:tab/><w:ruby>
                <w:rt><w:r><w:t>guide</w:t></w:r></w:rt>
                <w:rubyBase><w:r><w:t>base</w:t></w:r></w:rubyBase>
              </w:ruby><w:tab/></w:r>
              <m:oMath><m:f><m:num><m:r><m:t>x</m:t></m:r></m:num>
                <m:den><m:r><m:t>y</m:t></m:r></m:den></m:f></m:oMath>
              <w:r><w:t>.</w:t></w:r>
            </w:p>
            <m:oMathPara xmlns:m="http://purl.oclc.org/ooxml/officeDocument/math">
              <m:oMath><m:r><m:t>2 + 3</m:t></m:r></m:oMath>
            </m:oMathPara>"""))
        self.assertEqual(document.stories[0].blocks, (
            docwire.Block("paragraph", "Link base xy."), docwire.Block("paragraph", "2 + 3"),
        ))

    def test_page_hints_breaks_cached_field_and_properties_give_no_matter_locator(self) -> None:
        parts = _parts("""
            <w:p><w:r><w:lastRenderedPageBreak/><w:t>Bay</w:t><w:br w:type="page"/><w:t>Dock</w:t></w:r></w:p>
            <w:p><w:pPr><w:pageBreakBefore/></w:pPr><w:r><w:lastRenderedPageBreak/>
              <w:t>Route </w:t><w:fldChar w:fldCharType="begin"/><w:instrText> PAGE </w:instrText>
              <w:fldChar w:fldCharType="separate"/><w:t>47</w:t><w:fldChar w:fldCharType="end"/></w:r></w:p>""")
        parts["docProps/app.xml"] = """<Properties
            xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">
            <Pages>83</Pages></Properties>"""
        parts["_rels/.rels"] = parts["_rels/.rels"].replace("</Relationships>", f"""
            <Relationship Id="properties" Type="{_REL}/extended-properties" Target="docProps/app.xml"/>
            </Relationships>""")
        document = self.read(parts)
        text, sections, anchors, _, _ = worddocs.build(
            document, PIPELINES[PIPELINE_VERSION], len, ceiling_bytes=WORD_OUTPUT_BYTES,
        )
        self.assertEqual(text, "Bay\nDock\n\nRoute 47")
        self.assertEqual([(a.kind, a.label) for a in anchors], [("paragraph", "1"), ("paragraph", "2")])
        for anchor, paragraph in zip(anchors, ("Bay\nDock", "Route 47"), strict=True):
            start = text.index(paragraph)
            self.assertEqual(anchor.attrs, {
                "scheme": "body", "rule": worddocs.PARAGRAPH_RULE, "marks": [], "text": [start, start + len(paragraph)],
            })

        section, = sections
        pages = tuple(
            citation.PageRow(a.label, a.char_start, a.char_end) for a in anchors if a.kind == "reporter_page"
        )
        hit = citation.CitationHit(
            number=1, chunk_id="invented-dock", doc_id="invented-bay", case_name="Invented routes.docx",
            reporter_cites=(), docket=None, court_form=None, decided_date=None, section_type=section.section_type,
            footnote_label=None, authority_tier="matter", precedential="unknown",
            span=citation.CanonicalSpan("invented-dock", "invented-bay", section.char_start, section.char_end, text),
            page_facts=citation.PageFacts(pages, 0, None),
        )
        self.assertEqual(citation.render_citation(hit), "Invented routes.docx [matter] [1]")

    def test_all_paragraphs_deleted_build_only_mark_lines(self) -> None:
        document = self.read(_parts("".join(
            f'<w:p><w:del w:id="{index}"><w:r><w:delText>{value}</w:delText></w:r></w:del></w:p>'
            for index, value in enumerate(("Former pier", "Prior route"))
        )))
        text, _, anchors, _, protected = worddocs.build(
            document, PIPELINES[PIPELINE_VERSION], len, ceiling_bytes=WORD_OUTPUT_BYTES,
        )
        self.assertEqual(text, "[Deleted: Former pier]\n\n[Deleted: Prior route]")
        self.assertEqual([(a.char_start, a.char_end) for a in anchors], list(protected))
        self.assertEqual(len(anchors), 2)
        for anchor in anchors:
            self.assertNotIn("text", anchor.attrs)

    def test_nested_fields_across_paragraphs_and_simple_results(self) -> None:
        document = self.read(_parts("""
            <w:p><w:r><w:t>Start</w:t><w:fldChar w:fldCharType="begin"/>
              <w:instrText>Private instruction</w:instrText><w:t>Instruction</w:t></w:r>
              <w:fldSimple w:instr="invented"><w:r><w:t>Inner cache</w:t></w:r></w:fldSimple>
            </w:p>
            <w:p><w:r><w:fldChar w:fldCharType="begin"/><w:t>Nested instruction</w:t>
              <w:fldChar w:fldCharType="separate"/><w:t>Nested result inside instruction</w:t>
              <w:fldChar w:fldCharType="end"/><w:t>More instruction</w:t></w:r></w:p>
            <w:p><w:r><w:fldChar w:fldCharType="separate"/><w:t>Outer </w:t>
              <w:fldChar w:fldCharType="begin"/><w:t>Instruction in result</w:t>
              <w:fldChar w:fldCharType="separate"/><w:t>inner</w:t><w:fldChar w:fldCharType="end"/>
              <w:t> result</w:t></w:r></w:p>
            <w:p><w:r><w:t>Continued</w:t><w:fldChar w:fldCharType="end"/></w:r>
              <w:fldSimple w:instr="Private"><w:hyperlink><w:r><w:t> simple</w:t></w:r></w:hyperlink></w:fldSimple>
              <w:r><w:instrText>Never text</w:instrText><w:delInstrText>Nor this</w:delInstrText>
                <w:fldChar w:fldCharType="begin"/><w:t>Without result</w:t><w:fldChar w:fldCharType="end"/>
                <w:t>.</w:t></w:r></w:p>"""))
        self.assertEqual(document.stories[0].blocks, (
            docwire.Block("paragraph", "Start"), docwire.Block("paragraph", "Outer inner result"),
            docwire.Block("paragraph", "Continued simple."),
        ))

    def test_document_through_the_registered_reader_and_builder(self) -> None:
        styles = """
            <w:style w:type="paragraph" w:styleId="topic"><w:name w:val="heading 1"/></w:style>
            <w:style w:type="paragraph" w:styleId="point"><w:name w:val="heading 2"/></w:style>"""
        body = """
            <w:p><w:pPr><w:pStyle w:val="topic"/></w:pPr><w:r><w:t>Harbor</w:t></w:r></w:p>
            <w:p><w:r><w:t>The </w:t></w:r>
              <w:del w:id="1" w:author="Example" w:date="2030-06-08T23:15:00-08:00">
                <w:r><w:delText>old </w:delText></w:r><w:r><w:delText>wooden </w:delText></w:r>
              </w:del>
              <w:ins w:id="2"><w:r><w:t>new</w:t></w:r></w:ins><w:r><w:t> </w:t></w:r>
              <w:commentRangeStart w:id="6"/><w:r><w:t>pier</w:t></w:r><w:commentRangeEnd w:id="6"/>
              <w:r><w:commentReference w:id="6"/><w:t>.</w:t></w:r>
            </w:p>
            <w:p><w:pPr><w:pStyle w:val="point"/></w:pPr><w:r><w:t>Routes</w:t></w:r></w:p>
            <w:p><w:moveFrom w:id="3" w:author="Invented"><w:r><w:t>West</w:t></w:r></w:moveFrom>
              <w:r><w:t>East</w:t><w:footnoteReference w:id="8"/><w:t> then </w:t></w:r>
              <w:moveTo w:id="4"><w:r><w:t>West</w:t></w:r></w:moveTo>
            </w:p>
            <w:tbl><w:tr><w:tc><w:p><w:r><w:t>Dock</w:t></w:r></w:p></w:tc>
              <w:tc><w:p><w:r><w:t>Two</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"""
        comments = f"""<w:comment w:id="6" w:author="Reviewer" w:date="2031-01-02T03:00:00Z">
            {_paragraph("Check the tide.")}</w:comment>"""
        footnotes = f'<w:footnote w:id="8">{_paragraph("By the lighthouse.")}</w:footnote>'
        document = self.read(_parts(body, styles=styles, comments=comments, footnotes=footnotes))
        text, sections, anchors, counts, protected = worddocs.build(
            document, PIPELINES[PIPELINE_VERSION], len, ceiling_bytes=WORD_OUTPUT_BYTES,
        )
        deleted = "[Deleted by Example, 2030-06-08: old wooden]"
        comment = "[Comment by Reviewer, 2031-01-02: Check the tide.]"
        source = "[Moved from here by Invented: West]"
        self.assertEqual(text, (
            f"Harbor\n\nThe new pier.\n{deleted}\n{comment}\n\nRoutes\n\nEast then West\n{source}\n\nDock\tTwo"
            "\n\nBy the lighthouse."
        ))
        self.assertEqual([section.section_type for section in sections], ["body", "body", "table", "footnote"])
        self.assertEqual([a.kind for a in anchors], ["paragraph"] * 6)
        self.assertEqual([a.attrs.get("level") for a in anchors], [1, None, 2, None, None, None])
        self.assertEqual(tuple(text[start:end] for start, end in protected), (deleted, comment, source))
        self.assertEqual(text[sections[-1].char_start:sections[-1].char_end], "By the lighthouse.")
        self.assertEqual(anchors[-1].attrs["ref"], text.index("East") + len("East"))
        self.assertEqual(text.count("old wooden"), 1)
        start = anchors[1].char_start
        self.assertEqual(anchors[1].attrs["marks"], [
            {"kind": "deleted", "range": list(protected[0]), "offset": start + len("The ")},
            {"kind": "comment", "range": list(protected[1]), "offset": start + len("The new "),
             "end": start + len("The new pier")},
        ])
        self.assertEqual(anchors[3].attrs["marks"], [
            {"kind": "moved", "range": list(protected[2]), "offset": anchors[3].char_start},
        ])
        for anchor, name, expected in ((anchors[1], "inserted", "new"), (anchors[3], "moved", "West")):
            ranges = anchor.attrs[name]
            assert isinstance(ranges, list)
            current_range, = ranges
            assert isinstance(current_range, list)
            left, right = current_range
            assert isinstance(left, int) and isinstance(right, int)
            self.assertEqual(text[left:right], expected)
        self.assertEqual(dict(counts)["deletions"], 1)
        self.assertEqual(dict(counts)["moves"], 1)
        self.assertEqual(dict(counts)["comments"], 1)
        self.assertEqual(dict(counts)["footnotes"], 1)

    def test_comment_ranges_and_note_points_follow_normalized_text(self) -> None:
        body = """
            <w:p><w:r><w:t>   </w:t></w:r><w:commentRangeStart w:id="2"/>
              <w:r><w:t>Cafe\u0301</w:t><w:footnoteReference w:id="7"/></w:r>
              <w:commentRangeEnd w:id="2"/><w:r><w:t> open</w:t><w:commentReference w:id="2"/></w:r>
              <w:commentRangeStart w:id="3"/><w:r><w:t> late</w:t></w:r></w:p>
            <w:p><w:r><w:t>Next</w:t></w:r><w:commentRangeEnd w:id="3"/>
              <w:r><w:commentReference w:id="3"/><w:commentReference w:id="4"/><w:t> day</w:t></w:r></w:p>"""
        comments = f"""
            <w:comment w:id="2"><w:p><w:r><w:t>First</w:t><w:br/><w:t>line</w:t>
              <w:footnoteReference w:id="99"/></w:r></w:p>
              <w:tbl><w:tr><w:tc>{_paragraph("Left")}</w:tc><w:tc>{_paragraph("Right")}</w:tc></w:tr></w:tbl>
              {_paragraph("Last")}</w:comment>
            <w:comment w:id="3">{_paragraph("Across blocks")}</w:comment>
            <w:comment w:id="4">{_paragraph("Point")}</w:comment>"""
        footnotes = f'<w:footnote w:id="7">{_paragraph("Hours")}</w:footnote>'
        document = self.read(_parts(body, comments=comments, footnotes=footnotes))
        first, second = document.stories[0].blocks
        self.assertEqual(first.text, "Café open late")
        self.assertEqual(first.marks, (
            docwire.Mark("comment", "First line Left Right Last", 0, end=4),
            docwire.Mark("comment", "Across blocks", len("Café open")),
        ))
        self.assertEqual(first.references, (docwire.Reference("footnotes", 1, len("Café")),))
        self.assertEqual(second.marks, (docwire.Mark("comment", "Point", len("Next")),))
        text, _, anchors, _, protected = worddocs.build(
            document, PIPELINES[PIPELINE_VERSION], len, ceiling_bytes=WORD_OUTPUT_BYTES,
        )
        ref = anchors[-1].attrs["ref"]
        assert isinstance(ref, int)
        self.assertEqual(text[:ref], "Café")
        self.assertEqual([text[a:b] for a, b in protected], [
            "[Comment: First line Left Right Last]", "[Comment: Across blocks]", "[Comment: Point]",
        ])

    def test_comment_range_can_start_before_a_paragraph_and_span_cells_in_one_row(self) -> None:
        body = """
            <w:commentRangeStart w:id="1"/><w:p><w:r><w:t>Intro</w:t></w:r><w:commentRangeEnd w:id="1"/></w:p>
            <w:tbl><w:tr>
              <w:tc><w:p><w:r><w:t>A </w:t></w:r><w:commentRangeStart w:id="2"/>
                <w:r><w:t>red</w:t></w:r></w:p></w:tc>
              <w:tc><w:p><w:r><w:t>boat</w:t></w:r><w:commentRangeEnd w:id="2"/>
                <w:r><w:t> here</w:t></w:r></w:p></w:tc>
            </w:tr></w:tbl>"""
        comments = f"""
            <w:comment w:id="1">{_paragraph("Opening")}</w:comment>
            <w:comment w:id="2">{_paragraph("Across")}</w:comment>"""
        document = self.read(_parts(body, comments=comments))
        text, _, anchors, _, _ = worddocs.build(
            document, PIPELINES[PIPELINE_VERSION], len, ceiling_bytes=WORD_OUTPUT_BYTES,
        )
        for anchor, expected in zip(anchors, ("Intro", "red\tboat"), strict=True):
            marks = anchor.attrs["marks"]
            assert isinstance(marks, list)
            mark, = marks
            assert isinstance(mark, dict)
            start, end = mark["offset"], mark["end"]
            assert isinstance(start, int) and isinstance(end, int)
            self.assertEqual(text[start:end], expected)

    def test_each_unreferenced_comment_with_words_rides_the_last_block(self) -> None:
        comments = "".join(
            f'<w:comment w:id="{number}">{_paragraph(value)}</w:comment>'
            for number, value in enumerate(("One", "   ", "Two", "Three"))
        )
        document = self.read(_parts(_paragraph("Earlier") + _paragraph("Last"), comments=comments))
        earlier, last = document.stories[0].blocks
        self.assertEqual(earlier.marks, ())
        self.assertEqual(last.marks, tuple(
            docwire.Mark("comment", value, len("Last"), unreferenced=True) for value in ("One", "Two", "Three")
        ))
        self.assertEqual(document.counts.comments, 3)
        self.assertEqual(document.counts.unreferenced_comments, 3)

    def test_a_comment_in_a_footnote_marks_the_footnote_never_the_body(self) -> None:
        body = '<w:p><w:r><w:t>Claim</w:t><w:footnoteReference w:id="5"/></w:r></w:p>' + _paragraph("Last")
        footnotes = """<w:footnote w:id="5"><w:p><w:r><w:t>Source </w:t></w:r><w:commentRangeStart w:id="7"/>
            <w:r><w:t>page</w:t></w:r><w:commentRangeEnd w:id="7"/></w:p></w:footnote>"""
        comments = f'<w:comment w:id="7" w:author="Invented Reviewer">{_paragraph("Check it")}</w:comment>'
        document = self.read(_parts(body, footnotes=footnotes, comments=comments))
        body_story, notes = document.stories
        self.assertEqual([block.marks for block in body_story.blocks], [(), ()])
        note, = notes.blocks
        self.assertEqual(note.text, "Source page")
        mark, = note.marks
        self.assertEqual((mark.kind, mark.text, mark.author, mark.unreferenced), ("comment", "Check it", "Invented Reviewer", False))
        self.assertEqual(note.text[mark.offset:mark.end], "page")
        self.assertEqual(document.counts.unreferenced_comments, 0)

    def test_a_deletion_around_a_text_box_deletes_the_box_words(self) -> None:
        body = """<w:p><w:r><w:t>Kept</w:t></w:r><w:del w:id="1" w:author="Invented Editor">
            <w:r><w:drawing><w:txbxContent><w:p><w:r><w:delText>Withdrawn aside</w:delText></w:r></w:p>
            </w:txbxContent></w:drawing></w:r></w:del></w:p>
            <w:p><w:ins w:id="2" w:author="Invented Editor"><w:r><w:drawing><w:txbxContent>
            <w:p><w:r><w:t>Added aside</w:t></w:r></w:p></w:txbxContent></w:drawing></w:r></w:ins></w:p>"""
        document = self.read(_parts(body))
        kept, withdrawn, added = document.stories[0].blocks
        self.assertEqual(kept.text, "Kept")
        self.assertTrue(withdrawn.textbox)
        self.assertEqual(withdrawn.text, "")
        mark, = withdrawn.marks
        self.assertEqual((mark.kind, mark.text, mark.author), ("deleted", "Withdrawn aside", "Invented Editor"))
        self.assertTrue(added.textbox)
        self.assertEqual([added.text[a:b] for a, b in added.inserted], ["Added aside"])

    def test_notes_follow_first_reference_then_part_order_with_independent_ordinals(self) -> None:
        body = """
            <w:p><w:r><w:t>Start</w:t><w:footnoteReference w:id="8"/><w:endnoteReference w:id="8"/>
                <w:drawing><w:txbxContent><w:p><w:r><w:endnoteReference w:id="90"/></w:r></w:p></w:txbxContent>
                </w:drawing></w:r></w:p>
            <w:tbl><w:tr><w:tc><w:p><w:r><w:t>One</w:t></w:r></w:p></w:tc>
              <w:tc><w:p><w:r><w:t>Two</w:t><w:footnoteReference w:id="2"/>
              <w:footnoteReference w:id="8"/></w:r></w:p></w:tc></w:tr></w:tbl>"""
        footnotes = f"""
            <w:footnote w:id="0" w:type="separator">{_paragraph("Skip")}</w:footnote>
            <w:footnote w:id="1">{_paragraph("Unused")}</w:footnote>
            <w:footnote w:id="2" w:type="normal">{_paragraph("Later")}</w:footnote>
            <w:footnote w:id="8">{_paragraph("First")}{_paragraph("More")}</w:footnote>"""
        endnotes = f"""
            <w:endnote w:id="3" w:type="continuationSeparator">{_paragraph("Skip")}</w:endnote>
            <w:endnote w:id="8">{_paragraph("Finally")}</w:endnote>"""
        document = self.read(_parts(body, footnotes=footnotes, endnotes=endnotes))
        body_story, feet, ends = document.stories
        self.assertEqual(body_story.blocks[0].references, (
            docwire.Reference("footnotes", 1, 5), docwire.Reference("endnotes", 1, 5),
        ))
        self.assertEqual(body_story.blocks[1].references, (
            docwire.Reference("footnotes", 2, len("One\tTwo")), docwire.Reference("footnotes", 1, len("One\tTwo")),
        ))
        self.assertEqual([(b.ordinal, b.text) for b in feet.blocks], [
            (1, "First"), (1, "More"), (2, "Later"), (3, "Unused"),
        ])
        self.assertEqual(ends.blocks, (docwire.Block("paragraph", "Finally", ordinal=1),))
        text, _, anchors, _, _ = worddocs.build(
            document, PIPELINES[PIPELINE_VERSION], len, ceiling_bytes=WORD_OUTPUT_BYTES,
        )
        self.assertEqual([text[a.char_start:a.char_end] for a in anchors], [
            "Start", "One\tTwo", "First", "More", "Later", "Unused", "Finally",
        ])
        self.assertEqual([a.attrs.get("ref") for a in anchors[2:]], [5, 5, len("Start\n\nOne\tTwo"), None, 5])

    def test_picture_only_footnote_resolves_without_an_empty_section_or_anchor(self) -> None:
        body = '<w:p><w:r><w:t>Here</w:t><w:footnoteReference w:id="5"/></w:r></w:p>'
        picture = '<w:footnote w:id="5"><w:p><w:r><w:footnoteRef/><w:drawing/></w:r></w:p></w:footnote>'
        for other in ("", f'<w:footnote w:id="9">{_paragraph("Extra")}</w:footnote>'):
            with self.subTest(other=other):
                document = self.read(_parts(body, footnotes=picture + other))
                main, notes = document.stories
                self.assertEqual(main.blocks[0].references, (docwire.Reference("footnotes", 1, 4),))
                self.assertEqual(notes.end, docwire.StoryEnd(pictures=1, empty_notes=(1,)))
                text, sections, anchors, counts, _ = worddocs.build(
                    document, PIPELINES[PIPELINE_VERSION], len, ceiling_bytes=WORD_OUTPUT_BYTES,
                )
                self.assertEqual(dict(counts)["footnotes"], 2 if other else 1)
                self.assertEqual([s.section_type for s in sections], ["body", "footnote"] if other else ["body"])
                self.assertEqual([text[a.char_start:a.char_end] for a in anchors], ["Here", "Extra"] if other else ["Here"])
                self.assertTrue(all(s.char_start < s.char_end for s in sections))

    def test_deletion_wins_in_both_nesting_orders_and_deleted_text_alone_is_a_mark(self) -> None:
        document = self.read(_parts("""
            <w:p><w:ins><w:r><w:t>kept</w:t></w:r>
              <w:del w:id="8" w:author="A"><w:r><w:t>former</w:t></w:r></w:del>
              <w:r><w:t> now</w:t></w:r></w:ins></w:p>
            <w:p><w:del w:author="B"><w:ins><w:r><w:t>also gone</w:t></w:r></w:ins></w:del></w:p>
            <w:p><w:r><w:delText>standing alone</w:delText></w:r></w:p>"""))
        first, second, third = document.stories[0].blocks
        self.assertEqual(first.text, "kept now")
        self.assertEqual([first.text[a:b] for a, b in first.inserted], ["kept", " now"])
        self.assertEqual(first.marks, (docwire.Mark("deleted", "former", len("kept"), "A"),))
        self.assertEqual(second, docwire.Block("paragraph", marks=(docwire.Mark("deleted", "also gone", 0, "B"),)))
        self.assertEqual(third, docwire.Block("paragraph", marks=(docwire.Mark("deleted", "standing alone", 0),)))
        self.assertEqual(document.counts.deletions, 3)

    def test_trim_and_composition_move_revision_boundaries_before_marks_and_ranges(self) -> None:
        parts = _parts("""
            <w:p><w:r><w:t>   </w:t></w:r><w:del w:id="1"><w:r><w:delText>First</w:delText></w:r></w:del>
              <w:r><w:t>e</w:t></w:r><w:del w:id="2"><w:r><w:delText>Second</w:delText></w:r></w:del>
              <w:ins><w:r><w:t>́x</w:t></w:r></w:ins><w:r><w:br/></w:r>
              <w:moveTo><w:r><w:br/><w:t>🦉  </w:t></w:r></w:moveTo>
              <w:moveFrom><w:r><w:t>Third</w:t></w:r></w:moveFrom>
            </w:p>""")
        with patch.object(package, "XML_BLOCK_BYTES", 2):
            block, = self.read(parts).stories[0].blocks
        self.assertEqual(block.text, "éx\n🦉")
        self.assertEqual([block.text[a:b] for a, b in block.inserted], ["éx"])
        self.assertEqual([block.text[a:b] for a, b in block.moved], ["🦉"])
        self.assertEqual(block.marks, (
            docwire.Mark("deleted", "First", 0), docwire.Mark("deleted", "Second", 0),
            docwire.Mark("moved", "Third", len(block.text)),
        ))

    def test_deleted_and_moved_paragraph_marks_join_before_normalization(self) -> None:
        for tag in ("del", "moveFrom"):
            with self.subTest(tag=tag):
                mark = f"<w:rPr><w:{tag}/></w:rPr>"
                first = _paragraph("  Caf", mark)
                second = _paragraph("e", mark)
                last = "<w:p><w:ins><w:r><w:t>́ noir </w:t></w:r></w:ins></w:p>"
                document = self.read(_parts(first + second + last + _paragraph("Next")))
                joined, following = document.stories[0].blocks
                self.assertEqual(joined.text, "Café noir")
                self.assertEqual([joined.text[a:b] for a, b in joined.inserted], ["é noir"])
                self.assertEqual(following.text, "Next")

    def test_deleted_rows_follow_the_prior_row_or_the_next_block(self) -> None:
        removed = """<w:tr><w:trPr><w:del w:author="Former" w:date="2021-04-03"/></w:trPr>
            <w:tc><w:p><w:r><w:delText>Left</w:delText></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>Right</w:t></w:r></w:p></w:tc></w:tr>"""
        kept = f"<w:tr><w:tc>{_paragraph('New')}</w:tc><w:tc>{_paragraph('Row')}</w:tc></w:tr>"
        document = self.read(_parts(
            f"<w:tbl>{removed}{kept}{removed}{kept}</w:tbl><w:tbl>{removed}</w:tbl>" + _paragraph("Next")
        ))
        first, second, last = document.stories[0].blocks
        mark = docwire.Mark("deleted", "Left Right", 0, "Former", "2021-04-03")
        self.assertEqual(first.cells, ("New", "Row"))
        self.assertEqual(first.marks, (mark, docwire.Mark(
            "deleted", "Left Right", len("New\tRow"), "Former", "2021-04-03",
        )))
        self.assertEqual(second.cells, first.cells)
        self.assertEqual(second.marks, ())
        self.assertEqual(last, docwire.Block("paragraph", "Next", marks=(mark,)))
        self.assertEqual(document.counts, docwire.Closing(tables=1, rows=2, paragraphs=1, deletions=3))

    def test_cell_changes_count_and_row_ranges_cross_paragraphs_and_cells(self) -> None:
        document = self.read(_parts(f"""
            <w:tbl><w:tr><w:tc><w:tcPr><w:cellDel/></w:tcPr>{_paragraph("Left")}</w:tc>
            <w:tc><w:tcPr><w:cellIns/><w:cellMerge/></w:tcPr>{_paragraph("Part")}
            <w:p><w:ins><w:r><w:t>  café</w:t></w:r></w:ins>
              <w:del><w:r><w:delText>old</w:delText></w:r></w:del>
              <w:moveTo><w:r><w:t> right</w:t></w:r></w:moveTo></w:p></w:tc></w:tr></w:tbl>"""))
        row, = document.stories[0].blocks
        current = "\t".join(row.cells)
        self.assertEqual(current, "Left\tPart café right")
        self.assertEqual([current[a:b] for a, b in row.inserted], ["café"])
        self.assertEqual([current[a:b] for a, b in row.moved], [" right"])
        self.assertEqual(row.marks, (docwire.Mark("deleted", "old", current.index(" right")),))
        self.assertEqual(row.cell_changes, 3)
        self.assertEqual(document.counts.cell_changes, row.cell_changes)

    def test_mark_only_cell_paragraphs_add_no_separator_and_a_nested_row_stays_in_its_cell(self) -> None:
        deleted = '<w:p><w:del><w:r><w:delText>Old</w:delText></w:r></w:del></w:p>'
        nested = f'<w:tbl><w:tr><w:trPr><w:del/></w:trPr><w:tc>{_paragraph("Gone")}</w:tc></w:tr></w:tbl>'
        body = f"""<w:tbl><w:tr><w:tc>{deleted}{deleted}</w:tc>
            <w:tc>{_paragraph("Before")}{nested}{_paragraph("After")}</w:tc></w:tr></w:tbl>"""
        row, = self.read(_parts(body)).stories[0].blocks
        self.assertEqual(row.cells, ("", "Before After"))
        self.assertEqual(row.marks, (
            docwire.Mark("deleted", "Old", 0), docwire.Mark("deleted", "Old", 0),
            docwire.Mark("deleted", "Gone", len("\tBefore")),
        ))

    def test_old_properties_are_opaque_and_coauthor_conflicts_read_as_changes(self) -> None:
        changes = (
            "pPrChange", "rPrChange", "sectPrChange", "tblPrChange", "tblPrExChange",
            "trPrChange", "tcPrChange", "tblGridChange",
        )
        old = "".join(f'<w:{tag}><w:r><w:t>Old</w:t></w:r></w:{tag}>' for tag in changes)
        parts = _parts(f"""
            <w:p xmlns:mc="{_MC}" xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml">
              <w:pPr><w:pPrChange><w:pPr><w:pStyle w:val="old"/></w:pPr></w:pPrChange></w:pPr>
              {old}
              <mc:AlternateContent><mc:Choice Requires="w14">
                <w14:conflictIns><w:r><w:t>Visible</w:t></w:r></w14:conflictIns>
                <w14:conflictDel w:author="Other"><w:r><w:delText>earlier</w:delText></w:r></w14:conflictDel>
              </mc:Choice><mc:Fallback><w:r><w:t>Fallback</w:t></w:r></mc:Fallback></mc:AlternateContent>
            </w:p>""", styles='<w:style w:type="paragraph" w:styleId="old"><w:name w:val="Title"/></w:style>')
        block, = self.read(parts).stories[0].blocks
        self.assertEqual(block.type, "paragraph")
        self.assertEqual(block.text, "Visible")
        self.assertEqual([block.text[a:b] for a, b in block.inserted], ["Visible"])
        self.assertEqual(block.marks, (docwire.Mark("deleted", "earlier", len(block.text), "Other"),))

    def test_piece_boundaries_follow_composition_across_a_field(self) -> None:
        runs = word._Runs()
        runs.append("  e")
        runs.boundary("begin")
        runs.append("Ignored")
        runs.boundary("separate")
        runs.append("\u0301")
        runs.append("x  ")
        runs.boundary("end")
        text, boundaries = runs.compose()
        self.assertEqual(text, "éx")
        self.assertEqual(boundaries, (0, 0, 1, 2))

    def test_first_understood_choice_uses_all_prefixes_in_scope(self) -> None:
        parts = _parts(f"""
            <w:p xmlns:mc="{_MC}" xmlns:alias="{_W}" xmlns:unknown="urn:invented">
              <mc:AlternateContent>
                <mc:Choice Requires="w unknown"><w:r><w:t>Half known</w:t></w:r></mc:Choice>
                <mc:Choice Requires="alias" xmlns:alias="urn:shadow"><w:r><w:t>Shadow</w:t></w:r></mc:Choice>
                <mc:Choice Requires="alias eq" xmlns:eq="{_MATH}"><w:r><w:t>Chosen</w:t></w:r></mc:Choice>
                <mc:Choice Requires="w"><w:r><w:t>Later</w:t></w:r></mc:Choice>
                <mc:Fallback><w:r><w:t>Other</w:t></w:r></mc:Fallback>
              </mc:AlternateContent>
              <unknown:r><w:r><w:t>Unknown subtree</w:t></w:r></unknown:r>
              <w:r><w:t> once.</w:t></w:r>
            </w:p>""")
        self.assertEqual(self.read(parts).stories[0].blocks, (docwire.Block("paragraph", "Chosen once."),))

    def test_fallback_at_block_and_run_level_and_no_matching_branch(self) -> None:
        document = self.read(_parts(f"""
            <mc:AlternateContent xmlns:mc="{_MC}" xmlns:ext="urn:extension">
              <mc:Choice Requires="ext">{_paragraph("Decoy")}</mc:Choice>
              <mc:Fallback><w:p><w:r><w:t>Fallback</w:t>
                <mc:AlternateContent>
                  <mc:Choice Requires="missing"><w:t>Lost</w:t></mc:Choice>
                  <mc:Fallback><w:t> run</w:t></mc:Fallback>
                </mc:AlternateContent>
                <mc:AlternateContent><mc:Choice Requires="ext"><w:t>Neither</w:t></mc:Choice></mc:AlternateContent>
              </w:r></w:p></mc:Fallback>
            </mc:AlternateContent>"""))
        self.assertEqual(document.stories[0].blocks, (docwire.Block("paragraph", "Fallback run"),))

    def test_object_and_symbol_counts_follow_the_block_or_the_story_end(self) -> None:
        picture = "<w:p><w:r><w:drawing><w:t>Decoy</w:t></w:drawing></w:r></w:p>"
        symbol = '<w:p><w:r><w:sym w:font="Invented" w:char="F042"/></w:r></w:p>'
        body = _paragraph("First") + picture + symbol + _paragraph("Last")
        for tag in ("drawing", "object", "pict", "contentPart"):
            with self.subTest(tag=tag):
                document = self.read(_parts(body.replace("w:drawing", "w:" + tag)))
                self.assertEqual(document.stories[0].blocks, (
                    docwire.Block("paragraph", "First"), docwire.Block("paragraph", "Last"),
                ))
                self.assertEqual(document.stories[0].end, docwire.StoryEnd(pictures=1, symbols=1))
                self.assertEqual(document.counts, docwire.Closing(paragraphs=2, pictures=1, symbols=1))

    def test_row_holds_the_cells_picture_and_symbol_counts(self) -> None:
        paragraph = "<w:p><w:r><w:t>Caption</w:t><w:drawing/><w:pict/><w:sym/></w:r></w:p>"
        document = self.read(_parts(f"<w:tbl><w:tr><w:tc>{paragraph}</w:tc></w:tr></w:tbl>"))
        self.assertEqual(document.stories[0].blocks, (
            docwire.Block("row", table=1, row=1, cells=("Caption",), pictures=2, symbols=1),
        ))
        self.assertEqual(document.stories[0].end, docwire.StoryEnd())
        self.assertEqual(document.counts, docwire.Closing(tables=1, rows=1, pictures=2, symbols=1))

    def test_empty_story_is_omitted_but_counts_and_marks_each_open_one(self) -> None:
        wire = io.BytesIO()
        writer = docwire.DocumentWriter(wire, WORD_OUTPUT_BYTES)
        writer.write(docwire.Header())
        stories = word._Stories(writer)
        with zipfile.ZipFile(io.BytesIO(zip_bytes(_parts("<w:p/>")))) as archive:
            word._document(package.Package(archive), stories)
        self.assertEqual(stories.blocks, 0)
        stories.write(docwire.Story("footnotes"))
        stories.write(docwire.StoryEnd(symbols=1))
        stories.write(docwire.Story("furniture"))
        marked = docwire.Block("paragraph", marks=(docwire.Mark("deleted", "Former", 0),))
        stories.write(marked)
        stories.write(docwire.StoryEnd())
        self.assertEqual(stories.blocks, 1)
        writer.write(writer.closing())
        wire.seek(0)
        document = docwire.assemble(wire, WORD_OUTPUT_BYTES)
        self.assertEqual(document.stories, (
            docwire.StoryBlocks("footnotes", (), docwire.StoryEnd(symbols=1)),
            docwire.StoryBlocks("furniture", (marked,), docwire.StoryEnd()),
        ))

    def test_primary_names_parents_default_and_outline_only(self) -> None:
        styles = """
            <w:style w:type="paragraph" w:styleId="custom"><w:basedOn w:val="Überschrift"/></w:style>
            <w:style w:type="paragraph" w:styleId="Überschrift"><w:name w:val="HeAdInG 3"/></w:style>
            <w:style w:type="paragraph" w:styleId="a" w:default="1"><w:name w:val="TITLE"/></w:style>
            <w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="Invented clause"/>
              <w:pPr><w:outlineLvl w:val="2"/></w:pPr></w:style>
            <w:style w:type="paragraph" w:styleId="b"><w:basedOn w:val="c"/></w:style>
            <w:style w:type="paragraph" w:styleId="c"><w:basedOn w:val="b"/></w:style>
            <w:style w:type="paragraph" w:styleId="d"><w:name w:val="heading 9"/></w:style>
            <w:style w:type="paragraph" w:styleId="e"><w:name w:val="heading 10"/></w:style>
            <w:style w:type="paragraph" w:styleId="f"><w:name w:val="TİTLE"/></w:style>"""
        body = _paragraph("Default") + "".join(
            _styled(key) for key in ("Überschrift", "custom", "Heading1", "b", "d", "e", "f", "Heading2")
        )
        document = self.read(_parts(body, styles=styles))
        self.assertEqual(document.stories[0].blocks, (
            docwire.Block("heading", "Default", level=0),
            docwire.Block("heading", "Invented Überschrift", level=3),
            docwire.Block("heading", "Invented custom", level=3),
            docwire.Block("paragraph", "Invented Heading1", outline_only=True),
            docwire.Block("paragraph", "Invented b"),
            docwire.Block("heading", "Invented d", level=9),
            docwire.Block("paragraph", "Invented e"),
            docwire.Block("paragraph", "Invented f"),
            docwire.Block("paragraph", "Invented Heading2"),
        ))
        self.assertEqual(document.counts, docwire.Closing(headings=4, paragraphs=5, outline_only=1))

    def test_direct_outline_without_style(self) -> None:
        document = self.read(_parts(_paragraph("Clause", '<w:outlineLvl w:val="0"/>')
                                    + _paragraph("Body", '<w:outlineLvl w:val="9"/>')))
        self.assertEqual(document.stories[0].blocks, (
            docwire.Block("paragraph", "Clause", outline_only=True), docwire.Block("paragraph", "Body"),
        ))

    def test_nested_table_flattened_inside_its_cell(self) -> None:
        body = f"""
            <w:tbl><w:tr><w:tc>{_paragraph("First")}{_paragraph("second")}
              <w:tbl><w:tr><w:tc>{_paragraph("inner")}</w:tc><w:tc>{_paragraph("inside")}</w:tc></w:tr></w:tbl>
              {_paragraph("after")}</w:tc><w:tc/><w:tc>{_paragraph("end")}</w:tc></w:tr>
              <w:tr><w:tc/></w:tr><w:tr><w:tc>{_paragraph("Third")}</w:tc></w:tr></w:tbl>
            <w:tbl><w:tr><w:tc>{_paragraph("Another")}</w:tc></w:tr></w:tbl>"""
        document = self.read(_parts(body))
        self.assertEqual(document.stories[0].blocks, (
            docwire.Block("row", table=1, row=1, cells=("First second inner inside after", "", "end"), nested_tables=1),
            docwire.Block("row", table=1, row=3, cells=("Third",)),
            docwire.Block("row", table=2, row=1, cells=("Another",)),
        ))
        self.assertEqual(document.counts, docwire.Closing(tables=2, rows=3, nested_tables=1))

    def test_wrappers_at_both_levels_and_skipped_subtrees(self) -> None:
        parts = _parts("""
            <w:customXml><w:smartTag><w:sdt><w:sdtPr><w:p><w:r><w:t>Skip</w:t></w:r></w:p></w:sdtPr>
              <w:sdtContent><w:p><w:r><w:t>One</w:t></w:r>
                <w:sdt><w:sdtContent><w:customXml><w:smartTag><w:r><w:t> two</w:t></w:r></w:smartTag>
                </w:customXml></w:sdtContent></w:sdt><w:r><w:t> three</w:t></w:r>
                <x:r xmlns:x="urn:invented"><w:r><w:t>Ignored</w:t></w:r></x:r>
              </w:p></w:sdtContent></w:sdt></w:smartTag></w:customXml>
            <w:p><w:r><w:t>Four</w:t><w:object><w:t>Ignored</w:t></w:object></w:r></w:p>""")
        self.assertEqual(self.read(parts).stories[0].blocks, (
            docwire.Block("paragraph", "One two three"), docwire.Block("paragraph", "Four", pictures=1),
        ))

    def test_text_boxes_follow_the_anchor_once_in_the_selected_branch(self) -> None:
        body = f"""
            <w:p xmlns:mc="{_MC}" xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
                 xmlns:v="urn:schemas-microsoft-com:vml" xmlns:x="urn:example">
              <w:r><w:t>Before</w:t><mc:AlternateContent>
                <mc:Choice Requires="wps"><w:drawing><x:wrapper><wps:txbx><w:txbxContent>
                  {_paragraph("Choice")}<w:p><w:r><w:t>Second</w:t><w:footnoteReference w:id="4"/></w:r></w:p>
                </w:txbxContent></wps:txbx></x:wrapper></w:drawing></mc:Choice>
                <mc:Fallback><w:pict><v:textbox><w:txbxContent>{_paragraph("Fallback")}</w:txbxContent>
                  </v:textbox></w:pict></mc:Fallback>
              </mc:AlternateContent><w:t> after</w:t></w:r>
            </w:p>{_paragraph("Next")}"""
        for requires, expected in (("wps", ["Choice", "Second"]), ("x", ["Fallback"])):
            with self.subTest(requires=requires):
                document = self.read(_parts(body.replace('Requires="wps"', f'Requires="{requires}"')))
                blocks = document.stories[0].blocks
                self.assertEqual([b.text for b in blocks], ["Before after", *expected, "Next"])
                self.assertEqual([b.text for b in blocks if b.textbox], expected)
                self.assertEqual(document.counts.textboxes, len(expected))
                self.assertEqual(document.counts.pictures, 0)

    def test_box_in_cell_follows_whole_row_and_picture_in_same_drawing_counts(self) -> None:
        body = f"""
            <w:tbl><w:tr><w:tc><w:p><w:r><w:t>Left</w:t><w:drawing xmlns:a="urn:example">
              <a:pic/><a:txbx><w:txbxContent>{_paragraph("Aside")}</w:txbxContent></a:txbx>
            </w:drawing></w:r></w:p></w:tc><w:tc>{_paragraph("Right")}</w:tc></w:tr></w:tbl>"""
        document = self.read(_parts(body))
        self.assertEqual(document.stories[0].blocks, (
            docwire.Block("row", cells=("Left", "Right"), table=1, row=1, pictures=1),
            docwire.Block("paragraph", "Aside", textbox=True),
        ))

    def test_hidden_toggles_direct_overrides_and_normalized_ranges(self) -> None:
        styles = """
            <w:style w:type="paragraph" w:styleId="base"><w:rPr><w:vanish/></w:rPr></w:style>
            <w:style w:type="paragraph" w:styleId="child"><w:basedOn w:val="base"/></w:style>
            <w:style w:type="character" w:styleId="flip"><w:rPr><w:vanish w:val="on"/></w:rPr></w:style>
            <w:style w:type="table" w:styleId="table"><w:rPr><w:vanish/></w:rPr></w:style>"""
        body = """
            <w:p><w:r><w:rPr><w:vanish/></w:rPr><w:t>  Cafe\u0301</w:t></w:r>
              <w:r><w:t> open </w:t></w:r><w:r><w:rPr><w:rStyle w:val="flip"/></w:rPr><w:t>late </w:t></w:r></w:p>
            <w:p><w:pPr><w:pStyle w:val="child"/></w:pPr><w:r><w:t>Secret</w:t></w:r>
              <w:r><w:rPr><w:rStyle w:val="flip"/></w:rPr><w:t> shown</w:t></w:r>
              <w:r><w:rPr><w:vanish w:val="0"/></w:rPr><w:t> also shown</w:t></w:r></w:p>
            <w:tbl><w:tblPr><w:tblStyle w:val="table"/></w:tblPr><w:tr>
              <w:tc><w:p><w:r><w:t>Left</w:t></w:r></w:p></w:tc>
              <w:tc><w:p><w:r><w:rPr><w:vanish/></w:rPr><w:t>Right</w:t></w:r></w:p></w:tc>
            </w:tr></w:tbl>"""
        document = self.read(_parts(body, styles=styles))
        text, _, anchors, _, _ = worddocs.build(
            document, PIPELINES[PIPELINE_VERSION], len, ceiling_bytes=WORD_OUTPUT_BYTES,
        )
        self.assertEqual(text, "Café open late\n\nSecret shown also shown\n\nLeft\tRight")
        for anchor, expected in zip(anchors, (["Café", "late"], ["Secret"], ["Right"]), strict=True):
            ranges = anchor.attrs["hidden"]
            assert isinstance(ranges, list)
            found = []
            for span in ranges:
                assert isinstance(span, list)
                left, right = span
                assert isinstance(left, int) and isinstance(right, int)
                found.append(text[left:right])
            self.assertEqual(found, expected)

    def test_document_default_hidden_and_style_toggle(self) -> None:
        styles = """
            <w:docDefaults><w:rPrDefault><w:rPr><w:vanish/></w:rPr></w:rPrDefault></w:docDefaults>
            <w:style w:styleId="flip"><w:rPr><w:vanish/></w:rPr></w:style>"""
        document = self.read(_parts(_paragraph("Default") + _styled("flip"), styles=styles))
        first, second = document.stories[0].blocks
        self.assertEqual([first.text[a:b] for a, b in first.hidden], ["Default"])
        self.assertEqual(second.hidden, ())

    def test_hidden_within_one_style_level_is_overridden_never_toggled(self) -> None:
        styles = """
            <w:style w:type="paragraph" w:styleId="base"><w:rPr><w:vanish/></w:rPr></w:style>
            <w:style w:type="paragraph" w:styleId="again"><w:basedOn w:val="base"/><w:rPr><w:vanish/></w:rPr></w:style>
            <w:style w:type="paragraph" w:styleId="off"><w:basedOn w:val="base"/><w:rPr><w:vanish w:val="0"/></w:rPr></w:style>"""
        document = self.read(_parts(_styled("again") + _styled("off"), styles=styles))
        again, off = document.stories[0].blocks
        self.assertEqual([again.text[a:b] for a, b in again.hidden], [again.text])
        self.assertEqual(off.hidden, ())

    def test_numbering_direct_inherited_and_cancelled(self) -> None:
        numbering = '<w:numPr><w:numId w:val="7"/></w:numPr>'
        styles = f"""
            <w:style w:styleId="base"><w:pPr>{numbering}</w:pPr></w:style>
            <w:style w:styleId="child"><w:basedOn w:val="base"/></w:style>"""
        body = _paragraph("Direct", numbering) + _styled("child") + _paragraph(
            "Cancelled", '<w:pStyle w:val="child"/><w:numPr><w:numId w:val="0"/></w:numPr>',
        )
        document = self.read(_parts(body, styles=styles))
        self.assertEqual([(b.text, b.numbered) for b in document.stories[0].blocks], [
            ("Direct", True), ("Invented child", True), ("Cancelled", False),
        ])
        self.assertEqual(document.counts.numbered, 2)

    def test_placeholders_and_unimported_parts_are_only_story_counts(self) -> None:
        body = f"""
            <w:sdt><w:sdtPr><w:showingPlcHdr/></w:sdtPr><w:sdtContent>{_paragraph("Prompt")}</w:sdtContent></w:sdt>
            <w:altChunk/><w:p><w:subDoc/><w:sdt><w:sdtPr><w:showingPlcHdr w:val="false"/></w:sdtPr>
              <w:sdtContent><w:r><w:t>Actual</w:t></w:r></w:sdtContent></w:sdt></w:p>"""
        document = self.read(_parts(body))
        self.assertEqual(document.stories[0].blocks, (docwire.Block("paragraph", "Actual"),))
        self.assertEqual(document.stories[0].end, docwire.StoryEnd(placeholders=1, parts_not_imported=2))

    def test_furniture_follows_notes_in_first_section_reference_order_without_anchors(self) -> None:
        refs = f"""<w:sectPr xmlns:r="{_REL}"><w:footerReference w:type="first" r:id="bottom"/>
            <w:headerReference w:type="even" r:id="top"/></w:sectPr>"""
        body = f"""<w:p><w:pPr>{refs}</w:pPr><w:r><w:t>Main</w:t><w:endnoteReference w:id="1"/></w:r></w:p>
            {refs}"""
        parts = _parts(body, endnotes=f'<w:endnote w:id="1">{_paragraph("Note")}</w:endnote>')
        rels = "word/_rels/document.xml.rels"
        parts[rels] = parts[rels].replace("</Relationships>", f"""
            <Relationship Id="top" Type="{_REL}/header" Target="above.xml"/>
            <Relationship Id="bottom" Type="{_REL}/footer" Target="below.xml"/>
            </Relationships>""")
        parts["word/above.xml"] = f'<w:hdr xmlns:w="{_W}">{_paragraph("Top")}<w:altChunk/></w:hdr>'
        parts["word/below.xml"] = f'<w:ftr xmlns:w="{_W}">{_paragraph("Bottom")}</w:ftr>'
        document = self.read(parts)
        text, sections, anchors, _, _ = worddocs.build(
            document, PIPELINES[PIPELINE_VERSION], len, ceiling_bytes=WORD_OUTPUT_BYTES,
        )
        self.assertEqual(document.stories[-1].end, docwire.StoryEnd(parts_not_imported=1))
        self.assertEqual(text, "Main\n\nNote\n\nBottom\n\nTop")
        self.assertEqual([s.section_type for s in sections], ["body", "footnote", "unknown"])
        self.assertEqual(text[sections[-1].char_start:sections[-1].char_end], "Bottom\n\nTop")
        self.assertEqual([text[a.char_start:a.char_end] for a in anchors], ["Main", "Note"])

    def test_strict_relocated_main_and_styles(self) -> None:
        parts = _parts(
            _styled("Invented"), main="other/main.xml",
            namespace="http://purl.oclc.org/ooxml/wordprocessingml/main",
            relationships="http://purl.oclc.org/ooxml/officeDocument/relationships",
            styles='<w:style w:type="paragraph" w:styleId="Invented"><w:name w:val="Heading 1"/></w:style>',
        )
        parts["word/document.xml"] = "unreadable decoy"
        self.assertEqual(self.read(parts).stories[0].blocks, (docwire.Block("heading", "Invented Invented", level=1),))

    def test_document_and_template_main_types_with_and_without_macros(self) -> None:
        for content_type in (
            _MAIN, "application/vnd.openxmlformats-officedocument.wordprocessingml.template.main+xml",
            "application/vnd.ms-word.document.macroEnabled.main+xml",
            "application/vnd.ms-word.template.macroEnabledTemplate.main+xml",
        ):
            with self.subTest(content_type=content_type):
                document = self.read(_parts(_paragraph("Document"), content_type=content_type))
                self.assertEqual(document.stories[0].blocks, (docwire.Block("paragraph", "Document"),))

    def test_external_and_unrelated_parts_are_never_opened(self) -> None:
        parts = _parts(_paragraph("Visible"))
        parts["word/_rels/document.xml.rels"] = f"""<Relationships>
            <Relationship Id="a" Type="{_REL}/hyperlink" TargetMode="External" Target="https://example.invalid/"/>
            <Relationship Id="b" Type="{_REL}/glossaryDocument" Target="glossary.xml"/>
            <Relationship Id="c" Type="{_REL}/oleObject" Target="object.bin"/>
            <Relationship Id="d" Type="{_REL}/vbaProject" Target="macro.bin"/></Relationships>"""
        parts["word/glossary.xml"] = "broken"
        self.assertEqual(self.read(parts).stories[0].blocks, (docwire.Block("paragraph", "Visible"),))

    def test_other_main_type_and_empty_content_remove_output(self) -> None:
        for parts, reason in (
            (_parts(_paragraph("Decoy"), content_type="application/vnd.openxmlformats-officedocument."
                    "spreadsheetml.sheet.main+xml"), "unlisted"),
            (_parts("<w:p/>"), "empty"),
            (_parts(_paragraph("    ")), "empty"),
            (_parts("<w:p><w:r><w:drawing/><w:sym/></w:r></w:p>"), "empty"),
        ):
            with self.subTest(reason=reason), self.assertRaises(ReaderRefusal) as raised:
                self.read(parts)
            self.assertEqual(raised.exception.reason, reason)
            self.assertFalse(self.output.exists())

    def test_missing_relationships_and_structural_failures(self) -> None:
        parts = _parts(_paragraph("Private wording"))
        del parts["_rels/.rels"]
        for broken in (
            parts, {**parts, "_rels/.rels": "<Relationships/>"},
            _parts(_paragraph("Private wording"), relationships="urn:invented"),
            {**_parts(""), "word/document.xml": f'<w:document xmlns:w="{_W}"/>'},
            {**_parts(""), "word/document.xml": "<document><body/></document>"},
            _parts("<!DOCTYPE invalid>"),
        ):
            with self.subTest(parts=tuple(broken)), self.assertRaises((package.PackageError, expat.ExpatError)) as raised:
                self.read(broken)
            self.assertNotIn("Private wording", str(raised.exception))
            self.assertFalse(self.output.exists())

    def test_hostile_packages_end_reader_without_partial_output(self) -> None:
        parts = _parts(
            _paragraph("Invented pier"), styles='<w:style w:styleId="dock"/>',
            comments=f'<w:comment w:id="3">{_paragraph("Review")}</w:comment>',
            footnotes=f'<w:footnote w:id="7">{_paragraph("Note")}</w:footnote>',
        )
        cases = {}
        for name in ("word/document.xml", "parts/styles-example.xml", "parts/comments-example.xml",
                     "parts/footnotes-example.xml"):
            cases["declaration in " + name] = {**parts, name: "<!DOCTYPE invented>" + parts[name]}
        cases["case-equal names"] = {**parts, "WORD/Document.xml": parts["word/document.xml"]}
        cases["target outside package"] = {
            **parts, "_rels/.rels": parts["_rels/.rels"].replace('Target="word/', 'Target="../word/'),
        }
        cases["absent main part"] = {name: value for name, value in parts.items() if name != "word/document.xml"}
        cases["absent note"] = _parts(
            '<w:p><w:r><w:t>Here</w:t><w:footnoteReference w:id="9"/></w:r></w:p>',
            footnotes=f'<w:footnote w:id="6">{_paragraph("Another")}</w:footnote>',
        )
        cases["duplicate comment"] = _parts(
            _paragraph("Last"), comments=f'<w:comment w:id="4">{_paragraph("Aside")}</w:comment>' * 2,
        )
        for case, members in cases.items():
            with self.subTest(case=case):
                self.assert_reader_failure(zip_bytes(members))

    def run_child(self, payload: bytes) -> subprocess.CompletedProcess[bytes]:
        """Capture both child streams before the parse server would discard them."""
        root = self.source.parent
        (root / child.INPUT_FILE).write_bytes(payload)
        (root / child.LIMITS_FILE).write_text(json.dumps(asdict(TEST_LIMITS)), encoding="ascii")
        return subprocess.run(
            [sys.executable, "-B", "-m", "gideon.parse.child", READERS["word"]],
            cwd=root, env={"PYTHONPATH": str(ROOT)}, capture_output=True, check=False,
        )

    def assert_reader_failure(self, payload: bytes) -> None:
        result = self.run_child(payload)
        self.assertEqual(result.returncode, child.CHILD_STATUS["reader"])
        self.assertEqual((result.stdout, result.stderr), (b"", b""))
        self.assertFalse(self.output.exists())

    def test_word_sentinels_stay_out_of_child_streams_and_reader_errors(self) -> None:
        marked = WordSentinel()
        result = self.run_child(marked.payload())
        self.assertEqual(result.returncode, 0)
        self.assertEqual((result.stdout, result.stderr), (b"", b""))
        with self.output.open("rb") as source:
            document = docwire.assemble(source, WORD_OUTPUT_BYTES)
        text, _, anchors, _, _ = worddocs.build(
            document, PIPELINES[PIPELINE_VERSION], len, ceiling_bytes=WORD_OUTPUT_BYTES,
        )
        self.assertEqual(text, marked.canonical())
        self.assertEqual(anchors[0].attrs["level"], 1)

        self.output.unlink()
        damaged = marked.payload(damaged=True)
        self.assert_reader_failure(damaged)
        # The child maps the underlying exception to one status. Check its message too.
        self.source.write_bytes(damaged)
        with self.assertNoLogs(level="DEBUG"), self.assertRaises(package.PackageError) as raised:
            word.read_path(self.source, self.output, Limits())
        self.assertFalse(self.output.exists())
        for marker in astuple(marked):
            self.assertNotIn(marker, str(raised.exception))
            self.assertNotIn(marker, repr(raised.exception))
            for anchor in anchors:
                self.assertNotIn(marker, json.dumps(anchor.attrs))

    def test_member_outrunning_its_declared_size_is_refused(self) -> None:
        parts = _parts(_paragraph("Invented quay"))
        main = "word/document.xml"
        declared = len(parts[main].encode())
        # The declared prefix alone is complete XML. The extra bytes belong to the member's CRC.
        parts[main] += " " * 64
        archive = bytearray(zip_bytes(parts))
        central = archive.rindex(b"PK\x01\x02")
        self.assertEqual(archive[central + 46:central + 46 + len(main)], main.encode())
        self.assertEqual(int.from_bytes(archive[central + 24:central + 28], "little"), len(parts[main].encode()))
        archive[central + 24:central + 28] = declared.to_bytes(4, "little")
        self.assert_reader_failure(bytes(archive))

    def test_writer_ceiling_removes_partial_output(self) -> None:
        self.source.write_bytes(zip_bytes(_parts(_paragraph("Invented"))))
        with self.assertRaisesRegex(LimitExceeded, "^written$"):
            word.read_path(self.source, self.output, Limits(), ceiling_bytes=len(b"small"))
        self.assertFalse(self.output.exists())
