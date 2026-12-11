"""Read, validate, append, and mark blocks in the office's candidates file.

A block can start with a ``# reviewed`` or ``# taken`` marker. Both carry
the reviewer's role and date and any accepted flags. A taken marker also
names the eval set version. The marker reader exposes only the paragraph
index and the date, version, or marker status.
"""

import re
import shlex
import stat
import unicodedata
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from itertools import groupby
from pathlib import Path
from typing import Final, Literal, Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo

from gideon.host.owuifeedbackshapes import ID_SHAPE
from gideon.host.report import Problem, apply_fix
from gideon.host.sysio import LstatHost, PathLike, ReadBytesHost

CANDIDATES_PATH: Final = Path("/etc/gideon/candidates.txt")
ROLE_PATTERN: Final = re.compile(
    r"^(?:CHU\-attorney|CHU\-investigator|CHU\-paralegal|TRAD\-attorney|TRAD\-investigator|"
    r"TRAD\-legal\-assistant|support|CSA|unknown)-[1-9][0-9]*$"
)
_REVIEW_TAIL: Final = (
    r"(?P<role>[^ ]+) (?P<on>[^ ]+)"
    r"(?: accept=(?P<accepted>[A-Za-z0-9_]+(?:,[A-Za-z0-9_]+)*))?"
)
REVIEWED_PATTERN: Final = re.compile(rf"^# reviewed {_REVIEW_TAIL}$")
_SET_VERSION_PATTERN: Final = re.compile(r"eval-v[0-9]+")
TAKEN_PATTERN: Final = re.compile(rf"^# taken (?P<taken>{_SET_VERSION_PATTERN.pattern}) {_REVIEW_TAIL}$")
_BLOCK_PATTERN = re.compile(rf"# block (?P<id>{ID_SHAPE.pattern})")
_SOURCES_PATTERN = re.compile(rf"# sources (?P<ids>{ID_SHAPE.pattern}(?: {ID_SHAPE.pattern})*)")
_MODE = 0o600

type _StructuralFinding = Literal[
    "no-question", "question-lines", "no-block-id", "block-id-repeated", "sources-malformed", "extra-lines",
]


@dataclass(frozen=True, slots=True, repr=False)
class CandidateBlock:
    """One candidates paragraph with its location, review metadata, and structure."""

    index: int
    first_line: int
    role: str | None
    on: str | None
    accepted: tuple[str, ...]
    marker_malformed: bool
    question: str | None
    block_id: str | None
    source_ids: tuple[str, ...]
    finding: _StructuralFinding | None
    taken: str | None = None

    def __repr__(self) -> str:
        return f"CandidateBlock(index={self.index}, block_id={self.block_id!r})"


@dataclass(frozen=True, slots=True)
class CandidateFile:
    """The original file text and the blocks parsed from it."""

    text: str = field(repr=False)
    blocks: tuple[CandidateBlock, ...]


type MarkerKind = Literal["reviewed", "taken", "malformed", "none"]


@dataclass(frozen=True, slots=True)
class CandidateMarker:
    """One paragraph's index and its marker reading, and no other line.

    ``on`` is set for a ``reviewed`` marker and ``version`` for a ``taken``
    one; a ``malformed`` or absent marker carries neither.
    """

    index: int
    kind: MarkerKind
    on: date | None = None
    version: str | None = None


@dataclass(frozen=True, slots=True)
class _Marker:
    role: str
    on: date
    accepted: tuple[str, ...]
    taken: str | None


class CandidatesHost(LstatHost, ReadBytesHost, Protocol):
    """Inspect links and read the existing file without translating newlines."""


def check_state(host: LstatHost, path: PathLike = CANDIDATES_PATH) -> Problem | None:
    """Require a directory and either an absent or a private regular file."""

    target = Path(path)
    try:
        parent = host.stat(target.parent)
    except OSError:
        return Problem(f"the candidates directory {target.parent} is unavailable", apply_fix())
    if not stat.S_ISDIR(parent.st_mode):
        return Problem(f"{target.parent} is not a directory", apply_fix())

    quoted = shlex.quote(str(target))
    try:
        info = host.lstat(target)
    except FileNotFoundError:
        return None
    except OSError:
        return Problem(f"could not inspect the candidates file at {target}", f"Check access to {quoted}, then retry.")
    if stat.S_ISLNK(info.st_mode):
        return Problem(f"the candidates file at {target} is a symbolic link", f"Remove the link at {quoted}, then retry.")
    if not stat.S_ISREG(info.st_mode):
        return Problem(
            f"the candidates file at {target} is not a regular file",
            f"Move the entry at {quoted} aside, then retry.",
        )
    if info.st_uid != 0 or stat.S_IMODE(info.st_mode) != _MODE:
        return Problem(
            f"the candidates file at {target} must be owned by root and have mode {_MODE:04o}",
            f"Run sudo chown root {quoted} and sudo chmod {_MODE:04o} {quoted}, then retry.",
        )
    return None


# A stored character in these categories is shown as the placeholder, so a
# stored escape sequence or line break cannot drive the reviewer's terminal.
_HIDDEN_CATEGORIES: Final = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
DISPLAY_PLACEHOLDER: Final = "�"


def display_text(text: str, *, multiline: bool = False) -> str:
    """Show stored text with every hidden character but a kept line feed or tab replaced."""

    return "".join(
        DISPLAY_PLACEHOLDER if unicodedata.category(char) in _HIDDEN_CATEGORIES
        and not (multiline and char in "\n\t") else char
        for char in text
    )


def _normalized(text: str) -> str:
    # A hidden character and the display's placeholder both read as a space, so
    # a line copied from the display compares equal to the stored line it shows.
    visible = "".join(
        " " if char == DISPLAY_PLACEHOLDER or unicodedata.category(char) in _HIDDEN_CATEGORIES else char
        for char in text
    )
    return " ".join(visible.split()).casefold()


def check_question(line: str, *, question: str | None, answer: str | None) -> str | None:
    """Return a content-free reason when a typed line cannot be adopted."""

    if not line.strip():
        return "Enter a question with at least one non-whitespace character."
    if any(unicodedata.category(character) in {"Cc", "Cs", "Zl", "Zp"} for character in line):
        return "Enter the question on one line without control characters."
    if line.lstrip().startswith("#"):
        return "Start the question with a character other than #."
    candidate = _normalized(line)
    # The display breaks lines at a line feed alone; a stored text may break them otherwise.
    originals = {
        _normalized(original)
        for text in (question, answer) if text is not None
        for original in (*text.split("\n"), *text.splitlines())
    }
    if (question is not None and candidate == _normalized(question)) or candidate in originals:
        return "Write the question in your own words."
    return None


def new_block_id() -> str:
    """Draw a block identifier independent of the turn."""

    return str(uuid4())


def office_date(timezone: str, now: float) -> date:
    """Take the date at the given instant in the office's time zone."""

    return datetime.fromtimestamp(now, ZoneInfo(timezone)).date()


def format_block(
    role: str, on: date, question: str, block_id: str, *, source_ids: Sequence[str] = (),
) -> str:
    """Format a checked question with its review marker, block ID, and sources."""

    lines = [f"# reviewed {role} {on.isoformat()}", question, f"# block {block_id}"]
    if source_ids:
        lines.append("# sources " + " ".join(source_ids))
    return "\n".join(lines) + "\n"


def _parse_marker(line: str) -> _Marker | Literal["malformed"] | None:
    if not line.lstrip().startswith("#"):
        return None
    match = REVIEWED_PATTERN.fullmatch(line)
    taken = None
    if match is None:
        match = TAKEN_PATTERN.fullmatch(line)
        if match is None:
            return "malformed"
        taken = match["taken"]
    if ROLE_PATTERN.fullmatch(match["role"]) is None:
        return "malformed"
    on = match["on"]
    try:
        parsed_date = date.fromisoformat(on)
    except ValueError:
        return "malformed"
    if parsed_date.isoformat() != on:
        return "malformed"
    accepted = tuple(match["accepted"].split(",")) if match["accepted"] is not None else ()
    if len(set(accepted)) != len(accepted):
        return "malformed"
    return _Marker(match["role"], parsed_date, accepted, taken)


def _parse_block(index: int, first_line: int, lines: list[str], seen_ids: set[str]) -> CandidateBlock:
    marker = _parse_marker(lines[0])
    metadata = marker if isinstance(marker, _Marker) else None
    body = lines[1:] if marker is not None else lines

    block_at, block_id = next(
        ((i, match["id"]) for i, line in enumerate(body) if (match := _BLOCK_PATTERN.fullmatch(line)) is not None),
        (len(body), None),
    )
    before_block = body[:block_at]
    question_count = next((i for i, line in enumerate(before_block) if line.lstrip().startswith("#")), block_at)
    question = None
    if question_count == 1 and check_question(body[0], question=None, answer=None) is None:
        question = body[0]

    tail = body[block_at + 1:]
    sources = _SOURCES_PATTERN.fullmatch(tail[0]) if tail else None
    source_ids = tuple(sources["ids"].split(" ")) if sources is not None else ()
    if len(set(source_ids)) != len(source_ids):
        source_ids = ()

    finding: _StructuralFinding | None = None
    if question_count > 1:
        finding = "question-lines"
    elif question is None:
        finding = "no-question"
    elif block_id is None:
        finding = "no-block-id"
    elif block_id in seen_ids:
        finding = "block-id-repeated"
    elif tail and not source_ids and tail[0].split(maxsplit=2)[:2] == ["#", "sources"]:
        finding = "sources-malformed"
    elif question_count != block_at or len(tail) > 1 or (tail and not source_ids):
        finding = "extra-lines"

    return CandidateBlock(
        index=index,
        first_line=first_line,
        role=metadata.role if metadata is not None else None,
        on=metadata.on.isoformat() if metadata is not None else None,
        accepted=metadata.accepted if metadata is not None else (),
        marker_malformed=marker == "malformed",
        question=question,
        block_id=block_id,
        source_ids=source_ids,
        finding=finding,
        taken=metadata.taken if metadata is not None else None,
    )


def _paragraphs(text: str) -> Iterator[tuple[int, str, Iterator[str]]]:
    lines = enumerate((line.removesuffix("\r") for line in text.removeprefix("\ufeff").split("\n")), 1)
    for blank, paragraph in groupby(lines, key=lambda item: not item[1].strip()):
        if not blank:
            first_line, first = next(paragraph)
            yield first_line, first, (line for _, line in paragraph)


def parse_blocks(text: str) -> tuple[CandidateBlock, ...]:
    """Parse blank-line paragraphs in file order, retaining their physical locations."""

    blocks: list[CandidateBlock] = []
    seen_ids: set[str] = set()
    for index, (first_line, first, rest) in enumerate(_paragraphs(text), 1):
        block = _parse_block(index, first_line, [first, *rest], seen_ids)
        blocks.append(block)
        if block.block_id is not None:
            seen_ids.add(block.block_id)
    return tuple(blocks)


def _read_file(host: CandidatesHost, path: PathLike) -> str | Problem:
    problem = check_state(host, path)
    if problem is not None:
        return problem
    quoted = shlex.quote(str(path))
    try:
        return host.read_bytes(path).decode("utf-8")
    except FileNotFoundError:
        return ""
    except UnicodeError:
        return Problem(f"the candidates file at {path} is not UTF-8", f"Save {quoted} as UTF-8, then retry.")
    except OSError:
        return Problem(f"could not read the candidates file at {path}", f"Check access to {quoted}, then retry with sudo.")


def read_blocks(host: CandidatesHost, path: PathLike = CANDIDATES_PATH) -> tuple[CandidateBlock, ...] | Problem:
    """Check the file's state, then read its paragraphs through the host seam."""

    reading = read_text_and_blocks(host, path)
    return reading if isinstance(reading, Problem) else reading.blocks


def read_text_and_blocks(host: CandidatesHost, path: PathLike = CANDIDATES_PATH) -> CandidateFile | Problem:
    """Read checked UTF-8 text and parse its blocks without translating line endings."""

    contents = _read_file(host, path)
    if isinstance(contents, Problem):
        return contents
    return CandidateFile(contents, parse_blocks(contents))


def read_markers(host: CandidatesHost, path: PathLike = CANDIDATES_PATH) -> tuple[CandidateMarker, ...] | Problem:
    """Read each paragraph's marker from its first line."""

    contents = _read_file(host, path)
    if isinstance(contents, Problem):
        return contents
    return tuple(_marker_reading(index, first) for index, (_, first, _) in enumerate(_paragraphs(contents), 1))


def _marker_reading(index: int, first: str) -> CandidateMarker:
    marker = _parse_marker(first)
    if marker is None:
        return CandidateMarker(index, "none")
    if marker == "malformed":
        return CandidateMarker(index, "malformed")
    if marker.taken is not None:
        return CandidateMarker(index, "taken", version=marker.taken)
    return CandidateMarker(index, "reviewed", on=marker.on)


def read_block_ids(host: CandidatesHost, path: PathLike = CANDIDATES_PATH) -> frozenset[str] | Problem:
    """Read block markers independently of the review marker above them."""

    contents = _read_file(host, path)
    if isinstance(contents, Problem):
        return contents
    return frozenset(
        match["id"] for line in contents.split("\n")
        if (match := _BLOCK_PATTERN.fullmatch(line.removesuffix("\r"))) is not None
    )


def append_block(host: CandidatesHost, block: str, path: PathLike = CANDIDATES_PATH) -> Problem | None:
    """Append a block using a private atomic rewrite and preserve existing bytes."""

    contents = _read_file(host, path)
    if isinstance(contents, Problem):
        return contents
    separator = ""
    if contents:
        last_line = contents.removesuffix("\n").rsplit("\n", 1)[-1]
        if not contents.endswith("\n"):
            separator += "\n"
        if last_line.strip():
            separator += "\n"
    if not block.endswith("\n"):
        block += "\n"
    try:
        host.write_text(path, contents + separator + block, mode=_MODE)
    except (OSError, UnicodeError):
        quoted = shlex.quote(str(path))
        return Problem(
            f"could not append to the candidates file at {path}",
            f"Check write access to the directory containing {quoted}, then retry.",
        )
    return None


def mark_taken(
    host: CandidatesHost, path: PathLike, text: str, blocks: Sequence[CandidateBlock], version: str,
) -> Problem | None:
    """Mark selected review lines in one private rewrite after checking for edits."""

    contents = _read_file(host, path)
    if isinstance(contents, Problem):
        return contents
    if contents != text:
        return Problem(
            f"the candidates file at {path} changed since it was read",
            "Read the candidates file again, then retry the intake.",
        )
    if not blocks:
        return None
    if _SET_VERSION_PATTERN.fullmatch(version) is None:
        return Problem("the set version is invalid", "Choose a set version in the form eval-vN, then retry.")

    bom = "\ufeff" if contents.startswith("\ufeff") else ""
    lines = contents.removeprefix(bom).split("\n")
    reviewed = "# reviewed "
    taken = f"# taken {version} "
    block_indexes = {block.first_line: block.index for block in blocks}
    for first_line, index in block_indexes.items():
        offset = first_line - 1
        if not 0 <= offset < len(lines) or not lines[offset].startswith(reviewed):
            return Problem(
                f"candidate block {index} does not start with a review marker",
                "Restore the # reviewed <role-id> <date> marker, then retry.",
            )
        lines[offset] = taken + lines[offset].removeprefix(reviewed)

    try:
        host.write_text(path, bom + "\n".join(lines), mode=_MODE)
    except (OSError, UnicodeError):
        quoted = shlex.quote(str(path))
        return Problem(
            f"could not mark blocks in the candidates file at {path}",
            f"Check write access to the directory containing {quoted}, then retry.",
        )
    return None
