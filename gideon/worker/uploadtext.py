"""Read UTF-8 uploads as canonical plain text."""

import unicodedata
from pathlib import Path
from typing import Final

TEXT_FAILURE_REASONS: Final = frozenset({"undecodable", "empty"})


class TextFailure(Exception):
    """A text reader refusal carrying only its reason."""

    def __init__(self, reason: str) -> None:
        if reason not in TEXT_FAILURE_REASONS:
            raise ValueError("unknown text failure reason")
        self.reason = reason
        super().__init__(reason)


def read_text(data: bytes) -> str:
    """Decode and normalize the original bytes, preserving text offsets thereafter."""

    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise TextFailure("undecodable") from None
    if "\x00" in text:
        raise TextFailure("undecodable")
    text = unicodedata.normalize(
        "NFC", text.replace("\r\n", "\n").replace("\r", "\n").replace("\f", "\n"),
    )
    if not text.strip():
        raise TextFailure("empty")
    return text


def read_path(input_path: Path, output_path: Path, limits: object) -> None:
    """Read and write canonical text in the parse reader's callable shape."""

    # Plain text has no page or nesting structure; the process bounds its I/O.
    del limits
    output_path.write_bytes(read_text(input_path.read_bytes()).encode("utf-8"))
