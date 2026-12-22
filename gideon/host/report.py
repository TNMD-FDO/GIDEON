"""Operator-facing report and refusal text shared by the host commands."""

import os
import re
import shlex
import subprocess
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from enum import Enum, auto
from types import MappingProxyType
from typing import Literal

GIDEON_INSTALLED_COMMAND = "GIDEON_INSTALLED_COMMAND"
GIDEON_PASSTHROUGH_CHILD = "GIDEON_PASSTHROUGH_CHILD"
# Names how a run was invoked and configures nothing.
GIDEON_SESSION_WRAPPER = "GIDEON_SESSION_WRAPPER"
_INSTALLED_COMMAND = "gideon"
_PLAIN_COMMAND = "python3 -m gideon"
_SUDO_COMMAND = f"sudo {_PLAIN_COMMAND}"
NEXT_LABEL = "Next:"
FIX_LABEL = "Fix:"
_NEXT_PREFIX = f"{NEXT_LABEL} "
_FIX_PREFIX = f"{FIX_LABEL} "
_FIX_SEPARATOR = f" {_FIX_PREFIX}"
_COMMAND_FORMS = "|".join(map(re.escape, (_SUDO_COMMAND, _PLAIN_COMMAND, _INSTALLED_COMMAND)))
# A closing backtick ends a command set in code marks as sentence punctuation does.
_SENTENCE_PUNCTUATION = ".,;:!?)]`"
# Match complete placeholders as a unit before looking for a command prefix.
_COMMAND_PREFIX = re.compile(
    rf"<[^>]*>|(?<![\w./-])(?P<command>{_COMMAND_FORMS})"
    rf"(?=\s|$|[{re.escape(_SENTENCE_PUNCTUATION)}]+(?:\s|$))"
)
# A word is bare characters, placeholders, and shell-quoted spans, as shlex.join writes a value with a space.
_COMMAND_WORD = re.compile(r"""\s*((?:<[^>]*>|'[^']*'|"[^"]*"|[^\s<'"])+)""")
_installed_form = False
_stage_observer: Callable[[str], None] | None = None


class Tone(Enum):
    """The display tone of an operator-facing state."""

    PASSING = auto()
    ATTENTION = auto()
    NEUTRAL = auto()
    FAILING = auto()


STATE_TONES: Mapping[str, Tone] = MappingProxyType({
    "ok": Tone.PASSING,
    "pass": Tone.PASSING,
    "applied": Tone.PASSING,
    "mirrored": Tone.PASSING,
    "present": Tone.PASSING,
    "declared": Tone.PASSING,
    "warn": Tone.ATTENTION,
    "blocked": Tone.ATTENTION,
    "would-apply": Tone.ATTENTION,
    "would declare": Tone.ATTENTION,
    "reboot-required": Tone.ATTENTION,
    "inert": Tone.NEUTRAL,
    "skipped": Tone.NEUTRAL,
    "refuse": Tone.FAILING,
    "failed": Tone.FAILING,
})
_STAGE_HEADER = re.compile(rf": (?P<state>{'|'.join(map(re.escape, STATE_TONES))}) — ")
_REFUSAL_HEADER = re.compile(rf"(?P<name>{re.escape(_INSTALLED_COMMAND)} [^:\s]+(?: [^:\s]+)*): ")
_LINE_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def set_installed_form(installed: bool) -> None:
    """Set the command form used for fixes in this run."""

    global _installed_form
    _installed_form = installed


def set_form_from_environment(environment: Mapping[str, str]) -> None:
    """Read whether the installed command started this run."""

    set_installed_form(GIDEON_INSTALLED_COMMAND in environment)


def installed_form() -> bool:
    """Return whether this run started through the installed command."""

    return _installed_form


def session_wrapper_invoked() -> bool:
    """Whether a session wrapper started this run."""

    return GIDEON_SESSION_WRAPPER in os.environ


def command(path: str = "", *, sudo: bool = True, force_installed: bool = False) -> str:
    """Render a command path as the run's command form.

    ``sudo=False`` is reserved for ``root_fix``, whose sentence explains how
    to gain root. The installed form always omits ``sudo``. A fix that requires
    the box administrator's own run uses ``force_installed``.
    """

    if force_installed or _installed_form:
        prefix = _INSTALLED_COMMAND
    else:
        prefix = _SUDO_COMMAND if sudo else _PLAIN_COMMAND
    return f"{prefix} {path}" if path else prefix


def _unquoted(word: str) -> str:
    if word.startswith("<") and word.endswith(">"):
        return word
    try:
        parts = shlex.split(word)
    except ValueError:
        return word
    return parts[0] if len(parts) == 1 else word


@dataclass(frozen=True, slots=True)
class CommandRun:
    """A command prefix and the words following it, with offsets in the sentence."""

    prefix_start: int
    prefix_end: int
    words: tuple[str, ...]
    word_ends: tuple[int, ...]


def _command_words(sentence: str, start: int, end: int) -> tuple[tuple[str, ...], tuple[int, ...]]:
    words = []
    word_ends = []
    # Match only at the current position so an unclosed bracket or quote ends the run.
    while match := _COMMAND_WORD.match(sentence, start, end):
        word = match[1]
        stem = word.rstrip(_SENTENCE_PUNCTUATION)
        if stem:
            words.append(_unquoted(stem) if "'" in stem or '"' in stem else stem)
            word_ends.append(match.start(1) + len(stem))
        if stem != word:
            break
        start = match.end()
    return tuple(words), tuple(word_ends)


def positioned_command_runs(sentence: str) -> tuple[CommandRun, ...]:
    """Read command prefixes, including bare ones, and each word's end before punctuation."""

    prefixes = [match for match in _COMMAND_PREFIX.finditer(sentence) if match["command"] is not None]
    runs = []
    boundary = len(sentence)
    for prefix in reversed(prefixes):
        start, end = prefix.span("command")
        if end < len(sentence) and not sentence[end].isspace():
            # A bare prefix with closing punctuation never bounded an earlier run's words.
            runs.append(CommandRun(start, end, (), ()))
            continue
        words, word_ends = _command_words(sentence, end, boundary)
        runs.append(CommandRun(start, end, words, word_ends))
        boundary = start
    return tuple(reversed(runs))


def command_runs(sentence: str) -> tuple[tuple[str, ...], ...]:
    """Read words after each command prefix up to closing punctuation, the next prefix, or sentence end."""

    return tuple(run.words for run in positioned_command_runs(sentence) if run.words)


def apply_fix() -> str:
    """The apply fix's one home, rendered in the run's command form when called."""

    return f"Run {command('apply')}, then retry."


def root_fix(path: str) -> str:
    """The root fix's one home, rendered in the run's command form when called.

    Its own words say how to gain root, so the long form drops ``sudo``.
    """

    return f"Run {command(path, sudo=False)} as root, for example with sudo."


def command_name(path: str) -> str:
    """Name a command alike in both forms, for a refusal's prefix or a lock's holder label.

    A name says what is running; a fix says what to type, through command().
    """

    return f"{_INSTALLED_COMMAND} {path}"


def one_line(value: object) -> str:
    """Collapse *value* to a single line so report rows stay one row each."""

    return " ".join(str(value).splitlines())


def refusal(command: str, problem: object, fix: str) -> str:
    """The one refusal shape: the command, what is wrong, and the fix last."""

    return _refusal_text(command_name(command), one_line(problem), fix)


def _refusal_text(name: str, problem: str, fix: str) -> str:
    return f"{name}: {problem}{_FIX_SEPARATOR}{fix}"


def failure_lines(fix: str, problem: str | None = None) -> tuple[str, ...]:
    """Return a report's problem line when present, then its fix line."""

    if problem is None:
        return (_FIX_PREFIX + fix,)
    return (problem, _FIX_PREFIX + fix)


def next_step(path: str) -> str:
    """The one way a module writes a next step: the label and one command, nothing after it.

    A reason for the step belongs in the row or sentence printed before it.
    """

    return _NEXT_PREFIX + command(path)


def next_step_command(line: str) -> str | None:
    """Read back a printed next step: its command, or None when the line is not the shape.

    The shape is a whole line, so a label inside another line names no step.
    """

    if not line.startswith(NEXT_LABEL):
        return None
    return line[len(NEXT_LABEL):].strip() or None


def command_detail(result: subprocess.CompletedProcess[str]) -> str:
    """What a failed command said, stderr first, for a report row's detail.

    Both streams when both spoke: a Compose one-off puts its own progress on
    stderr, and the tool it ran may have put the real error on stdout.
    """

    stderr = one_line(result.stderr).strip()
    stdout = one_line(result.stdout).strip()
    if stderr and stdout:
        return f"{stderr} | {stdout}"
    return stderr or stdout or "command failed"


@dataclass(frozen=True, slots=True)
class Problem:
    """What is wrong and the command that fixes it, in refusal()'s two halves."""

    problem: str
    fix: str


@dataclass(frozen=True, slots=True)
class Timeout(Problem):
    """A problem that is a bound's expiry.

    The caller's own time bound ended the request with the answer still
    coming.  It prints as any problem and is typed so a caller can tell the
    bound from a failure.
    """


@dataclass(frozen=True, slots=True)
class StageResult:
    """The operator-facing result of one ordered host-command stage."""

    name: str
    ok: bool
    detail: str
    fix: str


def stage_line(result: StageResult) -> str:
    """One stage row in the shared operator-facing shape: ``name: ok|refuse — detail [Fix: …]``."""

    outcome = "ok" if result.ok else "refuse"
    fix = one_line(result.fix) if result.fix else None
    return _stage_text(result.name, outcome, one_line(result.detail), fix)


def _stage_text(name: str, state: str, detail: str, fix: str | None) -> str:
    line = f"{name}: {state} — {detail}"
    if fix is not None:
        line += _FIX_SEPARATOR + fix
    return line


def print_stage(result: StageResult) -> None:
    """Print one stage row with the shared operator-facing shape."""

    print(stage_line(result))


@contextmanager
def observe_stages(observer: Callable[[str], None]) -> Iterator[None]:
    """Send stage starts to the observer for the duration of the run."""

    global _stage_observer
    previous = _stage_observer
    try:
        _stage_observer = observer
        yield
    finally:
        _stage_observer = previous


def start_stage(name: str) -> None:
    """Announce a stage before its work starts."""

    if (observer := _stage_observer) is not None:
        with suppress(Exception):  # a display fault cannot stop a stage
            observer(name)


@dataclass(frozen=True, slots=True)
class Row:
    """A plain report line, with a missing fix distinct from an empty fix."""

    kind: Literal["stage", "refusal", "fix", "next"]
    name: str = ""
    state: str = ""
    detail: str = ""
    fix: str | None = None
    command: str = ""


def write_row(row: Row) -> str:
    """Write a row as a plain line without its newline."""

    match row.kind:
        case "stage":
            return _stage_text(row.name, row.state, row.detail, row.fix)
        case "refusal":
            return _refusal_text(row.name, row.detail, row.fix or "")
        case "fix":
            return _FIX_PREFIX + (row.fix or "")
        case "next":
            return _NEXT_PREFIX + row.command


def read_row(line: str) -> Row | None:
    """Read a plain line without its newline when its row can reproduce it exactly."""

    if not line or line[0].isspace() or _LINE_CONTROL.search(line):
        return None
    if line.startswith(_FIX_PREFIX):
        return Row("fix", fix=line[len(_FIX_PREFIX):])
    if line.startswith(NEXT_LABEL):
        step = next_step_command(line)
        if step is None:
            return None
        row = Row("next", command=step)
        return row if write_row(row) == line else None

    # A refusal's problem may quote an entire stage row.
    if header := _REFUSAL_HEADER.match(line):
        problem, separator, fix = line[header.end():].rpartition(_FIX_SEPARATOR)
        if separator:
            return Row("refusal", name=header["name"], state="refuse", detail=problem, fix=fix)

    if (header := _STAGE_HEADER.search(line)) and header.start() > 0:
        text = line[header.end():]
        detail, separator, fix = text.rpartition(_FIX_SEPARATOR)
        return Row(
            "stage", name=line[:header.start()], state=header["state"],
            detail=detail if separator else text, fix=fix if separator else None,
        )
    return None
