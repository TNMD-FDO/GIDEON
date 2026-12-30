"""Read plain text uploads into canonical text and its encoding facts."""

import unicodedata
from pathlib import Path

from .encoding import settle
from .limits import Limits, ReaderRefusal
from .textwire import Reading, write_text


def read_text(data: bytes) -> Reading:
    """Decode and normalize the original bytes, preserving text offsets thereafter."""

    reading = settle(data)
    text = unicodedata.normalize(
        "NFC", reading.text.replace("\r\n", "\n").replace("\r", "\n").replace("\f", "\n"),
    )
    if not text.strip():
        raise ReaderRefusal("empty")
    return Reading(text, reading.facts)


def read_path(input_path: Path, output_path: Path, limits: Limits) -> None:
    """Read and write canonical text in the parse reader's callable shape."""

    # Plain text has no page or nesting structure; the process bounds its I/O.
    del limits
    output_path.write_bytes(write_text(read_text(input_path.read_bytes())))
