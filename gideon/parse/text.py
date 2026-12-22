"""Read UTF-8 uploads as canonical plain text."""

import unicodedata
from pathlib import Path

from .limits import Limits, ReaderRefusal


def decode(data: bytes) -> str:
    """Decode UTF-8 with or without a byte-order mark, refusing invalid bytes or a NUL."""

    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ReaderRefusal("undecodable") from None
    if "\x00" in text:
        raise ReaderRefusal("undecodable")
    return text


def read_text(data: bytes) -> str:
    """Decode and normalize the original bytes, preserving text offsets thereafter."""

    text = unicodedata.normalize(
        "NFC", decode(data).replace("\r\n", "\n").replace("\r", "\n").replace("\f", "\n"),
    )
    if not text.strip():
        raise ReaderRefusal("empty")
    return text


def read_path(input_path: Path, output_path: Path, limits: Limits) -> None:
    """Read and write canonical text in the parse reader's callable shape."""

    # Plain text has no page or nesting structure; the process bounds its I/O.
    del limits
    output_path.write_bytes(read_text(input_path.read_bytes()).encode("utf-8"))
