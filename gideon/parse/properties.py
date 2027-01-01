"""Read creation dates and authors from Office core properties and PDF information keys."""

from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Final
from zipfile import BadZipFile, ZipFile

from .limits import Limits, ReaderRefusal
from .package import ElementPath, Package, PackageError, related
from .propertywire import (
    PACKAGE_KIND,
    PDF_KIND,
    Properties,
    clean_author,
    package_day,
    pdf_day,
    write_wire,
)

# The core properties relationship type both ECMA-376 parts name, without its final segment:
# the packaging conventions' own, which both conformance classes share, and the one Part 1 adds.
_RELATIONSHIPS: Final = (
    "http://schemas.openxmlformats.org/package/2006/relationships/metadata",
    "http://schemas.openxmlformats.org/officedocument/2006/relationships/metadata",
)
_ROOT: Final = "http://schemas.openxmlformats.org/package/2006/metadata/core-properties}coreProperties"
_CREATOR: Final = "http://purl.org/dc/elements/1.1/}creator"
_CREATED: Final = "http://purl.org/dc/terms/}created"


def _core(package: Package) -> Properties:
    part = related(package.relationships(""), "core-properties", namespaces=_RELATIONSHIPS)
    if part is None:
        return Properties(None, None, None)

    fields: dict[str, list[str]] = {}

    def start(path: ElementPath, attrs: dict[str, str]) -> None:
        if len(path) == 2 and path[1] in (_CREATOR, _CREATED):
            if path[1] in fields:
                raise PackageError("duplicate core property")
            fields[path[1]] = []

    def characters(path: ElementPath, text: str) -> None:
        if len(path) == 2 and path[1] in fields:
            fields[path[1]].append(text)

    package.namespaced_xml(part, _ROOT, start=start, characters=characters)
    day, instant = package_day("".join(fields.get(_CREATED, ()))) or (None, None)
    author = clean_author("".join(fields.get(_CREATOR, ())))
    return Properties(day, instant, author)


def _package(input_path: Path) -> Properties:
    try:
        opened = ZipFile(input_path)
    except BadZipFile:
        raise ReaderRefusal("damaged") from None
    with opened:
        return _core(Package(opened))


def _pdf(input_path: Path) -> Properties:
    import pypdfium2  # type: ignore[import-not-found]
    import pypdfium2.raw  # type: ignore[import-not-found]

    try:
        opened = pypdfium2.PdfDocument(input_path, password=None)
    except pypdfium2.PdfiumError as exc:
        if exc.err_code == pypdfium2.raw.FPDF_ERR_PASSWORD:
            raise ReaderRefusal("encrypted") from None
        if exc.err_code == pypdfium2.raw.FPDF_ERR_FORMAT:
            raise ReaderRefusal("damaged") from None
        raise
    with closing(opened) as pdf:
        day, instant = pdf_day(pdf.get_metadata_value("CreationDate")) or (None, None)
        author = clean_author(pdf.get_metadata_value("Author"))
    return Properties(day, instant, author)


def _read(input_path: Path, output_path: Path, kind: str, extract: Callable[[Path], Properties]) -> None:
    try:
        output_path.write_bytes(write_wire(kind, extract(input_path)))
    except ReaderRefusal as exc:
        failure: Exception = ReaderRefusal(exc.reason)
    except Exception:  # noqa: BLE001 - package and library errors can contain paths or metadata.
        failure = RuntimeError()
    else:
        return
    raise failure


def read_package(input_path: Path, output_path: Path, limits: Limits) -> None:
    _read(input_path, output_path, PACKAGE_KIND, _package)


def read_pdf(input_path: Path, output_path: Path, limits: Limits) -> None:
    _read(input_path, output_path, PDF_KIND, _pdf)
