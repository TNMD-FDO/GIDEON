"""Invented upload payloads, misleading names and their expected verdicts."""

import codecs
import io
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass

from compound_files import (
    CompoundFile,
    Entry,
    deck,
    encrypted_package,
    record,
    word,
    word_file,
    workbook,
)

from gideon.parse.allowlist import ACCEPTED_TYPES, Verdict


@dataclass(frozen=True)
class TypeCase:
    name: str
    data: bytes
    format_key: str
    verdict: Verdict


def zip_bytes(members: Mapping[str, str]) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, content in members.items():
            archive.writestr(zipfile.ZipInfo(name), content)
    return stream.getvalue()


TYPE_CASES = (
    TypeCase("invented-draft.csv", bytes(CompoundFile([word(identifier=0xA5DC)]).data), "ole-word", "unlisted"),
    TypeCase("invented-flyer.png", bytes(CompoundFile([Entry("Quill", [])]).data), "ole-publisher", "unlisted"),
    TypeCase("invented-diagram.txt", bytes(CompoundFile([Entry("VisioDocument", b"")]).data), "ole-visio", "unlisted"),
    TypeCase(
        "invented-timeline.pdf", bytes(CompoundFile([Entry("\x01CompObj", b""), Entry("   19", [])]).data),
        "ole-project", "unlisted",
    ),
    TypeCase("invented-globals.txt", bytes(CompoundFile([workbook(record(0x000A))]).data), "ole-sheet", "unlisted"),
    TypeCase(
        "invented-budget.png", bytes(CompoundFile([workbook(record(0x002F, bytes(6)))]).data),
        "ole-encrypted", "encrypted",
    ),
    TypeCase("invented-talk.csv", bytes(CompoundFile(deck()).data), "ole-slides", "unlisted"),
    TypeCase("invented-deck.wav", bytes(CompoundFile(deck(length=0x20)).data), "ole-encrypted", "encrypted"),
    TypeCase("invented-package.pdf", bytes(CompoundFile(encrypted_package()).data), "ooxml-encrypted", "encrypted"),
    TypeCase("invented-letter.txt", word_file(), "ole-word", "unlisted"),
    TypeCase("invented-protected.pdf", word_file(encrypted=True), "ole-encrypted", "encrypted"),
    TypeCase("fictitious-note.mp4", b"An invented note.\n", "text", ACCEPTED_TYPES["text"]),
    TypeCase("fictitious-audio.txt", b"RIFF\x10\x00\x00\x00WAVEfmt \x00", "wav", "media"),
    TypeCase("fictitious-record.csv", b"SQLite format 3\x00fictitious", "sqlite", "database"),
    TypeCase("fictitious-disk.pdf", b"EVF\x09\x0d\x0a\xff\x00fictitious", "ewf", "disk-image"),
    TypeCase("fictitious-hive.log", b"regf\x00fictitious", "registry-hive", "program"),
    TypeCase("fictitious-secret.docx", b"-----BEGIN PGP MESSAGE-----\nfictitious", "pgp", "encrypted"),
    TypeCase("fictitious-empty.wav", b"", "empty", "empty"),
    TypeCase("fictitious-zeros.png", bytes(64), "zeros", "zeros"),
    TypeCase("fictitious-page.txt", b"%PDF-1.0\nfictitious", "pdf", ACCEPTED_TYPES["pdf"]),
    TypeCase("fictitious-archive.json", b"PK\x03\x04fictitious", "zip", ACCEPTED_TYPES["zip"]),
    TypeCase(
        "fictitious-phone-report.txt",
        zip_bytes({"report.xml": "<fictitious/>", "files/note.txt": "Fictitious note."}),
        "phone-report", "case-file",
    ),
    TypeCase("fictitious-unknown.txt", b"\xff\x00fictitious", "unrecognised", "unlisted"),
    TypeCase(
        "fictitious-sheet.txt", b'Invented,Count\n\n"FICTITIOUS_SHEET_CELL_SENTINEL\nnote",007\n, \n',
        "delimited", ACCEPTED_TYPES["sheet"],
    ),
    TypeCase("fictitious-prose.csv", b"An invented note.\nAnother sentence here.\n", "text", ACCEPTED_TYPES["text"]),
    TypeCase("fictitious-markup.csv", b"<listing>,invented\n</listing>,words\n", "xml", "unlisted"),
    *(
        TypeCase(f"fictitious-{kind}-{codec}.mp4", mark + content.encode(codec), kind, verdict)
        for mark, codec in (
            (b"", "utf-8"), (b"", "utf-8-sig"),
            (codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be"),
            (b"", "windows-1252"),
        )
        for kind, content, verdict in (
            ("text", "An invented café note.", ACCEPTED_TYPES["text"]),
            ("delimited", "Item,Count\nCafé,7\n", ACCEPTED_TYPES["sheet"]),
            ("html", "<html><p>Invented café</p></html>", ACCEPTED_TYPES["html"]),
            ("subrip", "1\n0:00:01,020 --> 0:00:04,500\nCafé\n", ACCEPTED_TYPES["captions"]),
        )
    ),
)

# These packages exercise the format verdict from member names alone.
WORKBOOK_TYPE_CASES = (
    TypeCase(
        "fictitious-workbook.txt", zip_bytes({"[Content_Types].xml": "", "xl/workbook.xml": ""}),
        "ooxml-sheet", ACCEPTED_TYPES["sheet"],
    ),
    TypeCase(
        "fictitious-binary.xlsx", zip_bytes({"[Content_Types].xml": "", "xl/workbook.bin": ""}),
        "ooxml-package", "unlisted",
    ),
    TypeCase(
        "fictitious-other.xlsx", zip_bytes({"[Content_Types].xml": "", "invented/workbook.xml": ""}),
        "ooxml-package", "unlisted",
    ),
    TypeCase(
        "invented-word.txt", zip_bytes({"[Content_Types].xml": "", "word/document.xml": "<invented/>"}),
        "ooxml-word", ACCEPTED_TYPES["word"],
    ),
    TypeCase(
        "invented-presentation.txt", zip_bytes({"[Content_Types].xml": "", "ppt/presentation.xml": "<invented/>"}),
        "ooxml-presentation", ACCEPTED_TYPES["presentation"],
    ),
    *(
        TypeCase(
            f"invented-{name}.txt", zip_bytes({"[Content_Types].xml": "", part: "<invented/>"}),
            "ooxml-package", "unlisted",
        )
        for name, part in (
            ("drawing", "visio/document.xml"),
            ("xps", "Documents/1/FixedDoc.fdoc"),
        )
    ),
    TypeCase(
        "invented-letter.csv",
        zip_bytes({"mimetype": "application/vnd.oasis.opendocument.text",
                   "META-INF/manifest.xml": "<invented/>", "content.xml": "<invented/>"}),
        "opendocument", "unlisted",
    ),
    TypeCase("invented-java.xlsx", zip_bytes({"META-INF/MANIFEST.MF": "Invented"}), "zip", ACCEPTED_TYPES["zip"]),
)
