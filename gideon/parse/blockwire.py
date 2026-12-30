"""Versioned web page blocks, their text rule and checked assembly."""

import json
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field, fields
from typing import BinaryIO, ClassVar, Final

from .limits import LimitExceeded
from .textwire import EncodingFacts, facts_object, read_facts

# exempt: identity of the block wire and the web page reading rule.
BLOCK_WIRE_VERSION: Final = 1
WEB_PAGE_RULE: Final = 1
_ASCII_SPACE: Final = re.compile(r"[ \t\n\f\r]+")


class BlockWireError(ValueError):
    """The block wire could not be assembled."""


@dataclass(frozen=True, slots=True)
class Header:
    kind: ClassVar[str] = "header"
    facts: EncodingFacts
    version: int = BLOCK_WIRE_VERSION
    rule: int = WEB_PAGE_RULE


@dataclass(frozen=True, slots=True)
class Heading:
    kind: ClassVar[str] = "heading"
    text: str = field(repr=False)
    level: int


@dataclass(frozen=True, slots=True)
class Paragraph:
    kind: ClassVar[str] = "paragraph"
    text: str = field(repr=False)
    preformatted: bool = False


@dataclass(frozen=True, slots=True)
class Row:
    kind: ClassVar[str] = "row"
    cells: tuple[str, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class Closing:
    kind: ClassVar[str] = "closing"
    headings: int = 0
    paragraphs: int = 0
    rows: int = 0
    scripts: int = 0
    styles: int = 0
    images: int = 0
    frames: int = 0
    links: int = 0
    addresses_written: int = 0
    layout_tables: int = 0


type Block = Heading | Paragraph | Row
type Record = Header | Block | Closing


@dataclass(frozen=True, slots=True)
class Page:
    facts: EncodingFacts
    blocks: tuple[Block, ...]
    counts: Closing


def _controls_as_spaces(run: str) -> str:
    return "".join(
        " " if char not in "\n\r" and unicodedata.category(char) == "Cc" else char for char in run
    )


def block_text(source: str | Iterable[str], *, preformatted: bool = False, cell: bool = False) -> str:
    """Separate runs at break elements. A source newline ends a line only inside pre.

    White space is HTML's, ASCII alone, so a no-break space stays a character of the text.
    """

    runs = (source,) if isinstance(source, str) else source
    lines: list[str] = []
    for run in runs:
        if preformatted:
            run = _controls_as_spaces(run.replace("\r\n", "\n").replace("\r", "\n"))
            lines.extend(line.rstrip(" ") for line in run.split("\n"))
        else:
            lines.append(_ASCII_SPACE.sub(" ", _controls_as_spaces(run)).strip(" "))
    separator = " " if cell else "\n"
    return unicodedata.normalize("NFC", separator.join(filter(None, lines)))


@dataclass(slots=True)
class _Budget:
    ceiling_bytes: int
    wire_bytes: int = 0
    text_bytes: int = 0

    def charge_wire(self, size: int) -> None:
        self.wire_bytes += size
        if self.wire_bytes > self.ceiling_bytes:
            raise LimitExceeded("written")

    def charge_text(self, record: Record) -> None:
        if isinstance(record, Heading | Paragraph):
            self.text_bytes += len(record.text.encode("utf-8"))
        elif isinstance(record, Row):
            self.text_bytes += sum(len(cell.encode("utf-8")) for cell in record.cells)
        if self.text_bytes > self.ceiling_bytes:
            raise LimitExceeded("written")


class BlockWriter:
    """Count emitted blocks and charge both byte totals before writing each line."""

    def __init__(self, output: BinaryIO, ceiling_bytes: int) -> None:
        self._output = output
        self._budget = _Budget(ceiling_bytes)
        self._counts: Counter[str] = Counter()

    def closing(self, **reported: int) -> Closing:
        return Closing(
            headings=self._counts[Heading.kind], paragraphs=self._counts[Paragraph.kind],
            rows=self._counts[Row.kind], **reported,
        )

    def write(self, record: Record) -> None:
        if isinstance(record, Heading | Paragraph) and (not record.text or _ASCII_SPACE.fullmatch(record.text)):
            return
        if isinstance(record, Row) and not any(cell and not _ASCII_SPACE.fullmatch(cell) for cell in record.cells):
            return
        if isinstance(record, Header):
            data = {"version": record.version, "rule": record.rule, "facts": facts_object(record.facts)}
        else:
            data = asdict(record)
        try:
            self._budget.charge_text(record)
            line = (json.dumps(
                {"kind": record.kind, **data}, ensure_ascii=False, separators=(",", ":"),
            ) + "\n").encode("utf-8")
        except UnicodeError:
            raise BlockWireError from None
        self._budget.charge_wire(len(line))
        if isinstance(record, Heading | Paragraph | Row):
            self._counts[record.kind] += 1
        self._output.write(line)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise BlockWireError
    return data


def _canonical(text: object, *, preformatted: bool = False) -> bool:
    return isinstance(text, str) and bool(text) and text == block_text(text.split("\n"), preformatted=preformatted)


def _decode(line: bytes) -> Record:
    data = json.loads(line.decode("utf-8"), object_pairs_hook=_unique)
    kind = data.pop("kind")
    if kind == Header.kind:
        if (
            type(data["version"]) is int and data["version"] == BLOCK_WIRE_VERSION
            and type(data["rule"]) is int and data["rule"] == WEB_PAGE_RULE
        ):
            data["facts"] = read_facts(data["facts"])
            return Header(**data)
    elif kind == Heading.kind:
        heading = Heading(**data)
        if type(heading.level) is int and 0 <= heading.level <= 6 and _canonical(heading.text):
            return heading
    elif kind == Paragraph.kind:
        if type(data["preformatted"]) is bool and _canonical(data["text"], preformatted=data["preformatted"]):
            return Paragraph(**data)
    elif kind == Row.kind:
        cells = data["cells"]
        if isinstance(cells, list) and any(cells) and all(
            isinstance(cell, str) and cell == block_text(cell, cell=True) for cell in cells
        ):
            data["cells"] = tuple(cells)
            return Row(**data)
    elif (
        kind == Closing.kind and data.keys() == {item.name for item in fields(Closing)}
        and all(type(value) is int and value >= 0 for value in data.values())
    ):
        return Closing(**data)
    raise BlockWireError


def _records(source: BinaryIO, ceiling_bytes: int) -> Iterator[Record]:
    budget = _Budget(ceiling_bytes)
    while line := source.readline(ceiling_bytes - budget.wire_bytes + 1):
        budget.charge_wire(len(line))
        if not line.endswith(b"\n"):
            raise BlockWireError
        try:
            record = _decode(line)
            budget.charge_text(record)
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
            raise BlockWireError from None
        yield record


def assemble(source: BinaryIO, ceiling_bytes: int) -> Page:
    """Validate the page in order, recounting only what the blocks can establish."""

    records = _records(source, ceiling_bytes)
    header = next(records, None)
    if not isinstance(header, Header):
        raise BlockWireError
    blocks: list[Block] = []
    counts: Counter[str] = Counter()
    for record in records:
        if isinstance(record, Closing):
            if (
                record.headings != counts[Heading.kind] or record.paragraphs != counts[Paragraph.kind]
                or record.rows != counts[Row.kind] or next(records, None) is not None
            ):
                raise BlockWireError
            return Page(header.facts, tuple(blocks), record)
        if isinstance(record, Header) or (isinstance(record, Heading) and record.level == 0 and blocks):
            raise BlockWireError
        blocks.append(record)
        counts[record.kind] += 1
    raise BlockWireError
