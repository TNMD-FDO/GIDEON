"""Canonical text, sections and file numbering over invented slides and assembled stories."""

import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

import test_worker_tokens
import test_worker_upload
from parse_type_cases import zip_bytes
from test_parse_presentation import _furniture, _link, _notes, _parts, _shape

from gideon.parse import allowlist, docwire, presentation
from gideon.parse.docwire import Block, Header, Mark, Story, StoryEnd
from gideon.parse.limits import PRESENTATION_OUTPUT_BYTES, Limits
from gideon.turn import citation
from gideon.worker import documents, slidedecks, tokens, upload, worddocs
from gideon.worker.pipeline import PIPELINE_VERSION, PIPELINES

_PIPELINE = PIPELINES[PIPELINE_VERSION]


def _deck(*records: docwire.Record, first: int = 1) -> docwire.Document:
    wire = BytesIO()
    writer = docwire.DocumentWriter(wire, PRESENTATION_OUTPUT_BYTES)
    writer.write(Header(form="presentation", first_slide_number=first))
    for record in records:
        writer.write(record)
    writer.write(writer.closing())
    wire.seek(0)
    return docwire.assemble(wire, PRESENTATION_OUTPUT_BYTES)


def _wire(parts: dict[str, str]) -> bytes:
    with TemporaryDirectory() as directory:
        source = Path(directory) / "deck"
        output = Path(directory) / "wire"
        source.write_bytes(zip_bytes(parts))
        presentation.read_path(source, output, Limits())
        return output.read_bytes()


def _read(parts: dict[str, str]) -> docwire.Document:
    return docwire.assemble(BytesIO(_wire(parts)), PRESENTATION_OUTPUT_BYTES)


class SlideDecks(unittest.TestCase):
    def test_three_slides_in_list_order_with_titles_body_table_and_two_notes_pages(self) -> None:
        title = '<p:ph type="title"/>'
        parts = _parts(
            _shape("Island", title) + _shape("Beacon"),
            _shape("Distances", title),
            _shape("Harbor", title) + _shape("Quay"),
            first="5",
        )
        document = _read(parts)
        self.assertEqual(document.first_slide_number, 5)
        self.assertEqual([story.blocks[0].text for story in document.stories], ["Harbor", "Distances", "Island"])

        # Supply the table and notes at the wire boundary alongside the reader's shape blocks.
        records: list[docwire.Record] = []
        for story in document.stories:
            records.extend((Story(story.name, story.position), *story.blocks))
            if story.position == 2:
                records.append(Block("row", table=1, row=1, cells=("East", "West")))
            records.append(story.end)
            if story.position in (1, 3):
                note = "First note" if story.position == 1 else "Final note"
                records.extend((Story("notes", story.position), Block("paragraph", note), StoryEnd()))
        assert document.first_slide_number is not None
        deck = _deck(*records, first=document.first_slide_number)
        text, sections, anchors, counts, protected = slidedecks.build(
            deck, _PIPELINE, len, ceiling_bytes=PRESENTATION_OUTPUT_BYTES,
        )
        pieces = ("Harbor\n\nQuay\n\nFirst note", "Distances\n\nEast\tWest", "Island\n\nBeacon\n\nFinal note")
        self.assertEqual(text, "\n\n".join(pieces))
        self.assertEqual(protected, ())
        self.assertEqual([a.label for a in anchors], ["5", "6", "7"])
        self.assertEqual([a.kind for a in anchors], ["slide"] * len(pieces))
        self.assertEqual([text[a.char_start:a.char_end] for a in anchors], list(pieces))
        self.assertEqual([s.section_type for s in sections], ["body", "table", "body"])
        slices = [text[s.char_start:s.char_end] for s in sections]
        self.assertEqual(slices, [pieces[0] + "\n\n", pieces[1] + "\n\n", pieces[2]])
        self.assertEqual({s.typed_by for s in sections}, {"element"})
        self.assertEqual(dict(counts)["notes_pages"], 2)

        def span(piece: str) -> list[documents.JSONValue]:
            start = text.index(piece)
            return [start, start + len(piece)]

        for position, (anchor, heading, body, notes) in enumerate(zip(
            anchors, ("Harbor", "Distances", "Island"), ("Quay", "East\tWest", "Beacon"),
            ("First note", "", "Final note"), strict=True,
        ), 1):
            expected: dict[str, documents.JSONValue] = {
                "scheme": "file", "rule": slidedecks.SLIDE_RULE, "position": position,
                "text": span(heading + "\n\n" + body), "titles": [span(heading)],
            }
            if notes:
                expected["notes"] = span(notes)
            else:
                expected["rows"] = [{"table": 1, "row": 1, "cells": [span("East"), span("West")]}]
            self.assertEqual(anchor.attrs, expected)
        rows = documents.section_rows("invented", _PIPELINE.version, sections)
        chunks = documents.chunk_rows("invented", _PIPELINE, text, rows, (), len)
        self.assertEqual([text[c.char_start:c.char_end] for c in chunks], slices)

    def test_slide_numbering_ignores_properties_and_cached_fields_and_matter_has_no_locator(self) -> None:
        def field(value: str) -> str:
            return f"""<p:sp><p:txBody><a:p><a:fld type="slidenum">
                <a:t>{value}</a:t></a:fld></a:p></p:txBody></p:sp>"""

        def numbered(slide: str, notes: str, total: str) -> docwire.Document:
            parts = _parts(_shape("Jetty") + field(slide), _shape("Harbor"), first="5")
            _notes(parts, 1, _shape("Signal") + field(notes))
            parts["docProps/app.xml"] = (
                '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
                f"<Slides>{total}</Slides><Pages>{total}</Pages></Properties>"
            )
            parts["_rels/.rels"] = parts["_rels/.rels"].replace(
                "</Relationships>",
                '<Relationship Id="props" Target="docProps/app.xml" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties"/>'
                '</Relationships>',
            )
            return _read(parts)

        text, sections, anchors, _, _ = slidedecks.build(
            numbered("731", "842", "953"), _PIPELINE, len, ceiling_bytes=PRESENTATION_OUTPUT_BYTES,
        )
        self.assertEqual(text, "Harbor\n\nJetty\n\n731\n\nSignal\n\n842")
        rows = documents.anchor_rows("invented-deck", _PIPELINE.version, anchors)
        self.assertEqual([(row.kind, row.label) for row in rows], [("slide", "5"), ("slide", "6")])
        other, _, changed, _, _ = slidedecks.build(
            numbered("137", "248", "359"), _PIPELINE, len, ceiling_bytes=PRESENTATION_OUTPUT_BYTES,
        )
        self.assertNotEqual(text, other)
        self.assertEqual(anchors, changed)
        story_rows = documents.section_rows(rows[1].doc_id, _PIPELINE.version, sections)
        chunks = documents.chunk_rows(rows[1].doc_id, _PIPELINE, text, story_rows, (), len)
        passage = next(chunk for chunk in chunks if chunk.char_start == rows[1].char_start)
        hit = citation.CitationHit(
            number=1, chunk_id=passage.chunk_id, doc_id=passage.doc_id, case_name="Invented coast.pptx",
            reporter_cites=(), docket=None, court_form=None, decided_date=None, section_type=passage.section_type,
            footnote_label=None, authority_tier="matter", precedential="",
        )
        self.assertIsNone(citation.build_citation_parts(hit).line)
        self.assertEqual(citation.render_citation(hit), "Invented coast.pptx [matter] [1]")

    def test_empty_slide_keeps_its_position_between_a_hidden_slide_and_a_visible_one(self) -> None:
        confidential = _shape("Secluded").replace("<p:nvSpPr>", '<p:nvSpPr><p:cNvPr hidden="1"/>')
        parts = _parts(_shape("Cove") + confidential, '<p:pic/>', _shape("Jetty"), first="8")
        parts["pages/3.xml"] = parts["pages/3.xml"].replace("<p:sld ", '<p:sld show="false" ', 1)
        deck = _read(parts)
        text, sections, anchors, counts, _ = slidedecks.build(
            deck, _PIPELINE, len, ceiling_bytes=PRESENTATION_OUTPUT_BYTES,
        )
        self.assertEqual(text, "Jetty\n\nCove\n\nSecluded")
        self.assertEqual([story.position for story in deck.stories], [1, 2, 3])
        self.assertEqual([anchor.label for anchor in anchors], ["8", "10"])
        self.assertIs(anchors[0].attrs["hidden"], True)
        self.assertNotIn("hidden", anchors[1].attrs)
        self.assertEqual(anchors[1].attrs["hidden_text"], [[text.index("Secluded"), len(text)]])
        self.assertEqual([text[s.char_start:s.char_end] for s in sections], ["Jetty\n\n", "Cove\n\nSecluded"])
        self.assertEqual(dict(counts)["slides_without_anchor"], 1)

    def test_hidden_ranges_skips_empty_slide_notes_and_comments_only_and_furniture(self) -> None:
        deck = _deck(
            Story("slide", 1), StoryEnd(pictures=1),
            Story("slide", 2, hidden=True), Block("paragraph", "Bay", hidden=((0, 3),), pictures=1),
            StoryEnd(media=2, pictures=1, objects=1),
            Story("notes", 2), StoryEnd(charts=1, diagrams=2),
            Story("slide", 3), StoryEnd(), Story("notes", 3), Block("paragraph", "Jetty"), StoryEnd(),
            Story("slide", 4), StoryEnd(), Story("comments", 4),
            Block("paragraph", marks=(Mark("comment", "Check", 0),)), StoryEnd(),
            Story("furniture"), Block("paragraph", "Banner"), Block("paragraph", "Footer"), StoryEnd(placeholders=1),
            first=0,
        )
        text, sections, anchors, counts, protected = slidedecks.build(
            deck, _PIPELINE, len, ceiling_bytes=PRESENTATION_OUTPUT_BYTES,
        )
        self.assertEqual(text, "Bay\n\nJetty\n\n[Comment: Check]\n\nBanner\n\nFooter")
        self.assertEqual([a.label for a in anchors], ["1", "2", "3"])
        self.assertEqual([text[a.char_start:a.char_end] for a in anchors], ["Bay", "Jetty", "[Comment: Check]"])
        self.assertEqual(anchors[0].attrs, {
            "scheme": "file", "rule": slidedecks.SLIDE_RULE, "position": 2, "hidden": True,
            "text": [0, 3], "hidden_text": [[0, 3]], "pictures": 2, "media": 2, "objects": 1, "charts": 1, "diagrams": 2,
        })
        self.assertEqual(anchors[1].attrs, {
            "scheme": "file", "rule": slidedecks.SLIDE_RULE, "position": 3, "notes": [5, 10],
        })
        self.assertEqual(anchors[2].attrs, {
            "scheme": "file", "rule": slidedecks.SLIDE_RULE, "position": 4,
            "marks": [{"kind": "comment", "range": list(protected[0])}],
        })
        self.assertEqual([s.section_type for s in sections], ["body", "body", "body", "unknown"])
        self.assertEqual(text[sections[-1].char_start:], "Banner\n\nFooter")
        self.assertEqual("".join(text[s.char_start:s.char_end] for s in sections), text)
        self.assertEqual(counts, (
            ("slides", 4), ("hidden_slides", 1), ("slides_without_anchor", 1), ("notes_pages", 2),
            ("headings", 0), ("paragraphs", 5), ("tables", 0), ("rows", 0), ("comments", 1),
            ("hidden", 1), ("pictures", 3), ("media", 2), ("objects", 1), ("charts", 1),
            ("diagrams", 2), ("placeholders", 1),
        ))

    def test_long_comments_follow_notes_and_stay_whole_in_chunks(self) -> None:
        fixture = test_worker_tokens.FictitiousTokenizer()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        count = tokens.load_counter(fixture.pin, fixture.root)
        maximum = _PIPELINE.chunk_maximum
        mark = Mark("comment", "🦉" * maximum, 0, "Invented", "2031-05-09")
        deck = _deck(
            Story("slide", 1), Block("paragraph", "Pier"), StoryEnd(),
            Story("notes", 1), Block("paragraph", "Fog"), StoryEnd(),
            Story("comments", 1), Block("paragraph", marks=(mark, Mark("comment", "Reply", 0))), StoryEnd(),
            Story("slide", 2), Block("paragraph", "Lantern"), StoryEnd(),
        )
        text, sections, anchors, _, protected = slidedecks.build(
            deck, _PIPELINE, count, ceiling_bytes=PRESENTATION_OUTPUT_BYTES,
        )
        lines = list(worddocs.mark_lines(mark, maximum, count))
        self.assertGreater(len(lines), 1)
        self.assertEqual(text, "Pier\n\nFog\n\n" + "\n".join([*lines, "[Comment: Reply]"]) + "\n\nLantern")
        self.assertEqual([text[start:end] for start, end in protected], [*lines, "[Comment: Reply]"])
        self.assertEqual(anchors[0].attrs["marks"], [
            {"kind": "comment", "range": list(span), **({"continued": True} if 0 < i < len(lines) else {})}
            for i, span in enumerate(protected)
        ])
        rows = documents.section_rows("invented", _PIPELINE.version, sections)
        chunks = documents.chunk_rows("invented", _PIPELINE, text, rows, (), count, protected=protected)
        self.assertEqual(text[chunks[-1].char_start:], "Lantern")
        for chunk in chunks:
            for edge in (chunk.char_start, chunk.char_end):
                self.assertFalse(any(start < edge < end for start, end in protected))
        with self.assertRaises(worddocs.WordOutputError):
            slidedecks.build(deck, _PIPELINE, count, ceiling_bytes=len(text.encode()) - 1)

    def test_furniture_as_the_only_text_reaches_ready_with_a_chunk_and_no_anchor(self) -> None:
        parts = _parts("")
        _link(parts, "pages/1.xml", "slideLayout", "layouts/banner.xml")
        _link(parts, "layouts/banner.xml", "slideMaster", "masters/sign.xml")
        parts["layouts/banner.xml"] = _furniture("sldLayout", _shape("Replace me", "<p:ph/>"))
        parts["masters/sign.xml"] = _furniture("sldMaster", _shape("Invented dock hours"))
        job = test_worker_upload.UploadJob()
        self.addCleanup(job.doCleanups)
        job.setUp()
        accepted = allowlist.ACCEPTED_TYPES["presentation"]
        job.parse_outputs = {"detect": allowlist.typed_wire("ooxml-presentation"), accepted.reader_key: _wire(parts)}
        record = test_worker_upload.FakeRecord()
        job.run_job(record, original=zip_bytes(parts))
        finished = record.transactions[-1]
        self.assertEqual(finished[0][0], upload.FINISH_READY_SQL)
        self.assertFalse(any(sql == documents.ANCHOR_SQL for sql, _ in finished))
        chunk, = [values for sql, values in finished if sql == documents.CHUNK_SQL]
        self.assertEqual(chunk[5:8], ("unknown", 0, len("Invented dock hours")))

    def test_furniture_alone_and_wrong_form(self) -> None:
        deck = _deck(Story("furniture"), Block("paragraph", "Mooring"), StoryEnd())
        text, sections, anchors, _, _ = slidedecks.build(deck, _PIPELINE, len, ceiling_bytes=PRESENTATION_OUTPUT_BYTES)
        self.assertEqual(text, "Mooring")
        self.assertEqual(anchors, ())
        self.assertEqual([(s.section_type, s.typed_by) for s in sections], [("unknown", "element")])
        word = docwire.Document((), docwire.Closing(), "document", None)
        with self.assertRaises(docwire.DocumentWireError) as raised:
            slidedecks.build(word, _PIPELINE, len, ceiling_bytes=PRESENTATION_OUTPUT_BYTES)
        self.assertEqual(raised.exception.args, ())
