"""Build a container's canonical listing and the character offsets of its paths."""

import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final

from gideon.parse.limits import BOUND_REASONS
from gideon.parse.members import valid_path

_BOUND = "too large or too complex to read"
WORDS: Final = MappingProxyType({
    **dict.fromkeys(BOUND_REASONS, _BOUND),
    "path": "its path inside the archive cannot be shown",
    "media": "an audio or video file",
    "case-file": "a phone extraction report",
    "database": "a database file",
    "disk-image": "a disk image",
    "program": "a program or a system file",
    "encrypted": "encrypted",
    "empty": "nothing in it to read",
    "zeros": "only zero bytes",
    "unlisted": "a type of file GIDEON does not read in this release",
    "undecodable": "not readable as text",
    "unparseable": "GIDEON could not read it",
    "nesting": "an archive inside too many others to open",
    "ratio": "it expands too far for its size",
    "too-large": "larger than GIDEON accepts",
    "damaged": "damaged",
    "unsupported": "stored in a way GIDEON does not read",
    "split": "one part of a split archive",
})


@dataclass(frozen=True, slots=True)
class Outcome:
    position: int
    reason: str | None
    status: str | None
    failure_reason: str | None
    files: int | None = None
    unread: int | None = None


@dataclass(frozen=True, slots=True)
class Listing:
    text: str = field(repr=False)
    starts: list[int | None]
    ends: list[int | None]


def _line(path: str, outcome: Outcome) -> str:
    if outcome.status == "ready" and outcome.reason is None and outcome.failure_reason is None:
        if outcome.files is None and outcome.unread is None:
            return path
        if (type(outcome.files) is not int or type(outcome.unread) is not int
                or outcome.files <= 0 or not 0 <= outcome.unread <= outcome.files):
            raise ValueError
        return f"{path} (a zip archive of {outcome.files} files, {outcome.unread} not read)"
    if outcome.files is not None or outcome.unread is not None:
        raise ValueError
    if outcome.status is None and outcome.failure_reason is None:
        reason = outcome.reason
    elif outcome.status == "failed" and outcome.reason is None:
        reason = outcome.failure_reason
    else:
        raise ValueError
    if not isinstance(reason, str) or reason not in WORDS or reason == "path":
        raise ValueError
    # The same word can describe a parser bound on a row or a depth refusal on a link.
    words = _BOUND if outcome.status == "failed" and reason in BOUND_REASONS else WORDS[reason]
    return f"{path} (not read: {words})"


def build(manifest: str, outcomes: Sequence[Outcome]) -> Listing:
    """Match the manifest's lines to the ordered links before computing NFC offsets."""

    paths = manifest.split("\n")
    if paths.pop() or len(paths) != len(outcomes):
        raise ValueError
    count = len(paths)
    read = sum(outcome.status == "ready" for outcome in outcomes)
    opening = f"This zip archive holds {count} files. GIDEON read {read} and did not read {count - read}."
    lines = [opening]
    starts: list[int | None] = []
    ends: list[int | None] = []
    offset = len(opening)
    for position, (path, outcome) in enumerate(zip(paths, outcomes, strict=True)):
        if outcome.position != position:
            raise ValueError
        if outcome.reason == "path":
            if path or outcome != Outcome(position, "path", None, None):
                raise ValueError
            line = f"File {position + 1} of {count} (not read: {WORDS['path']})"
            starts.append(None)
            ends.append(None)
        else:
            if not valid_path(path):
                raise ValueError
            path = unicodedata.normalize("NFC", path)
            line = _line(path, outcome)
            starts.append(offset + 1)
            ends.append(offset + 1 + len(path))
        lines.append(line)
        offset += 1 + len(line)
    return Listing("\n".join(lines), starts, ends)
