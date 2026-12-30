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

from gideon.parse import child, docwire, package, word, word_numbers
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
    body: str, *, main: str = "word/document.xml", content_type: str = _MAIN, styles: str = "", numbering: str = "",
    namespace: str = _W, relationships: str = _REL, comments: str = "", footnotes: str = "", endnotes: str = "",
    settings: str = "",
) -> dict[str, str]:
    parts = {
        "[Content_Types].xml": f'<Types><Override PartName="/{main}" ContentType="{content_type}"/></Types>',
        "_rels/.rels": f"""<Relationships><Relationship Id="main" Type="{relationships}/officeDocument"
                         Target="{main}"/></Relationships>""",
        main: f'<w:document xmlns:w="{namespace}"><w:body>{body}</w:body></w:document>',
    }
    links = []
    for kind, content in (
        ("styles", styles), ("numbering", numbering), ("comments", comments), ("footnotes", footnotes),
        ("endnotes", endnotes), ("settings", settings),
    ):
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


def _item(text: str, level: int = 0, instance: int = 7, extra: str = "") -> str:
    properties = f'<w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="{instance}"/></w:numPr>'
    return _paragraph(text, properties + extra)


_LISTS = """
    <w:abstractNum w:abstractNumId="1">
      <w:lvl w:ilvl="0"><w:start w:val="1"/><w:lvlText w:val="%1."/></w:lvl>
      <w:lvl w:ilvl="1"><w:start w:val="1"/><w:lvlText w:val="%2."/></w:lvl>
      <w:lvl w:ilvl="2"><w:start w:val="1"/><w:lvlText w:val="%1.%2.%3"/></w:lvl>
    </w:abstractNum>
    <w:abstractNum w:abstractNumId="2">
      <w:lvl w:ilvl="0"><w:start w:val="5"/><w:lvlText w:val="%1."/></w:lvl>
    </w:abstractNum>
    <w:num w:numId="7"><w:abstractNumId w:val="1"/></w:num>
    <w:num w:numId="8"><w:abstractNumId w:val="2"/></w:num>"""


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
        self.assertEqual(dict(counts)["numbers_not_computed"], 1)
        self.assertEqual(anchors[-1].attrs["uncomputed"], 1)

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

    def test_custom_marks_round_trip_once_per_current_reference(self) -> None:
        body = """
            <w:p><w:r><w:t>Bay</w:t><w:footnoteReference w:id="9" w:customMarkFollows="true"/>
              <w:t>*</w:t><w:endnoteReference w:id="9" w:customMarkFollows="off"/></w:r>
              <w:del><w:r><w:footnoteReference w:id="3" w:customMarkFollows="1"/></w:r></w:del></w:p>
            <w:tbl><w:tr><w:tc><w:p><w:r><w:t>Pier</w:t>
              <w:endnoteReference w:id="2" w:customMarkFollows="1"/></w:r></w:p></w:tc></w:tr></w:tbl>"""
        feet = f'<w:footnote w:id="9">{_paragraph("* Port")}{_paragraph("More")}</w:footnote>'
        ends = f'<w:endnote w:id="9">{_paragraph("North")}</w:endnote><w:endnote w:id="2">{_paragraph("South")}</w:endnote>'
        document = self.read(_parts(body, footnotes=feet, endnotes=ends))
        main, footnotes, endnotes = document.stories
        paragraph, row = main.blocks
        self.assertEqual((paragraph.text, row.cells), ("Bay*", ("Pier",)))
        self.assertEqual(paragraph.references, (
            docwire.Reference("footnotes", 1, 3, custom=True), docwire.Reference("endnotes", 1, 4),
        ))
        self.assertEqual(row.references, (docwire.Reference("endnotes", 2, 4, custom=True),))
        self.assertEqual([b.text for b in footnotes.blocks + endnotes.blocks], ["* Port", "More", "North", "South"])
        self.assertEqual(document.counts.custom_marks, 2)
        self.assertEqual(document.counts.numbers, 0)
        self.assertEqual(document.counts.numbers_not_computed, 1)
        self.assertEqual([b.uncomputed for b in footnotes.blocks + endnotes.blocks], [0, 0, 1, 0])

    def _read_marks(self, parts: dict[str, str]) -> dict[tuple[str, int], str | None]:
        # Observe the registered reader's inputs before any mark joins a note's text.
        with patch.object(word_numbers, "note_marks", wraps=word_numbers.note_marks) as compute:
            self.read(parts)
        compute.assert_called_once()
        return word_numbers.note_marks(*compute.call_args.args, **compute.call_args.kwargs)

    def test_settings_and_section_ends_resolve_properties_after_the_references(self) -> None:
        settings = """<w:footnotePr><w:numStart w:val="4"/><w:numRestart w:val="eachSect"/></w:footnotePr>
            <w:endnotePr><w:numFmt w:val="upperRoman"/></w:endnotePr>"""
        body = """
            <w:p><w:pPr><w:sectPr><w:footnotePr><w:numFmt w:val="upperLetter"/></w:footnotePr>
              <w:sectPrChange><w:sectPr><w:footnotePr><w:numStart w:val="99"/></w:footnotePr></w:sectPr>
              </w:sectPrChange></w:sectPr></w:pPr>
              <w:r><w:t>Bay</w:t><w:footnoteReference w:id="7"/><w:endnoteReference w:id="7"/></w:r></w:p>
            <w:tbl><w:tr><w:tc><w:p><w:pPr><w:sectPr><w:footnotePr><w:numStart w:val="80"/></w:footnotePr>
              </w:sectPr></w:pPr><w:r><w:t>Port</w:t><w:footnoteReference w:id="8"/></w:r></w:p></w:tc></w:tr></w:tbl>
            <w:p><w:pPr><w:pPrChange><w:pPr><w:sectPr><w:endnotePr><w:numRestart w:val="eachPage"/></w:endnotePr>
              </w:sectPr></w:pPr></w:pPrChange></w:pPr>
              <w:r><w:t>Pier</w:t><w:footnoteReference w:id="9"/><w:endnoteReference w:id="8"/></w:r></w:p>
            <w:sectPr><w:footnotePr><w:numStart w:val="6"/></w:footnotePr>
              <w:endnotePr><w:numFmt w:val="lowerRoman"/></w:endnotePr></w:sectPr>"""
        feet = "".join(f'<w:footnote w:id="{i}">{_paragraph("Note")}</w:footnote>' for i in (7, 8, 9))
        ends = "".join(f'<w:endnote w:id="{i}">{_paragraph("Tail")}</w:endnote>' for i in (7, 8))
        parts = _parts(body, footnotes=feet, endnotes=ends, settings=settings, main="other/source.xml")
        self.assertEqual(self._read_marks(parts), {
            ("footnotes", 1): "D", ("footnotes", 2): "6", ("footnotes", 3): "7",
            ("endnotes", 1): "I", ("endnotes", 2): "ii",
        })

    def test_hidden_and_repeated_points_at_the_same_offset_stop_only_their_kind(self) -> None:
        feet = "".join(f'<w:footnote w:id="{i}">{_paragraph("Note")}</w:footnote>' for i in (1, 2, 3, 4))
        ends = f'<w:endnote w:id="1">{_paragraph("Tail")}</w:endnote>'
        settings = '<w:footnotePr><w:numRestart w:val="eachSect"/></w:footnotePr>'
        for event in (
            '<w:r><w:rPr><w:vanish/></w:rPr><w:footnoteReference w:id="2"/></w:r>',
            '<w:r><w:footnoteReference w:id="1"/></w:r>',
        ):
            with self.subTest(event=event):
                body = f"""<w:p><w:pPr><w:sectPr/></w:pPr><w:r><w:t>Pier</w:t><w:footnoteReference w:id="1"/></w:r>
                    {event}<w:r><w:footnoteReference w:id="3"/><w:endnoteReference w:id="1"/></w:r></w:p>
                    <w:p><w:r><w:t>Bay</w:t><w:footnoteReference w:id="4"/></w:r></w:p>"""
                marks = self._read_marks(_parts(body, footnotes=feet, endnotes=ends, settings=settings))
                self.assertEqual(marks["footnotes", 1], "1")
                self.assertIsNone(marks["footnotes", 3 if 'id="2"' in event else 2])
                self.assertEqual(marks["footnotes", 4 if 'id="2"' in event else 3], "1")
                self.assertEqual(marks["endnotes", 1], "i")

    def test_unseen_body_content_and_furniture_leave_sequences_uncertain(self) -> None:
        feet = "".join(f'<w:footnote w:id="{i}">{_paragraph("Note")}</w:footnote>' for i in (1, 2))
        ends = "".join(f'<w:endnote w:id="{i}">{_paragraph("Tail")}</w:endnote>' for i in (1, 2))
        first = '<w:r><w:t>Pier</w:t><w:footnoteReference w:id="1"/><w:endnoteReference w:id="1"/></w:r>'
        later = '<w:r><w:t>Bay</w:t><w:footnoteReference w:id="2"/><w:endnoteReference w:id="2"/></w:r>'
        for gap in ("<w:subDoc/>", "<w:altChunk/>", "<w:sdt><w:sdtPr><w:showingPlcHdr/></w:sdtPr></w:sdt>"):
            with self.subTest(gap=gap):
                body = f"<w:p>{first}</w:p>{gap}<w:p>{later}</w:p>"
                marks = self._read_marks(_parts(body, footnotes=feet, endnotes=ends))
                self.assertEqual(marks, {
                    ("footnotes", 1): "1", ("footnotes", 2): None, ("endnotes", 1): "i", ("endnotes", 2): None,
                })
        parts = _parts(f"<w:p>{first}</w:p>", footnotes=feet, endnotes=ends)
        links = "word/_rels/document.xml.rels"
        header = f'<Relationship Id="h" Type="{_REL}/header" Target="top.xml"/>'
        parts[links] = parts[links].replace("</Relationships>", header + "</Relationships>")
        parts["word/top.xml"] = f'<w:hdr xmlns:w="{_W}"><w:p>{first}</w:p></w:hdr>'
        self.assertEqual(self._read_marks(parts), {("footnotes", 1): None, ("endnotes", 1): None})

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
        self.assertEqual(ends.blocks, (docwire.Block("paragraph", "Finally", ordinal=1, uncomputed=1),))
        self.assertEqual([b.uncomputed for b in feet.blocks], [1, 0, 1, 0])
        self.assertEqual(document.counts.numbers_not_computed, 3)
        text, _, anchors, _, _ = worddocs.build(
            document, PIPELINES[PIPELINE_VERSION], len, ceiling_bytes=WORD_OUTPUT_BYTES,
        )
        self.assertEqual([text[a.char_start:a.char_end] for a in anchors], [
            "Start", "One\tTwo", "First", "More", "Later", "Unused", "Finally",
        ])
        self.assertEqual([a.attrs.get("ref") for a in anchors[2:]], [5, 5, len("Start\n\nOne\tTwo"), None, 5])
        self.assertEqual([a.attrs.get("uncomputed") for a in anchors[2:]], [1, None, 1, None, 1])

    def test_automatic_marks_stand_at_the_note_element_in_both_stories(self) -> None:
        body = """<w:p><w:r><w:t>Port</w:t><w:footnoteReference w:id="4"/><w:endnoteReference w:id="4"/>
            <w:footnoteReference w:id="8"/></w:r></w:p>"""
        feet = """
            <w:footnote w:id="4"><w:p><w:r><w:footnoteRef/><w:t xml:space="preserve">  Source</w:t></w:r></w:p>
              <w:p><w:r><w:t>Next</w:t><w:footnoteRef/></w:r></w:p></w:footnote>
            <w:footnote w:id="8"><w:p><w:r><w:footnoteRef/><w:t>Joined</w:t></w:r></w:p></w:footnote>"""
        ends = """<w:endnote w:id="4"><w:p><w:r><w:endnoteRef/></w:r></w:p>
            <w:p><w:r><w:t>Tail</w:t></w:r></w:p></w:endnote>"""
        document = self.read(_parts(body, footnotes=feet, endnotes=ends))
        main, footnotes, endnotes = document.stories
        self.assertEqual(main.blocks[0].text, "Port")
        self.assertEqual([ref.offset for ref in main.blocks[0].references], [4, 4, 4])
        self.assertEqual([(b.text, b.numbers) for b in footnotes.blocks], [
            ("1  Source", ((0, 1),)), ("Next1", ((4, 5),)), ("2Joined", ((0, 1),)),
        ])
        self.assertEqual([(b.text, b.numbers) for b in endnotes.blocks], [("i", ((0, 1),)), ("Tail", ())])
        self.assertEqual(document.counts.numbers, 4)
        self.assertEqual(document.counts.numbers_not_computed, 0)
        self.assertNotIn(b"\xef\xbf\xbf", self.output.read_bytes())

    def test_each_section_applies_its_own_format_and_start_at_the_note(self) -> None:
        settings = '<w:footnotePr><w:numRestart w:val="eachSect"/><w:numStart w:val="4"/></w:footnotePr>'
        body = """
            <w:p><w:pPr><w:sectPr><w:footnotePr><w:numFmt w:val="upperRoman"/></w:footnotePr></w:sectPr></w:pPr>
              <w:r><w:t>Port</w:t><w:footnoteReference w:id="33"/></w:r></w:p>
            <w:p><w:r><w:t>Bay</w:t><w:footnoteReference w:id="21"/><w:footnoteReference w:id="9"/></w:r></w:p>
            <w:sectPr><w:footnotePr><w:numFmt w:val="lowerLetter"/><w:numStart w:val="2"/></w:footnotePr></w:sectPr>"""
        notes = "".join(f'<w:footnote w:id="{n}"><w:p><w:r><w:footnoteRef/></w:r></w:p></w:footnote>' for n in (9, 21, 33))
        document = self.read(_parts(body, footnotes=notes, settings=settings))
        self.assertEqual([(b.text, b.numbers) for b in document.stories[1].blocks], [
            ("IV", ((0, 2),)), ("b", ((0, 1),)), ("c", ((0, 1),)),
        ])
        self.assertEqual((document.counts.numbers, document.counts.numbers_not_computed), (3, 0))

    def test_custom_and_unused_marks_disappear_without_advancing_or_charging_the_note(self) -> None:
        body = """<w:p><w:r><w:t>Port</w:t><w:footnoteReference w:id="1"/>
            <w:footnoteReference w:id="2" w:customMarkFollows="1"/><w:t>*</w:t>
            <w:footnoteReference w:id="3"/></w:r></w:p>"""
        notes = "".join(f"""<w:footnote w:id="{n}"><w:p><w:r><w:footnoteRef/></w:r></w:p>
            {_paragraph(label)}</w:footnote>""" for n, label in ((1, "Alpha"), (2, "* Printed"), (3, "Beta"), (4, "Unused")))
        document = self.read(_parts(body, footnotes=notes))
        blocks = document.stories[1].blocks
        self.assertEqual([(b.ordinal, b.text) for b in blocks], [
            (1, "1"), (1, "Alpha"), (2, "* Printed"), (3, "2"), (3, "Beta"), (4, "Unused"),
        ])
        self.assertEqual([b.numbers for b in blocks], [((0, 1),), (), (), ((0, 1),), (), ()])
        self.assertEqual((document.counts.custom_marks, document.counts.numbers_not_computed), (1, 0))
        self.assertEqual(document.counts.numbers, 2)
        text, _, anchors, _, _ = worddocs.build(
            document, PIPELINES[PIPELINE_VERSION], len, ceiling_bytes=WORD_OUTPUT_BYTES,
        )
        self.assertEqual(text[anchors[3].char_start:anchors[3].char_end], "* Printed")
        self.assertEqual([a.attrs.get("custom_mark") for a in anchors], [None, None, None, True, None, None, None])

    def test_missing_own_reference_consumes_a_value_and_charges_only_the_first_block(self) -> None:
        body = """<w:p><w:r><w:t>Pier</w:t><w:footnoteReference w:id="2"/><w:footnoteReference w:id="8"/></w:r></w:p>"""
        notes = f"""<w:footnote w:id="2">{_paragraph("Source")}{_paragraph("Details")}</w:footnote>
            <w:footnote w:id="8"><w:p><w:r><w:footnoteRef/><w:t> Two</w:t></w:r></w:p></w:footnote>"""
        document = self.read(_parts(body, footnotes=notes))
        self.assertEqual(document.stories[1].blocks, (
            docwire.Block("paragraph", "Source", ordinal=1, uncomputed=1),
            docwire.Block("paragraph", "Details", ordinal=1),
            docwire.Block("paragraph", "2 Two", ordinal=2, numbers=((0, 1),)),
        ))
        self.assertEqual((document.counts.numbers, document.counts.numbers_not_computed), (1, 1))

    def test_own_mark_sits_outside_neighboring_insertions_and_inside_its_own_change(self) -> None:
        body = '<w:p><w:r><w:t>Port</w:t><w:footnoteReference w:id="1"/></w:r></w:p>'
        settings = '<w:footnotePr><w:numStart w:val="12"/></w:footnotePr>'
        notes = """<w:footnote w:id="1">
            <w:p><w:ins w:id="1"><w:r><w:t>A</w:t></w:r></w:ins>
              <w:r><w:footnoteRef/></w:r><w:del><w:r><w:delText>Former</w:delText></w:r></w:del>
              <w:ins w:id="2"><w:r><w:t>B</w:t></w:r></w:ins></w:p>
            <w:p><w:ins w:id="3"><w:r><w:t>In</w:t><w:footnoteRef/><w:t>side</w:t></w:r></w:ins></w:p>
            <w:p><w:moveTo w:id="4"><w:r><w:footnoteRef/></w:r></w:moveTo><w:r><w:t>Moved</w:t></w:r></w:p>
            </w:footnote>"""
        document = self.read(_parts(body, footnotes=notes, settings=settings))
        edge, inside, moved = document.stories[1].blocks
        self.assertEqual((edge.text, edge.inserted, edge.numbers), ("A12B", ((0, 1), (3, 4)), ((1, 3),)))
        self.assertEqual(edge.marks, (docwire.Mark("deleted", "Former", 3),))
        self.assertEqual((inside.text, inside.inserted, inside.numbers), ("In12side", ((0, 8),), ((2, 4),)))
        self.assertEqual((moved.text, moved.moved, moved.numbers), ("12Moved", ((0, 2),), ((0, 2),)))
        self.assertEqual(document.counts.numbers, 3)

    def test_hidden_and_removed_own_references_take_no_slot(self) -> None:
        body = '<w:p><w:r><w:t>Port</w:t><w:footnoteReference w:id="8"/></w:r></w:p>'
        for occurrence in (
            "<w:r><w:rPr><w:vanish/></w:rPr><w:footnoteRef/></w:r>",
            "<w:del><w:r><w:footnoteRef/></w:r></w:del>",
            "<w:moveFrom><w:r><w:footnoteRef/></w:r></w:moveFrom>",
        ):
            with self.subTest(occurrence=occurrence):
                notes = f'<w:footnote w:id="8"><w:p>{occurrence}<w:r><w:t>  Source</w:t></w:r></w:p></w:footnote>'
                document = self.read(_parts(body, footnotes=notes))
                self.assertEqual(document.stories[1].blocks, (docwire.Block("paragraph", "Source", ordinal=1, uncomputed=1),))
                self.assertEqual((document.counts.numbers, document.counts.numbers_not_computed), (0, 1))

    def test_note_mark_does_not_compose_with_its_neighbor(self) -> None:
        body = '<w:p><w:r><w:t>Port</w:t><w:footnoteReference w:id="1"/></w:r></w:p>'
        settings = '<w:footnotePr><w:numFmt w:val="upperLetter"/></w:footnotePr>'
        notes = '<w:footnote w:id="1"><w:p><w:r><w:footnoteRef/><w:t>\u0301 aside</w:t></w:r></w:p></w:footnote>'
        document = self.read(_parts(body, footnotes=notes, settings=settings))
        self.assertEqual(document.stories[1].blocks, (docwire.Block("paragraph", "\u0301 aside", ordinal=1, uncomputed=1),))
        self.assertEqual((document.counts.numbers, document.counts.numbers_not_computed), (0, 1))

    def test_row_offsets_follow_replacement_and_cell_removal_with_empty_columns_kept(self) -> None:
        body = '<w:p><w:r><w:t>Port</w:t><w:footnoteReference w:id="6"/></w:r></w:p>'
        notes = """<w:footnote w:id="6"><w:tbl><w:tr>
            <w:tc><w:p><w:r><w:t>Key</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:ins><w:r><w:footnoteRef/></w:r></w:ins></w:p></w:tc>
            <w:tc><w:p><w:r><w:t xml:space="preserve">Bay </w:t></w:r><w:moveTo><w:r>
              <w:footnoteRef/></w:r></w:moveTo><w:r><w:t xml:space="preserve"> Pier</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:rPr><w:vanish/></w:rPr><w:t>Tip</w:t></w:r>
              <w:del><w:r><w:delText>Was</w:delText></w:r></w:del></w:p></w:tc>
            </w:tr></w:tbl></w:footnote>"""
        settings = '<w:footnotePr><w:numStart w:val="12"/></w:footnotePr>'
        for fmt, cells in (("decimal", ("Key", "12", "Bay 12 Pier", "Tip")), ("ordinal", ("Key", "", "Bay  Pier", "Tip"))):
            with self.subTest(fmt=fmt):
                section = f'<w:sectPr><w:footnotePr><w:numFmt w:val="{fmt}"/></w:footnotePr></w:sectPr>'
                document = self.read(_parts(body + section, footnotes=notes, settings=settings))
                row, = document.stories[1].blocks
                self.assertEqual(row.cells, cells)
                joined = "\t".join(cells)
                last = joined.index("Tip")
                self.assertEqual(row.hidden, ((last, last + 3),))
                self.assertEqual(row.marks, (docwire.Mark("deleted", "Was", len(joined)),))
                if fmt == "decimal":
                    self.assertEqual(row.numbers, ((4, 6), (11, 13)))
                    self.assertEqual((row.inserted, row.moved), (((4, 6),), ((11, 13),)))
                    self.assertEqual((document.counts.numbers, document.counts.numbers_not_computed), (2, 0))
                else:
                    self.assertEqual((row.numbers, row.inserted, row.moved, row.uncomputed), ((), (), (), 1))
                    self.assertEqual((document.counts.numbers, document.counts.numbers_not_computed), (0, 1))

    def test_removed_note_mark_renormalizes_only_its_cell_and_maps_comment_ends(self) -> None:
        body = '<w:p><w:r><w:t>Port</w:t><w:footnoteReference w:id="1"/></w:r></w:p>'
        settings = '<w:footnotePr><w:numRestart w:val="eachPage"/></w:footnotePr>'
        comments = f'<w:comment w:id="3">{_paragraph("Check")}</w:comment>'
        notes = """<w:footnote w:id="1"><w:tbl><w:tr>
            <w:tc><w:p><w:r><w:t>Key</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:footnoteRef/><w:t xml:space="preserve">   </w:t></w:r>
              <w:commentRangeStart w:id="3"/><w:ins><w:r><w:t>Port</w:t></w:r></w:ins>
              <w:commentRangeEnd w:id="3"/></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>Cafe</w:t><w:footnoteRef/><w:t>\u0301</w:t></w:r></w:p></w:tc>
            </w:tr></w:tbl></w:footnote>"""
        document = self.read(_parts(body, footnotes=notes, comments=comments, settings=settings))
        row, = document.stories[1].blocks
        self.assertEqual(row.cells, ("Key", "Port", "Café"))
        self.assertEqual(row.marks, (docwire.Mark("comment", "Check", 4, end=8),))
        self.assertEqual((row.inserted, row.numbers, row.uncomputed), (((4, 8),), (), 1))
        self.assertEqual(document.counts.numbers_not_computed, 1)

    def test_empty_note_row_transfers_all_skipped_counts_and_a_mark_only_block_survives(self) -> None:
        body = """<w:p><w:r><w:t>Port</w:t><w:footnoteReference w:id="6"/><w:footnoteReference w:id="8"/></w:r></w:p>"""
        settings = '<w:footnotePr><w:numRestart w:val="eachPage"/></w:footnotePr>'
        notes = """<w:footnote w:id="6">
            <w:tbl><w:tr><w:tc><w:tcPr><w:cellDel/></w:tcPr>
              <w:p><w:r><w:footnoteRef/><w:drawing/><w:sym w:font="Fiction" w:char="F041"/></w:r></w:p>
              <w:tbl><w:tr><w:tc><w:p/></w:tc></w:tr></w:tbl>
            </w:tc></w:tr></w:tbl></w:footnote>
            <w:footnote w:id="8"><w:p><w:r><w:footnoteRef/></w:r><w:del><w:r>
              <w:delText>Former</w:delText></w:r></w:del></w:p></w:footnote>"""
        document = self.read(_parts(body, footnotes=notes, settings=settings))
        main, feet = document.stories
        self.assertEqual(len(main.blocks[0].references), 2)
        self.assertEqual(feet.end, docwire.StoryEnd(
            empty_notes=(1,), pictures=1, symbols=1, nested_tables=1, cell_changes=1,
        ))
        self.assertEqual(feet.blocks, (docwire.Block(
            "paragraph", ordinal=2, marks=(docwire.Mark("deleted", "Former", 0),), uncomputed=1,
        ),))
        self.assertEqual((document.counts.footnotes, document.counts.numbers_not_computed), (2, 1))

    def test_page_layout_and_unknown_formats_leave_the_first_surviving_block_uncomputed(self) -> None:
        for kind in ("footnote", "endnote"):
            for rule in ('<w:numRestart w:val="eachPage"/>', '<w:numFmt w:val="ordinalText"/>'):
                with self.subTest(kind=kind, rule=rule):
                    body = f'<w:p><w:r><w:t>Bay</w:t><w:{kind}Reference w:id="1"/></w:r></w:p>'
                    settings = f'<w:{kind}Pr>{rule}</w:{kind}Pr>'
                    note = f"""<w:{kind} w:id="1"><w:p><w:r><w:{kind}Ref/></w:r></w:p>
                        <w:p><w:ins><w:r><w:{kind}Ref/><w:t>  Source</w:t></w:r></w:ins></w:p>
                        {_paragraph("Details")}</w:{kind}>"""
                    document = self.read(_parts(body, settings=settings, **{kind + "s": note}))
                    self.assertEqual(document.stories[1].blocks, (
                        docwire.Block("paragraph", "Source", ordinal=1, uncomputed=1, inserted=((0, 6),)),
                        docwire.Block("paragraph", "Details", ordinal=1),
                    ))
                    self.assertEqual((document.counts.numbers, document.counts.numbers_not_computed), (0, 1))
                    self.assertEqual(document.counts.numbered, 0)

    def test_gap_before_a_note_loses_the_mark_until_a_settled_section_restart(self) -> None:
        body = """<w:altChunk/><w:p><w:pPr><w:sectPr/></w:pPr>
            <w:r><w:t>Bay</w:t><w:footnoteReference w:id="1"/></w:r></w:p>
            <w:p><w:r><w:t>Pier</w:t><w:footnoteReference w:id="2"/></w:r></w:p>"""
        settings = '<w:footnotePr><w:numRestart w:val="eachSect"/></w:footnotePr>'
        feet = "".join(f"""<w:footnote w:id="{i}"><w:p><w:r><w:footnoteRef/>
            <w:t>  Source</w:t></w:r></w:p></w:footnote>""" for i in (1, 2))
        document = self.read(_parts(body, settings=settings, footnotes=feet))
        self.assertEqual(document.stories[1].blocks, (
            docwire.Block("paragraph", "Source", ordinal=1, uncomputed=1),
            docwire.Block("paragraph", "1  Source", ordinal=2, numbers=((0, 1),)),
        ))
        self.assertEqual((document.counts.numbers, document.counts.numbers_not_computed), (1, 1))

    def test_hidden_reference_at_visible_word_end_is_distinct_from_a_visible_point(self) -> None:
        feet = '<w:footnote w:id="1"><w:p><w:r><w:footnoteRef/><w:t>Source</w:t></w:r></w:p></w:footnote>'
        for properties, expected, missing in (("", "1Source", 0), ("<w:rPr><w:vanish/></w:rPr>", "Source", 1)):
            with self.subTest(properties=properties):
                body = f"""<w:p><w:r><w:t>Port</w:t></w:r>
                    <w:r>{properties}<w:footnoteReference w:id="1"/></w:r></w:p>"""
                document = self.read(_parts(body, footnotes=feet))
                main, notes = document.stories
                self.assertEqual(main.blocks[0].references, (docwire.Reference("footnotes", 1, 4),))
                self.assertEqual(main.blocks[0].hidden, ())
                self.assertEqual(notes.blocks[0].text, expected)
                self.assertEqual(notes.blocks[0].uncomputed, missing)
                self.assertEqual(document.counts.numbers_not_computed, missing)
                self.assertEqual(document.counts.numbers, 1 - missing)

    def test_header_reference_keeps_one_kind_uncertain_even_after_a_section_restart(self) -> None:
        body = """<w:p><w:pPr><w:sectPr/></w:pPr><w:r><w:t>Bay</w:t>
            <w:footnoteReference w:id="1"/><w:endnoteReference w:id="1"/></w:r></w:p>
            <w:p><w:r><w:t>Pier</w:t><w:footnoteReference w:id="2"/><w:endnoteReference w:id="2"/></w:r></w:p>"""
        settings = """<w:footnotePr><w:numRestart w:val="eachSect"/></w:footnotePr>
            <w:endnotePr><w:numRestart w:val="eachSect"/></w:endnotePr>"""
        feet = "".join(f"""<w:footnote w:id="{i}"><w:p><w:r><w:footnoteRef/>
            <w:t> Source</w:t></w:r></w:p></w:footnote>""" for i in (1, 2))
        ends = feet.replace("footnote", "endnote")
        parts = _parts(body, footnotes=feet, endnotes=ends, settings=settings)
        links = "word/_rels/document.xml.rels"
        header = f'<Relationship Id="h" Type="{_REL}/header" Target="top.xml"/>'
        parts[links] = parts[links].replace("</Relationships>", header + "</Relationships>")
        parts["word/top.xml"] = f'<w:hdr xmlns:w="{_W}"><w:p><w:r><w:footnoteReference w:id="1"/></w:r></w:p></w:hdr>'
        document = self.read(parts)
        main, footnotes, endnotes = document.stories
        self.assertEqual(len(main.blocks), 2)
        self.assertEqual([(b.text, b.uncomputed) for b in footnotes.blocks], [("Source", 1), ("Source", 1)])
        self.assertEqual([b.text for b in endnotes.blocks], ["i Source", "i Source"])
        self.assertEqual((document.counts.numbers, document.counts.numbers_not_computed), (2, 2))

    def test_picture_only_footnote_resolves_without_an_empty_section_or_anchor(self) -> None:
        body = '<w:p><w:r><w:t>Here</w:t><w:footnoteReference w:id="5"/></w:r></w:p>'
        picture = '<w:footnote w:id="5"><w:p><w:r><w:footnoteRef/><w:drawing/></w:r></w:p></w:footnote>'
        for other in ("", f'<w:footnote w:id="9">{_paragraph("Extra")}</w:footnote>'):
            with self.subTest(other=other, restart="default"):
                document = self.read(_parts(body, footnotes=picture + other))
                main, notes = document.stories
                self.assertEqual(main.blocks[0].references, (docwire.Reference("footnotes", 1, 4),))
                self.assertEqual(notes.end, docwire.StoryEnd())
                self.assertEqual(notes.blocks[0], docwire.Block(
                    "paragraph", "1", numbers=((0, 1),), ordinal=1, pictures=1,
                ))
                text, sections, anchors, counts, protected = worddocs.build(
                    document, PIPELINES[PIPELINE_VERSION], len, ceiling_bytes=WORD_OUTPUT_BYTES,
                )
                self.assertEqual(dict(counts)["footnotes"], 2 if other else 1)
                self.assertEqual(dict(counts)["pictures"], 1)
                self.assertEqual(dict(counts)["numbers"], 1)
                self.assertEqual(dict(counts)["numbers_not_computed"], 0)
                self.assertEqual([s.section_type for s in sections], ["body", "footnote"])
                self.assertEqual([text[a.char_start:a.char_end] for a in anchors], ["Here", "1", "Extra"] if other else ["Here", "1"])
                self.assertEqual(anchors[1].attrs["numbers"], [[6, 7]])
                self.assertEqual(anchors[1].attrs["ref"], 4)
                self.assertEqual(protected, ((6, 7),))
                self.assertTrue(all(s.char_start < s.char_end for s in sections))
            with self.subTest(other=other, restart="eachPage"):
                settings = '<w:footnotePr><w:numRestart w:val="eachPage"/></w:footnotePr>'
                document = self.read(_parts(body, footnotes=picture + other, settings=settings))
                self.assertEqual(document.counts.numbers_not_computed, 0)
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

    def test_unresolved_list_keeps_its_flag_and_current_text(self) -> None:
        direct = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="7"/></w:numPr>'
        styles = f'<w:style w:styleId="pier"><w:pPr>{direct}</w:pPr></w:style>'
        numbering = """
            <w:abstractNum w:abstractNumId="1"><w:lvl w:ilvl="0">
              <w:numFmt w:val="upperRoman"/><w:lvlText w:val="%1."/>
            </w:lvl></w:abstractNum>
            <w:num w:numId="7"><w:abstractNumId w:val="1"/></w:num>"""
        body = _paragraph("Mooring", direct) + _styled("pier") + _paragraph("", direct)
        for part in ("", numbering, numbering.replace("upperRoman", "decimal")):
            with self.subTest(part=part):
                document = self.read(_parts(body, styles=styles, numbering=part))
                first, second = document.stories[0].blocks
                self.assertEqual(second.text, "Invented pier")
                self.assertEqual(second.uncomputed, 1)
                self.assertEqual(document.counts.numbered, 2)
                if "decimal" in part:
                    self.assertEqual(first.text, "0. Mooring")
                    self.assertEqual(document.counts.numbers_not_computed, 1)
                else:
                    self.assertEqual(first.text, "Mooring")
                    self.assertEqual(document.counts.numbers_not_computed, 2)

    def test_style_heading_and_linked_list_share_the_definition(self) -> None:
        styles = """
            <w:style w:type="numbering" w:styleId="Log">
              <w:pPr><w:numPr><w:numId w:val="3"/></w:numPr></w:pPr></w:style>
            <w:style w:styleId="base"><w:pPr><w:numPr><w:numId w:val="7"/></w:numPr></w:pPr></w:style>
            <w:style w:styleId="dock"><w:name w:val="Heading 1"/><w:basedOn w:val="base"/></w:style>"""
        numbering = """
            <w:abstractNum w:abstractNumId="8"><w:numStyleLink w:val="Log"/></w:abstractNum>
            <w:abstractNum w:abstractNumId="5"><w:styleLink w:val="Log"/>
              <w:lvl w:ilvl="0"><w:start w:val="4"/><w:lvlText w:val="%1."/></w:lvl>
              <w:lvl w:ilvl="1"><w:pStyle w:val="dock"/><w:start w:val="2"/>
                <w:numFmt w:val="lowerLetter"/><w:lvlText w:val="%1(%2)"/></w:lvl>
            </w:abstractNum>
            <w:num w:numId="7"><w:abstractNumId w:val="8"/></w:num>
            <w:num w:numId="3"><w:abstractNumId w:val="5"/></w:num>"""
        direct = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="3"/></w:numPr>'
        body = _paragraph("Bay", direct) + _styled("dock") + _paragraph("Pier", direct) + _styled("dock")
        document = self.read(_parts(body, numbering=numbering, styles=styles))
        blocks = document.stories[0].blocks
        self.assertEqual([b.text for b in blocks], ["4. Bay", "4(b) Invented dock", "5. Pier", "5(b) Invented dock"])
        self.assertEqual((blocks[1].type, blocks[1].level, blocks[1].numbers), ("heading", 1, ((0, 4),)))
        self.assertEqual(document.counts.numbers, 4)

    def test_bullets_and_empty_labels_are_uncounted(self) -> None:
        properties = '<w:numPr><w:numId w:val="7"/><w:ilvl w:val="0"/></w:numPr>'
        for fmt, extra in (
            ("bullet", ""), ("bullet", '<w:lvlPicBulletId w:val="4"/>'), ("none", ""), ("decimal", ""),
        ):
            with self.subTest(fmt=fmt, extra=extra):
                pattern = "" if fmt == "decimal" else '<w:lvlText w:val="%1"/>'
                numbering = f"""
                    <w:abstractNum w:abstractNumId="5"><w:lvl w:ilvl="0">
                      <w:numFmt w:val="{fmt}"/>{pattern}{extra}</w:lvl></w:abstractNum>
                    <w:num w:numId="7"><w:abstractNumId w:val="5"/></w:num>"""
                document = self.read(_parts(_paragraph("Pier", properties), numbering=numbering))
                self.assertEqual(document.stories[0].blocks, (docwire.Block("paragraph", "Pier", numbered=True),))
                self.assertEqual(document.counts.numbers_not_computed, 0)
                self.assertEqual(document.counts.numbers, 0)

    def test_closed_lists_stay_closed_for_other_instances(self) -> None:
        level = '<w:lvl w:ilvl="0"><w:start w:val="4"/><w:lvlText w:val="%1."/></w:lvl>'
        alternate = '<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"/>'
        after_break = ('xmlns:w15="http://schemas.microsoft.com/office/word/2012/wordml" '
                       'w15:restartNumberingAfterBreak="1"')
        link = '<w:abstractNum w:abstractNumId="9"><w:numStyleLink w:val="Log"/></w:abstractNum>'
        styles = """<w:style w:type="numbering" w:styleId="Log">
            <w:pPr><w:numPr><w:numId w:val="7"/></w:numPr></w:pPr></w:style>"""
        override = '<w:lvlOverride w:ilvl="0"><w:startOverride w:val="1"/></w:lvlOverride>'
        direct = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="7"/></w:numPr>'
        again = _paragraph("South", direct.replace('val="7"', 'val="8"'))
        second = '<w:lvlOverride w:ilvl="1"><w:startOverride w:val="2"/></w:lvlOverride>'
        restart = '<w:lvlRestart w:val="0"/>'
        zero = level.replace('val="4"', 'val="0"').replace("</w:lvl>", restart + "</w:lvl>")
        for reason, attributes, levels, changes, trigger in (
            ("break", after_break, level, "", direct),
            ("alternate definition", "", level + alternate, "", direct),
            ("alternate instance", "", level, alternate, direct),
            ("multiple starts", "", level, override + second, direct),
            ("replacement start", "", level, f'<w:lvlOverride w:ilvl="0">{level}</w:lvlOverride>', direct),
            ("replacement restart", "", zero, f'<w:lvlOverride w:ilvl="0">{level}</w:lvlOverride>', direct),
            ("intermediate override", "", level, override, direct.replace('val="7"', 'val="9"')),
            ("missing level", "", level, "", direct.replace('val="0"', 'val="1"')),
            ("level above eight", "", level, "", direct.replace('val="0"', 'val="9"')),
            ("id alone", "", level, "", '<w:numPr><w:numId w:val="7"/></w:numPr>'),
        ):
            with self.subTest(reason=reason):
                numbering = f"""
                    <w:abstractNum w:abstractNumId="5" {attributes}>{levels}</w:abstractNum>{link}
                    <w:num w:numId="7"><w:abstractNumId w:val="5"/>{changes}</w:num>
                    <w:num w:numId="8"><w:abstractNumId w:val="5"/></w:num>
                    <w:num w:numId="9"><w:abstractNumId w:val="9"/></w:num>"""
                body = _paragraph("North", trigger) + again
                document = self.read(_parts(body, styles=styles, numbering=numbering))
                self.assertEqual(document.stories[0].blocks, (
                    docwire.Block("paragraph", "North", numbered=True, uncomputed=1),
                    docwire.Block("paragraph", "South", numbered=True, uncomputed=1),
                ))
                self.assertEqual(document.counts.numbered, 2)
                self.assertEqual(document.counts.numbers_not_computed, 2)
                self.assertEqual(document.counts.numbers, 0)

    def test_closed_list_leaves_an_independent_list_running(self) -> None:
        numbering = """
            <w:abstractNum w:abstractNumId="1">
              <w:lvl w:ilvl="0"><w:lvlText w:val="%1."/></w:lvl>
            </w:abstractNum>
            <w:abstractNum w:abstractNumId="2">
              <w:lvl w:ilvl="0"><w:lvlText w:val="%1."/></w:lvl>
            </w:abstractNum>
            <w:num w:numId="7"><w:abstractNumId w:val="1"/></w:num>
            <w:num w:numId="8"><w:abstractNumId w:val="2"/></w:num>"""
        body = "".join(
            _paragraph("Dock", f'<w:numPr><w:numId w:val="{item}"/><w:ilvl w:val="{level}"/></w:numPr>')
            for item, level in ((7, 0), (8, 0), (7, 1), (8, 0), (7, 0))
        )
        document = self.read(_parts(body, numbering=numbering))
        blocks = document.stories[0].blocks
        self.assertEqual([b.text for b in blocks], ["0. Dock", "0. Dock", "Dock", "1. Dock", "Dock"])
        self.assertTrue(all(b.numbered for b in blocks))
        self.assertEqual(document.counts.numbers_not_computed, 2)

    def test_style_conflict_and_defaults(self) -> None:
        direct = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="7"/></w:numPr>'
        numbering = """
            <w:abstractNum w:abstractNumId="1">
              <w:lvl w:ilvl="0"><w:pStyle w:val="dock"/><w:lvlText w:val="%1."/></w:lvl>
            </w:abstractNum><w:num w:numId="7"><w:abstractNumId w:val="1"/></w:num>"""
        matching = f'<w:style w:styleId="dock"><w:pPr>{direct}</w:pPr></w:style>'
        document = self.read(_parts(_styled("dock"), styles=matching, numbering=numbering))
        self.assertEqual(document.stories[0].blocks[0].text, "0. Invented dock")
        for name, extra in (("dock", '<w:ilvl w:val="1"/>'), ("pier", "")):
            with self.subTest(name=name):
                styles = f"""<w:style w:styleId="{name}"><w:pPr><w:numPr>
                    <w:numId w:val="7"/>{extra}</w:numPr></w:pPr></w:style>"""
                document = self.read(_parts(_styled(name) + _paragraph("Bay", direct), styles=styles, numbering=numbering))
                self.assertEqual(document.stories[0].blocks, (
                    docwire.Block("paragraph", f"Invented {name}", numbered=True, uncomputed=1),
                    docwire.Block("paragraph", "Bay", numbered=True, uncomputed=1),
                ))
                self.assertEqual(document.counts.numbered, 2)
                self.assertEqual(document.counts.numbers_not_computed, 2)
        defaults = f'<w:docDefaults><w:pPrDefault><w:pPr>{direct}</w:pPr></w:pPrDefault></w:docDefaults>'
        document = self.read(_parts(_paragraph("Bay", direct), numbering=numbering, styles=defaults))
        self.assertEqual(document.stories[0].blocks, (docwire.Block("paragraph", "Bay", numbered=True, uncomputed=1),))
        self.assertEqual(document.counts.numbers_not_computed, 1)

    def test_style_level_stated_apart_from_its_inherited_id(self) -> None:
        numbering = """
            <w:abstractNum w:abstractNumId="1">
              <w:lvl w:ilvl="0"><w:start w:val="1"/><w:lvlText w:val="%1."/></w:lvl>
              <w:lvl w:ilvl="1"><w:pStyle w:val="dock"/><w:start w:val="1"/><w:lvlText w:val="%1.%2"/></w:lvl>
            </w:abstractNum><w:num w:numId="7"><w:abstractNumId w:val="1"/></w:num>"""
        direct = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="7"/></w:numPr>'
        for level, expected in (("1", (("1.1 Invented dock", ((0, 3),), 0))), ("0", ("Invented dock", (), 1))):
            with self.subTest(level=level):
                # The nearer style's own level is the one compared with the back-link.
                styles = f"""
                    <w:style w:styleId="base"><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="7"/>
                      </w:numPr></w:pPr></w:style>
                    <w:style w:styleId="dock"><w:basedOn w:val="base"/><w:pPr><w:numPr>
                      <w:ilvl w:val="{level}"/></w:numPr></w:pPr></w:style>"""
                document = self.read(_parts(_paragraph("Bay", direct) + _styled("dock"), styles=styles,
                                            numbering=numbering))
                block = document.stories[0].blocks[1]
                self.assertEqual((block.text, block.numbers, block.uncomputed), expected)
                self.assertTrue(block.numbered)

    def test_bullet_shared_with_a_note_is_never_counted(self) -> None:
        properties = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="7"/></w:numPr>'
        numbering = """
            <w:abstractNum w:abstractNumId="5"><w:lvl w:ilvl="0">
              <w:numFmt w:val="bullet"/><w:lvlText w:val="-"/></w:lvl></w:abstractNum>
            <w:num w:numId="7"><w:abstractNumId w:val="5"/></w:num>"""
        body = _paragraph("Pier", properties) + '<w:p><w:r><w:t>Bay</w:t><w:footnoteReference w:id="1"/></w:r></w:p>'
        footnotes = f"""<w:footnote w:id="1"><w:p><w:pPr>{properties}</w:pPr>
            <w:r><w:footnoteRef/><w:t xml:space="preserve"> Tide</w:t></w:r></w:p></w:footnote>"""
        document = self.read(_parts(body, numbering=numbering, footnotes=footnotes))
        body_story, feet = document.stories
        # The note closes the shared list before the body, yet neither bullet is a missing number.
        self.assertEqual([(b.text, b.numbered, b.uncomputed) for b in body_story.blocks], [
            ("Pier", True, 0), ("Bay", False, 0),
        ])
        self.assertEqual([(b.text, b.numbered, b.uncomputed) for b in feet.blocks], [("1 Tide", True, 0)])
        self.assertEqual(document.counts.numbers_not_computed, 0)

    def test_spacing_the_file_writes_after_a_number_stands(self) -> None:
        properties = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="7"/></w:numPr>'
        numbering = """
            <w:abstractNum w:abstractNumId="5"><w:lvl w:ilvl="0"><w:start w:val="1"/>
              <w:lvlText w:val="%1."/><w:suff w:val="nothing"/></w:lvl></w:abstractNum>
            <w:num w:numId="7"><w:abstractNumId w:val="5"/></w:num>"""
        body = (
            f'<w:p><w:pPr>{properties}</w:pPr><w:r><w:t xml:space="preserve"> clause</w:t></w:r></w:p>'
            + _paragraph("Pier", properties)
        )
        document = self.read(_parts(body, numbering=numbering))
        self.assertEqual([(b.text, b.numbers) for b in document.stories[0].blocks], [
            ("1. clause", ((0, 2),)), ("2.Pier", ((0, 2),)),
        ])
        # The pattern's own trailing space stands too, outside the number's range.
        document = self.read(_parts(body, numbering=numbering.replace('"%1."', '"%1. "')))
        self.assertEqual([(b.text, b.numbers) for b in document.stories[0].blocks], [
            ("1.  clause", ((0, 2),)), ("2. Pier", ((0, 2),)),
        ])

    def test_a_bullet_whose_format_may_change_is_counted(self) -> None:
        properties = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="{}"/></w:numPr>'
        alternate = '<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"/>'
        numbering = f"""
            <w:abstractNum w:abstractNumId="5"><w:lvl w:ilvl="0">
              <w:numFmt w:val="bullet"/><w:lvlText w:val="-"/></w:lvl></w:abstractNum>
            <w:abstractNum w:abstractNumId="6"><w:lvl w:ilvl="0"><w:start w:val="1"/>
              <w:lvlText w:val="%1."/></w:lvl></w:abstractNum>
            <w:num w:numId="7"><w:abstractNumId w:val="5"/>{alternate}</w:num>
            <w:num w:numId="8"><w:abstractNumId w:val="5"/></w:num>
            <w:num w:numId="9"><w:abstractNumId w:val="6"/></w:num>"""
        deleted_mark = '<w:rPr><w:del w:id="1" w:author="Invented Editor"/></w:rPr>'
        mixed = """
            <w:abstractNum w:abstractNumId="4">
              <w:lvl w:ilvl="0"><w:start w:val="1"/><w:lvlText w:val="%1."/></w:lvl>
              <w:lvl w:ilvl="1"><w:numFmt w:val="bullet"/><w:lvlText w:val="-"/></w:lvl></w:abstractNum>
            <w:num w:numId="3"><w:abstractNumId w:val="4"/></w:num>"""
        level = '<w:numPr><w:ilvl w:val="{}"/><w:numId w:val="3"/></w:numPr>'
        note = '<w:p><w:r><w:t>Tide</w:t><w:footnoteReference w:id="1"/></w:r></w:p>'
        footnotes = f'<w:footnote w:id="1">{_paragraph("Ebb", level.format(0))}</w:footnote>'
        for case, body, notes in (
            # An alternate branch in the instance may draw the level as a number.
            ("alternate", _paragraph("Pier", properties.format(7)), ""),
            # A tracked join of a decimal item and a bullet leaves unknown which is drawn.
            ("join", _paragraph("Bay", properties.format(9) + deleted_mark) + _paragraph("Dock", properties.format(8)),
             ""),
            # The same holds for two levels of one list that a note closed before the body.
            ("closed join", note + _paragraph("Bay", level.format(0) + deleted_mark) + _paragraph("Dock", level.format(1)),
             footnotes),
        ):
            with self.subTest(case=case):
                document = self.read(_parts(body, numbering=numbering + mixed, footnotes=notes))
                *before, block = document.stories[0].blocks
                self.assertEqual((block.numbered, block.numbers, block.uncomputed), (True, (), 1))
                self.assertEqual(sum(b.uncomputed for b in before), 0)

    def test_partial_and_missing_list_properties(self) -> None:
        numbering = '<w:num w:numId="7"><w:abstractNumId w:val="5"/></w:num>'
        for properties in (
            '<w:ilvl w:val="0"/>', '<w:numId w:val="7"/><w:ilvl w:val="0"/>',
            '<w:numId w:val="8"/><w:ilvl w:val="0"/>',
        ):
            with self.subTest(properties=properties):
                body = _paragraph("Dock", f"<w:numPr>{properties}</w:numPr>")
                document = self.read(_parts(body, numbering=numbering))
                self.assertEqual(document.stories[0].blocks, (
                    docwire.Block("paragraph", "Dock", numbered=True, uncomputed=1),
                ))
                self.assertEqual(document.counts.numbers_not_computed, 1)

    def test_skipped_ancestors_stay_uncertain_until_restart(self) -> None:
        body = "".join(_item("Bay", index) for index in (1, 2, 1, 0, 1, 2))
        document = self.read(_parts(body, numbering=_LISTS))
        blocks = document.stories[0].blocks
        self.assertEqual([block.text for block in blocks], ["1. Bay", "Bay", "2. Bay", "Bay", "1. Bay", "Bay"])
        self.assertTrue(all(block.numbered for block in blocks))
        self.assertEqual(document.counts.numbers_not_computed, 3)
        self.assertEqual(document.counts.numbers, 3)

    def test_hidden_mark_unsettles_its_level_and_descendants(self) -> None:
        hidden = '<w:rPr><w:vanish/></w:rPr>'
        body = (_item("Bay") + _item("A", 1, extra=hidden) + _item("B", 1)
                + _item("C", 2) + _item("Pier") + _item("D", 1))
        document = self.read(_parts(body, numbering=_LISTS))
        blocks = document.stories[0].blocks
        self.assertEqual([b.text for b in blocks], ["1. Bay", "A", "B", "C", "2. Pier", "1. D"])
        self.assertTrue(all(b.numbered for b in blocks))
        self.assertEqual(document.counts.numbers_not_computed, 3)

    def test_uncertainty_survives_a_shallower_level_that_does_not_restart_it(self) -> None:
        restart = '<w:lvlRestart w:val="0"/>'
        numbering = _LISTS.replace('<w:lvl w:ilvl="1">', f'<w:lvl w:ilvl="1">{restart}', 1)
        body = _item("Bay") + _item("Slip", 1, extra="<w:rPr><w:vanish/></w:rPr>")
        body += _item("Pier") + _item("Dock", 1)
        document = self.read(_parts(body, numbering=numbering))
        blocks = document.stories[0].blocks
        self.assertEqual([b.text for b in blocks], ["1. Bay", "Slip", "2. Pier", "Dock"])
        self.assertTrue(all(b.numbered for b in blocks))
        self.assertEqual(document.counts.numbers_not_computed, 2)

    def test_merge_continuation_unsettles_the_cell_list(self) -> None:
        for merge in ("<w:vMerge/>", '<w:vMerge w:val="continue"/>'):
            with self.subTest(merge=merge):
                body = _item("Bay") + f"""<w:tbl>
                    <w:tr><w:tc><w:tcPr><w:vMerge w:val="restart"/></w:tcPr>{_item("Pier", 1)}</w:tc></w:tr>
                    <w:tr><w:tc><w:tcPr>{merge}</w:tcPr>{_item("Slip", 1)}</w:tc></w:tr></w:tbl>"""
                document = self.read(_parts(body + _item("East", 1) + _item("West") + _item("Dock", 1), numbering=_LISTS))
                blocks = document.stories[0].blocks
                self.assertEqual([b.cells for b in blocks[1:3]], [("1. Pier",), ("Slip",)])
                self.assertEqual([b.text for b in blocks[3:]], ["East", "2. West", "1. Dock"])
                self.assertTrue(all(b.numbered for b in blocks))
                self.assertEqual(document.counts.numbers_not_computed, 2)

    def test_start_override_restart_needs_agreement(self) -> None:
        for first, expected in ((1, "1. East"), (4, "East")):
            with self.subTest(first=first):
                override = f"""<w:lvlOverride w:ilvl="1">
                    <w:startOverride w:val="{first}"/></w:lvlOverride>"""
                numbering = _LISTS.replace("</w:num>", override + "</w:num>", 1)
                body = _item("Bay") + _item("Dock", 1) + _item("Pier") + _item("East", 1)
                document = self.read(_parts(body, numbering=numbering))
                blocks = document.stories[0].blocks
                self.assertEqual([b.text for b in blocks], ["1. Bay", f"{first}. Dock", "2. Pier", expected])
                self.assertTrue(all(b.numbered for b in blocks))
                self.assertEqual(document.counts.numbers_not_computed, int(expected == "East"))

    def test_deleted_row_skips_the_list_and_empty_item_advances(self) -> None:
        row = f'<w:tbl><w:tr><w:trPr><w:del/></w:trPr><w:tc>{_item("Former")}</w:tc></w:tr></w:tbl>'
        body = _item("Bay") + row + _item("") + _item("Dock")
        document = self.read(_parts(body, numbering=_LISTS))
        self.assertEqual([b.text for b in document.stories[0].blocks], ["1. Bay", "3. Dock"])
        self.assertEqual(document.counts.numbers, 2)
        self.assertEqual(document.counts.numbers_not_computed, 0)
        self.assertEqual(document.counts.numbered, 2)

    def test_deleted_mark_joins_resolved_items_once_and_closes_disagreements(self) -> None:
        deletion = "<w:rPr><w:del/></w:rPr>"
        first = _item("Port", extra=deletion)
        styles = """<w:style w:styleId="pier"><w:pPr><w:numPr>
            <w:numId w:val="7"/></w:numPr></w:pPr></w:style>"""
        numbering = _LISTS.replace('<w:lvl w:ilvl="0">', '<w:lvl w:ilvl="0"><w:pStyle w:val="pier"/>', 1)
        body = first + _styled("pier") + _item("Bay")
        document = self.read(_parts(body, numbering=numbering, styles=styles))
        self.assertEqual([b.text for b in document.stories[0].blocks], ["1. PortInvented pier", "2. Bay"])
        for tail, other, missing in (
            (_paragraph("Side"), "5. Dock", 2),
            (_item("Side", 1), "5. Dock", 2),
            (_item("Side", instance=8), "Dock", 3),
        ):
            with self.subTest(tail=tail):
                body = first + tail + _item("Bay") + _item("Dock", instance=8)
                document = self.read(_parts(body, numbering=_LISTS))
                blocks = document.stories[0].blocks
                self.assertEqual([b.text for b in blocks], ["PortSide", "Bay", other])
                self.assertTrue(all(b.numbered for b in blocks))
                self.assertEqual(document.counts.numbers_not_computed, missing)

    def test_pre_body_stories_close_only_their_own_lists(self) -> None:
        body = _item("Bay") + _item("Dock", instance=8)
        for kind, tag in (("footnotes", "footnote"), ("endnotes", "endnote"), ("comments", "comment")):
            with self.subTest(kind=kind):
                part = f'<w:{tag} w:id="3">{_item("Aside")}</w:{tag}>'
                document = self.read(_parts(body, numbering=_LISTS, **{kind: part}))
                first, second = document.stories[0].blocks
                self.assertEqual((first.text, first.numbered, first.uncomputed), ("Bay", True, 1))
                self.assertEqual(second.text, "5. Dock")
                if kind == "comments":
                    self.assertEqual(second.marks[0].text, "Aside")
                    self.assertEqual(document.counts.numbers_not_computed, 1)
                else:
                    note = document.stories[1].blocks[0]
                    self.assertEqual((note.text, note.numbered, note.uncomputed), ("Aside", True, 1))
                    self.assertEqual(document.counts.numbers_not_computed, 2)

    def test_furniture_closes_lists_before_the_body_even_without_section_references(self) -> None:
        for kind, root in (("header", "hdr"), ("footer", "ftr")):
            for referred in (False, True):
                with self.subTest(kind=kind, referred=referred):
                    reference = f'<w:sectPr xmlns:r="{_REL}"><w:{kind}Reference r:id="frame"/></w:sectPr>'
                    parts = _parts(_item("Bay") + (reference if referred else ""), numbering=_LISTS)
                    relationships = "word/_rels/document.xml.rels"
                    links = f"""<Relationship Id="frame" Type="{_REL}/{kind}" Target="frame.xml"/>
                        <Relationship Id="again" Type="{_REL}/{kind}" Target="frame.xml"/>"""
                    parts[relationships] = parts[relationships].replace("</Relationships>", links + "</Relationships>")
                    parts["word/frame.xml"] = f"""<w:{root} xmlns:w="{_W}">{_item("Edge")}
                        <w:p><w:r><w:footnoteReference w:id="7"/></w:r></w:p></w:{root}>"""
                    document = self.read(parts)
                    blocks = [block for story in document.stories for block in story.blocks]
                    self.assertEqual([b.text for b in blocks], ["Bay", "Edge"] if referred else ["Bay"])
                    self.assertTrue(all(b.numbered and b.uncomputed == 1 for b in blocks))
                    self.assertEqual(document.counts.numbers_not_computed, len(blocks))
                    self.assertEqual(document.counts.numbers, 0)

    def test_text_box_closes_its_list_at_the_anchor(self) -> None:
        box = f'<w:p><w:r><w:pict><w:txbxContent>{_item("Box")}</w:txbxContent></w:pict></w:r></w:p>'
        body = _item("Before") + box + _item("After") + _item("Dock", instance=8)
        document = self.read(_parts(body, numbering=_LISTS))
        blocks = document.stories[0].blocks
        self.assertEqual([b.text for b in blocks], ["1. Before", "Box", "After", "5. Dock"])
        self.assertTrue(blocks[1].textbox)
        self.assertTrue(all(b.numbered for b in blocks))
        self.assertEqual(document.counts.numbers_not_computed, 2)
        self.assertEqual(document.counts.numbers, 2)

    def test_unseen_blocks_close_all_lists_but_an_inline_prompt_does_not(self) -> None:
        prompt = f"<w:sdt><w:sdtPr><w:showingPlcHdr/></w:sdtPr><w:sdtContent>{_paragraph('Prompt')}</w:sdtContent></w:sdt>"
        for event in ("<w:altChunk/>", "<w:p><w:subDoc/></w:p>", prompt):
            with self.subTest(event=event):
                body = _item("Before") + event + _item("After") + _item("Other", instance=8)
                document = self.read(_parts(body, numbering=_LISTS))
                blocks = document.stories[0].blocks
                self.assertEqual([b.text for b in blocks], ["1. Before", "After", "Other"])
                self.assertTrue(all(b.numbered for b in blocks))
                self.assertEqual(document.counts.numbers_not_computed, 2)
                self.assertEqual(document.counts.numbers, 1)
        document = self.read(_parts("<w:p>" + prompt + "</w:p>" + _item("Pier"), numbering=_LISTS))
        self.assertEqual(document.stories[0].blocks[0].text, "1. Pier")
        self.assertEqual(document.counts.numbers_not_computed, 0)

    def test_each_automatic_field_counts_once_and_only_listnum_closes_lists(self) -> None:
        for name in ("AUTONUM", "AUTONUMLGL", "AUTONUMOUT", "LISTNUM"):
            for simple in (False, True):
                with self.subTest(name=name, simple=simple):
                    if simple:
                        field = f'<w:fldSimple w:instr="  {name.lower()} private"><w:r><w:t>Cache</w:t></w:r></w:fldSimple>'
                    else:
                        field = f"""<w:r><w:fldChar w:fldCharType="begin"/><w:instrText> {name[:3]}</w:instrText></w:r>
                            <w:r><w:instrText>{name[3:]} private</w:instrText><w:fldChar w:fldCharType="separate"/>
                            <w:t>Cache</w:t><w:fldChar w:fldCharType="end"/></w:r>"""
                    body = _item("Before") + f"<w:p>{field}</w:p>" + _item("After")
                    document = self.read(_parts(body, numbering=_LISTS))
                    first, middle, last = document.stories[0].blocks
                    self.assertEqual(first.text, "1. Before")
                    self.assertEqual(middle, docwire.Block("paragraph", "Cache", uncomputed=1))
                    self.assertTrue(last.numbered)
                    if name == "LISTNUM":
                        self.assertEqual(last.text, "After")
                        self.assertEqual(document.counts.numbers_not_computed, 2)
                    else:
                        self.assertEqual(last.text, "2. After")
                        self.assertEqual(document.counts.numbers_not_computed, 1)

    def test_nested_number_fields_are_ignored_and_multiple_fields_add_in_a_cell(self) -> None:
        fields = """<w:p><w:r><w:fldChar w:fldCharType="begin"/><w:instrText>IF LISTNUM</w:instrText>
            <w:fldChar w:fldCharType="begin"/><w:instrText>LISTNUM</w:instrText>
            <w:fldChar w:fldCharType="end"/><w:fldChar w:fldCharType="separate"/></w:r>
            <w:fldSimple w:instr="LISTNUM"><w:r><w:t>Tide</w:t></w:r></w:fldSimple>
            <w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>"""
        simple = """<w:p><w:fldSimple w:instr="IF"><w:fldSimple w:instr="LISTNUM"/></w:fldSimple>
            <w:fldSimple w:instr="AUTONUM"/><w:fldSimple w:instr="AUTONUMOUT"/>
            <w:r><w:t>Water</w:t></w:r></w:p>"""
        body = f"<w:tbl><w:tr><w:tc>{fields}</w:tc><w:tc>{simple}</w:tc></w:tr></w:tbl>" + _item("Pier")
        document = self.read(_parts(body, numbering=_LISTS))
        row, paragraph = document.stories[0].blocks
        self.assertEqual((row.cells, row.uncomputed), (("Tide", "Water"), 2))
        self.assertEqual(paragraph.text, "1. Pier")
        self.assertEqual(document.counts.numbers_not_computed, 2)

    def test_decimal_list(self) -> None:
        properties = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="7"/></w:numPr>'
        numbering = """
            <w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0">
              <w:lvlText w:val="Pier %1."/>
            </w:lvl></w:abstractNum>
            <w:num w:numId="7"><w:abstractNumId w:val="0"/></w:num>"""
        body = "".join(_paragraph(item, properties) for item in ("North", "", "South"))
        document = self.read(_parts(body, numbering=numbering))
        blocks = document.stories[0].blocks
        self.assertEqual([(b.text, b.numbers) for b in blocks], [
            ("Pier 0. North", ((0, 7),)), ("Pier 2. South", ((0, 7),)),
        ])
        self.assertEqual(document.counts.numbers, 2)
        self.assertEqual(document.counts.numbers_not_computed, 0)
        text, _, anchors, _, protected = worddocs.build(
            document, PIPELINES[PIPELINE_VERSION], len, ceiling_bytes=WORD_OUTPUT_BYTES,
        )
        self.assertEqual(text, "Pier 0. North\n\nPier 2. South")
        self.assertEqual(protected, ((0, 7), (15, 22)))
        self.assertEqual([anchor.attrs["numbers"] for anchor in anchors], [[[0, 7]], [[15, 22]]])

    def test_decimal_sublevels_in_cells_restart_after_parent(self) -> None:
        def item(level: int, text: str) -> str:
            return _paragraph(text, f'<w:numPr><w:numId w:val="9"/><w:ilvl w:val="{level}"/></w:numPr>')

        numbering = """
            <w:abstractNum w:abstractNumId="3">
              <w:lvl w:ilvl="0"><w:start w:val="4"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/></w:lvl>
              <w:lvl w:ilvl="1"><w:start w:val="1"/><w:lvlText w:val="%1(%2)"/><w:suff w:val="nothing"/></w:lvl>
            </w:abstractNum>
            <w:num w:numId="9"><w:abstractNumId w:val="3"/></w:num>"""
        body = item(0, "Bay") + f"""<w:tbl><w:tr>
            <w:tc>{_paragraph("At")}{item(1, "A")}</w:tc><w:tc>{item(1, "B")}</w:tc>
            </w:tr></w:tbl>""" + item(0, "Dock") + item(1, "C")
        document = self.read(_parts(body, numbering=numbering))
        self.assertEqual(document.stories[0].blocks[1].numbers, ((3, 7), (9, 13)))
        self.assertEqual(document.counts.numbers, 5)
        text, _, anchors, _, protected = worddocs.build(
            document, PIPELINES[PIPELINE_VERSION], len, ceiling_bytes=WORD_OUTPUT_BYTES,
        )
        self.assertEqual(text, "4. Bay\n\nAt 4(1)A\t4(2)B\n\n5. Dock\n\n5(1)C")
        self.assertEqual([text[a:b] for a, b in protected], ["4.", "4(1)", "4(2)", "5.", "5(1)"])
        self.assertEqual(anchors[1].attrs["numbers"], [list(span) for span in protected[1:3]])

    def test_list_outside_the_body_and_a_composing_number_are_not_computed(self) -> None:
        properties = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="7"/></w:numPr>'
        numbering = """
            <w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0">
              <w:start w:val="1"/><w:lvlText w:val="%1e"/><w:suff w:val="nothing"/>
            </w:lvl></w:abstractNum>
            <w:num w:numId="8"><w:abstractNumId w:val="1"/></w:num>
            <w:abstractNum w:abstractNumId="1"><w:lvl w:ilvl="0"/></w:abstractNum>
            <w:num w:numId="7"><w:abstractNumId w:val="0"/></w:num>"""
        body = (
            '<w:p><w:r><w:t>Body</w:t><w:footnoteReference w:id="1"/></w:r></w:p>'
            + _paragraph("Pier", properties) + _paragraph("\u0301 accent", properties)
        )
        other = properties.replace('val="7"', 'val="8"')
        footnotes = f'<w:footnote w:id="1">{_paragraph("Note", other)}</w:footnote>'
        document = self.read(_parts(body, numbering=numbering, footnotes=footnotes))
        body_story, feet = document.stories
        # The note's numbered paragraph neither takes a number nor advances the body's list.
        self.assertEqual([(b.text, b.uncomputed) for b in feet.blocks], [("Note", 2)])
        self.assertEqual([(b.text, b.numbers, b.uncomputed) for b in body_story.blocks[1:]], [
            ("1ePier", ((0, 2),), 0), ("\u0301 accent", (), 1),
        ])
        self.assertEqual(document.counts.numbers, 1)
        self.assertEqual(document.counts.numbers_not_computed, 3)

    def test_plain_document_bytes_and_anchors(self) -> None:
        document = self.read(_parts(_paragraph("Café") + _paragraph("Bay")))
        text, _, anchors, _, protected = worddocs.build(
            document, PIPELINES[PIPELINE_VERSION], len, ceiling_bytes=WORD_OUTPUT_BYTES,
        )
        self.assertEqual(text.encode(), b"Caf\xc3\xa9\n\nBay")
        self.assertEqual(protected, ())
        self.assertEqual(anchors, (
            worddocs.ParagraphAnchor("paragraph", "1", 0, 4, {
                "text": [0, 4], "marks": [], "scheme": "body", "rule": worddocs.PARAGRAPH_RULE,
            }),
            worddocs.ParagraphAnchor("paragraph", "2", 6, 9, {
                "text": [6, 9], "marks": [], "scheme": "body", "rule": worddocs.PARAGRAPH_RULE,
            }),
        ))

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
