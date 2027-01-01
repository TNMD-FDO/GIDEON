"""Canonical Word text, sections and anchors over invented document stories."""

import json
import unittest
from dataclasses import replace
from io import BytesIO

import test_worker_tokens

from gideon.parse import docwire
from gideon.parse.docwire import Block, Mark, Reference, Story, StoryEnd
from gideon.parse.limits import WORD_OUTPUT_BYTES
from gideon.parse.word_numbers import LIST_NUMBER_RULE
from gideon.worker import documents, tokens, worddocs
from gideon.worker.pipeline import PIPELINE_VERSION, PIPELINES

_PIPELINE = PIPELINES[PIPELINE_VERSION]


def _document(*records: docwire.Record) -> docwire.Document:
    wire = BytesIO()
    writer = docwire.DocumentWriter(wire, WORD_OUTPUT_BYTES)
    writer.write(docwire.Header())
    for record in records:
        writer.write(record)
    writer.write(writer.closing())
    wire.seek(0)
    return docwire.assemble(wire, WORD_OUTPUT_BYTES)


class WordDocuments(unittest.TestCase):
    def test_time_anchors_follow_all_paragraphs_and_include_composed_marks(self) -> None:
        notice = "Draft for review"
        spoken = "[00:00:09]  Kite\nflies"
        under = "Original"
        note = "[00:00:10] Check wind"
        document = _document(
            Story("body"),
            Block("row", cells=("Recording", "Kite"), table=1, row=1),
            Block("row", cells=("SHA-256", "Digest"), table=1, row=2),
            Block("paragraph", notice, marks=(Mark("comment", "Draft comment", 0),)),
            Block("paragraph", spoken, marks=(Mark("deleted", "Old", 1),)),
            Block("paragraph", under, marks=(Mark("comment", "Check", 0),)),
            Block("paragraph", note, marks=(Mark("comment", "Review", 0),)),
            Block("paragraph", "Processing record"),
            Block("row", cells=("Engine", "Wind"), table=2, row=1), StoryEnd(),
            Story("footnotes"), Block("paragraph", "Tail", ordinal=1), StoryEnd(),
        )
        text, _, anchors, counts, protected = worddocs.build(
            document, _PIPELINE, len, ceiling_bytes=WORD_OUTPUT_BYTES,
        )
        *paragraphs, segment, moment = anchors
        self.assertEqual([a.kind for a in paragraphs], ["paragraph"] * 9)
        self.assertEqual([a.kind for a in (segment, moment)], ["tr_time", "tr_time"])
        self.assertEqual(text[segment.char_start:segment.char_end], (
            spoken + "\n[Deleted: Old]\n\n" + under + "\n[Comment: Check]"
        ))
        self.assertEqual(text[moment.char_start:moment.char_end], note + "\n[Comment: Review]")
        for anchor in (segment, moment):
            self.assertEqual(anchor.attrs["notice"], [paragraphs[2].char_start, paragraphs[2].char_end])
        self.assertEqual([text[a:b] for a, b in protected], [
            "[Comment: Draft comment]", "[Deleted: Old]", "[Comment: Check]", "[Comment: Review]",
        ])
        self.assertEqual(counts, (
            *((name, getattr(document.counts, name)) for name in worddocs.COUNT_NAMES), ("tr_times", 2),
        ))

    def test_summary_keeps_only_its_paragraphs_and_original_counts(self) -> None:
        document = _document(
            Story("body"), Block("row", cells=("Recording", "Kite"), table=1, row=1),
            Block("row", cells=("SHA-256", "Digest"), table=1, row=2),
            Block("paragraph", "At [00:00:09] the kite flew."), StoryEnd(),
        )
        text, _, anchors, counts, protected = worddocs.build(
            document, _PIPELINE, len, ceiling_bytes=WORD_OUTPUT_BYTES,
        )
        self.assertEqual(text, "Recording\tKite\n\nSHA-256\tDigest\n\nAt [00:00:09] the kite flew.")
        self.assertEqual([(a.kind, a.label) for a in anchors], [
            ("paragraph", "1"), ("paragraph", "2"), ("paragraph", "3"),
        ])
        self.assertEqual(counts, tuple((name, getattr(document.counts, name)) for name in worddocs.COUNT_NAMES))
        self.assertEqual(protected, ())

    def test_only_the_original_word_counts_reach_the_ready_line(self) -> None:
        self.assertEqual(worddocs.COUNT_NAMES, (
            "pictures", "symbols", "nested_tables", "cell_changes", "paragraphs", "headings", "tables", "rows",
            "footnotes", "endnotes", "comments", "deletions", "insertions", "moves", "hidden", "textboxes",
            "numbered", "numbers", "numbers_not_computed", "custom_marks",
            "outline_only", "placeholders", "parts_not_imported", "unreferenced_comments",
        ))

    def test_presentation_refused_before_composition(self) -> None:
        document = replace(_document(), form="presentation", first_slide_number=1)
        with self.assertRaises(docwire.DocumentWireError) as raised:
            worddocs.build(document, _PIPELINE, len, ceiling_bytes=WORD_OUTPUT_BYTES)
        self.assertEqual(raised.exception.args, ())

    def test_number_ranges_and_missing_numbers(self) -> None:
        document = _document(
            Story("body"), Block("paragraph", "Log"),
            Block("row", cells=("4. Pier", "5. Bay"), table=1, row=1, numbers=((0, 2), (8, 10)), numbered=True),
            Block("paragraph", "Dock", numbered=True, uncomputed=1), StoryEnd(),
        )
        text, _, anchors, _, protected = worddocs.build(
            document, _PIPELINE, len, ceiling_bytes=WORD_OUTPUT_BYTES,
        )
        self.assertEqual(text, "Log\n\n4. Pier\t5. Bay\n\nDock")
        self.assertEqual(protected, ((5, 7), (13, 15)))
        self.assertEqual(anchors[1].attrs["numbers"], [list(span) for span in protected])
        self.assertEqual([text[a:b] for a, b in protected], ["4.", "5."])
        self.assertNotIn("uncomputed", anchors[1].attrs)
        self.assertEqual(anchors[2].attrs["uncomputed"], 1)
        self.assertNotIn("numbers", anchors[2].attrs)
        for anchor in anchors[1:]:
            self.assertEqual(anchor.attrs["number_rule"], LIST_NUMBER_RULE)
        self.assertNotIn("number_rule", anchors[0].attrs)

    def test_custom_reference_flags_each_block_of_only_its_note(self) -> None:
        document = _document(
            Story("body"),
            Block("paragraph", "Bay*", references=(Reference("footnotes", 1, 3, custom=True),)),
            Block("paragraph", "Pier", references=(Reference("endnotes", 1, 2),)), StoryEnd(),
            Story("footnotes"), Block("paragraph", "* Source", ordinal=1),
            Block("paragraph", "Details", ordinal=1), Block("paragraph", "Unused", ordinal=2), StoryEnd(),
            Story("endnotes"), Block("paragraph", "Tail", ordinal=1, uncomputed=1), StoryEnd(),
        )
        text, _, anchors, counts, protected = worddocs.build(
            document, _PIPELINE, len, ceiling_bytes=WORD_OUTPUT_BYTES,
        )
        self.assertEqual(text, "Bay*\n\nPier\n\n* Source\n\nDetails\n\nUnused\n\nTail")
        self.assertEqual([a.attrs.get("custom_mark") for a in anchors], [None, None, True, True, None, None])
        self.assertEqual([a.attrs.get("ref") for a in anchors[2:]], [3, 3, None, text.index("Pier") + 2])
        self.assertEqual(dict(counts)["custom_marks"], 1)
        self.assertEqual([a.attrs.get("uncomputed") for a in anchors], [None, None, None, None, None, 1])
        self.assertEqual(dict(counts)["numbers_not_computed"], 1)
        self.assertEqual(protected, ())

    def test_note_numbers_protect_only_the_marks_and_use_canonical_offsets(self) -> None:
        document = _document(
            Story("body"), Block("paragraph", "Log", references=(
                Reference("footnotes", 1, 1), Reference("endnotes", 1, 3),
            )), StoryEnd(),
            Story("footnotes"), Block("paragraph", "12 Pier", ordinal=1, numbers=((0, 2),), inserted=((0, 7),)),
            StoryEnd(), Story("endnotes"),
            Block("row", cells=("Bay", "ixDock"), table=1, row=1, ordinal=1, numbers=((4, 6),), moved=((4, 6),)),
            StoryEnd(),
        )
        text, _, anchors, counts, protected = worddocs.build(
            document, _PIPELINE, len, ceiling_bytes=WORD_OUTPUT_BYTES,
        )
        self.assertEqual(text, "Log\n\n12 Pier\n\nBay\tixDock")
        self.assertEqual([text[left:right] for left, right in protected], ["12", "ix"])
        self.assertEqual(dict(counts)["numbers"], 2)
        self.assertEqual(dict(counts)["numbers_not_computed"], 0)
        self.assertNotIn("numbers", anchors[0].attrs)
        for note, span, ref in zip(anchors[1:], protected, (1, 3), strict=True):
            self.assertEqual(note.attrs["numbers"], [list(span)])
            self.assertEqual(note.attrs["number_rule"], LIST_NUMBER_RULE)
            self.assertEqual(note.attrs["ref"], ref)
            self.assertNotIn("uncomputed", note.attrs)
        self.assertEqual(anchors[1].attrs["inserted"], [[5, 12]])
        self.assertEqual(anchors[2].attrs["moved"], [list(protected[1])])

    def test_mark_labels_cover_the_wire_vocabulary(self) -> None:
        self.assertEqual(worddocs._MARK_LABELS.keys(), docwire.MARK_KINDS)
        for kind, label in worddocs._MARK_LABELS.items():
            mark = Mark(kind, "Invented", 0)
            self.assertEqual(list(worddocs.mark_lines(mark, _PIPELINE.chunk_maximum, len)), [f"[{label}: Invented]"])

    def test_long_deletion_and_comment_stay_labelled_through_chunking(self) -> None:
        fixture = test_worker_tokens.FictitiousTokenizer()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        count = tokens.load_counter(fixture.pin, fixture.root)
        maximum = _PIPELINE.chunk_maximum
        for kind, label, word, separator in (
            ("deleted", "Deleted", "zircon", " "),
            ("comment", "Comment", "🦉", ""),
        ):
            with self.subTest(kind=kind):
                value = separator.join([word] * maximum)
                self.assertGreater(count(value), maximum)
                mark = Mark(kind, value, 1, "Invented", "2031-05-09")
                document = _document(
                    Story("body"), Block("paragraph", "Current", marks=(mark,)),
                    Block("paragraph", "Next"), StoryEnd(),
                )
                text, sections, anchors, _, protected = worddocs.build(
                    document, _PIPELINE, count, ceiling_bytes=WORD_OUTPUT_BYTES,
                )
                self.assertGreater(len(protected), 1)
                entries = anchors[0].attrs["marks"]
                assert isinstance(entries, list)
                parts: list[str] = []
                for index, (entry, span) in enumerate(zip(entries, protected, strict=True)):
                    left, right = span
                    line = text[left:right]
                    suffix = " continued" if index else ""
                    prefix = f"[{label} by Invented, 2031-05-09{suffix}: "
                    self.assertTrue(line.startswith(prefix) and line.endswith("]"))
                    self.assertLessEqual(count(line), maximum)
                    parts.append(line[len(prefix):-1])
                    self.assertEqual(entry, {
                        "kind": kind, "range": list(span), "offset": 1, **({"continued": True} if index else {}),
                    })
                self.assertEqual(separator.join(parts), value)
                doc_id = "invented-matter"
                rows = documents.section_rows(doc_id, _PIPELINE.version, sections)
                chunks = documents.chunk_rows(doc_id, _PIPELINE, text, rows, (), count, protected=protected)
                self.assertGreater(len(chunks), 1)
                self.assertEqual("".join(text[c.char_start:c.char_end] for c in chunks), text)
                for chunk in chunks:
                    piece = text[chunk.char_start:chunk.char_end]
                    if word in piece:
                        self.assertIn(f"[{label} by Invented", piece)
                    self.assertLessEqual(count(piece), maximum)
                    for edge in (chunk.char_start, chunk.char_end):
                        self.assertFalse(any(left < edge < right for left, right in protected))

    def test_block_order_sections_and_note_ordinals(self) -> None:
        document = _document(
            Story("body"),
            Block("paragraph", "Before"),
            Block("heading", "A title", level=0),
            Block("paragraph", "Café 🐈", references=(Reference("endnotes", 2, 6),)),
            Block("heading", "Ledger", level=1),
            Block("row", cells=("One", "", "B"), table=3, row=2, references=(Reference("footnotes", 4, 5),)),
            Block("row", cells=("Two", "D"), table=3, row=3),
            Block("heading", "After", level=1),
            StoryEnd(pictures=2), Story("footnotes"),
            Block("paragraph", "First part", ordinal=4, uncomputed=1), Block("paragraph", "Second part", ordinal=4),
            Block("paragraph", "Unused", ordinal=5), StoryEnd(),
            Story("endnotes"), Block("paragraph", "Tail", ordinal=2, uncomputed=1), StoryEnd(),
            Story("furniture"), Block("paragraph", "Invented running header"),
            Block("paragraph", "Footer"), StoryEnd(),
        )
        text, sections, anchors, counts, protected = worddocs.build(
            document, _PIPELINE, len, ceiling_bytes=WORD_OUTPUT_BYTES,
        )
        self.assertEqual(text, (
            "Before\n\nA title\n\nCafé 🐈\n\nLedger\n\nOne\t\tB\n\nTwo\tD\n\nAfter\n\n"
            "First part\n\nSecond part\n\nUnused\n\nTail\n\nInvented running header\n\nFooter"
        ))
        self.assertEqual(protected, ())
        self.assertEqual(counts, tuple((name, getattr(document.counts, name)) for name in worddocs.COUNT_NAMES))
        self.assertEqual([section.section_type for section in sections], [
            "body", "body", "table", "heading", "footnote", "footnote", "unknown",
        ])
        self.assertEqual({section.typed_by for section in sections}, {"element"})
        self.assertEqual("".join(text[s.char_start:s.char_end] for s in sections), text)
        self.assertEqual([text[s.char_start:s.char_end] for s in sections], [
            "Before\n\n", "A title\n\nCafé 🐈\n\n", "Ledger\n\nOne\t\tB\n\nTwo\tD\n\n", "After\n\n",
            "First part\n\nSecond part\n\nUnused\n\n", "Tail\n\n", "Invented running header\n\nFooter",
        ])

        def span(piece: str) -> list[int]:
            start = text.index(piece)
            return [start, start + len(piece)]

        self.assertEqual({item.kind for item in anchors}, {"paragraph"})
        self.assertEqual([item.label for item in anchors], ["1", "2", "3", "4", "5", "6", "7", "4", "4", "5", "2"])
        pieces = (
            "Before", "A title", "Café 🐈", "Ledger", "One\t\tB", "Two\tD", "After",
            "First part", "Second part", "Unused", "Tail",
        )
        for anchor, piece in zip(anchors, pieces, strict=True):
            self.assertEqual(text[anchor.char_start:anchor.char_end], piece)
            self.assertEqual(anchor.attrs["text"], span(piece))
            self.assertEqual(anchor.attrs["rule"], worddocs.PARAGRAPH_RULE)
            self.assertEqual(anchor.attrs["marks"], [])
        self.assertEqual([item.attrs["scheme"] for item in anchors], ["body"] * 7 + ["footnote"] * 3 + ["endnote"])
        self.assertEqual(anchors[0].attrs, {
            "scheme": "body", "rule": worddocs.PARAGRAPH_RULE, "text": span("Before"), "marks": [],
        })
        self.assertEqual(anchors[1].attrs["level"], 0)
        empty = text.index("\t\t") + 1
        last = text.index("B\n")
        self.assertEqual(anchors[4].attrs, {
            "scheme": "body", "rule": worddocs.PARAGRAPH_RULE, "text": span("One\t\tB"),
            "heading": span("Ledger"), "under": 1, "table": 3, "row": 2,
            "cells": [span("One"), [empty, empty], [last, last + 1]],
            "marks": [],
        })
        self.assertEqual(anchors[5].attrs["cells"], [span("Two"), span("D")])
        self.assertEqual(anchors[6].attrs["heading"], span("A title"))
        self.assertEqual(anchors[6].attrs["under"], 5)
        for note in anchors[7:9]:
            self.assertEqual(note.attrs["ref"], text.index("B\n"))
            self.assertNotIn("heading", note.attrs)
        self.assertNotIn("ref", anchors[9].attrs)
        self.assertEqual(anchors[10].attrs["ref"], text.index("🐈") + 1)
        self.assertEqual([anchor.attrs.get("uncomputed") for anchor in anchors[7:]], [1, None, None, 1])
        self.assertEqual(dict(counts)["numbers_not_computed"], 2)
        rows = documents.anchor_rows("invented-document", _PIPELINE.version, anchors)
        self.assertEqual([row.attrs for row in rows], [item.attrs for item in anchors])

    def test_heading_governs_until_a_peer_or_higher_heading(self) -> None:
        document = _document(
            Story("body"), Block("heading", "Root", level=1), Block("heading", "Branch", level=3),
            Block("paragraph", "Leaf"), Block("heading", "Sibling", level=3),
            Block("heading", "Higher", level=2), Block("heading", "New root", level=1),
            Block("paragraph", "Last"), StoryEnd(),
        )
        text, _, anchors, _, _ = worddocs.build(document, _PIPELINE, len, ceiling_bytes=WORD_OUTPUT_BYTES)
        for anchor, (parent, under) in zip(anchors, (
            (None, None), ("Root", 1), ("Branch", 1), ("Root", 3), ("Root", 4), (None, None), ("New root", 1),
        ), strict=True):
            if parent is None:
                self.assertNotIn("heading", anchor.attrs)
                self.assertNotIn("under", anchor.attrs)
            else:
                span = anchor.attrs["heading"]
                assert isinstance(span, list)
                start, end = span
                assert isinstance(start, int) and isinstance(end, int)
                self.assertEqual(text[start:end], parent)
                self.assertEqual(anchor.attrs["under"], under)

    def test_absolute_ranges_and_protected_lines_keep_content_out_of_attrs(self) -> None:
        document = _document(
            Story("body"), Block("heading", "Brief", level=1, marks=(Mark("comment", "aside", 0),)),
            Block("paragraph", "Café 🐈", inserted=((0, 4),), moved=((5, 6),), hidden=((1, 2),),
                  marks=(
                      Mark("deleted", "old", 1, "Invented Author", "2026-04-01T23:30:00-08:00"),
                      Mark("moved", "away", 4, "Invented Author"),
                      Mark("comment", "check", 5, date="2026-03-01", end=6),
                  ), numbered=True, textbox=True, pictures=2),
            Block("paragraph", marks=(Mark("deleted", "alone", 0), Mark("comment", "extra", 0))),
            StoryEnd(),
        )
        text, _, anchors, counts, protected = worddocs.build(document, _PIPELINE, len, ceiling_bytes=WORD_OUTPUT_BYTES)
        lines = (
            "[Comment: aside]", "[Deleted by Invented Author, 2026-04-01: old]",
            "[Moved from here by Invented Author: away]", "[Comment, 2026-03-01: check]",
            "[Deleted: alone]", "[Comment: extra]",
        )
        current = "Café 🐈"
        marked = "\n".join((current, *lines[1:4]))
        only = "\n".join(lines[4:])
        self.assertEqual(text, f"Brief\n{lines[0]}\n\n{marked}\n\n{only}")
        self.assertEqual(tuple(text[left:right] for left, right in protected), lines)
        self.assertEqual([text[a.char_start:a.char_end] for a in anchors], ["Brief\n" + lines[0], marked, only])
        start = text.index(current)
        self.assertEqual(anchors[1].attrs, {
            "scheme": "body", "rule": worddocs.PARAGRAPH_RULE, "text": [start, start + len(current)],
            "heading": [0, len("Brief")], "under": 1,
            "inserted": [[start, start + 4]], "moved": [[start + 5, start + 6]], "hidden": [[start + 1, start + 2]],
            "textbox": True, "numbered": True, "pictures": 2,
            "marks": [
                {"kind": "deleted", "range": list(protected[1]), "offset": start + 1},
                {"kind": "moved", "range": list(protected[2]), "offset": start + 4},
                {"kind": "comment", "range": list(protected[3]), "offset": start + 5, "end": start + 6},
            ],
        })
        self.assertEqual(text[start:start + 4], "Café")
        self.assertEqual(text[start + 5:start + 6], "🐈")
        self.assertEqual(text[start + 1:start + 2], "a")
        self.assertNotIn("text", anchors[2].attrs)
        self.assertEqual(anchors[2].label, "3")
        self.assertEqual(anchors[2].attrs["marks"], [
            {"kind": kind, "range": list(span), "offset": anchors[2].char_start}
            for kind, span in zip(("deleted", "comment"), protected[4:], strict=True)
        ])
        metadata = json.dumps([item.attrs for item in anchors] + [dict(counts)])
        for private in ("Invented Author", "2026-04", "Brief", "check", "alone"):
            self.assertNotIn(private, metadata)

    def test_story_reporting_only_counts_leaves_no_text_or_section(self) -> None:
        document = _document(
            Story("body"), StoryEnd(placeholders=1),
            Story("footnotes"), StoryEnd(empty_notes=(3,)),
            Story("endnotes"), Block("paragraph", "Only", ordinal=2), StoryEnd(),
        )
        text, sections, anchors, counts, protected = worddocs.build(document, _PIPELINE, len, ceiling_bytes=WORD_OUTPUT_BYTES)
        self.assertEqual(text, "Only")
        self.assertEqual([(s.section_type, s.char_start, s.char_end) for s in sections], [("footnote", 0, len(text))])
        self.assertEqual([(a.label, a.attrs["scheme"]) for a in anchors], [("2", "endnote")])
        self.assertEqual(counts, tuple((name, getattr(document.counts, name)) for name in worddocs.COUNT_NAMES))
        self.assertEqual(protected, ())

    def test_byte_ceiling_charges_utf8_tabs_separators_and_mark_labels(self) -> None:
        document = _document(
            Story("body"), Block("paragraph", "🦉"),
            Block("row", table=1, row=1, cells=("é", "Invented"), marks=(Mark("moved", "here", 1),)),
            StoryEnd(),
        )
        expected = "🦉\n\né\tInvented\n[Moved from here: here]"
        size = len(expected.encode("utf-8"))
        self.assertEqual(worddocs.build(document, _PIPELINE, len, ceiling_bytes=size)[0], expected)
        for ceiling in (len(expected), size - 1, len("🦉".encode()), 0):
            with self.subTest(ceiling=ceiling), self.assertRaises(worddocs.WordOutputError) as raised:
                worddocs.build(document, _PIPELINE, len, ceiling_bytes=ceiling)
            self.assertEqual(raised.exception.args, ())
