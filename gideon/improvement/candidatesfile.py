"""Read, validate, and append blocks in the office's candidates file."""

import re
import shlex
import stat
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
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
REVIEWED_PATTERN: Final = re.compile(
    r"^# reviewed (?P<role>[^ ]+) (?P<on>[^ ]+)"
    r"(?: accept=(?P<accepted>[A-Za-z0-9_]+(?:,[A-Za-z0-9_]+)*))?$"
)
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

    def __repr__(self) -> str:
        return f"CandidateBlock(index={self.index}, block_id={self.block_id!r})"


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


def _parse_marker(line: str) -> tuple[str, str, tuple[str, ...]] | None:
    match = REVIEWED_PATTERN.fullmatch(line)
    if match is None or ROLE_PATTERN.fullmatch(match["role"]) is None:
        return None
    on = match["on"]
    try:
        parsed_date = date.fromisoformat(on)
    except ValueError:
        return None
    if parsed_date.isoformat() != on:
        return None
    accepted = tuple(match["accepted"].split(",")) if match["accepted"] is not None else ()
    if len(set(accepted)) != len(accepted):
        return None
    return match["role"], on, accepted


def _parse_block(index: int, first_line: int, lines: list[str], seen_ids: set[str]) -> CandidateBlock:
    has_marker = lines[0].lstrip().startswith("#")
    marker = _parse_marker(lines[0]) if has_marker else None
    role, on, accepted = marker if marker is not None else (None, None, ())
    body = lines[1:] if has_marker else lines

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
        index=index, first_line=first_line, role=role, on=on, accepted=accepted,
        marker_malformed=has_marker and marker is None, question=question,
        block_id=block_id, source_ids=source_ids, finding=finding,
    )


def parse_blocks(text: str) -> tuple[CandidateBlock, ...]:
    """Parse blank-line paragraphs in file order, retaining their physical locations."""

    lines = enumerate((line.removesuffix("\r") for line in text.removeprefix("\ufeff").split("\n")), 1)
    blocks: list[CandidateBlock] = []
    seen_ids: set[str] = set()
    for blank, paragraph in groupby(lines, key=lambda item: not item[1].strip()):
        if blank:
            continue
        (first_line, first), *rest = paragraph
        block = _parse_block(len(blocks) + 1, first_line, [first, *(line for _, line in rest)], seen_ids)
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

    contents = _read_file(host, path)
    if isinstance(contents, Problem):
        return contents
    return parse_blocks(contents)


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
