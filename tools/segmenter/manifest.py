"""Manifest fields, slice-file pins, and sheet headers for the segmenter kit."""

from collections.abc import Mapping
from pathlib import Path
from typing import Final

from tools import kits

MANIFEST_FORMAT: Final[int] = 2
MANIFEST_KEYS: Final[tuple[str, ...]] = (
    "format", "set_root", "set_digest", "slice_pins", "prompt", "prompt_digest", "cases",
)
CASE_KEYS: Final[tuple[str, ...]] = (
    "case_id", "opinion_id", "doc_id", "sha256", "length", "starts",
    "status", "failure_code", "sheet_sha256",
)
SHEET_PARAGRAPHS_HEADER: Final[str] = "Paragraphs:"
CASE_PATH: Final[Path] = Path("build-gates/segmenter-300.jsonl")
IDS_PATH: Final[Path] = Path("slices/segmenter-300/sample.ids")
MIRROR_IDS_PATH: Final[Path] = Path("slices/build-gates/sample.ids")


def pin_slice(set_root: Path) -> dict[str, tuple[int, str]]:
    """Record the line count and byte-prefix digest of each slice file.

    Both files exist once the draw has written its sample, so an absent one
    raises rather than pinning as absent.
    """

    pins: dict[str, tuple[int, str]] = {}
    for path in (CASE_PATH, IDS_PATH):
        pin = kits.pin_file(set_root / path)
        if pin is None:
            raise FileNotFoundError(f"slice file {path.as_posix()} is absent")
        pins[path.as_posix()] = pin
    return pins


def hold_slice(set_root: Path, pins: Mapping[str, tuple[int, str]]) -> bool:
    """Hold recorded byte prefixes while allowing newline-terminated appends.

    An absent slice file raises, and an empty one is never held.
    """

    for path in (CASE_PATH, IDS_PATH):
        target = set_root / path
        if target.stat().st_size == 0 or not kits.hold_file(target, pins[path.as_posix()]):
            return False
    return True


def sheet_header(case_id: str, opinion_id: int, court: str, sha256: str,
                 length: int, paragraphs: int, status: str) -> str:
    """The content-free first line of a review sheet."""

    return (
        f"case {case_id} | opinion {opinion_id} | court {court} | "
        f"sha256 {sha256[:12]} | length {length} | paragraphs {paragraphs} | status {status}"
    )
