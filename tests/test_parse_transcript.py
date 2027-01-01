"""Read invented text exports by their layout and check ranges against the source."""

import unittest

from gideon.parse.docwire import Block
from gideon.parse.encoding import settle
from gideon.parse.text import read_text
from gideon.parse.transcript import (
    Span,
    Stamp,
    TextExport,
    WordExport,
    WordSegment,
    opens_captions,
    read_captions,
    read_text_export,
    read_word_export,
    stamp,
)

_FACTS = "Kite, uploaded Tuesday. Processed Wednesday"
_HEAD = f"Kite\n{_FACTS}\n"
_SEGMENT = "[00:00:07] Fly"
_NOTE = "    [00:00:02] Check wind"


def _row(table: int, label: str, row: int = 1) -> Block:
    return Block("row", cells=(label, "Invented"), table=table, row=row)


_COVER = (
    Block("heading", "Kite", level=1),
    _row(1, "Recording"), _row(1, "Length", 2), _row(1, "SHA-256", 3),
)
_RECORD = (Block("paragraph", "Processing record"), _row(3, "Engine"), _row(3, "Date", 2))
_SPOKEN = Block("paragraph", "[00:00:07]  Fly")
_MOMENT = Block("paragraph", "[00:00:02] Check wind")


class WordExportTests(unittest.TestCase):
    def test_only_the_first_table_and_its_outer_rows_first_cells_identify_the_cover(self) -> None:
        for cover in (
            (), (_row(1, "Summary"), *_COVER[1:]), (_row(1, "SHA-256"), _row(1, "Recording", 2)),
            (_row(1, "Recording"), _row(2, "SHA-256")),
            (*_COVER, _row(1, "Later", 4)), (_row(1, "Other"), *_COVER[2:]),
            (Block("row", cells=("Other", "Recording"), table=1, row=1), *_COVER[2:]),
            (*_COVER[:-1], Block("row", cells=("Other", "SHA-256"), table=1, row=3)),
            (Block("row", table=1, row=1), *_COVER[2:]),
            (*_COVER[:-1], Block("row", table=1, row=3)),
        ):
            with self.subTest(cover=cover):
                self.assertIsNone(read_word_export((*cover, _SPOKEN, *_RECORD)))

    def test_notice_by_place_and_optional_appearances_table(self) -> None:
        appearances = (Block("paragraph", "Appearances"), _row(2, "Speaker"), _row(2, "Jo", 2))
        for lines in ((), ("Draft",), ("Reworded",), ("First", "Second"), ("Legend alone",)):
            for table in ((), appearances):
                with self.subTest(lines=lines, appearances=bool(table)):
                    head = (*_COVER, *(Block("paragraph", line) for line in lines), *table)
                    first = len(head)
                    notice = (len(_COVER), len(_COVER) + len(lines) - 1) if lines else None
                    self.assertEqual(read_word_export((*head, _SPOKEN, *_RECORD)), WordExport(
                        notice, (WordSegment(first, first, 7, False),),
                    ))

    def test_mark_columns_internal_breaks_and_under_paragraphs(self) -> None:
        corrected = Block("paragraph", "[100:02:03]* Jo: Fly\n[00:00:01] still the correction")
        under = (Block("paragraph", "Original"), Block("paragraph", "Comment"))
        body = (*_COVER, _MOMENT, corrected, *under, _SPOKEN, *_RECORD)
        first = len(_COVER)
        self.assertEqual(read_word_export(body), WordExport(None, (
            WordSegment(first, first, 2, True),
            WordSegment(first + 1, first + 3, 360123, False),
            WordSegment(first + 4, first + 4, 7, False),
        )))

    def test_malformed_mark_or_unattached_paragraph_refuses_the_whole_talk(self) -> None:
        loose = Block("paragraph", "Loose")
        malformed = ("", "*No gap", "X Wrong", "Words", "** Double")
        for talk in (
            (), (_MOMENT, loose), (_MOMENT, loose, _SPOKEN), (_SPOKEN, _MOMENT, loose),
            (_SPOKEN, _row(2, "Extra"), _SPOKEN),
            (_SPOKEN, Block("heading", "Unrelated", level=1)),
            *((Block("paragraph", "[00:00:01]" + suffix), _SPOKEN) for suffix in malformed),
        ):
            with self.subTest(talk=talk):
                self.assertIsNone(read_word_export((*_COVER, *talk, *_RECORD)))

    def test_notes_alone_and_camera_stop_before_later_stamps(self) -> None:
        for heading in (
            Block("paragraph", "This transcript has no segments."),
            Block("paragraph", "What the camera showed"),
            Block("heading", "What the camera showed", level=1),
        ):
            with self.subTest(heading=heading):
                body = (*_COVER, _MOMENT, _MOMENT, heading, _SPOKEN, *_RECORD)
                first = len(_COVER)
                self.assertEqual(read_word_export(body), WordExport(None, (
                    WordSegment(first, first, 2, True), WordSegment(first + 1, first + 1, 2, True),
                )))

    def test_camera_section_before_any_talk_is_no_export(self) -> None:
        camera = Block("paragraph", "[00:00:31]  Blue triangle")
        for heading in (
            Block("paragraph", "This transcript has no segments."),
            Block("paragraph", "What the camera showed"),
            Block("heading", "What the camera showed", level=1),
        ):
            with self.subTest(heading=heading):
                body = (*_COVER, Block("paragraph", "Draft"), heading, camera, *_RECORD)
                self.assertIsNone(read_word_export(body))

    def test_summary_with_the_same_cover_and_missing_record_stays_plain(self) -> None:
        summary = Block("paragraph", "Jo flew at [00:00:07] today.")
        for tail in (
            (summary,), (summary, *_RECORD), (_SPOKEN,), (_SPOKEN, _RECORD[0]),
            (_MOMENT, Block("paragraph", "This transcript has no segments.")),
            (Block("paragraph", "Appearances"), _row(2, "Speaker"), _SPOKEN, _MOMENT),
        ):
            with self.subTest(tail=tail):
                self.assertIsNone(read_word_export((*_COVER, *tail)))


class CaptionTests(unittest.TestCase):
    def check_opening(self, source: str, expected: bool) -> str:
        data = source.encode()
        canonical = read_text(data).text
        self.assertEqual(opens_captions(settle(data).text), expected)
        self.assertEqual(opens_captions(canonical), expected)
        return canonical

    def test_line_breaks_and_canonical_offsets(self) -> None:
        timing = "1:02:03,004 --> 123:59:59.999 X1:5"
        for ending in ("\r", "\n", "\r\n", "\f"):
            with self.subTest(ending=ending):
                source = ending.join(("", "  ", "007", timing, "Cafe\u0301", "  second", "\t", ""))
                text = self.check_opening(source, True)
                result = read_captions(text)
                assert result is not None
                cue, = result.cues
                self.assertEqual(result.skipped, 0)
                self.assertEqual(text[cue.span.start:cue.span.end], f"007\n{timing}\nCafé\n  second")
                self.assertEqual(text[cue.words.start:cue.words.end], "Café\n  second")
                self.assertEqual(cue.start_ms, 3723004)
                self.assertEqual(cue.end_ms, (123 * 3600 + 3599) * 1000 + 999)

    def test_opening_reads_the_number_then_the_next_line_and_ascii_digits(self) -> None:
        timing = "0:00:00.000 --> 0:00:01,001"
        for between in ("\r\n", "\r", "\n", "\f"):
            with self.subTest(between=between):
                self.check_opening("\n \n1" + between + timing, True)
        # A blank line after the number parts the cue in the reading, so the opening refuses it too.
        for between in ("\r\n \f", "\r\n\r\n", "\n\n", "\r\r", "\n\t\n"):
            with self.subTest(between=between):
                self.check_opening("1" + between + timing, False)
        self.check_opening("1\n999999999:59:59,999 --> 999999999:59:59.999", True)
        self.assertFalse(opens_captions(""))
        for number in ("1 ", " 1", "١", "²", "1,2", "WEBVTT\n1", "1\nextra"):
            with self.subTest(number=number):
                self.assertIsNone(read_captions(self.check_opening(number + "\n" + timing, False)))
        self.assertIsNone(read_captions(self.check_opening("1\n", False)))

    def test_timing_fields_and_exact_arrow(self) -> None:
        valid = "0:00:01,001"
        for bad in (
            ":01:01,001", "0000000000:00:00,000", "９:00:00,000", "0:60:00,000",
            "0:00:60,000", "0:0:00,000", "0:00:0,000", "0:00:00:000", "0:00:00,00",
            "0:00:00,0000", "0:00:00,0０0", "0:00:00,001x", "0:00:00,001\tposition",
        ):
            for line in (f"{bad} --> {valid}", f"{valid} --> {bad}"):
                with self.subTest(line=line):
                    self.check_opening("1\n" + line + "\nWords", False)
        for arrow in ("-->", " -> ", "  --> ", " -->  "):
            with self.subTest(arrow=arrow):
                self.check_opening("1\n" + valid + arrow + valid, False)

    def test_bad_blocks_are_counted_and_later_cues_survive(self) -> None:
        timing = "0:00:01,010 --> 0:00:01.010"
        rejected = (
            "1\n0:00:01,011 --> 0:00:01.010\nBackwards", "Loose block", "2\n" + timing,
            "3\nbad timing\nDraft", "٤\n" + timing + "\nWords",
        )
        last = "5\n" + timing + "\nSame moment"
        text = self.check_opening("\n\n".join((*rejected, last)), True)
        result = read_captions(text)
        assert result is not None
        self.assertEqual(result.skipped, len(rejected))
        cue, = result.cues
        self.assertEqual(cue.span, Span(text.index(last), len(text)))
        self.assertEqual((cue.start_ms, cue.end_ms), (1010, 1010))


class StampTests(unittest.TestCase):
    def test_whole_seconds_and_end_column(self) -> None:
        for mark, seconds in (
            ("[00:00:00]", 0), ("[01:59:59]", 7199), ("[123:00:05]", 442805),
            ("[999999999:00:00]", 999999999 * 3600),
        ):
            with self.subTest(mark=mark):
                self.assertEqual(stamp(mark + " words"), Stamp(seconds, len(mark)))

    def test_bounds_width_digits_and_delimiters(self) -> None:
        for mark in (
            "[0:00:00]", "[00:60:00]", "[00:00:60]", "[00:1:00]", "[00:00:1]",
            "[00:000:00]", "[00:00:000]", "00:00:00]", "[00-00:00]", "[00:00-00]",
            "[00:00:00", "[0x:00:00]", "[00:0x:00]", "[00:00:0x]", "[０0:00:00]",
            "[00:00:０0]", " [00:00:00]", "", "[1234567890:00:00]", "[" + "9" * 5000 + ":00:00]",
        ):
            with self.subTest(mark=mark):
                self.assertIsNone(stamp(mark))


class TextExportTests(unittest.TestCase):
    def reading(self, text: str) -> TextExport:
        result = read_text_export(text)
        assert result is not None
        return result

    def test_title_and_ordered_facts_on_second_line(self) -> None:
        for head in (
            "", "\n" + _FACTS, "  \n" + _FACTS, "Kite", "Kite\nOther\n" + _FACTS,
            "Kite\nKite. Processed Wednesday", "Kite\nKite, uploaded Tuesday",
            "Kite\nKite. Processed Wednesday, uploaded Tuesday",
            "Kite\nKite, uploaded Tuesday\n. Processed Wednesday",
        ):
            with self.subTest(head=head):
                self.assertIsNone(read_text_export(head + "\n\n" + _SEGMENT))

    def test_first_stamp_must_follow_a_blank_line(self) -> None:
        for body in (
            "", "Notice\n" + _SEGMENT, "\n[00:00:07]Fly", "\n [00:00:07] Fly",
            "\n    loose line\n" + _SEGMENT, "\n[00:01:60] Fly",
        ):
            with self.subTest(body=body):
                self.assertIsNone(read_text_export(_HEAD + body))

    def test_notice_by_position_with_and_without_speakers(self) -> None:
        for speakers in ("", "Speakers: Jo\n"):
            for notice in (
                "", "Draft", "Replacement words", "First\nSecond", "First\n\nLast",
                " * corrected", " Pasted notice", "First\nSpeakers: Jo", "  Draft  ",
                "No gap below\n" + _SEGMENT,
            ):
                with self.subTest(speakers=speakers, notice=notice):
                    prefix = _HEAD + speakers + "\n\n"
                    text = prefix + notice + "\n\n\n" + _SEGMENT
                    result = self.reading(text)
                    expected = Span(len(prefix), len(prefix) + len(notice)) if notice else None
                    self.assertEqual(result.notice, expected)
                    if result.notice:
                        self.assertEqual(text[result.notice.start : result.notice.end], notice)
                    self.assertEqual(len(result.segments), 1)
                    self.assertEqual(result.segments[0].span, Span(text.rindex("["), len(text)))

    def test_empty_notice_directly_after_header(self) -> None:
        for speakers in ("", "Speakers: Jo\n"):
            self.assertIsNone(self.reading(_HEAD + speakers + "\n" + _SEGMENT).notice)

    def test_note_then_correction_under_lines_and_two_segments_in_one_second(self) -> None:
        words = "Jo: Café\nopen\n\nagain"
        under = ("    Original", "    Margin note")
        corrected = "[00:00:07] " + words
        talk = "\n".join((_NOTE, corrected, *under, _SEGMENT))
        text = _HEAD + "\n" + talk + "\n"
        note, first, second = self.reading(text).segments
        self.assertEqual([item.seconds for item in (note, first, second)], [2, 7, 7])
        self.assertEqual([item.note for item in (note, first, second)], [True, False, False])
        self.assertEqual(text[note.span.start : note.span.end], _NOTE[4:])
        self.assertEqual(text[note.words.start : note.words.end], "Check wind")
        self.assertEqual(text[first.span.start : first.span.end], "\n".join((corrected, *under)))
        self.assertEqual(text[first.words.start : first.words.end], words)
        self.assertEqual(tuple(text[r.start : r.end] for r in first.under), under)
        self.assertEqual(text[second.span.start : second.span.end], _SEGMENT)
        self.assertEqual(text[second.words.start : second.words.end], "Fly")
        self.assertEqual(second.under, ())

    def test_notes_alone(self) -> None:
        text = _HEAD + "\n" + _NOTE + "\n    [01:02:03] Check tail"
        notes = self.reading(text).segments
        self.assertEqual([item.seconds for item in notes], [2, 3723])
        self.assertTrue(all(item.note and not item.under for item in notes))

    def test_blank_lines_ending_the_file_belong_to_no_segment(self) -> None:
        for talk in (_NOTE, _SEGMENT, _SEGMENT + "\n    Original"):
            with self.subTest(talk=talk):
                text = _HEAD + "\n" + talk
                self.assertEqual(self.reading(text + "\n\n  \n\n"), self.reading(text))

    def test_orphan_lines_refuse_the_whole_export(self) -> None:
        for body in (
            _NOTE + "\n    loose", _NOTE + "\ncontinued", _NOTE + "\n\n" + _SEGMENT,
            _SEGMENT + "\n" + _NOTE + "\n    loose",
            _SEGMENT + "\n    original\ncontinued", _SEGMENT + "\n    original\n\n" + _SEGMENT,
        ):
            with self.subTest(body=body):
                self.assertIsNone(read_text_export(_HEAD + "\n" + body))

    def test_camera_requires_a_blank_and_an_exact_heading(self) -> None:
        prefix = _HEAD + "\n" + _NOTE
        for tail in ("", "\n", "\n" + _SEGMENT):
            self.assertEqual(self.reading(prefix + "\n\nWhat the camera showed" + tail),
                             self.reading(prefix))
        for tail in ("\nWhat the camera showed", "\n\nWhat the camera showed later"):
            self.assertIsNone(read_text_export(prefix + tail))

    def test_camera_section_before_any_talk_is_no_export(self) -> None:
        for camera in ("[00:00:31] Blue triangle", "\n[00:00:31] Blue triangle"):
            with self.subTest(camera=camera):
                self.assertIsNone(read_text_export(_HEAD + "Draft\n\nWhat the camera showed\n" + camera))

    def test_canonical_line_endings_and_two_line_correction(self) -> None:
        text = _HEAD + "Notice\n\n" + _SEGMENT + "\nhigher\n[00:00:08] Land"
        lf = read_text(text.encode()).text
        crlf = read_text(text.replace("\n", "\r\n").encode()).text
        reading = self.reading(lf)
        self.assertEqual(self.reading(crlf), reading)
        first, second = reading.segments
        self.assertEqual(crlf[first.words.start : first.words.end], "Fly\nhigher")
        self.assertEqual(second.seconds, 8)
