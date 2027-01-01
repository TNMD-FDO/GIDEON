"""The release's accepted upload types and verdicts for recognised file formats."""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

ALLOWLIST_VERSION: Final = 9


@dataclass(frozen=True)
class AcceptedType:
    key: str
    reader_key: str
    words: str
    container: bool = False


Verdict = AcceptedType | str

ACCEPTED_TYPES: Final[Mapping[str, AcceptedType]] = MappingProxyType(
    {
        "text": AcceptedType("text", "text", "plain text files"),
        "sheet": AcceptedType("sheet", "sheet", "Excel (.xlsx) and CSV spreadsheets"),
        "pdf": AcceptedType("pdf", "pdf", "PDF files"),
        "word": AcceptedType("word", "word", "Word (.docx) documents"),
        "presentation": AcceptedType("presentation", "presentation", "PowerPoint (.pptx) presentations"),
        "html": AcceptedType("html", "html", "web pages (.html)"),
        "captions": AcceptedType("captions", "text", "caption files (.srt)"),
        "zip": AcceptedType("zip", "zip", "zip archives", container=True),
    }
)

REFUSAL_REASONS: Final = frozenset(
    {"media", "case-file", "database", "disk-image", "program", "encrypted",
     "empty", "zeros", "unlisted"}
)
RECHECKED_REASONS: Final = REFUSAL_REASONS - {"empty", "zeros"}

FORMAT_VERDICTS: Final[Mapping[str, Verdict]] = MappingProxyType(
    {
        # Plain UTF-8 text includes ASCII.
        "text": ACCEPTED_TYPES["text"],
        "delimited": ACCEPTED_TYPES["sheet"],
        "ooxml-sheet": ACCEPTED_TYPES["sheet"],
        "pdf": ACCEPTED_TYPES["pdf"],
        "ooxml-word": ACCEPTED_TYPES["word"],
        "ooxml-presentation": ACCEPTED_TYPES["presentation"],
        "html": ACCEPTED_TYPES["html"],
        "subrip": ACCEPTED_TYPES["captions"],
        "empty": "empty",
        "zeros": "zeros",
        "avi": "media",
        "wav": "media",
        "aiff": "media",
        "mp4": "media",
        "quicktime": "media",
        "m4a": "media",
        "bare-bmff": "media",
        "ebml": "media",
        "mpeg-ps": "media",
        "mpeg-video": "media",
        "asf": "media",
        "flv": "media",
        "realmedia": "media",
        # A recorder format whose header no primary source confirms has no row,
        # so its files fall to unlisted rather than claim to be media.
        "hikvision": "media",
        "ifv": "media",
        "dvr-dat": "media",
        "ogg": "media",
        "flac": "media",
        "amr": "media",
        "silk": "media",
        "caf": "media",
        "mp3": "media",
        "aac": "media",
        "mpeg-ts": "media",
        "h26x": "media",
        "phone-report": "case-file",
        "sqlite": "database",
        "sqlite-wal": "database",
        "access": "database",
        "ese": "database",
        "ewf": "disk-image",
        "aff": "disk-image",
        "ad1": "disk-image",
        "vmdk": "disk-image",
        "vhd": "disk-image",
        "vhdx": "disk-image",
        "qcow": "disk-image",
        "iso-9660": "disk-image",
        "boot-sector": "disk-image",
        "windows-program": "program",
        "elf": "program",
        "mach-o": "program",
        "registry-hive": "program",
        "windows-shortcut": "program",
        "windows-event-log": "program",
        "cabinet": "program",
        "font": "program",
        "binary-plist": "program",
        "xml-plist": "program",
        "ds-store": "program",
        "appledouble": "program",
        "pgp": "encrypted",
        "age": "encrypted",
        "openssl-salted": "encrypted",
        "ooxml-package": "unlisted",
        "opendocument": "unlisted",
        "zip": ACCEPTED_TYPES["zip"],
        "7z": "unlisted",
        "rar": "unlisted",
        "gzip": "unlisted",
        "bzip2": "unlisted",
        "xz": "unlisted",
        "zstd": "unlisted",
        "ole2": "unlisted",
        "ole-word": "unlisted",
        "ole-sheet": "unlisted",
        "ole-slides": "unlisted",
        "ole-publisher": "unlisted",
        "ole-visio": "unlisted",
        "ole-project": "unlisted",
        "ole-encrypted": "encrypted",
        "ooxml-encrypted": "encrypted",
        "rtf": "unlisted",
        "postscript": "unlisted",
        "pst-ost": "unlisted",
        "dbx": "unlisted",
        "nsf": "unlisted",
        "tnef": "unlisted",
        "riff-other": "unlisted",
        "webp": "unlisted",
        "jpeg": "unlisted",
        "png": "unlisted",
        "tiff": "unlisted",
        "gif": "unlisted",
        "jpeg-2000": "unlisted",
        "photoshop": "unlisted",
        "heic": "unlisted",
        "bmp": "unlisted",
        "android-backup": "unlisted",
        "network-capture": "unlisted",
        "vcard": "unlisted",
        "calendar": "unlisted",
        "xml": "unlisted",
        "mail-text": "unlisted",
        "utf16-text": "unlisted",
        "flash-compressed": "unlisted",
        "dicom": "unlisted",
        "unrecognised": "unlisted",
    }
)


FORMAT_FILE_TYPES: Final[Mapping[str, str]] = MappingProxyType({
    "text": "text",
    "delimited": "delimited",
    "ooxml-sheet": "excel",
    "pdf": "pdf",
    "ooxml-word": "word",
    "ooxml-presentation": "powerpoint",
    "html": "html",
    "subrip": "text",
})
FILE_TYPES: Final = frozenset(FORMAT_FILE_TYPES.values())


def verdict_for(format_key: str) -> Verdict:
    """Look up the accepted type or refusal for a format."""
    return FORMAT_VERDICTS.get(format_key, "unlisted")


def typed_wire(format_key: str) -> bytes:
    """Encode the accepted key and, for a document, its file type."""
    verdict = verdict_for(format_key)
    if isinstance(verdict, str):
        raise ValueError(verdict)
    if verdict.container:
        return verdict.key.encode("ascii")
    return f"{verdict.key} {FORMAT_FILE_TYPES[format_key]}".encode("ascii")


_TYPED_VERDICTS: Final = {
    typed_wire(format_key): (entry, FORMAT_FILE_TYPES.get(format_key))
    for format_key, entry in FORMAT_VERDICTS.items()
    if isinstance(entry, AcceptedType)
}


def read_typed_wire(wire: bytes) -> tuple[AcceptedType, str | None]:
    """Accept only exact replies a recognised format can produce."""
    try:
        return _TYPED_VERDICTS[wire]
    except KeyError:
        raise ValueError("invalid file type reply") from None


def accepted_sentence() -> str:
    """Compose the user-facing sentence in the accepted types' display order."""
    words = [entry.words for entry in ACCEPTED_TYPES.values()]
    if len(words) == 1:
        names = words[0]
    elif len(words) == 2:
        names = " and ".join(words)
    else:
        names = ", ".join(words[:-1]) + ", and " + words[-1]
    return f"GIDEON reads {names}."
