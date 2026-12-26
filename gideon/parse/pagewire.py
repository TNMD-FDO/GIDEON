"""The PDF page wire, its text rule and its assembly into page ranges."""

import json
import unicodedata
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, fields
from typing import BinaryIO, ClassVar, Final

from .limits import LimitExceeded

# exempt: identifies the normalization rule that determines page offsets.
PAGE_TEXT_RULE: Final = 1
# exempt: identifies the record format shared by the reader and worker.
PAGE_WIRE_VERSION: Final = 1
_CAUSES: Final = frozenset({"decode", "load", "doubt"})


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
class Page:
    kind: ClassVar[str] = "page"
    number: int
    signals: Signals
    warned: bool
    text: str | None = field(default=None, repr=False)
    cause: str | None = None


@dataclass(frozen=True, slots=True)
class Closing:
    kind: ClassVar[str] = "closing"
    pages: int
    unread: int
    characters: int


Record = Header | Page | Closing


@dataclass(frozen=True, slots=True)
class PageSpan:
    number: int
    char_start: int
    char_end: int
    signals: Signals
    warned: bool
    cause: str | None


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


def _validate_page(page: Page) -> None:
    signals = page.signals
    if (
        not _natural(page.number) or type(page.warned) is not bool
        or not isinstance(signals, Signals)
        or not all(_natural(getattr(signals, item.name)) for item in fields(Signals))
        or max(signals.text_share, signals.hidden_share, signals.image_share) > 1000
    ):
        raise PageWireError
    if page.text is None:
        if not isinstance(page.cause, str) or page.cause not in _CAUSES:
            raise PageWireError
    elif (
        page.cause is not None or not isinstance(page.text, str)
        or page.text != page_text(page.text.split("\n"))
    ):
        raise PageWireError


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
    closed: bool = False

    def charge_wire(self, size: int) -> None:
        self.wire_bytes += size
        if self.wire_bytes > self.ceiling_bytes:
            raise LimitExceeded("written")

    def accept(self, record: Record) -> None:
        if self.closed:
            raise PageWireError
        if self.header is None:
            if (
                not isinstance(record, Header)
                or type(record.version) is not int or record.version != PAGE_WIRE_VERSION
                or not _natural(record.pages) or not record.pages
                or type(record.encrypted) is not bool or type(record.repaired) is not bool
            ):
                raise PageWireError
            self.header = record
        elif isinstance(record, Page):
            _validate_page(record)
            if record.number != self.pages + 1 or record.number > self.header.pages:
                raise PageWireError
            text = record.text or ""
            self.text_bytes += len(text.encode("utf-8")) + 1
            if self.text_bytes > self.ceiling_bytes:
                raise LimitExceeded("written")
            self.characters += len(text) + 1
            self.pages += 1
            self.unread += int(record.cause is not None)
        elif (
            isinstance(record, Closing) and self.pages == self.header.pages
            and all(_natural(value) for value in (record.pages, record.unread, record.characters))
            and record == Closing(self.pages, self.unread, self.characters)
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
        try:
            self._stream.accept(record)
            data = asdict(record)
            if isinstance(record, Page):
                del data["text" if record.cause is not None else "cause"]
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


def _decode(line: bytes) -> Record:
    try:
        data = json.loads(line.decode("utf-8"), object_pairs_hook=_unique)
        kind = data.pop("kind")
        if kind == Header.kind and "version" in data:
            return Header(**data)
        if kind == Page.kind and ("text" in data) != ("cause" in data):
            data["signals"] = Signals(**data["signals"])
            return Page(**data)
        if kind == Closing.kind:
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
        record = _decode(line)
        start = stream.characters
        try:
            stream.accept(record)
        except UnicodeError:
            raise PageWireError from None
        if isinstance(record, Page):
            parts.extend((record.text or "", "\n"))
            pages.append(PageSpan(
                record.number, start, stream.characters, record.signals, record.warned, record.cause
            ))
        elif isinstance(record, Closing):
            if stream.header is None or source.read(1):
                raise PageWireError
            return Pages("".join(parts), tuple(pages), stream.header, record)
    raise PageWireError
