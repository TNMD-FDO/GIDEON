"""Time anchors point into the supplied text and carry only layout facts."""

import unittest

from gideon.parse.docwire import Block
from gideon.parse.transcript import TRANSCRIPT_RULE
from gideon.worker import documents, transcripts

_HEAD = "Wind tunnel\nKite, uploaded Tuesday. Processed Wednesday\nSpeakers: Jo\n"
_NOTE = "[00:00:02] Check wind"
_WORDS = "Jo: Café\nopen again"
_UNDER = ("    Original words", "    Margin note")
_FIRST = "\n".join(("[123:04:05] " + _WORDS, *_UNDER))
_SECOND = "[123:04:05] Land"
_TALK = "\n".join(("    " + _NOTE, _FIRST, _SECOND))


def _range(text: str, part: str) -> list[int]:
    start = text.index(part)
    return [start, start + len(part)]


class WordAnchors(unittest.TestCase):
    def test_composed_ranges_cover_marks_and_under_paragraphs_without_copying_words(self) -> None:
        cover = (
            Block("row", cells=("Recording", "Kite"), table=1, row=1),
            Block("row", cells=("SHA-256", "Digest"), table=1, row=2),
        )
        note = "[00:00:02] Inspect the tail"
        corrected = "[101:02:03]* Jo: Café\nopen again"
        original = "Original words"
        mark = "[Comment: Check spelling]"
        for notice in ((), ("Draft",), ("New terms", "Legend")):
            with self.subTest(notice=notice):
                paragraphs = (*notice, note, corrected, original, "Processing record")
                blocks = (
                    *cover, *(Block("paragraph", part) for part in paragraphs),
                    Block("row", cells=("Engine", "Wind"), table=2, row=1),
                )
                pieces = ["\t".join(b.cells) if b.cells else b.text for b in blocks]
                pieces[pieces.index(original)] += "\n" + mark
                text = "\n\n".join(pieces)
                ranges = []
                for piece in pieces:
                    left, right = _range(text, piece)
                    ranges.append((left, right))
                moment, segment = transcripts.build_word(blocks, ranges)
                common = {"scheme": "word", "rule": TRANSCRIPT_RULE}
                if notice:
                    common["notice"] = _range(text, "\n\n".join(notice))
                else:
                    common["no_notice"] = True
                self.assertEqual((moment.kind, moment.label), ("tr_time", "00:00:02"))
                self.assertEqual([moment.char_start, moment.char_end], _range(text, note))
                self.assertEqual(moment.attrs, {
                    **common, "start_ms": 2000, "text": _range(text, "Inspect the tail"), "note": True,
                })
                self.assertEqual((segment.kind, segment.label), ("tr_time", "101:02:03"))
                self.assertEqual([segment.char_start, segment.char_end], _range(
                    text, corrected + "\n\n" + original + "\n" + mark,
                ))
                self.assertEqual(segment.attrs, {
                    **common, "start_ms": (101 * 3600 + 123) * 1000,
                    "text": _range(text, "Jo: Café\nopen again"), "under": [_range(text, original + "\n" + mark)],
                })

    def test_plain_body_has_no_time_anchors(self) -> None:
        self.assertEqual(transcripts.build_word((Block("paragraph", "Draft"),), ((0, 5),)), ())


class CaptionAnchors(unittest.TestCase):
    def test_same_second_distinct_blocks_with_only_offsets_and_times(self) -> None:
        words = "Jo: Café\n  Fictitious speaker"
        first = "7\n0:01:03,999 --> 0:01:04,123 position:42\n" + words
        second = "8\n00:01:03.999 --> 00:01:05.000\nReturn"
        text = "\n" + first + "\n\nLoose block\n\n" + second + "\n"
        anchors, counts = transcripts.build_text(text)
        self.assertEqual(counts, (("tr_times", 2), ("tr_notes", 0), ("tr_skipped", 1)))
        for anchor, block, part, end in zip(anchors, (first, second), (words, "Return"), (64123, 65000), strict=True):
            self.assertEqual((anchor.kind, anchor.label), ("tr_time", "00:01:03"))
            self.assertEqual([anchor.char_start, anchor.char_end], _range(text, block))
            self.assertEqual(anchor.attrs, {
                "scheme": "captions", "rule": TRANSCRIPT_RULE, "start_ms": 63999, "end_ms": end,
                "text": _range(text, part), "no_notice": True,
            })
        left, right = documents.anchor_rows("invented", "draft", anchors)
        self.assertNotEqual(left.anchor_id, right.anchor_id)

    def test_caption_file_with_no_usable_block_still_reports_counts(self) -> None:
        text = "1\n0:00:00,002 --> 0:00:00,001\nBackwards\n\n2\n0:00:01,000 --> 0:00:02,000"
        anchors, counts = transcripts.build_text(text)
        self.assertEqual(anchors, ())
        self.assertEqual(counts, (("tr_times", 0), ("tr_notes", 0), ("tr_skipped", 2)))


class TextAnchors(unittest.TestCase):
    def test_canonical_ranges_times_flags_and_counts(self) -> None:
        notice = "Edited draft\n\nCheck with office"
        text = _HEAD + notice + "\n\n" + _TALK + "\n\nWhat the camera showed\nTail"
        anchors, counts = transcripts.build_text(text)
        note, first, second = anchors
        self.assertEqual(counts, (("tr_times", 3), ("tr_notes", 1)))
        common = {"scheme": "text", "rule": TRANSCRIPT_RULE, "notice": _range(text, notice)}
        start_ms = (123 * 3600 + 4 * 60 + 5) * 1000
        self.assertEqual(note.attrs, {
            **common, "start_ms": 2000, "text": _range(text, "Check wind"), "note": True,
        })
        self.assertEqual(first.attrs, {
            **common, "start_ms": start_ms, "text": _range(text, _WORDS),
            "under": [_range(text, line) for line in _UNDER],
        })
        self.assertEqual(second.attrs, {
            **common, "start_ms": start_ms, "text": _range(text, "Land"),
        })
        for anchor, part, label in zip(
            anchors, (_NOTE, _FIRST, _SECOND), ("00:00:02", "123:04:05", "123:04:05"), strict=True,
        ):
            self.assertEqual((anchor.kind, anchor.label), ("tr_time", label))
            self.assertEqual([anchor.char_start, anchor.char_end], _range(text, part))
            self.assertEqual([v for v in anchor.attrs.values() if isinstance(v, str)], ["text"])
        rows = documents.anchor_rows("invented", "draft", anchors)
        self.assertNotEqual(rows[1].anchor_id, rows[2].anchor_id)

    def test_notes_alone_and_absent_notice(self) -> None:
        text = _HEAD + "\n    " + _NOTE + "\n\n"
        (note,), counts = transcripts.build_text(text)
        self.assertEqual(counts, (("tr_times", 1), ("tr_notes", 1)))
        self.assertEqual(note.attrs, {
            "scheme": "text", "rule": TRANSCRIPT_RULE, "start_ms": 2000,
            "text": _range(text, "Check wind"), "note": True, "no_notice": True,
        })

    def test_plain_text_and_broken_layout_have_no_time_anchors_or_counts(self) -> None:
        for text in (_TALK, _HEAD + "\n    " + _NOTE + "\nloose words"):
            with self.subTest(text=text):
                self.assertEqual(transcripts.build_text(text), ((), ()))
