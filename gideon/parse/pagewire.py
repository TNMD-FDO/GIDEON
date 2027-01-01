"""The PDF page wire, its text rule and its assembly into page ranges."""

import json
import unicodedata
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, fields
from typing import Any, BinaryIO, ClassVar, Final

from .limits import LimitExceeded

# exempt: identifies the normalization rule that determines page offsets.
PAGE_TEXT_RULE: Final = 1
# exempt: identifies the record format shared by the reader and worker.
PAGE_WIRE_VERSION: Final = 1
# exempt: identifies the page format carrying OCR results.
OCR_WIRE_VERSION: Final = 2
_CAUSES: Final = frozenset({"decode", "load", "doubt"})
_OCR_CAUSES: Final = frozenset({"render", "engine", "budget"})
_OCR_COUNTS: Final = ("ocr_read", "ocr_no_text", "ocr_unread")


class PageWireError(ValueError):
    """The page wire is invalid."""


@dataclass(frozen=True, slots=True)
class Header:
    kind: ClassVar[str] = "header"
    pages: int
    encrypted: bool
    repaired: bool
    version: int = PAGE_WIRE_VERSION


@dataclass(frozen=True, slots=True)
class Signals:
    painted: int
    hidden: int
    text_share: int
    hidden_share: int
    image_share: int
    images: int
    shapes: int


@dataclass(frozen=True, slots=True)
class OCRLine:
    """A top-left page box and optional recognition score, both in thousandths."""

    box: tuple[int, int, int, int] = field(repr=False)
    score: int | None


@dataclass(frozen=True, slots=True)
class OCR:
    """The reader's result for one candidate page."""

    state: str
    cause: str | None
    confidence: int | None
    omitted: int
    lines: tuple[OCRLine, ...]


@dataclass(frozen=True, slots=True)
class Page:
    kind: ClassVar[str] = "page"
    number: int
    signals: Signals
    warned: bool
    text: str | None = field(default=None, repr=False)
    cause: str | None = None
    ocr: OCR | None = None


@dataclass(frozen=True, slots=True)
class Closing:
    kind: ClassVar[str] = "closing"
    pages: int
    unread: int
    characters: int
    ocr_read: int = 0
    ocr_no_text: int = 0
    ocr_unread: int = 0


Record = Header | Page | Closing


@dataclass(frozen=True, slots=True)
class PageSpan:
    number: int
    char_start: int
    char_end: int
    signals: Signals
    warned: bool
    cause: str | None
    ocr: OCR | None = None


@dataclass(frozen=True, slots=True)
class Pages:
    text: str = field(repr=False)
    pages: tuple[PageSpan, ...]
    header: Header
    counts: Closing


def page_text(lines: Iterable[str]) -> str:
    """Apply PAGE_TEXT_RULE to line cells in parser order."""

    kept = []
    for line in lines:
        clean = "".join(
            " " if unicodedata.category(char) in {"Cc", "Zl", "Zp"} else char
            for char in line
        )
        if clean.strip():
            kept.append(unicodedata.normalize("NFC", clean))
    return "\n".join(kept)


def _natural(value: object) -> bool:
    return type(value) is int and value >= 0


def _thousandths(value: object) -> bool:
    return type(value) is int and 0 <= value <= 1000


def _validate_ocr(ocr: OCR, text: str) -> None:
    if (
        not isinstance(ocr, OCR) or ocr.state not in ("read", "no-text", "unread")
        or not _natural(ocr.omitted)
        or (ocr.confidence is not None and not _thousandths(ocr.confidence))
        or not isinstance(ocr.lines, tuple) or len(ocr.lines) != (text.count("\n") + 1 if text else 0)
    ):
        raise PageWireError
    if ocr.state == "unread":
        if not isinstance(ocr.cause, str) or ocr.cause not in _OCR_CAUSES:
            raise PageWireError
    elif ocr.cause is not None:
        raise PageWireError

    scored = False
    for line in ocr.lines:
        if (
            not isinstance(line, OCRLine) or not isinstance(line.box, tuple)
            or len(line.box) != 4 or not all(map(_thousandths, line.box))
        ):
            raise PageWireError
        left, top, right, bottom = line.box
        if left >= right or top >= bottom:
            raise PageWireError
        if line.score is not None:
            if not _thousandths(line.score):
                raise PageWireError
            scored = True
    if scored != (ocr.state == "read") or scored != (ocr.confidence is not None):
        raise PageWireError


def _validate_page(page: Page, version: int) -> None:
    signals = page.signals
    if (
        not _natural(page.number) or type(page.warned) is not bool
        or not isinstance(signals, Signals)
        or not all(_natural(getattr(signals, item.name)) for item in fields(Signals))
        or max(signals.text_share, signals.hidden_share, signals.image_share) > 1000
    ):
        raise PageWireError
    if page.text is None and page.cause is None:
        raise PageWireError
    if page.cause is not None and (not isinstance(page.cause, str) or page.cause not in _CAUSES):
        raise PageWireError
    if page.text is not None and (
        not isinstance(page.text, str)
        or page.text != page_text(page.text.split("\n"))
    ):
        raise PageWireError
    # Only an OCR result may give text to a page the file's own decode left unread.
    if page.ocr is None:
        if page.text is not None and page.cause is not None:
            raise PageWireError
    elif version == PAGE_WIRE_VERSION:
        raise PageWireError
    else:
        _validate_ocr(page.ocr, page.text or "")


@dataclass(slots=True)
class _Stream:
    """Both ends check the same sequence and charge UTF-8 before accepting a record."""

    ceiling_bytes: int
    wire_bytes: int = 0
    text_bytes: int = 0
    header: Header | None = None
    pages: int = 0
    unread: int = 0
    characters: int = 0
    ocr_read: int = 0
    ocr_no_text: int = 0
    ocr_unread: int = 0
    closed: bool = False

    def charge_wire(self, size: int) -> None:
        """Charge one JSON line against the wire bound."""
        self.wire_bytes += size
        if self.wire_bytes > self.ceiling_bytes:
            raise LimitExceeded("written")

    def accept(self, record: Record) -> None:
        """Check the next record and accumulate its contribution to the closing."""
        if self.closed:
            raise PageWireError
        if self.header is None:
            if (
                not isinstance(record, Header)
                or type(record.version) is not int
                or record.version not in (PAGE_WIRE_VERSION, OCR_WIRE_VERSION)
                or not _natural(record.pages) or not record.pages
                or type(record.encrypted) is not bool or type(record.repaired) is not bool
            ):
                raise PageWireError
            self.header = record
        elif isinstance(record, Page):
            _validate_page(record, self.header.version)
            if record.number != self.pages + 1 or record.number > self.header.pages:
                raise PageWireError
            text = record.text or ""
            self.text_bytes += len(text.encode("utf-8")) + 1
            if self.text_bytes > self.ceiling_bytes:
                raise LimitExceeded("written")
            self.characters += len(text) + 1
            self.pages += 1
            self.unread += int(record.cause is not None)
            if record.ocr is not None:
                self.ocr_read += int(record.ocr.state == "read")
                self.ocr_no_text += int(record.ocr.state == "no-text")
                self.ocr_unread += int(record.ocr.state == "unread")
        elif (
            isinstance(record, Closing) and self.pages == self.header.pages
            and all(_natural(getattr(record, item.name)) for item in fields(Closing))
            and record == Closing(
                self.pages, self.unread, self.characters, self.ocr_read, self.ocr_no_text, self.ocr_unread
            )
        ):
            self.closed = True
        else:
            raise PageWireError


class PageWriter:
    """Validate and bound each JSON line before writing it."""

    def __init__(self, output: BinaryIO, ceiling_bytes: int) -> None:
        self._output = output
        self._stream = _Stream(ceiling_bytes)

    def write(self, record: Record) -> None:
        """Write the fields belonging to the header's version."""
        try:
            self._stream.accept(record)
            data = asdict(record)
            if isinstance(record, Page):
                for key in ("text", "cause", "ocr"):
                    if data[key] is None:
                        del data[key]
                if record.ocr is not None and record.ocr.cause is None:
                    del data["ocr"]["cause"]
            elif (
                isinstance(record, Closing) and self._stream.header is not None
                and self._stream.header.version == PAGE_WIRE_VERSION
            ):
                for key in _OCR_COUNTS:
                    del data[key]
            line = json.dumps(
                {"kind": record.kind, **data}, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8") + b"\n"
        except UnicodeError:
            raise PageWireError from None
        self._stream.charge_wire(len(line))
        self._output.write(line)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise PageWireError
    return data


def _decode_ocr(data: dict[str, Any]) -> OCR:
    lines = data.pop("lines")
    if not isinstance(lines, list):
        raise PageWireError
    result = []
    for line in lines:
        if not isinstance(line, dict) or not isinstance(line["box"], list):
            raise PageWireError
        line["box"] = tuple(line["box"])
        result.append(OCRLine(**line))
    if "cause" in data and data["cause"] is None:
        raise PageWireError
    return OCR(lines=tuple(result), cause=data.pop("cause", None), **data)


def _decode(line: bytes, header: Header | None) -> Record:
    try:
        data = json.loads(line.decode("utf-8"), object_pairs_hook=_unique)
        kind = data.pop("kind")
        if kind == Header.kind and "version" in data:
            return Header(**data)
        if kind == Page.kind:
            if any(key in data and data[key] is None for key in ("text", "cause", "ocr")):
                raise PageWireError
            data["signals"] = Signals(**data["signals"])
            if "ocr" in data:
                data["ocr"] = _decode_ocr(data["ocr"])
            return Page(**data)
        if kind == Closing.kind and header is not None:
            if any((key in data) != (header.version == OCR_WIRE_VERSION) for key in _OCR_COUNTS):
                raise PageWireError
            return Closing(**data)
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise PageWireError from None
    raise PageWireError


def assemble(source: BinaryIO, ceiling_bytes: int) -> Pages:
    """Check a complete wire and tile the text in Unicode code points."""

    stream = _Stream(ceiling_bytes)
    parts: list[str] = []
    pages: list[PageSpan] = []
    while line := source.readline(ceiling_bytes - stream.wire_bytes + 1):
        stream.charge_wire(len(line))
        if not line.endswith(b"\n"):
            raise PageWireError
        record = _decode(line, stream.header)
        start = stream.characters
        try:
            stream.accept(record)
        except UnicodeError:
            raise PageWireError from None
        if isinstance(record, Page):
            parts.extend((record.text or "", "\n"))
            pages.append(PageSpan(
                record.number, start, stream.characters, record.signals, record.warned, record.cause,
                record.ocr,
            ))
        elif isinstance(record, Closing):
            if stream.header is None or source.read(1):
                raise PageWireError
            return Pages("".join(parts), tuple(pages), stream.header, record)
    raise PageWireError
