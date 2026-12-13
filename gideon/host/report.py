"""Operator-facing report and refusal text shared by the host commands."""

import re
import shlex
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass

GIDEON_INSTALLED_COMMAND = "GIDEON_INSTALLED_COMMAND"
_INSTALLED_COMMAND = "gideon"
_PLAIN_COMMAND = "python3 -m gideon"
_SUDO_COMMAND = f"sudo {_PLAIN_COMMAND}"
NEXT_LABEL = "Next:"
_COMMAND_FORMS = "|".join(map(re.escape, (_SUDO_COMMAND, _PLAIN_COMMAND, _INSTALLED_COMMAND)))
# Match complete placeholders as a unit before looking for a command prefix.
_COMMAND_PREFIX = re.compile(rf"<[^>]*>|(?<![\w./-])(?P<command>{_COMMAND_FORMS})(?=\s|$)")
# A word is bare characters, placeholders, and shell-quoted spans, as shlex.join writes a value with a space.
_COMMAND_WORD = re.compile(r"""\s*((?:<[^>]*>|'[^']*'|"[^"]*"|[^\s<'"])+)""")
# A closing backtick ends a command set in code marks as sentence punctuation does.
_SENTENCE_PUNCTUATION = ".,;:!?)]`"
_installed_form = False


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


def command(path: str = "", *, sudo: bool = True) -> str:
    """Render a command path as the run's command form.

    ``sudo=False`` is reserved for ``root_fix``, whose sentence explains how
    to gain root. The installed form always omits ``sudo``.
    """

    if _installed_form:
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


def _command_words(sentence: str, start: int, end: int) -> tuple[str, ...]:
    words = []
    # Match only at the current position so an unclosed bracket or quote ends the run.
    while match := _COMMAND_WORD.match(sentence, start, end):
        word = match[1]
        stem = word.rstrip(_SENTENCE_PUNCTUATION)
        if stem:
            words.append(_unquoted(stem) if "'" in stem or '"' in stem else stem)
        if stem != word:
            break
        start = match.end()
    return tuple(words)


def command_runs(sentence: str) -> tuple[tuple[str, ...], ...]:
    """Read words after each command prefix up to closing punctuation, the next prefix, or sentence end."""

    prefixes = [match for match in _COMMAND_PREFIX.finditer(sentence) if match["command"] is not None]
    if not prefixes:
        return ()
    ends =[match.start() for match in prefixes[1:]] + [len(sentence)]
    return tuple(
        words for match, end in zip(prefixes, ends, strict=True)
        if (words := _command_words(sentence, match.end(), end))
    )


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

    return f"{command_name(command)}: {one_line(problem)} Fix: {fix}"


def failure_lines(fix: str, problem: str | None = None) -> tuple[str, ...]:
    """Return a report's problem line when present, then its fix line."""

    if problem is None:
        return (f"Fix: {fix}",)
    return (problem, f"Fix: {fix}")


def next_step(path: str) -> str:
    """The one way a module writes a next step: the label and one command, nothing after it.

    A reason for the step belongs in the row or sentence printed before it.
    """

    return f"{NEXT_LABEL} {command(path)}"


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
    line = f"{result.name}: {outcome} — {one_line(result.detail)}"
    if result.fix:
        line += f" Fix: {one_line(result.fix)}"
    return line


def print_stage(result: StageResult) -> None:
    """Print one stage row with the shared operator-facing shape."""

    print(stage_line(result))
