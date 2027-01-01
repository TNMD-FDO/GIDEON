"""Reader signature and the registry of readers available to the service."""

from collections.abc import Callable, Mapping
from importlib import import_module
from pathlib import Path
from types import MappingProxyType
from typing import Final, cast

from .limits import Limits

Reader = Callable[[Path, Path, Limits], None]
# Values name a module and callable separated by a colon. A request names a key.
READERS: Final[Mapping[str, str]] = MappingProxyType({
    "text": "gideon.parse.text:read_path",
    "sheet": "gideon.parse.sheet:read_path",
    "pdf": "gideon.parse.pdf:read_path",
    "ocr": "gideon.parse.ocr:read_path",
    "word": "gideon.parse.word:read_path",
    "presentation": "gideon.parse.presentation:read_path",
    "html": "gideon.parse.webpage:read_path",
    "layout": "gideon.parse.layout:read_path",
    "layout-cells": "gideon.parse.layout:read_cells_path",
    "zip": "gideon.parse.archive:read_path",
    "filetype": "gideon.parse.filetype:read_path",
    "detect": "gideon.parse.filetype:detect",
    "package-properties": "gideon.parse.properties:read_package",
    "pdf-properties": "gideon.parse.properties:read_pdf",
})


def load_reader(target: str) -> Reader:
    module, separator, name = target.partition(":")
    if not separator or not module or not name:
        raise ValueError("invalid reader import target")
    reader = getattr(import_module(module), name)
    if not callable(reader):
        raise ValueError("reader must be callable")
    return cast(Reader, reader)
