"""Identify uploads by signatures, directories, member names and decoded text including SubRip captions."""

import codecs
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Final

from . import allowlist, compound, compound_kinds, delimited, encoding, transcript
from .limits import Limits, ReaderRefusal

# exempt: the head bounds the search for marked text and structural signatures.
SIGNATURE_WINDOW: Final = 4096
# exempt: a bounded block for the whole-file zero check.
READ_BYTES: Final = 64 * 1024


@dataclass(frozen=True)
class Signature:
    format_key: str
    marks: tuple[tuple[int, bytes], ...]


ZIP_SIGNATURES: Final = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08", b"PK00PK", b"PK\x06\x06", b"PK\x06\x08")

# More specific container signatures precede their general signatures. Phone
# reports precede workbooks, then Word documents, then presentations within ZIPs.
# A compound signature requires a walk of the root directory before any text rule.
# Marked text precedes captions, then delimited text. An assumed reading yields to weak
# signatures and binary tests.
STRONG_SIGNATURES: Final = (
    Signature("avi", ((0, b"RIFF"), (8, b"AVI "))),
    Signature("wav", ((0, b"RIFF"), (8, b"WAVE"))),
    Signature("webp", ((0, b"RIFF"), (8, b"WEBP"))),
    Signature("aiff", ((0, b"FORM"), (8, b"AIFF"))),
    Signature("aiff", ((0, b"FORM"), (8, b"AIFC"))),
    Signature("pdf", ((0, b"%PDF-"),)),
    *(Signature("zip", ((0, mark),)) for mark in ZIP_SIGNATURES),
    Signature("7z", ((0, b"7z\xbc\xaf\x27\x1c"),)),
    Signature("rar", ((0, b"Rar!\x1a\x07"),)),
    Signature("gzip", ((0, b"\x1f\x8b\x08"),)),
    Signature("bzip2", ((4, b"1AY&SY"),)),
    Signature("xz", ((0, b"\xfd7zXZ\x00"),)),
    Signature("zstd", ((0, b"\x28\xb5\x2f\xfd"),)),
    Signature("cabinet", ((0, b"MSCF\x00\x00\x00\x00"),)),
    Signature("ole2", ((0, b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"),)),
    Signature("rtf", ((0, b"{\\rtf"),)),
    Signature("postscript", ((0, b"%!PS"),)),
    Signature("pst-ost", ((0, b"!BDN"),)),
    Signature("dbx", ((0, b"\xcf\xad\x12\xfe"),)),
    Signature("nsf", ((0, b"\x1a\x00\x00\x04\x00\x00"),)),
    Signature("tnef", ((0, b"\x78\x9f\x3e\x22"),)),
    Signature("riff-other", ((0, b"RIFF"),)),
    Signature("ebml", ((0, b"\x1a\x45\xdf\xa3"),)),
    Signature("mpeg-ps", ((0, b"\x00\x00\x01\xba"),)),
    Signature("mpeg-video", ((0, b"\x00\x00\x01\xb3"),)),
    Signature("mpeg-video", ((0, b"\x00\x00\x01\xb0"),)),
    Signature("asf", ((0, b"\x30\x26\xb2\x75\x8e\x66\xcf\x11\xa6\xd9\x00\xaa\x00\x62\xce\x6c"),)),
    Signature("flv", ((0, b"FLV\x01"),)),
    Signature("realmedia", ((0, b".RMF"),)),
    Signature("hikvision", ((0, b"IMKH"),)),
    Signature("ifv", ((0, b"\x11\xd2\xd3\xab\xba\xa9\xcf\x11\x8e\xe6\x00\xc0\x0c\x20\x53\x65\x44"),)),
    Signature("ogg", ((0, b"OggS"),)),
    Signature("flac", ((0, b"fLaC"),)),
    Signature("amr", ((0, b"#!AMR"),)),
    Signature("silk", ((0, b"#!SILK"),)),
    Signature("silk", ((1, b"#!SILK"),)),
    Signature("caf", ((0, b"caff\x00\x01"),)),
    Signature("mp3", ((0, b"ID3\x02"),)),
    Signature("mp3", ((0, b"ID3\x03"),)),
    Signature("mp3", ((0, b"ID3\x04"),)),
    Signature("jpeg", ((0, b"\xff\xd8\xff"),)),
    Signature("png", ((0, b"\x89PNG\r\n\x1a\n"),)),
    Signature("tiff", ((0, b"II*\x00"),)),
    Signature("tiff", ((0, b"MM\x00*"),)),
    Signature("tiff", ((0, b"II+\x00"),)),
    Signature("tiff", ((0, b"MM\x00+"),)),
    Signature("gif", ((0, b"GIF87a"),)),
    Signature("gif", ((0, b"GIF89a"),)),
    Signature("jpeg-2000", ((0, b"\x00\x00\x00\x0cjP  \r\n\x87\n"),)),
    Signature("jpeg-2000", ((0, b"\xff\x4f\xff\x51"),)),
    Signature("photoshop", ((0, b"8BPS"),)),
    Signature("sqlite", ((0, b"SQLite format 3\x00"),)),
    Signature("sqlite-wal", ((0, b"\x37\x7f\x06\x82"),)),
    Signature("sqlite-wal", ((0, b"\x37\x7f\x06\x83"),)),
    Signature("access", ((4, b"Standard Jet DB\x00"),)),
    Signature("access", ((4, b"Standard ACE DB\x00"),)),
    Signature("ese", ((4, b"\xef\xcd\xab\x89"),)),
    Signature("binary-plist", ((0, b"bplist"),)),
    Signature("ewf", ((0, b"EVF\x09\x0d\x0a\xff\x00"),)),
    Signature("ewf", ((0, b"LVF\x09\x0d\x0a\xff\x00"),)),
    Signature("ewf", ((0, b"EVF2\x0d\x0a\x81\x00"),)),
    Signature("ewf", ((0, b"LEF2\x0d\x0a\x81\x00"),)),
    Signature("aff", ((0, b"AFF10\r\n\x00"),)),
    Signature("ad1", ((0, b"ADSEGMENTEDFILE\x00"),)),
    Signature("vmdk", ((0, b"KDMV"),)),
    Signature("vmdk", ((0, b"COWD\x01"),)),
    Signature("vmdk", ((0, b"# Disk DescriptorFile"),)),
    Signature("vhd", ((0, b"conectix"),)),
    Signature("vhdx", ((0, b"vhdxfile"),)),
    Signature("qcow", ((0, b"QFI\xfb"),)),
    Signature("boot-sector", ((3, b"NTFS    "),)),
    Signature("boot-sector", ((3, b"EXFAT   "),)),
    Signature("boot-sector", ((3, b"MSDOS5.0"),)),
    Signature("boot-sector", ((3, b"-FVE-FS-"),)),
    Signature("boot-sector", ((0, b"\x33\xc0\x8e\xd0\xbc\x00\x7c"),)),
    Signature("android-backup", ((0, b"ANDROID BACKUP\n"),)),
    Signature("windows-event-log", ((0, b"ElfFile\x00"),)),
    Signature("registry-hive", ((0, b"regf"),)),
    Signature("windows-shortcut", ((0, b"\x4c\x00\x00\x00\x01\x14\x02\x00"),)),
    Signature("ds-store", ((0, b"\x00\x00\x00\x01Bud1"),)),
    Signature("appledouble", ((0, b"\x00\x05\x16\x07"),)),
    Signature("network-capture", ((0, b"\xd4\xc3\xb2\xa1"),)),
    Signature("network-capture", ((0, b"\xa1\xb2\xc3\xd4"),)),
    Signature("font", ((0, b"wOFF"),)),
    Signature("font", ((0, b"wOF2"),)),
    Signature("font", ((0, b"OTTO\x00"),)),
    Signature("font", ((0, b"\x00\x01\x00\x00\x00"),)),
    Signature("elf", ((0, b"\x7fELF"),)),
    Signature("mach-o", ((0, b"\xfe\xed\xfa\xce"),)),
    Signature("mach-o", ((0, b"\xce\xfa\xed\xfe"),)),
    Signature("mach-o", ((0, b"\xfe\xed\xfa\xcf"),)),
    Signature("mach-o", ((0, b"\xcf\xfa\xed\xfe"),)),
    Signature("mach-o", ((0, b"\xca\xfe\xba\xbe"),)),
    Signature("mach-o", ((0, b"\xbe\xba\xfe\xca"),)),
    Signature("mach-o", ((0, b"\xca\xfe\xba\xbf"),)),
    Signature("mach-o", ((0, b"\xbf\xba\xfe\xca"),)),
    Signature("iso-9660", ((32769, b"CD001"),)),
    Signature("iso-9660", ((34817, b"CD001"),)),
    Signature("iso-9660", ((36865, b"CD001"),)),
    # A binary OpenPGP packet tag alone cannot establish an encrypted message.
    Signature("pgp", ((0, b"-----BEGIN PGP MESSAGE-----"),)),
    Signature("age", ((0, b"age-encryption.org/v1\n"),)),
    Signature("age", ((0, b"-----BEGIN AGE ENCRYPTED FILE-----"),)),
    Signature("openssl-salted", ((0, b"Salted__"),)),
    Signature("dicom", ((128, b"DICM"),)),
)

WEAK_SIGNATURES: Final = (
    Signature("windows-program", ((0, b"MZ"),)),
    Signature("dvr-dat", ((0, b"luo "),)),
    # The pcapng section header's magic is also four text line endings.
    Signature("network-capture", ((0, b"\x0a\x0d\x0d\x0a"),)),
)

STILL_BRANDS: Final = frozenset(
    {b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"msf1", b"avif", b"avis"}
)
BMP_HEADER_SIZES: Final = frozenset({12, 40, 52, 56, 64, 108, 124})
MP3_FRAMES: Final = frozenset({0xFB, 0xFA, 0xF3, 0xF2, 0xE3, 0xE2})
AAC_FRAMES: Final = frozenset({0xF0, 0xF1, 0xF8, 0xF9})
H264_FIRST_UNITS: Final = frozenset({0x06, 0x09, 0x27, 0x47, 0x67})
H265_FIRST_UNITS: Final = frozenset({b"\x40\x01", b"\x42\x01", b"\x46\x01"})
OTHER_TEXT_CONTROLS: Final = re.compile(rb"[\x00-\x08\x0b\x0e-\x1f]")
MAIL_FIELD: Final = re.compile(rb"([!-9;-~]+):")
# A typed memo can open with To, From, Date, or Subject lines, so only a field
# that a mail system adds in transit marks the text as a message.
MAIL_TRANSPORT_FIELDS: Final = frozenset(
    {b"received", b"return-path", b"delivered-to", b"message-id", b"mime-version"}
)
# A mailbox's separator line carries the sender and an asctime date, which no
# typed memo's opening line does.
MBOX_SEPARATOR: Final = re.compile(
    rb"From \S+ +(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) +"
    rb"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) +\d{1,2} +\d{1,2}:\d{2}(?::\d{2})? +"
    rb"(?:\S+ +)?\d{4}"
)
# Markup with no declaration is named only when it opens with a tag and a
# closing or self-closing tag follows in the head, so a note that happens to
# open with an angle bracket stays text.
MARKUP_OPENING: Final = re.compile(rb"<([a-z][a-z0-9:_.-]*)(?:\s[^<>]*)?>")
MARKUP_CLOSING: Final = re.compile(
    rb"</[a-z][a-z0-9:_.-]*\s*>|<[a-z][a-z0-9:_.-]*(?:\s[^<>]*)?/>"
)
HTML_ELEMENTS: Final = frozenset({
    b"a", b"article", b"aside", b"b", b"base", b"blockquote", b"body", b"br", b"center", b"div",
    b"em", b"font", b"footer", b"form", b"h1", b"h2", b"h3", b"h4", b"h5", b"h6", b"head",
    b"header", b"hr", b"html", b"i", b"img", b"li", b"link", b"main", b"meta", b"nav",
    b"noscript", b"ol", b"p", b"pre", b"script", b"section", b"span", b"strong", b"style",
    b"table", b"td", b"th", b"title", b"tr", b"u", b"ul",
})


def _matches(source: BinaryIO, mark: tuple[int, bytes]) -> bool:
    offset, expected = mark
    source.seek(offset)
    return source.read(len(expected)) == expected


def _signature_format(source: BinaryIO, rows: tuple[Signature, ...]) -> str | None:
    for row in rows:
        if all(_matches(source, mark) for mark in row.marks):
            return row.format_key
    return None


def _zip_format(source: BinaryIO) -> str:
    """Distinguish reports, workbooks, Word documents, presentations and other packages by member names alone."""
    try:
        with zipfile.ZipFile(source) as archive:
            names = archive.namelist()
    except MemoryError:
        raise
    except Exception:  # noqa: BLE001 - a directory read failure leaves the ZIP verdict.
        return "zip"
    if "report.xml" in names and (
        "DbData/database.db" in names
        or any(name.startswith("files/") and name != "files/" for name in names)
    ):
        return "phone-report"
    if "[Content_Types].xml" in names and "xl/workbook.xml" in names:
        return "ooxml-sheet"
    if "[Content_Types].xml" in names and "word/document.xml" in names:
        return "ooxml-word"
    if "[Content_Types].xml" in names and "ppt/presentation.xml" in names:
        return "ooxml-presentation"
    if "[Content_Types].xml" in names:
        return "ooxml-package"
    if "mimetype" in names and "META-INF/manifest.xml" in names:
        return "opendocument"
    return "zip"


def _mail_header(body: bytes) -> bool:
    lines = body.splitlines()
    if lines and lines[0].startswith(b"From "):
        if MBOX_SEPARATOR.match(lines[0]) and len(lines) > 1 and MAIL_FIELD.match(lines[1]):
            return True
        lines = lines[1:]
    for line in lines:
        if line[:1] in (b" ", b"\t"):
            continue
        field = MAIL_FIELD.match(line)
        if field is None:
            return False
        if field.group(1).lower() in MAIL_TRANSPORT_FIELDS:
            return True
    return False


def _skip_comments(head: bytes) -> bytes:
    start = head.lstrip()
    while start.startswith(b"<!--"):
        end = start.find(b"-->", 4)
        if end < 0:
            break
        start = start[end + 3:].lstrip()
    return start


def _marked_text(head: bytes) -> str:
    start = _skip_comments(head.lower())
    if b"<!doctype plist" in start or start.startswith(b"<plist"):
        return "xml-plist"
    if start.startswith(b"<?xml"):
        _, closed, root = start.partition(b"?>")
        if closed and re.match(rb"(?:<!doctype html|<html)(?=[\s/>]|$)", _skip_comments(root)):
            return "html"
        return "xml"
    if start.startswith((b"<!doctype html", b"<html")):
        return "html"
    opening = MARKUP_OPENING.match(start)
    if opening is not None and MARKUP_CLOSING.search(start, opening.end()):
        return "html" if opening.group(1) in HTML_ELEMENTS else "xml"
    if _mail_header(head):
        return "mail-text"
    if start.startswith(b"begin:vcard"):
        return "vcard"
    if start.startswith(b"begin:vcalendar"):
        return "calendar"
    return "text"


def _text_format(source: BinaryIO, head: bytes) -> tuple[str | None, bool]:
    """Return the decoded format and whether it rests on an assumed encoding."""

    utf16 = head.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
    # Reject a binary opening before allocating the full file. UTF-16 uses
    # zero bytes even in ordinary ASCII cells, so only a decoded NUL counts.
    if not utf16 and b"\x00" in head:
        return None, False
    source.seek(0)
    data = source.read()
    declared = None
    controls = False
    if not utf16:
        if b"\x00" in data:
            return None, False
        controls = OTHER_TEXT_CONTROLS.search(data) is not None
        # A meta element quoted in a memo or CSV cannot declare its encoding.
        declared = encoding.declared_label(head)
        if declared and _marked_text(head.removeprefix(codecs.BOM_UTF8)) != "html":
            declared = None
    try:
        reading = encoding.settle(data, declared)
    except ReaderRefusal:
        if utf16:
            return "utf16-text", False
        return None, False
    assumed = reading.facts.assumed
    if assumed and controls:
        return None, False
    marked = _marked_text(reading.text[:SIGNATURE_WINDOW].encode("utf-8"))
    if marked == "text":
        if transcript.opens_captions(reading.text):
            return "subrip", assumed
        # Use the sheet reader's records before any line-break normalization.
        if delimited.records(reading.text) is not None:
            return "delimited", assumed
    return marked, assumed


def _iso_media(head: bytes) -> str | None:
    if head[4:8] in {b"moov", b"mdat", b"wide", b"moof", b"styp"}:
        return "bare-bmff"
    if head[4:8] != b"ftyp" or len(head) < 12:
        return None
    brand = head[8:12]
    if brand in STILL_BRANDS:
        return "heic"
    if brand == b"qt  ":
        return "quicktime"
    if brand in {b"M4A ", b"M4B "}:
        return "m4a"
    return "mp4"


def _binary_format(head: bytes) -> str | None:
    # The program or service table of a transport stream, including M2TS.
    for start in (0, 4):
        packet = head[start:start + 4]
        if (
            len(packet) == 4 and packet.startswith(b"G@")
            and packet[2] in {0x00, 0x11} and packet[3] & 0xF0 in {0x10, 0x30}
        ):
            return "mpeg-ts"
    for prefix in (b"\x00\x00\x00\x01", b"\x00\x00\x01"):
        unit = head[len(prefix):len(prefix) + 2]
        if head.startswith(prefix) and len(unit) == 2 and (
            unit[0] in H264_FIRST_UNITS or unit in H265_FIRST_UNITS
        ):
            return "h26x"
    if len(head) >= 4 and (
        (head.startswith(b"CWS") and head[3] >= 6)
        or (head.startswith(b"ZWS") and head[3] >= 13)
    ):
        return "flash-compressed"
    if len(head) < 18:
        return None
    if head[0] == 0xFF:
        rate, frequency = head[2] >> 4, head[2] >> 2
        if head[1] in MP3_FRAMES and 0 < rate < 15 and frequency & 3 != 3:
            return "mp3"
        if head[1] in AAC_FRAMES and frequency & 15 < 13:
            return "aac"
    if (
        head.startswith(b"BM") and head[6:10] == bytes(4)
        and int.from_bytes(head[14:18], "little") in BMP_HEADER_SIZES
    ):
        return "bmp"
    return None


def format_of(path: Path) -> str:
    """Name the format by bytes or refuse an unreadable compound structure as damaged."""
    with path.open("rb") as source:
        head = source.read(SIGNATURE_WINDOW)
        if not head:
            return "empty"
        if not head.strip(b"\x00") and all(
            not chunk.strip(b"\x00") for chunk in iter(lambda: source.read(READ_BYTES), b"")
        ):
            return "zeros"
        matched = _signature_format(source, STRONG_SIGNATURES)
        if matched == "zip":
            return _zip_format(source)
        if matched == "ole2":
            try:
                return compound_kinds.kind_of(source)
            except compound.CompoundError:
                raise ReaderRefusal("damaged") from None
        if matched is not None:
            return matched
        text_format, assumed = _text_format(source, head)
        if text_format is not None and not assumed:
            return text_format
        matched = (
            _signature_format(source, WEAK_SIGNATURES)
            or _iso_media(head)
            or _binary_format(head)
        )
        if matched is not None:
            return matched
        if text_format is not None:
            return text_format
        return "unrecognised"


def read_path(input_path: Path, output_path: Path, limits: Limits) -> None:
    """Write the accepted type's key or refuse the upload by its reason."""
    del limits
    verdict = allowlist.verdict_for(format_of(input_path))
    if isinstance(verdict, str):
        raise ReaderRefusal(verdict)
    output_path.write_bytes(verdict.key.encode("ascii"))


def detect(input_path: Path, output_path: Path, limits: Limits) -> None:
    """Write the accepted key and file type or refuse the upload by its reason."""
    del limits
    format_key = format_of(input_path)
    verdict = allowlist.verdict_for(format_key)
    if isinstance(verdict, str):
        raise ReaderRefusal(verdict)
    output_path.write_bytes(allowlist.typed_wire(format_key))
