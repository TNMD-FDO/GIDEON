"""Read spreadsheet uploads into the table wire."""

import re
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final
from urllib.parse import unquote, urlsplit
from xml.parsers import expat

from . import delimited, sheet_formats, sheet_values, table, text
from .filetype import ZIP_SIGNATURES
from .limits import SHEET_OUTPUT_BYTES, Limits, ReaderRefusal

# exempt: a bounded read from a member into the parser; nothing is sized from it.
XML_BLOCK_BYTES: Final = 64 * 1024
_ASCII_CASE: Final = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_REL_NAMESPACES: Final = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "http://purl.oclc.org/ooxml/officeDocument/relationships",
)
_UNREAD_SHEETS: Final = frozenset({"chartsheet", "dialogsheet", "xlMacrosheet", "xlIntlMacrosheet"})
_ESCAPE: Final = re.compile(r"_x([0-9A-Fa-f]{4})_")
_SURROGATE: Final = re.compile(r"[\ud800-\udfff]")
_UINT: Final = re.compile(r"[0-9]+")
_CELL_REFERENCE: Final = re.compile(r"([A-Z]+)([1-9][0-9]*)")
_ROW: Final = ("worksheet", "sheetData", "row")
_CELL: Final = (*_ROW, "c")
_INLINE_TEXT: Final = ((*_CELL, "is", "t"), (*_CELL, "is", "r", "t"))
_SHARED_TEXT: Final = (("sst", "si", "t"), ("sst", "si", "r", "t"))


type _ElementPath = tuple[str, ...]


class WorkbookError(ValueError):
    """A workbook's package or part has an invalid structure or value."""


def _doctype(*_args: object) -> None:
    raise WorkbookError("workbook XML contains a document type declaration")


def _target(source: str, target: str) -> str:
    """Resolve an internal part reference, refusing a traversal above the package root."""
    if "\\" in target or any(ord(character) < 32 for character in target):
        raise WorkbookError("invalid workbook relationship target")
    reference = urlsplit(target)
    if reference.scheme or reference.netloc or reference.query or reference.fragment or not reference.path:
        raise WorkbookError("invalid workbook relationship target")
    parts = [] if reference.path.startswith("/") else source.split("/")[:-1]
    for segment in reference.path.removeprefix("/").split("/"):
        decoded = unquote(segment, errors="strict")
        if "/" in decoded or "\\" in decoded or any(ord(character) < 32 for character in decoded):
            raise WorkbookError("invalid workbook relationship target")
        if decoded == "..":
            if not parts:
                raise WorkbookError("workbook relationship leaves the package")
            parts.pop()
        elif decoded == ".":
            continue
        elif not segment:
            raise WorkbookError("invalid workbook relationship target")
        else:
            parts.append(segment)
    if not parts:
        raise WorkbookError("invalid workbook relationship target")
    return "/".join(parts)


@dataclass(frozen=True, slots=True)
class _Relationship:
    kind: str
    target: str | None


class _Package:
    def __init__(self, archive: zipfile.ZipFile) -> None:
        self.archive = archive
        self.members: dict[str, zipfile.ZipInfo] = {}
        for member in archive.infolist():
            name = member.filename.translate(_ASCII_CASE)
            if name in self.members:
                raise WorkbookError("duplicate workbook member name")
            self.members[name] = member

    def xml(
        self, part: str, root: str,
        *, start: Callable[[_ElementPath, dict[str, str]], None] | None = None,
        end: Callable[[_ElementPath], None] | None = None,
        characters: Callable[[_ElementPath, str], None] | None = None,
    ) -> None:
        member = self.members.get(part.translate(_ASCII_CASE))
        if member is None or member.is_dir():
            raise WorkbookError("workbook part missing")
        parser = expat.ParserCreate(namespace_separator="}")
        path: list[str] = []

        def begin(name: str, attrs: dict[str, str]) -> None:
            local = name.rsplit("}", 1)[-1]
            if not path and local != root:
                raise WorkbookError("unexpected workbook part root")
            path.append(local)
            if start is not None:
                start(tuple(path), attrs)

        def finish(_name: str) -> None:
            if end is not None:
                end(tuple(path))
            path.pop()

        parser.StartElementHandler = begin
        parser.EndElementHandler = finish
        parser.StartDoctypeDeclHandler = _doctype
        if characters is not None:
            parser.CharacterDataHandler = lambda value: characters(tuple(path), value)
        with self.archive.open(member) as source:
            while block := source.read(XML_BLOCK_BYTES):
                parser.Parse(block, False)
            parser.Parse(b"", True)

    def relationships(self, source: str) -> dict[str, _Relationship]:
        parent, _, name = source.rpartition("/")
        prefix = parent + "/" if parent else ""
        rels = f"{prefix}_rels/{name}.rels"
        relationships: dict[str, _Relationship] = {}

        def start(path: _ElementPath, attrs: dict[str, str]) -> None:
            if path != ("Relationships", "Relationship"):
                return
            identifier = attrs["Id"]
            if identifier in relationships:
                raise WorkbookError("duplicate workbook relationship id")
            mode = attrs.get("TargetMode", "Internal")
            if mode not in ("Internal", "External"):
                raise WorkbookError("invalid workbook relationship mode")
            target = _target(source, attrs["Target"]) if mode == "Internal" else None
            relationships[identifier] = _Relationship(attrs["Type"].rsplit("/", 1)[-1], target)

        self.xml(rels, "Relationships", start=start)
        return relationships


def _related(relationships: dict[str, _Relationship], kind: str) -> str | None:
    matches = [rel.target for rel in relationships.values() if rel.kind == kind]
    if len(matches) > 1 or matches == [None]:
        raise WorkbookError("invalid workbook part relationship")
    return matches[0] if matches else None


def _unescape(value: str) -> str:
    decoded = _ESCAPE.sub(lambda match: chr(int(match[1], 16)), value)
    if _SURROGATE.search(decoded):
        # A pair of escapes joins into one character; a lone half is unreadable.
        decoded = decoded.encode("utf-16-le", errors="surrogatepass").decode("utf-16-le", errors="replace")
    return decoded


def _string(value: str) -> str:
    return table.cell_text(_unescape(value))


def _workbook_metadata(package: _Package, part: str) -> tuple[list[tuple[str, str, str]], sheet_values.DateSystem]:
    sheets: list[tuple[str, str, str]] = []
    strict = date1904 = False

    def start(path: _ElementPath, attrs: dict[str, str]) -> None:
        nonlocal strict, date1904
        if path == ("workbook",):
            strict = attrs.get("conformance") == "strict"
        elif path == ("workbook", "workbookPr"):
            date1904 = _boolean(attrs.get("date1904", "0"))
        if path != ("workbook", "sheets", "sheet"):
            return
        name = _string(attrs["name"])
        state = attrs.get("state", "visible")
        identifiers = [attrs[f"{namespace}}}id"] for namespace in _REL_NAMESPACES if f"{namespace}}}id" in attrs]
        if not name or state not in ("visible", "hidden", "veryHidden") or len(identifiers) != 1:
            raise WorkbookError("invalid workbook sheet")
        sheets.append((name, "very_hidden" if state == "veryHidden" else state, identifiers[0]))

    package.xml(part, "workbook", start=start)
    if date1904:
        return sheets, sheet_values.DateSystem.MAC_1904
    return sheets, sheet_values.DateSystem.STRICT if strict else sheet_values.DateSystem.COMPATIBILITY


def _shared_strings(package: _Package, part: str) -> list[str]:
    strings: list[str] = []
    pieces: list[str] = []
    chunks: list[str] = []

    def characters(path: _ElementPath, value: str) -> None:
        if path in _SHARED_TEXT:
            chunks.append(value)

    def end(path: _ElementPath) -> None:
        if path in _SHARED_TEXT:
            pieces.append(_unescape("".join(chunks)))
            chunks.clear()
        elif path == ("sst", "si"):
            strings.append(table.cell_text("".join(pieces)))
            pieces.clear()

    package.xml(part, "sst", end=end, characters=characters)
    return strings


def _unsigned(value: str) -> int:
    if not _UINT.fullmatch(value):
        raise WorkbookError("invalid workbook integer")
    return int(value)


@dataclass(frozen=True, slots=True)
class _Style:
    date: bool = False
    compiled: sheet_formats.CompiledFormat = sheet_formats.FormatKind.GENERAL


_DEFAULT_STYLE: Final = _Style()


def _styles(package: _Package, part: str) -> tuple[_Style, ...]:
    cell_xfs: list[int] = []
    formats: dict[int, str] = {}

    def start(path: _ElementPath, attrs: dict[str, str]) -> None:
        if path == ("styleSheet", "cellXfs", "xf"):
            cell_xfs.append(_unsigned(attrs.get("numFmtId", "0")))
        elif path == ("styleSheet", "numFmts", "numFmt"):
            formats[_unsigned(attrs["numFmtId"])] = _unescape(attrs["formatCode"])

    package.xml(part, "styleSheet", start=start)
    styles: dict[int, _Style] = {}
    for identifier in cell_xfs:
        if identifier not in styles:
            code = formats.get(identifier)
            date = sheet_values.is_date_format(identifier, code)
            compiled = sheet_formats.FormatKind.GENERAL if date else sheet_formats.compile_format(identifier, code)
            styles[identifier] = _Style(date, compiled)
    return tuple(styles[identifier] for identifier in cell_xfs)


def _boolean(value: str) -> bool:
    if value in ("1", "true"):
        return True
    if value in ("0", "false"):
        return False
    raise WorkbookError("invalid workbook boolean")


def _value(
    kind: str, raw: str, inline: str, shared: list[str], system: sheet_values.DateSystem, style: _Style,
) -> sheet_values.CellValue:
    if kind == "inlineStr":
        return sheet_values.CellValue(table.cell_text(inline), "text")
    if not raw:
        return sheet_values.CellValue("", "text")
    if kind == "n":
        try:
            return sheet_values.number_text(raw, system if style.date else None, style.compiled)
        except ValueError:
            raise WorkbookError("invalid workbook number") from None
    if kind == "d":
        value = _string(raw)
        return sheet_values.CellValue(value, sheet_values.iso_type(value))
    if kind == "s":
        index = _unsigned(raw)
        if index >= len(shared):
            raise WorkbookError("invalid shared string index")
        return sheet_values.CellValue(shared[index], "text")
    if kind == "b":
        return sheet_values.CellValue("TRUE" if _boolean(raw) else "FALSE", "boolean")
    if kind == "e":
        return sheet_values.CellValue(_string(raw), "error")
    if kind == "str":
        return sheet_values.CellValue(_string(raw), "text")
    raise WorkbookError("unsupported workbook cell type")


class _Worksheet:
    """Stream valued rows; retain the layout that applies after the rows."""

    def __init__(
        self, writer: table.TableWriter, shared: list[str],
        styles: tuple[_Style, ...], system: sheet_values.DateSystem,
    ) -> None:
        self.writer = writer
        self.shared = shared
        self.styles, self.system = styles, system
        self.formats_not_rendered = 0
        self.rows = self.cells = self.drawings = self.formulas_without_cache = 0
        self.formula_ranges: list[tuple[tuple[int, int], tuple[int, int]]] = []
        self.merged: list[str] = []
        self.hidden_ranges: list[tuple[int, int]] = []
        self.last_column = 0
        self.number = self.column = 0
        self.hidden = False
        self.positions: set[int] = set()
        self.valued: list[table.Cell] = []
        self.kind = "n"
        self.formula = False
        self.style = _DEFAULT_STYLE
        self.value: list[str] = []
        self.inline: list[str] = []
        self.chunks: list[str] = []

    def start(self, path: _ElementPath, attrs: dict[str, str]) -> None:
        if path == _ROW:
            number = _unsigned(attrs["r"]) if "r" in attrs else self.number + 1
            if number <= self.number:
                raise WorkbookError("workbook rows are out of order")
            self.number, self.column = number, 0
            self.hidden = _boolean(attrs.get("hidden", "0"))
            self.positions.clear()
            self.valued.clear()
            self.formula_ranges = [bounds for bounds in self.formula_ranges if bounds[1][0] >= number]
        elif path == _CELL:
            if "r" in attrs:
                match = _CELL_REFERENCE.fullmatch(attrs["r"])
                if match is None or int(match[2]) != self.number:
                    raise WorkbookError("invalid workbook cell reference")
                self.column = table.column_number(match[1])
            else:
                self.column += 1
            if self.column in self.positions:
                raise WorkbookError("duplicate workbook cell position")
            self.positions.add(self.column)
            self.kind = attrs.get("t", "n")
            style = _unsigned(attrs.get("s", "0"))
            self.style = self.styles[style] if style < len(self.styles) else _DEFAULT_STYLE
            self.formula = False
            self.value.clear()
            self.inline.clear()
        elif path == (*_CELL, "f"):
            self.formula = True
            if attrs.get("t") in ("array", "dataTable") and "ref" in attrs:
                bounds = table.cell_range(attrs["ref"])
                if bounds[0] != (self.number, self.column):
                    raise WorkbookError("formula range does not start at its cell")
                self.formula_ranges.append(bounds)
        elif path == ("worksheet", "cols", "col") and _boolean(attrs.get("hidden", "0")):
            first, last = _unsigned(attrs["min"]), _unsigned(attrs["max"])
            if first < 1 or last < first:
                raise WorkbookError("invalid workbook column range")
            self.hidden_ranges.append((first, last))
        elif path == ("worksheet", "mergeCells", "mergeCell"):
            self.merged.append(attrs["ref"])
        elif path == ("worksheet", "drawing"):
            self.drawings += 1

    def hidden_columns(self) -> tuple[int, ...]:
        """The hidden columns up to the last valued one, a range past it costing nothing."""

        hidden: list[int] = []
        reached = 0
        for first, last in sorted(self.hidden_ranges):
            last = min(last, self.last_column)
            first = max(first, reached + 1)
            if first <= last:
                hidden.extend(range(first, last + 1))
                reached = last
        return tuple(hidden)

    def characters(self, path: _ElementPath, value: str) -> None:
        if path == (*_CELL, "v"):
            self.value.append(value)
        elif path in _INLINE_TEXT:
            self.chunks.append(value)

    def end(self, path: _ElementPath) -> None:
        if path in _INLINE_TEXT:
            self.inline.append(_unescape("".join(self.chunks)))
            self.chunks.clear()
        elif path == _CELL:
            raw, inline = "".join(self.value), "".join(self.inline)
            if self.formula and not (inline if self.kind == "inlineStr" else raw):
                self.formulas_without_cache += 1
                return
            value = _value(self.kind, raw, inline, self.shared, self.system, self.style)
            text, stored = value.text, value.stored
            if stored is not None:
                text = table.cell_text(text)
                if not text:
                    # A shown text the cell text rule empties keeps the stored value.
                    text, stored = stored, None
            if value.format_not_rendered or (value.stored is not None and stored is None):
                self.formats_not_rendered += 1
            if text:
                self.valued.append(table.Cell(self.column, text, value.type, self.formula, stored))
        elif path == _ROW and self.valued:
            cells = tuple(
                replace(cell, formula=True) if not cell.formula and any(
                    first[0] <= self.number <= last[0] and first[1] <= cell.column <= last[1]
                    for first, last in self.formula_ranges
                ) else cell for cell in sorted(self.valued, key=lambda cell: cell.column)
            )
            self.writer.write(table.Row(self.number, self.hidden, cells))
            self.last_column = max(self.last_column, cells[-1].column)
            self.rows += 1
            self.cells += len(cells)


def _write_workbook(writer: table.TableWriter, archive: zipfile.ZipFile) -> table.Closing:
    package = _Package(archive)
    workbook = _related(package.relationships(""), "officeDocument")
    if workbook is None:
        raise WorkbookError("workbook relationship missing")
    sheets, system = _workbook_metadata(package, workbook)
    relationships = package.relationships(workbook)
    shared_part = _related(relationships, "sharedStrings")
    shared = _shared_strings(package, shared_part) if shared_part is not None else []
    styles_part = _related(relationships, "styles")
    styles = _styles(package, styles_part) if styles_part is not None else ()
    formats_not_rendered = 0
    rows = cells = formulas_without_cache = sheets_not_read = drawings = 0
    for position, (name, state, identifier) in enumerate(sheets, 1):
        relationship = relationships.get(identifier)
        if relationship is None or relationship.target is None:
            raise WorkbookError("sheet relationship missing")
        kind = relationship.kind
        if kind != "worksheet" and kind not in _UNREAD_SHEETS:
            raise WorkbookError("unknown workbook sheet kind")
        writer.write(table.Sheet(position, name, state, kind == "worksheet"))
        if kind == "worksheet":
            sheet = _Worksheet(writer, shared, styles, system)
            package.xml(relationship.target, "worksheet", start=sheet.start, end=sheet.end, characters=sheet.characters)
            merges = tuple(sheet.merged)
            table.merge_openings(merges)
            writer.write(table.SheetEnd(merges, sheet.hidden_columns(), sheet.formulas_without_cache,
                                        drawings_not_read=sheet.drawings, formats_not_rendered=sheet.formats_not_rendered))
            rows += sheet.rows
            cells += sheet.cells
            formulas_without_cache += sheet.formulas_without_cache
            drawings += sheet.drawings
            formats_not_rendered += sheet.formats_not_rendered
        else:
            writer.write(table.SheetEnd())
            sheets_not_read += 1
    return table.Closing(len(sheets), rows, cells, formulas_without_cache, sheets_not_read, drawings, formats_not_rendered)


def _write_rows(writer: table.TableWriter, rows: Iterable[table.Row]) -> table.Closing:
    writer.write(table.Sheet(1, None, "visible", True))
    row_count = cell_count = 0
    for row in rows:
        if row.cells:
            writer.write(row)
            row_count += 1
            cell_count += len(row.cells)
    writer.write(table.SheetEnd())
    return table.Closing(1, row_count, cell_count, 0, 0, 0, 0)


def read_path(input_path: Path, output_path: Path, limits: Limits) -> None:
    """Read a spreadsheet in the parse reader's callable shape."""

    # The process bounds the parse; the table writer bounds its own output.
    del limits
    with input_path.open("rb") as source:
        signature = source.read(max(map(len, ZIP_SIGNATURES)))
        source.seek(0)
        workbook = signature.startswith(ZIP_SIGNATURES)
        rows = None if workbook else delimited.records(text.decode(source.read()))
        if not workbook and rows is None:
            raise ValueError("text is not delimited")
        try:
            with output_path.open("wb") as output:
                writer = table.TableWriter(output, SHEET_OUTPUT_BYTES)
                writer.write(table.Header())
                if rows is None:
                    with zipfile.ZipFile(source) as archive:
                        counts = _write_workbook(writer, archive)
                else:
                    counts = _write_rows(writer, rows)
                if not counts.cells:
                    raise ReaderRefusal("empty")
                writer.write(counts)
        except BaseException:
            output_path.unlink(missing_ok=True)
            raise
