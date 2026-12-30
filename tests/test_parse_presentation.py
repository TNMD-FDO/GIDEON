"""Read hand-written PresentationML packages through the registered reader and document wire."""

import json
import subprocess
import sys
import unittest
import zipfile
from dataclasses import asdict, astuple, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from parse_type_cases import zip_bytes
from test_parse_service import ROOT, TEST_LIMITS

from gideon.parse import child, docwire, package, presentation
from gideon.parse.limits import (
    PRESENTATION_OUTPUT_BYTES,
    LimitExceeded,
    Limits,
    ReaderRefusal,
)
from gideon.parse.readers import READERS, load_reader
from gideon.worker import slidedecks
from gideon.worker.pipeline import PIPELINE_VERSION, PIPELINES

_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_MAIN = "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
_MATH = "http://schemas.openxmlformats.org/officeDocument/2006/math"
_MODERN = "http://schemas.microsoft.com/office/powerpoint/2018/8/main"
_MODERN_REL = "http://schemas.microsoft.com/office/2018/10/relationships"
_P14 = "http://schemas.microsoft.com/office/powerpoint/2010/main"


def _frame(uri: str, contents: str) -> str:
    return f"""<p:graphicFrame><a:graphic><a:graphicData uri="{uri}">
        {contents}</a:graphicData></a:graphic></p:graphicFrame>"""


def _table(*rows: str) -> str:
    entries = "".join(f"<a:tr>{row}</a:tr>" for row in rows)
    return _frame(f"{_A}/table", f"<a:tbl>{entries}</a:tbl>")


def _cell(*values: str, attrs: str = "") -> str:
    paragraphs = "".join(f"<a:p><a:r><a:t>{value}</a:t></a:r></a:p>" for value in values)
    return f"<a:tc {attrs}><a:txBody>{paragraphs}</a:txBody></a:tc>"


def _link(parts: dict[str, str], source: str, kind: str, target: str, namespace: str = _R) -> None:
    directory, _, filename = source.rpartition("/")
    key = f"{directory}/_rels/{filename}.rels"
    links = parts.get(key, "<Relationships></Relationships>")
    entry = f'<Relationship Id="link{len(links)}" Type="{namespace}/{kind}" Target="/{target}"/>'
    parts[key] = links.replace("</Relationships>", entry + "</Relationships>")


def _notes(parts: dict[str, str], page: int, tree: str) -> None:
    path = f"notes/leaf{page}.xml"
    _link(parts, f"pages/{page}.xml", "notesSlide", path)
    parts[path] = f"""<p:notes xmlns:p="{_P}" xmlns:a="{_A}">
        <p:cSld><p:spTree>{tree}</p:spTree></p:cSld></p:notes>"""


def _furniture(root: str, tree: str) -> str:
    return f"""<p:{root} xmlns:p="{_P}" xmlns:a="{_A}" showMasterSp="false">
        <p:cSld><p:spTree>{tree}</p:spTree></p:cSld></p:{root}>"""


def _comments(parts: dict[str, str], page: int, classic: str, modern: str) -> None:
    slide = f"pages/{page}.xml"
    old = f"remarks/plain{page}.xml"
    new = f"remarks/thread{page}.xml"
    if classic:
        _link(parts, slide, "comments", old)
        parts[old] = f'<p:cmLst xmlns:p="{_P}">{classic}</p:cmLst>'
    if modern:
        _link(parts, slide, "comments", new, _MODERN_REL)
        parts[new] = f'<c:cmLst xmlns:c="{_MODERN}" xmlns:a="{_A}">{modern}</c:cmLst>'
        override = f'<Override PartName="/{new}" ContentType="application/vnd.ms-powerpoint.comments+xml"/>'
        parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace("</Types>", override + "</Types>")


def _shape(text: str, placeholder: str = "") -> str:
    return f"""<p:sp><p:nvSpPr><p:nvPr>{placeholder}</p:nvPr></p:nvSpPr>
        <p:txBody><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:txBody></p:sp>"""


def _parts(
    *shapes: str, first: str | None = None, content_type: str = _MAIN, strict: bool = False,
) -> dict[str, str]:
    p, a, r = _P, _A, _R
    if strict:
        p = "http://purl.oclc.org/ooxml/presentationml/main"
        a = "http://purl.oclc.org/ooxml/drawingml/main"
        r = "http://purl.oclc.org/ooxml/officeDocument/relationships"
    number = "" if first is None else f'firstSlideNum="{first}"'
    parts = {
        "[Content_Types].xml": f'<Types><Override PartName="/show/main.xml" ContentType="{content_type}"/></Types>',
        "_rels/.rels": f"""<Relationships><Relationship Id="deck" Type="{r}/officeDocument"
            Target="show/main.xml"/></Relationships>""",
    }
    entries = []
    links = []
    for index, tree in enumerate(shapes, 1):
        entries.append(f'<p:sldId id="{255 + index}" r:id="page{index}"/>')
        links.append(f'<Relationship Id="page{index}" Type="{r}/slide" Target="../pages/{index}.xml"/>')
        parts[f"pages/{index}.xml"] = f"""<p:sld xmlns:p="{p}" xmlns:a="{a}">
            <p:cSld><p:spTree>{tree}</p:spTree></p:cSld></p:sld>"""
    parts["show/main.xml"] = f"""<p:presentation xmlns:p="{p}" xmlns:r="{r}" {number}>
        <p:sldIdLst>{"".join(reversed(entries))}</p:sldIdLst>
        <p:custShowLst><p:custShow><p:sldLst><p:sld r:id="unused"/></p:sldLst></p:custShow></p:custShowLst>
        </p:presentation>"""
    parts["show/_rels/main.xml.rels"] = f'<Relationships>{"".join(links)}</Relationships>'
    return parts


@dataclass(frozen=True, slots=True, repr=False)
class PresentationSentinel:
    author: str = "INVENTED_DECK_AUTHOR_SENTINEL"
    comment: str = "INVENTED_DECK_COMMENT_SENTINEL"
    title: str = "INVENTED_DECK_TITLE_SENTINEL"
    note: str = "INVENTED_DECK_NOTE_SENTINEL"
    banner: str = "INVENTED_DECK_BANNER_SENTINEL"
    alternative: str = "INVENTED_DECK_ALTERNATIVE_SENTINEL"

    def payload(self, *, broken: bool = False) -> bytes:
        picture = f'<p:pic><p:nvPicPr><p:cNvPr descr="{self.alternative}" title="{self.alternative}"/></p:nvPicPr></p:pic>'
        parts = _parts(_shape(self.title, '<p:ph type="title"/>') + picture)
        _notes(parts, 1, _shape(self.note))
        _comments(parts, 1, f'<p:cm authorId="7"><p:text>{self.comment}</p:text></p:cm>', "")
        _link(parts, "show/main.xml", "commentAuthors", "people/authors.xml")
        parts["people/authors.xml"] = f"""<p:cmAuthorLst xmlns:p="{_P}">
            <p:cmAuthor id="7" name="{self.author}"/></p:cmAuthorLst>"""
        _link(parts, "pages/1.xml", "slideLayout", "layout/banner.xml")
        parts["layout/banner.xml"] = _furniture("sldLayout", _shape(self.banner))
        if broken:
            # Refuse after all three slide stories and the banner have been read.
            _link(parts, "layout/banner.xml", "slideMaster", f"missing/{self.author}.xml")
        return zip_bytes({
            name.replace("show/", "ppt/").replace("main.xml", "presentation.xml"):
                xml.replace("show/main.xml", "ppt/presentation.xml")
            for name, xml in parts.items()
        })

    def canonical(self) -> str:
        return f"{self.title}\n\n{self.note}\n\n[Comment by {self.author}: {self.comment}]\n\n{self.banner}"


class Presentation(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name) / "input"
        self.output = Path(directory.name) / "output"

    def read(self, parts: dict[str, str]) -> docwire.Document:
        self.source.write_bytes(zip_bytes(parts))
        reader = load_reader(READERS["presentation"])
        self.assertIs(reader, presentation.read_path)
        reader(self.source, self.output, Limits())
        with self.output.open("rb") as source:
            return docwire.assemble(source, PRESENTATION_OUTPUT_BYTES)

    def test_list_order_includes_blank_slides_and_ignores_custom_shows(self) -> None:
        for strict in (False, True):
            parts = _parts(_shape("Invented tail"), "", _shape("Invented start"), strict=strict)
            parts["ppt/presentation.xml"] = "Unused part"
            with self.subTest(strict=strict):
                deck = self.read(parts)
                self.assertEqual(deck.form, "presentation")
                self.assertEqual(deck.first_slide_number, 1)
                self.assertEqual(deck.counts, docwire.Closing(slides=3, paragraphs=2))
                self.assertEqual(
                    [(story.name, story.position) for story in deck.stories],
                    [("slide", 1), ("slide", 2), ("slide", 3)],
                )
                self.assertEqual([story.blocks for story in deck.stories], [
                    (docwire.Block("paragraph", "Invented start"),), (),
                    (docwire.Block("paragraph", "Invented tail"),),
                ])

    def test_titles_only_by_the_shape_and_runs_join_before_normalization(self) -> None:
        tree = _shape("Lighthouse", '<p:ph type="title"/>') + _shape("Harbor", '<p:ph type="ctrTitle"/>')
        tree += _shape("Quay", "<p:ph/>") + _shape("Pier", '<p:ph type="body"/>')
        tree += """<p:sp><p:txBody><a:p><a:r><a:t>  Cafe</a:t></a:r><a:r><a:t>́ dock  </a:t></a:r></a:p>
            <a:p/><a:p><a:r><a:t>  </a:t></a:r></a:p><a:p><a:r><a:t>Wharf</a:t></a:r></a:p>
            </p:txBody></p:sp>"""
        tree += f'<extra xmlns="urn:invented">{_shape("Excluded")}</extra>'
        with patch.object(package, "XML_BLOCK_BYTES", 3):
            deck = self.read(_parts(tree))
        self.assertEqual(deck.counts, docwire.Closing(slides=1, headings=2, paragraphs=4))
        self.assertEqual(deck.stories[0].blocks, (
            docwire.Block("heading", "Lighthouse", level=1), docwire.Block("heading", "Harbor", level=1),
            docwire.Block("paragraph", "Quay"), docwire.Block("paragraph", "Pier"),
            docwire.Block("paragraph", "Café dock"), docwire.Block("paragraph", "Wharf"),
        ))

    def test_nested_groups_tables_and_text_shapes_in_drawing_order(self) -> None:
        merged = _cell("North", "bay", attrs='gridSpan="2" rowSpan="2"') + _cell(attrs='hMerge="1"')
        continuation = _cell(attrs='vMerge="1"') + _cell(attrs='vMerge="true" hMerge="true"')
        grid = _table(merged, continuation, _cell("  ") + _cell("Harbor"))
        group = f'<p:grpSp>{_shape("Inside")}<p:grpSp>{grid}{_shape("After table")}</p:grpSp></p:grpSp>'
        other = _table(_cell("Second table"))
        parts = _parts(other, _shape("Start") + group + other + _shape("Finish"))
        deck = self.read(parts)
        self.assertEqual(deck.stories[0].blocks, (
            docwire.Block("paragraph", "Start"), docwire.Block("paragraph", "Inside"),
            docwire.Block("row", table=1, row=1, cells=("North bay", "")),
            docwire.Block("row", table=1, row=3, cells=("", "Harbor")),
            docwire.Block("paragraph", "After table"),
            docwire.Block("row", table=2, row=1, cells=("Second table",)),
            docwire.Block("paragraph", "Finish"),
        ))
        self.assertEqual(deck.stories[1].blocks, (docwire.Block("row", table=1, row=1, cells=("Second table",)),))
        self.assertEqual((deck.counts.tables, deck.counts.rows), (3, 4))

    def test_three_slides_with_notes_and_a_blank_table_row_keep_their_file_ranges(self) -> None:
        title = '<p:ph type="title"/>'
        grid = _table(
            _cell("North") + _cell("South"),
            _cell() + _cell("   "),
            _cell("Ridge") + _cell("Valley"),
        )
        parts = _parts(
            _shape("Shore", title) + _shape("Inlet"),
            _shape("Compass", title) + grid,
            _shape("Channel", title) + _shape("Passage"),
            first="5",
        )
        _notes(parts, 3, _shape("First signal"))
        _notes(parts, 1, _shape("Final signal"))
        deck = self.read(parts)
        self.assertEqual([(story.name, story.position) for story in deck.stories], [
            ("slide", 1), ("notes", 1), ("slide", 2), ("slide", 3), ("notes", 3),
        ])
        text, sections, anchors, counts, protected = slidedecks.build(
            deck, PIPELINES[PIPELINE_VERSION], len, ceiling_bytes=PRESENTATION_OUTPUT_BYTES,
        )
        pieces = (
            "Channel\n\nPassage\n\nFirst signal",
            "Compass\n\nNorth\tSouth\n\nRidge\tValley",
            "Shore\n\nInlet\n\nFinal signal",
        )
        self.assertEqual(text, "\n\n".join(pieces))
        self.assertEqual(protected, ())
        self.assertEqual([anchor.label for anchor in anchors], ["5", "6", "7"])
        self.assertEqual([text[a.char_start:a.char_end] for a in anchors], list(pieces))
        self.assertEqual([s.section_type for s in sections], ["body", "table", "body"])
        self.assertEqual(
            [text[s.char_start:s.char_end] for s in sections],
            [pieces[0] + "\n\n", pieces[1] + "\n\n", pieces[2]],
        )
        self.assertEqual((dict(counts)["notes_pages"], dict(counts)["rows"]), (2, 2))
        self.assertEqual(anchors[1].attrs["rows"], [
            {"table": 1, "row": row, "cells": [[text.index(v), text.index(v) + len(v)] for v in cells]}
            for row, cells in ((1, ("North", "South")), (3, ("Ridge", "Valley")))
        ])

    def test_group_depth_is_independent_of_the_python_call_stack(self) -> None:
        depth = sys.getrecursionlimit() + 1
        shapes = "<p:grpSp>" * depth + _shape("Deep quay") + "</p:grpSp>" * depth
        self.assertEqual(self.read(_parts(shapes)).stories[0].blocks, (docwire.Block("paragraph", "Deep quay"),))

    def test_alternate_content_selects_once_with_scoped_prefixes_or_falls_back(self) -> None:
        tree = f"""<mc:AlternateContent xmlns:mc="{_MC}" xmlns:alias="{_A}" xmlns:other="urn:unknown">
            <mc:Choice Requires="p other">{_shape("Wrong")}</mc:Choice>
            <mc:Choice Requires="alias" xmlns:alias="urn:shadow">{_shape("Shadow")}</mc:Choice>
            <mc:Choice Requires="alias p">
                <p:grpSp>{_shape("Chosen")}<mc:AlternateContent>
                    <mc:Choice Requires="unknown">{_shape("Missing")}</mc:Choice>
                    <mc:Fallback>{_shape("Nested fallback")}</mc:Fallback>
                </mc:AlternateContent></p:grpSp>
            </mc:Choice>
            <mc:Choice Requires="p">{_shape("Later")}</mc:Choice>
            <mc:Fallback>{_shape("Unused")}</mc:Fallback>
        </mc:AlternateContent>
        <mc:AlternateContent xmlns:mc="{_MC}"><mc:Choice Requires="alias">{_shape("Out of scope")}</mc:Choice>
            <mc:Fallback>{_shape("Fallback")}</mc:Fallback></mc:AlternateContent>
        <mc:AlternateContent xmlns:mc="{_MC}"><mc:Choice Requires="missing">{_shape("Hidden")}</mc:Choice>
        </mc:AlternateContent>"""
        for strict in (False, True):
            with self.subTest(strict=strict):
                deck = self.read(_parts(tree, strict=strict))
                self.assertEqual(
                    [block.text for block in deck.stories[0].blocks], ["Chosen", "Nested fallback", "Fallback"],
                )

    def test_breaks_fields_math_and_unknown_wrappers_in_a_paragraph(self) -> None:
        shape = f"""<p:sp xmlns:mc="{_MC}" xmlns:m="{_MATH}" xmlns:x="urn:invented"
            xmlns:a14="http://schemas.microsoft.com/office/drawing/2010/main"><p:txBody>
            <a:p><a:r><a:t>Marker</a:t></a:r><a:br/><a:fld type="slidenum"><a:t>918</a:t></a:fld>
            <x:extra><a:r><a:t>Discarded</a:t></a:r><a:br/></x:extra>
            <a:r><a:t> on </a:t></a:r><a:fld type="datetime1"><a:t>Mayday</a:t></a:fld>
            <mc:AlternateContent><mc:Choice Requires="a14 m"><a14:m><m:oMath>
                <m:r><m:t> x</m:t></m:r><m:sSup><m:sup><m:r><m:t>2</m:t></m:r></m:sup></m:sSup>
            </m:oMath></a14:m></mc:Choice><mc:Fallback><a:r><a:t>Other</a:t></a:r></mc:Fallback>
            </mc:AlternateContent></a:p></p:txBody></p:sp>"""
        with patch.object(package, "XML_BLOCK_BYTES", 2):
            deck = self.read(_parts(shape))
        self.assertEqual(deck.stories[0].blocks, (docwire.Block("paragraph", "Marker\n918 on Mayday x2"),))

    def test_notes_in_drawing_order_without_title_or_slide_image(self) -> None:
        parts = _parts(_shape("Last"), _shape("Middle"), _shape("First"))
        image = _shape("Picture prompt", '<p:ph type="sldImg"/>')
        _notes(parts, 3, image + _shape("Body", '<p:ph type="body"/>') +
               f'<p:grpSp>{_shape("Added box")}</p:grpSp>' + _shape("Plain title", '<p:ph type="title"/>'))
        _notes(parts, 2, image + "<p:pic><p:nvPicPr><p:nvPr><p:ph type='sldImg'/></p:nvPr></p:nvPicPr></p:pic>")
        deck = self.read(parts)
        self.assertEqual([(s.name, s.position) for s in deck.stories], [
            ("slide", 1), ("notes", 1), ("slide", 2), ("notes", 2), ("slide", 3),
        ])
        self.assertEqual(deck.stories[1].blocks, tuple(
            docwire.Block("paragraph", text) for text in ("Body", "Added box", "Plain title")
        ))
        self.assertEqual((deck.stories[3].blocks, deck.stories[3].end), ((), docwire.StoryEnd()))
        self.assertEqual(deck.counts, docwire.Closing(slides=3, notes_pages=2, paragraphs=6))
        _link(parts, "pages/2.xml", "notesSlide", "notes/leaf3.xml")
        with self.assertRaises(package.PackageError):
            self.read(parts)
        self.assertFalse(self.output.exists())

    def test_six_main_types_and_other_office_types(self) -> None:
        for kind in ("presentation", "slideshow", "template"):
            for content_type in (
                f"application/vnd.openxmlformats-officedocument.presentationml.{kind}.main+xml",
                f"application/vnd.ms-powerpoint.{kind}.macroEnabled.main+xml",
            ):
                with self.subTest(content_type=content_type):
                    deck = self.read(_parts(_shape("Invented"), content_type=content_type))
                    self.assertEqual(deck.counts.slides, 1)
        for other in ("wordprocessingml.document", "spreadsheetml.sheet"):
            with self.subTest(other=other), self.assertRaises(ReaderRefusal) as raised:
                content_type = f"application/vnd.openxmlformats-officedocument.{other}.main+xml"
                self.read(_parts(_shape("Invented"), content_type=content_type))
            self.assertEqual(raised.exception.reason, "unlisted")
            self.assertFalse(self.output.exists())

    def test_first_slide_number(self) -> None:
        for first in ("0", "5", "00005", "9999"):
            with self.subTest(first=first):
                self.assertEqual(self.read(_parts(_shape("Beacon"), first=first)).first_slide_number, int(first))
        for first in ("", "-1", "10000", "1.5", "1_0", "Invented"):
            with self.subTest(first=first), self.assertRaises(package.PackageError) as raised:
                self.read(_parts(_shape("Beacon"), first=first))
            self.assertNotIn("Invented", str(raised.exception))
            self.assertFalse(self.output.exists())

    def test_broken_or_repeated_slide_relationship_removes_partial_wire(self) -> None:
        parts = _parts(_shape("End"), _shape("Start"))
        main = "show/main.xml"
        rels = "show/_rels/main.xml.rels"
        for part, old, new in (
            ("_rels/.rels", "/officeDocument", "/other"),
            (main, 'r:id="page1"', ""), (main, "page1", "absent"), (main, "page1", "page2"),
            (rels, 'Id="page1"', 'Id="page1" TargetMode="External"'),
            (rels, "pages/1.xml", "missing.xml"), (rels, "pages/1.xml", "PAGES/2.xml"),
            (rels, "/slide", "/other"),
        ):
            with self.subTest(part=part, new=new), self.assertRaises(package.PackageError):
                self.read({**parts, part: parts[part].replace(old, new, 1)})
            self.assertFalse(self.output.exists())

    def test_comments_and_replies_are_marked_after_the_notes_with_distinct_author_lists(self) -> None:
        parts = _parts(_shape("Invented harbor"), _shape("Invented point"))
        _notes(parts, 2, _shape("Private cove"))
        _link(parts, "show/main.xml", "commentAuthors", "people/plain.xml")
        _link(parts, "show/main.xml", "authors", "people/new.xml", _MODERN_REL)
        parts["people/plain.xml"] = f"""<p:cmAuthorLst xmlns:p="{_P}">
            <p:cmAuthor id="8" name="Captain Violet" initials="CV"/></p:cmAuthorLst>"""
        parts["people/new.xml"] = f"""<c:authorLst xmlns:c="{_MODERN}">
            <c:author id="8" name="Pilot Indigo"/><c:author id="9" name="Mate Scarlet"/></c:authorLst>"""
        classic = """<p:cm authorId="8" dt="2033-05-08T14:00:00Z" idx="1"><p:pos x="10" y="10"/>
            <p:text>Check
the buoy</p:text></p:cm>"""
        modern = """<c:cm authorId="8" created="2033-05-09T09:00:00Z" id="post" status="resolved">
            <c:replyLst><c:reply id="reply" authorId="9" created="2033-05-10T12:00:00Z">
            <c:txBody><a:p><a:r><a:t>Checked</a:t></a:r><a:br/><a:r><a:t>by boat</a:t></a:r></a:p>
            <a:p><a:r><a:t>today</a:t></a:r></a:p></c:txBody></c:reply></c:replyLst>
            <c:txBody><a:p><a:r><a:t>Check the </a:t></a:r><a:r><a:t>buoy</a:t></a:r></a:p></c:txBody>
            </c:cm>"""
        _comments(parts, 2, classic, modern)
        _comments(parts, 1, '<p:cm authorId="absent"><p:text>Still here</p:text></p:cm>', "")
        with patch.object(
            package.Package, "namespaced_xml", autospec=True, side_effect=package.Package.namespaced_xml,
        ) as read:
            deck = self.read(parts)
        opened = [call.args[1] for call in read.call_args_list]
        for path in ("people/plain.xml", "people/new.xml"):
            self.assertEqual(opened.count(path), 1)
            self.assertLess(opened.index(path), opened.index("pages/2.xml"))
        self.assertEqual([story.name for story in deck.stories], ["slide", "notes", "comments", "slide", "comments"])
        self.assertEqual(deck.stories[2].blocks, (docwire.Block("paragraph", marks=(
            docwire.Mark("comment", "Check the buoy", 0, "Captain Violet", "2033-05-08T14:00:00Z"),
            docwire.Mark("comment", "Check the buoy", 0, "Pilot Indigo", "2033-05-09T09:00:00Z"),
            docwire.Mark("comment", "Checked by boat today", 0, "Mate Scarlet", "2033-05-10T12:00:00Z"),
        )),))
        self.assertEqual(deck.stories[4].blocks, (docwire.Block("paragraph", marks=(
            docwire.Mark("comment", "Still here", 0),
        )),))
        text, _, anchors, counts, protected = slidedecks.build(
            deck, PIPELINES[PIPELINE_VERSION], len, ceiling_bytes=PRESENTATION_OUTPUT_BYTES,
        )
        lines = (
            "[Comment by Captain Violet, 2033-05-08: Check the buoy]",
            "[Comment by Pilot Indigo, 2033-05-09: Check the buoy]",
            "[Comment by Mate Scarlet, 2033-05-10: Checked by boat today]",
        )
        self.assertEqual(text, "Invented point\n\nPrivate cove\n\n" + "\n".join(lines) +
                         "\n\nInvented harbor\n\n[Comment: Still here]")
        self.assertEqual([text[left:right] for left, right in protected], [*lines, "[Comment: Still here]"])
        self.assertEqual(anchors[0].attrs["marks"], [
            {"kind": "comment", "range": list(span)} for span in protected[:len(lines)]
        ])
        self.assertEqual(dict(counts)["comments"], len(protected))

    def test_comments_alone_count_and_a_wrong_modern_content_type_refuses_the_whole_deck(self) -> None:
        parts = _parts("")
        _comments(parts, 1, "", """<c:cm id="single" authorId="missing">
            <c:txBody><a:p><a:r><a:t>Only remark</a:t></a:r></a:p></c:txBody></c:cm>""")
        deck = self.read(parts)
        self.assertEqual(deck.stories[1].blocks[0].marks, (docwire.Mark("comment", "Only remark", 0),))
        self.assertEqual(deck.counts.comments, 1)
        types = "[Content_Types].xml"
        parts[types] = parts[types].replace("application/vnd.ms-powerpoint.comments+xml", "application/xml")
        with self.assertRaises(package.PackageError) as raised:
            self.read(parts)
        self.assertNotIn("Only remark", str(raised.exception))
        self.assertFalse(self.output.exists())

    def run_child(self, payload: bytes) -> subprocess.CompletedProcess[bytes]:
        root = self.source.parent
        (root / child.LIMITS_FILE).write_text(json.dumps(asdict(TEST_LIMITS)), encoding="ascii")
        (root / child.INPUT_FILE).write_bytes(payload)
        return subprocess.run(
            [sys.executable, "-B", "-m", "gideon.parse.child", READERS["presentation"]],
            cwd=root, env={"PYTHONPATH": str(ROOT)}, capture_output=True, check=False,
        )

    def test_deck_sentinels_stay_out_of_child_streams_errors_and_anchor_attributes(self) -> None:
        marked = PresentationSentinel()
        result = self.run_child(marked.payload())
        self.assertEqual(result.returncode, 0)
        self.assertEqual((result.stdout, result.stderr), (b"", b""))
        with self.output.open("rb") as source:
            deck = docwire.assemble(source, PRESENTATION_OUTPUT_BYTES)
        text, _, anchors, _, _ = slidedecks.build(
            deck, PIPELINES[PIPELINE_VERSION], len, ceiling_bytes=PRESENTATION_OUTPUT_BYTES,
        )
        self.assertEqual(text, marked.canonical())
        self.assertNotIn(marked.alternative, text)
        self.assertNotIn(marked.alternative.encode(), self.output.read_bytes())
        anchor, = anchors
        self.assertEqual(anchor.attrs["pictures"], 1)
        self.output.unlink()
        broken = marked.payload(broken=True)
        result = self.run_child(broken)
        self.assertEqual(result.returncode, child.CHILD_STATUS["reader"])
        self.assertEqual((result.stdout, result.stderr), (b"", b""))
        self.assertFalse(self.output.exists())
        self.source.write_bytes(broken)
        with self.assertNoLogs(level="DEBUG"), self.assertRaises(package.PackageError) as raised:
            presentation.read_path(self.source, self.output, Limits())
        self.assertFalse(self.output.exists())
        for marker in astuple(marked):
            self.assertNotIn(marker, str(raised.exception))
            self.assertNotIn(marker, repr(raised.exception))
            self.assertNotIn(marker, json.dumps(anchor.attrs))

    def test_child_distinguishes_other_office_types_damage_and_no_text_without_output(self) -> None:
        broken = _parts(_shape("Last"), _shape("First"))
        del broken["pages/1.xml"]
        doctype = _parts(_shape("Last"), _shape("First"))
        doctype["pages/1.xml"] = '<!DOCTYPE p:sld [<!ENTITY example "Invented">]>' + doctype["pages/1.xml"]
        duplicate = _parts(_shape("Invented"))
        duplicate["PAGES/1.XML"] = duplicate["pages/1.xml"]
        traversal = _parts(_shape("Invented"))
        links = "show/_rels/main.xml.rels"
        traversal[links] = traversal[links].replace("../pages/", "../../outside/")
        office = "application/vnd.openxmlformats-officedocument"
        for parts, reason in (
            (_parts(_shape("Workbook"), content_type=f"{office}.spreadsheetml.sheet.main+xml"), "unlisted"),
            (_parts(_shape("Letter"), content_type=f"{office}.wordprocessingml.document.main+xml"), "unlisted"),
            (broken, "reader"), (doctype, "reader"), (duplicate, "reader"), (traversal, "reader"),
            (_parts(_shape(" ")), "empty"),
        ):
            with self.subTest(reason=reason):
                result = self.run_child(zip_bytes(parts))
                self.assertEqual(result.returncode, child.CHILD_STATUS[reason])
                self.assertEqual((result.stdout, result.stderr), (b"", b""))
                self.assertFalse(self.output.exists())

    def test_wire_ceiling_refuses_the_first_excess_byte_and_removes_the_partial_file(self) -> None:
        self.read(_parts(_shape("Invented lighthouse"), _shape("Invented harbor")))
        size = self.output.stat().st_size
        presentation.read_path(self.source, self.output, Limits(), ceiling_bytes=size)
        self.assertEqual(self.output.stat().st_size, size)
        with self.assertRaisesRegex(LimitExceeded, "^written$"):
            presentation.read_path(self.source, self.output, Limits(), ceiling_bytes=size - 1)
        self.assertFalse(self.output.exists())

    def test_hidden_slide_and_hidden_shapes_are_independent_and_keep_normalized_ranges(self) -> None:
        title = _shape("  Café ⚓  ", '<p:ph type="title"/>').replace(
            "<p:nvSpPr>", '<p:nvSpPr><p:cNvPr hidden="true"/>',
        ).replace("</p:txBody>", "<a:p><a:r><a:t>Next</a:t></a:r></a:p></p:txBody>")
        grid = _table(_cell("North") + _cell("Bay")).replace(
            "<p:graphicFrame>", '<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr hidden="1"/></p:nvGraphicFramePr>',
        )
        for value in ("false", "0"):
            with self.subTest(show=value):
                parts = _parts(_shape("Open"), title + grid + _shape("Public"))
                parts["pages/1.xml"] = parts["pages/1.xml"].replace("<p:sld ", f'<p:sld show="{value}" ', 1)
                deck = self.read(parts)
                self.assertEqual([s.hidden for s in deck.stories], [False, True])
                self.assertEqual(deck.stories[0].blocks, (
                    docwire.Block("heading", "Café ⚓", level=1, hidden=((0, len("Café ⚓")),)),
                    docwire.Block("heading", "Next", level=1, hidden=((0, len("Next")),)),
                    docwire.Block("row", cells=("North", "Bay"), table=1, row=1, hidden=((0, len("North\tBay")),)),
                    docwire.Block("paragraph", "Public"),
                ))
                self.assertEqual(deck.stories[1].blocks, (docwire.Block("paragraph", "Open"),))
                self.assertEqual((deck.counts.hidden_slides, deck.counts.hidden), (1, 3))

    def test_a_hidden_group_hides_every_shape_inside_it_to_any_depth(self) -> None:
        hidden = '<p:nvGrpSpPr><p:cNvPr hidden="1"/></p:nvGrpSpPr>'
        grid = _table(_cell("Dock") + _cell("Pier"))
        group = (
            f"<p:grpSp>{hidden}{_shape('Outer')}"
            f"<p:grpSp><p:nvGrpSpPr><p:cNvPr/></p:nvGrpSpPr>{_shape('Inner')}{grid}</p:grpSp></p:grpSp>"
        )
        shown = f"<p:grpSp><p:nvGrpSpPr><p:cNvPr/></p:nvGrpSpPr>{_shape('Shown')}</p:grpSp>"
        deck = self.read(_parts(group + shown + _shape("After")))
        self.assertEqual(deck.stories[0].blocks, (
            docwire.Block("paragraph", "Outer", hidden=((0, len("Outer")),)),
            docwire.Block("paragraph", "Inner", hidden=((0, len("Inner")),)),
            docwire.Block("row", cells=("Dock", "Pier"), table=1, row=1, hidden=((0, len("Dock\tPier")),)),
            docwire.Block("paragraph", "Shown"),
            docwire.Block("paragraph", "After"),
        ))
        self.assertEqual(deck.counts.hidden, 3)

    def test_unread_frame_and_picture_parts_stay_closed_and_out_of_the_wire(self) -> None:
        picture = f"""<p:pic xmlns:r="{_R}" xmlns:p14="{_P14}">
            <p:nvPicPr><p:cNvPr descr="Invented private caption" title="Invented private title"/>
            <p:nvPr>LINKS</p:nvPr></p:nvPicPr><p:blipFill><a:blip r:embed="image"/></p:blipFill></p:pic>"""
        video = '<a:videoFile r:link="video"/><a:extLst><a:ext><p14:media r:embed="media"/></a:ext></a:extLst>'
        chart = _A.removesuffix("/main") + "/chart"
        diagram = _A.removesuffix("/main") + "/diagram"
        tree = (
            picture.replace("LINKS", "") + picture.replace("LINKS", video) +
            picture.replace("LINKS", '<a:audioFile r:link="audio"/>') +
            _frame(_P.removesuffix("/main") + "/ole", f'<p:oleObj r:id="oleObject">{picture}</p:oleObj>') +
            f'<p14:contentPart xmlns:p14="{_P14}" r:id="contentPart"/>' +
            _frame(chart, f'<c:chart xmlns:c="{chart}" r:id="chart"/>') +
            _frame(diagram, f'<d:relIds xmlns:d="{diagram}" r:dm="diagramData"/>')
        )
        parts = _parts(_shape("After"), f'<p:grpSp xmlns:r="{_R}">{tree}</p:grpSp>')
        links = []
        for kind in ("image", "audio", "video", "media", "oleObject", "contentPart", "chart", "diagramData"):
            target = f"unread/{kind}.xml"
            links.append(f'<Relationship Id="{kind}" Type="{_R}/{kind}" Target="/{target}"/>')
            parts[target] = "This part is deliberately not XML."
        parts["pages/_rels/2.xml.rels"] = f'<Relationships>{"".join(links)}</Relationships>'
        original = zipfile.ZipFile.open
        with patch.object(zipfile.ZipFile, "open", autospec=True, side_effect=original) as read:
            deck = self.read(parts)
        opened = [call.args[1].filename for call in read.call_args_list if call.args[0].mode == "r"]
        self.assertIn("pages/_rels/2.xml.rels", opened)
        self.assertFalse(any(part.startswith("unread/") for part in opened))
        self.assertNotIn(b"Invented private", self.output.read_bytes())
        self.assertEqual(deck.stories[0].blocks, ())
        self.assertEqual(deck.stories[0].end, docwire.StoryEnd(pictures=1, media=2, objects=2, charts=1, diagrams=1))
        self.assertEqual(deck.stories[1].end, docwire.StoryEnd())
        self.assertEqual(deck.counts, docwire.Closing(
            slides=2, paragraphs=1, pictures=1, media=2, objects=2, charts=1, diagrams=1,
        ))

    def test_layout_before_master_once_in_first_use_order_with_only_unprompted_text(self) -> None:
        parts = _parts(_shape("Third"), _shape("Second"), _shape("First"))
        for index, layout in ((1, "a"), (2, "b"), (3, "b")):
            _link(parts, f"pages/{index}.xml", "slideLayout", f"layouts/{layout}.xml")
        for layout in ("a", "b"):
            _link(parts, f"layouts/{layout}.xml", "slideMaster", "masters/shared.xml")
        prompt = _shape("Invented prompt", '<p:ph type="title"/>') + _shape("Default prompt", "<p:ph/>")
        parts["layouts/b.xml"] = _furniture("sldLayout", prompt + _shape("North banner") + "<p:pic/>")
        parts["layouts/a.xml"] = _furniture("sldLayout", _shape("South banner") + _table(_cell("Layout cell")))
        parts["masters/shared.xml"] = _furniture("sldMaster", _shape("Seal") + prompt + _table(_cell("Master cell")))
        _link(parts, "show/main.xml", "slideMaster", "masters/unused.xml")
        _link(parts, "show/main.xml", "notesMaster", "masters/unused-notes.xml")
        _link(parts, "masters/shared.xml", "theme", "themes/unused.xml")
        original = package.Package.namespaced_xml
        with patch.object(package.Package, "namespaced_xml", autospec=True, side_effect=original) as read:
            deck = self.read(parts)
        self.assertEqual([call.args[1] for call in read.call_args_list], [
            "show/main.xml", "pages/3.xml", "pages/2.xml", "pages/1.xml",
            "layouts/b.xml", "masters/shared.xml", "layouts/a.xml",
        ])
        self.assertEqual([s.name for s in deck.stories], ["slide", "slide", "slide", "furniture"])
        self.assertEqual(deck.stories[-1].blocks, (
            docwire.Block("paragraph", "North banner"), docwire.Block("paragraph", "Seal"),
            docwire.Block("row", cells=("Master cell",), table=1, row=1),
            docwire.Block("paragraph", "South banner"),
            docwire.Block("row", cells=("Layout cell",), table=2, row=1),
        ))
        self.assertEqual(deck.stories[-1].end, docwire.StoryEnd(placeholders=4, pictures=1))
        self.assertNotIn(b"prompt", self.output.read_bytes())

    def test_furniture_alone_counts_as_text_and_an_empty_layout_adds_no_story(self) -> None:
        parts = _parts("")
        _link(parts, "pages/1.xml", "slideLayout", "layouts/only.xml")
        parts["layouts/only.xml"] = _furniture("sldLayout", _shape("Posted hours"))
        deck = self.read(parts)
        text, sections, anchors, _, _ = slidedecks.build(
            deck, PIPELINES[PIPELINE_VERSION], len, ceiling_bytes=PRESENTATION_OUTPUT_BYTES,
        )
        self.assertEqual(text, "Posted hours")
        self.assertEqual([s.section_type for s in sections], ["unknown"])
        self.assertEqual(anchors, ())
        parts.update(_parts(_shape("Only slide")))
        parts["layouts/only.xml"] = _furniture("sldLayout", "")
        self.assertEqual([s.name for s in self.read(parts).stories], ["slide"])
        parts["layouts/only.xml"] = _furniture("sldLayout", _shape("Title prompt", "<p:ph/>"))
        furniture = self.read(parts).stories[-1]
        self.assertEqual((furniture.name, furniture.blocks, furniture.end), (
            "furniture", (), docwire.StoryEnd(placeholders=1),
        ))

    def test_no_block_refused_empty(self) -> None:
        for parts in (_parts(), _parts("", _shape("   "))):
            with self.assertRaises(ReaderRefusal) as raised:
                self.read(parts)
            self.assertEqual(raised.exception.reason, "empty")
            self.assertFalse(self.output.exists())
