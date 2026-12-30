"""Read a saved web page into ordered text blocks without resolving any resource."""

import re
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from typing import Final

from . import blockwire, encoding
from .limits import HTML_OUTPUT_BYTES, LimitExceeded, Limits, ReaderRefusal

# exempt: HTML element names, space characters and the address schemes kept in text.
_SPACE: Final = " \t\n\f\r"
_BLOCKS: Final = frozenset({
    "address", "article", "aside", "blockquote", "body", "caption", "center", "dd", "details",
    "dialog", "dir", "div", "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form",
    "header", "hgroup", "hr", "legend", "li", "main", "menu", "nav", "ol", "p", "section",
    "search", "summary", "ul",
})
_LEVELS: Final = {f"h{level}": level for level in range(1, 7)}
_RAW: Final = frozenset({"script", "style", "iframe", "noembed", "noframes", "xmp"})
_CELLS: Final = frozenset({"th", "td"})
# A head holds only these; any other element, or text outside the title, ends it as a browser's parser does.
_IN_HEAD: Final = frozenset({
    "base", "basefont", "bgsound", "head", "link", "meta", "noscript", "script", "style", "template", "title",
})
_ADDRESS: Final = re.compile(r"(?:https?://|mailto:)[^ \t\n\f\r]+", re.ASCII | re.IGNORECASE)

type _Attributes = list[tuple[str, str | None]]
type _Prose = blockwire.Heading | blockwire.Paragraph


def _attribute(attrs: _Attributes, key: str) -> str:
    return next((value or "" for name, value in attrs if name == key), "")


class _Table:
    """Keep only the innermost candidate until a nested table reveals its layout role."""

    def __init__(self, ceiling_bytes: int) -> None:
        self.rows: list[list[list[_Prose]]] = []
        self.cell: list[_Prose] | None = None
        self._size = 0
        self._ceiling = ceiling_bytes

    def begin_cell(self) -> None:
        if not self.rows:
            self.rows.append([])
        self.cell = []
        self.rows[-1].append(self.cell)

    def add(self, block: _Prose) -> None:
        assert self.cell is not None
        self._size += len(block.text.encode("utf-8"))
        if self._size > self._ceiling:
            raise LimitExceeded("written")
        self.cell.append(block)

    def emit(self, writer: blockwire.BlockWriter, *, layout: bool) -> None:
        for row in self.rows:
            if layout:
                for cell in row:
                    for block in cell:
                        writer.write(block)
            else:
                writer.write(blockwire.Row(tuple(
                    blockwire.block_text((block.text for block in cell), cell=True) for cell in row
                )))


class _Page(HTMLParser):
    """Stream the body, retaining inline runs only as far as the next block boundary."""

    def __init__(self, writer: blockwire.BlockWriter, ceiling_bytes: int) -> None:
        super().__init__(convert_charrefs=True)
        self.writer = writer
        self.ceiling_bytes = ceiling_bytes
        self.counts: Counter[str] = Counter()
        self._head = False
        self._head_noscript = 0
        self._templates = 0
        self._raw = ""
        self._level: int | None = None
        self._pre = False
        self._parts: list[str] = []
        self._runs: list[str] = []
        self._address = ""
        self._words: list[str] = []
        self._table: _Table | None = None
        self._started = False

    def handle_data(self, data: str) -> None:
        if self._raw or self._templates:
            return
        if self._head and self._level != 0:
            if not data.strip(_SPACE) or self._head_noscript:
                return
            self._head = False
        self._parts.append(data)
        if self._address:
            self._words.append(data)

    def _end_link(self) -> None:
        if self._address:
            words = blockwire.block_text("".join(self._words))
            if words != self._address:
                self._parts.append(f" <{self._address}>")
                self.counts["addresses_written"] += 1
            self._words.clear()
            self._address = ""

    def _flush(self) -> None:
        # An anchor can wrap a block. Wait for its words before appending the address.
        if self._address and any(part.strip(_SPACE) for part in self._words):
            self._end_link()
        self._runs.append("".join(self._parts))
        text = blockwire.block_text(self._runs, preformatted=self._pre)
        self._runs.clear()
        self._parts.clear()
        if text:
            if self._level is None:
                block: _Prose = blockwire.Paragraph(text, self._pre)
            else:
                block = blockwire.Heading(text, self._level)
            if self._table is not None and self._table.cell is not None:
                self._table.add(block)
            else:
                self.writer.write(block)
            self._started = True
        self._pre = False
        self._level = None

    def _end_table(self, *, layout: bool = False) -> None:
        if self._table is not None:
            self._table.emit(self.writer, layout=layout)
            self.counts["layout_tables"] += int(layout)
            self._table = None

    def handle_starttag(self, tag: str, attrs: _Attributes) -> None:
        if self._raw:
            return
        if tag == "script":
            self.counts["scripts"] += 1
        elif tag == "style" or (
            tag == "link" and "stylesheet" in re.split(r"[ \t\n\f\r]+", _attribute(attrs, "rel").lower())
        ):
            self.counts["styles"] += 1
        elif tag in {"iframe", "frame"}:
            self.counts["frames"] += 1
        elif tag == "img":
            self.counts["images"] += 1

        if tag in _RAW:
            self._raw = tag
            return
        if tag == "template":
            self._templates += 1
        if self._templates:
            return
        if tag in {"head", "body"}:
            self._head = tag == "head"
        elif self._head and tag not in _IN_HEAD:
            self._head = False
        if self._head and tag != "title":
            if tag == "noscript":
                self._head_noscript += 1
            return
        if tag == "br":
            self._runs.append("".join(self._parts))
            self._parts.clear()
            if self._address:
                self._words.append(" ")
        elif tag == "img":
            self.handle_data(_attribute(attrs, "alt"))
        elif tag == "a":
            self._end_link()
            address = _attribute(attrs, "href").strip(_SPACE)
            if address:
                self.counts["links"] += 1
                if _ADDRESS.fullmatch(address):
                    self._address = address
        elif tag == "title" or tag in _LEVELS:
            self._flush()
            self._level = _LEVELS.get(tag)
            if tag == "title" and not self._started:
                self._level = 0
        elif tag == "pre":
            self._flush()
            self._pre = True
        elif tag == "table":
            self._flush()
            self._end_table(layout=True)
            self._table = _Table(self.ceiling_bytes)
        elif tag == "tr" or tag in _CELLS:
            self._flush()
            if self._table is not None:
                if tag == "tr":
                    self._table.cell = None
                    self._table.rows.append([])
                else:
                    self._table.begin_cell()
        elif tag in _BLOCKS:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        if self._raw:
            if self._raw == tag:
                self._raw = ""
            return
        if self._templates:
            if tag == "template":
                self._templates -= 1
            return
        if tag == "head":
            self._head = False
        if self._head and tag != "title":
            if tag == "noscript" and self._head_noscript:
                self._head_noscript -= 1
            return
        if tag == "a":
            self._end_link()
        elif tag == "table":
            self._flush()
            self._end_table()
        elif tag == "tr" or tag in _CELLS:
            self._flush()
            if self._table is not None:
                self._table.cell = None
        elif tag in _BLOCKS or tag in _LEVELS or tag in {"title", "pre"}:
            self._flush()

    def finish(self) -> None:
        self.close()
        self._end_link()
        self._flush()
        self._end_table()
        if not self._started:
            raise ReaderRefusal("empty")
        self.writer.write(self.writer.closing(**self.counts))


def read_path(
    input_path: Path, output_path: Path, limits: Limits, *, ceiling_bytes: int = HTML_OUTPUT_BYTES,
) -> None:
    """Write the page wire, removing partial output on any refusal."""
    del limits
    try:
        data = input_path.read_bytes()
        reading = encoding.settle(data, encoding.declared_label(data))
        with output_path.open("wb") as output:
            writer = blockwire.BlockWriter(output, ceiling_bytes)
            writer.write(blockwire.Header(reading.facts))
            page = _Page(writer, ceiling_bytes)
            page.feed(reading.text)
            page.finish()
    except BaseException:
        output_path.unlink(missing_ok=True)
        raise
