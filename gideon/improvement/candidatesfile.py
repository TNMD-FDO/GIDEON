"""Validate and append reviewed questions in the office's candidates file."""

import re
import shlex
import stat
import unicodedata
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Final, Protocol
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
_MODE = 0o600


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
        return Problem(f"could not read the candidates file at {path}", f"Check access to {quoted}, then retry.")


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
