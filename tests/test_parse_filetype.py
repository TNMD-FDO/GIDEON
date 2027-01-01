"""Format detection and allowlist decisions over invented bytes."""

import ast
import codecs
import inspect
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from compound_files import CompoundFile
from parse_type_cases import TYPE_CASES, WORKBOOK_TYPE_CASES, zip_bytes

from gideon.parse import (
    allowlist,
    compound_kinds,
    delimited,
    encoding,
    filetype,
    pdf,
    propertywire,
    text,
    transcript,
)
from gideon.parse.limits import Limits, ReaderRefusal
from gideon.parse.readers import READERS, load_reader

PAD = b"\x90\x00fictitious contents\x00"

# These formats are named by rules rather than by fixed signature rows.
RULE_CASES = (
    ("mp4", b"\x00\x00\x00\x18ftypisom"),
    ("quicktime", b"\x00\x00\x00\x14ftypqt  "),
    ("m4a", b"\x00\x00\x00\x18ftypM4A "),
    ("heic", b"\x00\x00\x00\x18ftypheic"),
    ("bare-bmff", b"\x00\x00\x00\x08wide"),
    ("mpeg-ts", b"G@\x00\x10" + PAD),
    ("h26x", b"\x00\x00\x00\x01\x67\x42" + PAD),
    ("mp3", b"\xff\xfb\x90\x00" + PAD),
    ("aac", b"\xff\xf1\x50\x80" + PAD),
    ("bmp", b"BM\x36\x00\x0c\x00\x00\x00\x00\x00\x36\x00\x00\x00\x28\x00\x00\x00" + PAD),
    ("flash-compressed", b"CWS\x09\x12\x00\x00\x00" + PAD),
    ("flash-compressed", b"ZWS\x0d\x12\x00\x00\x00" + PAD),
    ("xml", b'<?xml version="1.0"?><fictitious/>'),
    ("xml-plist", b'<?xml version="1.0"?>\n<!DOCTYPE plist PUBLIC "-//Apple//DTD">'),
    ("html", b"\r\n<!DOCTYPE html><html>"),
    ("mail-text", b"Received: from example.test"),
    ("vcard", b"BEGIN:VCARD\nFN:Fictitious Name\nEND:VCARD"),
    ("calendar", b"BEGIN:VCALENDAR\nEND:VCALENDAR"),
    ("utf16-text", codecs.BOM_UTF16_LE + b"x"),
)


def signature_bytes(marks: tuple[tuple[int, bytes], ...]) -> bytes:
    end = max(offset + len(mark) for offset, mark in marks)
    data = bytearray(b"\x90" * end)
    for offset, mark in marks:
        data[offset:offset + len(mark)] = mark
    return bytes(data) + PAD


class FileTypes(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def format_of(self, data: bytes, name: str = "fictitious.txt") -> str:
        path = self.root / name
        path.write_bytes(data)
        return filetype.format_of(path)

    def test_each_signature_row_names_its_format(self) -> None:
        for row in (*filetype.STRONG_SIGNATURES, *filetype.WEAK_SIGNATURES):
            if row.format_key == "ole2":
                continue
            with self.subTest(row=row):
                self.assertEqual(self.format_of(signature_bytes(row.marks)), row.format_key)
                if len(row.marks) > 1:
                    first, *rest = row.marks
                    self.assertNotEqual(self.format_of(signature_bytes((first,))), row.format_key)
                    self.assertNotEqual(self.format_of(signature_bytes(tuple(rest))), row.format_key)

    def test_compound_signature_requires_a_walkable_file(self) -> None:
        data = bytes(CompoundFile([]).data)
        with self.assertRaises(ReaderRefusal) as raised:
            self.format_of(data[:8])
        self.assertEqual(raised.exception.reason, "damaged")
        self.assertEqual(self.format_of(data), "ole2")

    def test_each_structural_and_marked_text_rule_names_its_format(self) -> None:
        for expected, data in RULE_CASES:
            with self.subTest(expected=expected, data=data):
                self.assertEqual(self.format_of(data), expected)

    def test_format_keys_equal_the_verdict_table(self) -> None:
        rows = (*filetype.STRONG_SIGNATURES, *filetype.WEAK_SIGNATURES)
        exercised = {row.format_key for row in rows}
        exercised.update(expected for expected, _ in RULE_CASES)
        exercised.update(case.format_key for case in (*TYPE_CASES, *WORKBOOK_TYPE_CASES))
        # Every literal format returned by a rule has an exercised example.
        returned = set()
        for module in (filetype, compound_kinds):
            for node in ast.walk(ast.parse(inspect.getsource(module))):
                if isinstance(node, ast.Return):
                    key = node.value.elts[0] if isinstance(node.value, ast.Tuple) else node.value
                    if isinstance(key, ast.Constant) and isinstance(key.value, str):
                        returned.add(key.value)
        self.assertEqual(exercised, {row.format_key for row in rows} | returned)
        self.assertEqual(exercised, allowlist.FORMAT_VERDICTS.keys())

    def test_zip_member_names_order_reports_workbooks_word_presentations_and_other_packages(self) -> None:
        for expected, names in (
            ("phone-report", ("report.xml", "files/note.txt")),
            ("phone-report", ("report.xml", "DbData/database.db")),
            ("phone-report", ("report.xml", "files/deeper/item.txt", "DbData/database.db")),
            ("phone-report", ("report.xml", "files/note.txt", "[Content_Types].xml", "xl/workbook.xml")),
            ("ooxml-sheet", ("[Content_Types].xml", "xl/workbook.xml")),
            ("ooxml-sheet", ("[Content_Types].xml", "xl/workbook.xml", "xl/vbaProject.bin")),
            ("ooxml-package", ("[Content_Types].xml", "xl/workbook.bin")),
            ("ooxml-package", ("[Content_Types].xml", "invented/workbook.xml")),
            ("ooxml-sheet", ("[Content_Types].xml", "xl/workbook.xml", "mimetype", "META-INF/manifest.xml")),
            ("ooxml-package", ("[Content_Types].xml", "mimetype", "META-INF/manifest.xml")),
            ("opendocument", ("mimetype", "META-INF/manifest.xml")),
            ("zip", ("mimetype",)),
            ("zip", ("META-INF/manifest.xml",)),
            ("zip", ("META-INF/MANIFEST.MF",)),
            ("zip", ("parts/[Content_Types].xml",)),
            ("zip", ("xl/workbook.xml",)),
            ("ooxml-package", ("[Content_Types].xml",)),
            ("zip", ("report.xml",)),
            ("zip", ("report.xml", "files/")),
            ("ooxml-word", ("[Content_Types].xml", "_rels/.rels", "word/document.xml")),
            ("ooxml-sheet", ("[Content_Types].xml", "word/document.xml", "xl/workbook.xml")),
            ("zip", ("word/document.xml",)),
            ("ooxml-word", ("[Content_Types].xml", "word/document.xml", "ppt/presentation.xml")),
            ("ooxml-presentation", ("[Content_Types].xml", "ppt/presentation.xml")),
            ("ooxml-presentation", ("[Content_Types].xml", "ppt/presentation.xml", "ppt/vbaProject.bin")),
            ("zip", ("ppt/presentation.xml",)),
            ("ooxml-package", ("[Content_Types].xml", "visio/document.xml")),
            ("zip", ("note.txt", "files/item.txt")),
            ("zip", ("files/report.xml", "files/item.txt", "DbData/database.db")),
            ("zip", ("report.xml", "other/files/note.txt", "other/DbData/database.db")),
            ("zip", ("Report.xml", "files/note.txt")),
            ("zip", ()),
        ):
            data = zip_bytes(dict.fromkeys(names, ""))
            with (
                self.subTest(names=names),
                patch.object(zipfile.ZipFile, "read", side_effect=AssertionError("member read")) as read,
                patch.object(zipfile.ZipFile, "open", side_effect=AssertionError("member opened")) as opened,
            ):
                self.assertEqual(self.format_of(data), expected)
                if expected == "zip":
                    self.assertIs(allowlist.verdict_for(expected), allowlist.ACCEPTED_TYPES["zip"])
                read.assert_not_called()
                opened.assert_not_called()

    def test_zip_that_cannot_be_opened_keeps_its_format(self) -> None:
        for data in (b"PK\x03\x04fictitious", zip_bytes({"report.xml": ""})[:-1]):
            with self.subTest(data=data):
                with self.assertRaises(zipfile.BadZipFile):
                    zipfile.ZipFile(io.BytesIO(data))
                self.assertEqual(self.format_of(data), "zip")

    def test_zip_directory_read_failure_keeps_its_format(self) -> None:
        data = zip_bytes({"report.xml": "", "files/note.txt": ""})
        for failure in (zipfile.BadZipFile, OSError, ValueError, RuntimeError):
            with self.subTest(failure=failure), patch.object(zipfile.ZipFile, "namelist", side_effect=failure):
                self.assertEqual(self.format_of(data), "zip")
        with patch.object(zipfile.ZipFile, "namelist", side_effect=MemoryError), self.assertRaises(MemoryError):
            self.format_of(data)

    def test_rule_order(self) -> None:
        self.assertEqual(self.format_of(b""), "empty")
        self.assertEqual(self.format_of(bytes(filetype.READ_BYTES * 2)), "zeros")
        self.assertEqual(self.format_of(bytes(filetype.READ_BYTES * 2) + b"x"), "unrecognised")
        for offset in (32769, 34817, 36865):
            with self.subTest(offset=offset):
                self.assertEqual(self.format_of(bytes(offset) + b"CD001"), "iso-9660")
        self.assertEqual(self.format_of(bytes(128) + b"DICM"), "dicom")
        for expected, data in (
            ("pdf", b"%PDF-fictitious text"),
            ("rtf", b"{\\rtf1 fictitious text}"),
            ("pgp", b"-----BEGIN PGP MESSAGE-----\nfictitious text"),
            ("age", b"age-encryption.org/v1\nfictitious text"),
            ("zip", b"PK\x03\x04fictitious text"),
            ("riff-other", b"RIFF\x10\x00\x00\x00CDXA"),
            ("windows-program", b"MZ\xfffictitious"),
            ("dvr-dat", b"luo \xfffictitious"),
            ("mp3", b"\xff\xfb\x90x" + b"fictitious text"),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(self.format_of(data), expected)

    def test_weak_marks_at_the_start_of_text_stay_text(self) -> None:
        for row in filetype.WEAK_SIGNATURES:
            for offset, mark in row.marks:
                data = b" " * offset + mark + b" is only text here"
                with self.subTest(row=row):
                    self.assertEqual(self.format_of(data), "text")
        for data in (
            b"DAHUA is only text here", b"DHAV is only text here",
            b"BM is only text as well, at some length", b"G@ text",
        ):
            with self.subTest(data=data):
                self.assertEqual(self.format_of(data), "text")
        for data in (b"DHAV\xf0" + PAD, b"DAHUA\x00\x01" + PAD):
            with self.subTest(data=data):
                self.assertEqual(self.format_of(data), "unrecognised")

    def test_captions_precede_delimited_and_an_export_stays_text(self) -> None:
        data = b"1\r00:00:00,000 --> 00:00:01,500\rInvented, words"
        with patch.object(delimited, "records", side_effect=AssertionError("delimited rule called")):
            self.assertEqual(self.format_of(data, "fictitious.csv"), "subrip")
        export = b"Kite\nKite, uploaded Tuesday. Processed Wednesday\n\n[00:00:02] Fly"
        self.assertEqual(self.format_of(export, "fictitious.srt"), "text")

    def test_assumed_captions_yield_to_a_binary_signature(self) -> None:
        data = b"\n\r\r\n1\n00:00:00,000 --> 00:00:01,500\nCaf\xe9"
        reading = encoding.settle(data)
        self.assertTrue(reading.facts.assumed)
        self.assertTrue(transcript.opens_captions(reading.text))
        self.assertEqual(self.format_of(data), "network-capture")
        self.assertEqual(self.format_of(data[4:]), "subrip")

    def test_delimited_rule_reads_the_whole_text(self) -> None:
        data = b"Invented,Count\n" * filetype.SIGNATURE_WINDOW
        self.assertEqual(self.format_of(data), "delimited")
        self.assertEqual(self.format_of(data + b"Ragged,extra,field\n"), "text")
        self.assertEqual(self.format_of(b"Invented;1,25\nFictitious;2,50\n"), "text")

    def test_marked_text_never_reaches_the_delimited_rule(self) -> None:
        for expected, data in (
            ("xml", b"<listing>,invented\n</listing>,words\n"),
            ("html", b"<html>,invented\n</html>,words\n"),
            ("mail-text", b"Message-ID: invented,words\nSubject: fictitious,more\n"),
        ):
            with self.subTest(expected=expected):
                self.assertIsNotNone(delimited.records(text.read_text(data).text))
                with patch.object(delimited, "records", side_effect=AssertionError("delimited rule called")):
                    self.assertEqual(self.format_of(data), expected)

    def test_utf8_is_checked_whole_and_incrementally(self) -> None:
        for bom in (b"", codecs.BOM_UTF8):
            data = bom + b"x" * (filetype.READ_BYTES - len(bom) - 1) + "é".encode()
            with self.subTest(bom=bom):
                self.assertEqual(self.format_of(data), "text")
                self.assertTrue(text.read_text(data).text.endswith("é"))
                self.assertEqual(self.format_of(data + b"\x00"), "unrecognised")
                self.assertEqual(self.format_of(data + b"\xc3"), "unrecognised" if bom else "text")
        for data in (b"text\x01with control", b" \r\n\f\t", b"\n\r\r\n", codecs.BOM_UTF8):
            with self.subTest(data=data):
                self.assertEqual(self.format_of(data), "text")
        for end in (1, 2):
            with self.subTest(end=end):
                data = codecs.BOM_UTF8[:end]
                self.assertEqual(self.format_of(data), "text")
                reading = text.read_text(data)
                self.assertEqual(reading.text, data.decode("windows-1252"))
                self.assertTrue(reading.facts.assumed)
        for data in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
            with self.subTest(bom=data):
                self.assertEqual(self.format_of(data + bytes(64)), "utf16-text")
                self.assertEqual(self.format_of(data + b"x"), "utf16-text")
        self.assertEqual(self.format_of("Invented".encode("utf-16-le")), "unrecognised")
        self.assertEqual(self.format_of("Invented".encode("utf-32")), "utf16-text")

    def test_other_encoding_is_considered_only_after_binary_formats(self) -> None:
        plain = b"Fictitious text \xe9\t\n\r\f" + b"x" * filetype.READ_BYTES
        self.assertEqual(self.format_of(plain), "text")
        for control in (*range(0, 9), 11, *range(14, 32)):
            with self.subTest(control=control):
                self.assertEqual(self.format_of(plain + bytes([control])), "unrecognised")

    def test_assumed_delimited_text_yields_to_each_weak_signature(self) -> None:
        for row in filetype.WEAK_SIGNATURES:
            offset, mark = row.marks[0]
            data = b" " * offset + mark + b"Caf\xe9,7\nInvented,8\n"
            with self.subTest(row=row):
                self.assertIsNotNone(delimited.records(encoding.settle(data).text))
                self.assertEqual(self.format_of(data), row.format_key)

    def test_only_a_page_uses_its_declared_label(self) -> None:
        prefix = b"\n\r\r\n"
        page = prefix + b"<html><meta charset=windows-1252><p>Caf\xe9</p>"
        self.assertEqual(self.format_of(page), "html")
        self.assertEqual(self.format_of(page.replace(b"windows-1252", b"utf-8")), "network-capture")
        memo = prefix + b"Memo: <meta charset=windows-1252> Caf\xe9"
        self.assertEqual(self.format_of(memo), "network-capture")

    def test_marked_formats_in_utf16_and_windows_1252(self) -> None:
        for mark, codec in (
            (codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be"),
            (b"", "windows-1252"),
        ):
            for expected, content in (
                ("html", "<p>,Café\n</p>,fiction\n"),
                ("xml", "<listing>,Café\n</listing>,fiction\n"),
                ("mail-text", "Received: Café,fiction\nSubject: invented,note\n"),
                ("vcard", "BEGIN:VCARD\nFN:Café\nEND:VCARD"),
                ("calendar", "BEGIN:VCALENDAR\nSUMMARY:Café\nEND:VCALENDAR"),
            ):
                with self.subTest(codec=codec, expected=expected):
                    self.assertEqual(self.format_of(mark + content.encode(codec), "invented.pdf"), expected)

    def test_utf16_ascii_cells_are_delimited_in_both_byte_orders(self) -> None:
        for mark, codec in ((codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be")):
            with self.subTest(codec=codec):
                self.assertEqual(self.format_of(mark + "Item,Count\nInvented,7\n".encode(codec)), "delimited")

    def test_a_page_opening_with_head_elements_is_html(self) -> None:
        for data in (
            b"<meta charset=utf-8><title>Order</title><p>Granted.</p>",
            b'<link rel="stylesheet" href="https://style.invalid/"><p>Invented</p>',
            b"<script>var invented = 1;</script><p>Invented</p>",
            b"<base href='https://base.invalid/'><div>Invented</div>",
        ):
            with self.subTest(data=data):
                self.assertEqual(self.format_of(data), "html")

    def test_leading_comments_and_xhtml_root(self) -> None:
        for data, expected in (
            (b" \t<!-- saved -->\r\n<!DOCTYPE HTML>", "html"),
            (b"<!-- one -->\n <!-- two --> <html>", "html"),
            (b"<!-- saved --><p>Invented</p>", "html"),
            (b"<!-- never closed <html>", "text"),
            (b"<!--" + b"x" * filetype.SIGNATURE_WINDOW + b"--><html>", "text"),
            (b'<?xml version="1.0"?>\n<!DOCTYPE html PUBLIC "invented">', "html"),
            (b'<?xml version="1.0"?> <html xmlns="urn:invented">', "html"),
            (b'<?xml version="1.0"?><listing><html/></listing>', "xml"),
            (b'<?xml version="1.0"?><htmlfile/>', "xml"),
        ):
            with self.subTest(data=data):
                self.assertEqual(self.format_of(data), expected)

    def test_marked_text_accepts_bom_and_case(self) -> None:
        for expected, data in (
            ("xml", b'<?xml version="1.0"?><fictitious/>'),
            ("xml-plist", b"<plist><dict/></plist>"),
            ("html", b"\r\n<HTML><body>"),
            ("mail-text", b"From fictitious@example.test Thu\nReturn-Path: <a@example.test>"),
            ("mail-text", b"From: a@example.test\nTo: b@example.test\n\tc@example.test\nMessage-ID: <1@example.test>"),
            ("vcard", b"begin:vcard\n"),
            ("calendar", b"begin:vcalendar\n"),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(self.format_of(codecs.BOM_UTF8 + data), expected)
                self.assertEqual(self.format_of(data + b"\x00"), "unrecognised")

    def test_markup_with_no_declaration_is_named_when_a_tag_closes(self) -> None:
        for expected, data in (
            ("xml", b"<listing>\n  <entry id='1'>Fictitious</entry>\n</listing>\n"),
            ("xml", b"  <Record><Name>Fictitious</Name></Record>"),
            ("html", b"<p>A fictitious paragraph.</p>"),
            ("html", b"<div class='x'><span>Fictitious</span></div>"),
            # Self-closing records past the window hold no closing tag in the head.
            ("xml", b"<smses count='120'>\n" + b"  <sms body='Fictitious' date='1' />\n" * 160 + b"</smses>\n"),
        ):
            with self.subTest(data=data):
                self.assertEqual(self.format_of(data), expected)
        for data in (
            b"<draft> fictitious note with no markup after it",
            b"<fictitious@example.test> wrote: see </p>",
            b"A note that mentions <p> and </p> later on.",
        ):
            with self.subTest(data=data):
                self.assertEqual(self.format_of(data), "text")

    def test_a_mailbox_separator_and_its_header_name_mail_text(self) -> None:
        for data in (
            b"From fictitious@example.test Thu Dec 20 15:10:00 2026\nFrom: a@example.test\nSubject: x\n\nBody.",
            b"From fictitious@example.test  Mon Jan  4 09:05 2027\nDate: today\n\nBody.",
        ):
            with self.subTest(data=data):
                self.assertEqual(self.format_of(data), "mail-text")
        for data in (
            b"From fictitious@example.test Thu Dec 20 15:10:00 2026\n\nBody with no header.",
            b"From the desk of counsel Thu Dec 20 2026\nTo: Fictitious Judge\n\nBody.",
        ):
            with self.subTest(data=data):
                self.assertEqual(self.format_of(data), "text")

    def test_armored_age_is_encrypted(self) -> None:
        data = b"-----BEGIN AGE ENCRYPTED FILE-----\nYWdlLWVuY3J5cHRpb24=\n-----END AGE ENCRYPTED FILE-----\n"
        self.assertEqual(self.format_of(data), "age")
        self.assertEqual(allowlist.verdict_for("age"), "encrypted")

    def test_a_memo_header_without_a_transport_field_stays_text(self) -> None:
        for data in (
            b"TO: Fictitious Judge\nFROM: Fictitious Counsel\nDATE: 1 May\nRE: Motion\n\nBody.",
            b"Subject: fictitious notes\nDate: today\n\nBody.",
            b"From the desk of a fictitious counsel\nTo: Fictitious Judge\n\nBody.",
            b"To: a@example.test\n\nMessage-ID: <1@example.test>",
        ):
            with self.subTest(data=data):
                self.assertEqual(self.format_of(data), "text")

    def test_iso_media_brands_precede_general_container(self) -> None:
        for brand in filetype.STILL_BRANDS:
            with self.subTest(brand=brand):
                self.assertEqual(self.format_of(b"\x00\x00\x00\x18ftyp" + brand), "heic")
        self.assertEqual(self.format_of(b"\x00\x00\x00\x18ftypM4B "), "m4a")
        for box in (b"moov", b"mdat", b"wide", b"moof", b"styp"):
            with self.subTest(box=box):
                self.assertEqual(self.format_of(b"\x00\x00\x00\x08" + box), "bare-bmff")
        self.assertEqual(self.format_of(b"\x00\x00\x00\x18ftyp"), "unrecognised")

    def test_transport_streams_and_bare_video(self) -> None:
        for prefix in (b"", bytes(4)):
            for pid in (0x00, 0x11):
                for control in (0x10, 0x30):
                    with self.subTest(prefix=prefix, pid=pid, control=control):
                        self.assertEqual(self.format_of(prefix + b"G@" + bytes([pid, control]) + PAD), "mpeg-ts")
        for prefix in (b"\x00\x00\x01", b"\x00\x00\x00\x01"):
            for unit in (*filetype.H265_FIRST_UNITS, *(bytes([unit, 0x42]) for unit in filetype.H264_FIRST_UNITS)):
                with self.subTest(prefix=prefix, unit=unit):
                    self.assertEqual(self.format_of(prefix + unit + PAD), "h26x")
        for data in (b"G@\x00\x20" + PAD, b"G@\x01\x10" + PAD, b"\x00\x00\x01\x67"):
            with self.subTest(data=data):
                self.assertEqual(self.format_of(data), "unrecognised")

    def test_audio_frame_bits_and_bitmap_header(self) -> None:
        for expected, frames, third in (
            ("mp3", filetype.MP3_FRAMES, 0x90), ("aac", filetype.AAC_FRAMES, 0x50),
        ):
            for frame in frames:
                with self.subTest(expected=expected, frame=frame):
                    self.assertEqual(self.format_of(bytes([0xff, frame, third, 0]) + PAD), expected)
        for size in filetype.BMP_HEADER_SIZES:
            with self.subTest(size=size):
                self.assertEqual(self.format_of(b"BM" + bytes(12) + size.to_bytes(4, "little")), "bmp")
        for data in (
            b"\xff\xfb\x00\x00" + PAD, b"\xff\xfb\xfc\x00" + PAD,
            b"\xff\xf1\x34\x00" + PAD, b"BM" + bytes(12) + b"\x01\x00\x00\x00",
            b"BM" + b"\x01" * 12 + b"\x28\x00\x00\x00",
            b"CWS\x05" + PAD, b"ZWS\x0c" + PAD,
        ):
            with self.subTest(data=data):
                self.assertEqual(self.format_of(data), "unrecognised")

    def test_cases_with_lying_names_reach_their_verdicts(self) -> None:
        self.assertIs(load_reader(READERS[allowlist.ACCEPTED_TYPES["pdf"].reader_key]), pdf.read_path)
        reader = load_reader(READERS["filetype"])
        self.assertIs(reader, filetype.read_path)
        detect = load_reader(READERS["detect"])
        self.assertIs(detect, filetype.detect)
        # The layout, cells, OCR, and properties readers are second passes over an accepted file, never a type's own reader.
        self.assertEqual(set(READERS), {
            "filetype", "detect", "layout", "layout-cells", "ocr", propertywire.PACKAGE_KIND, propertywire.PDF_KIND,
            *(entry.reader_key for entry in allowlist.ACCEPTED_TYPES.values()),
        })
        expected_wires = {
            "text": b"text text",
            "subrip": b"captions text",
            "delimited": b"sheet delimited",
            "ooxml-sheet": b"sheet excel",
            "pdf": b"pdf pdf",
            "ooxml-word": b"word word",
            "ooxml-presentation": b"presentation powerpoint",
            "html": b"html html",
            "zip": b"zip",
        }
        detected = set()
        output = self.root / "output"
        cases = (*TYPE_CASES, *WORKBOOK_TYPE_CASES)
        for case in cases:
            with self.subTest(name=case.name):
                self.assertEqual(self.format_of(case.data, case.name), case.format_key)
                if case.format_key == "subrip":
                    self.assertTrue(transcript.opens_captions(encoding.settle(case.data).text))
                    self.assertTrue(transcript.opens_captions(text.read_text(case.data).text))
                self.assertEqual(allowlist.verdict_for(case.format_key), case.verdict)
                source = self.root / case.name
                if isinstance(case.verdict, str):
                    for check in (reader, detect):
                        with self.assertRaises(ReaderRefusal) as raised:
                            check(source, output, Limits())
                        self.assertEqual(raised.exception.reason, case.verdict)
                        self.assertFalse(output.exists())
                else:
                    reader(source, output, Limits())
                    self.assertEqual(output.read_bytes(), case.verdict.key.encode("ascii"))
                    output.unlink()
                    detect(source, output, Limits())
                    self.assertEqual(output.read_bytes(), expected_wires[case.format_key])
                    detected.add(case.format_key)
                    output.unlink()
        self.assertEqual(detected, expected_wires.keys())
        self.assertEqual(
            {case.verdict for case in cases},
            {*allowlist.ACCEPTED_TYPES.values(), *allowlist.REFUSAL_REASONS},
        )
