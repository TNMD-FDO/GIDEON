"""Compose the command menu's opening for a terminal window."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from itertools import accumulate, chain, count, zip_longest
from pathlib import Path

from gideon.host import startscreen, style, tree, wordmark

# exempt: terminal columns for the two layouts and the menu's display spacing.
_PURPOSE_COLUMNS = 100
_TWO_COLUMN_MIN = 110
_COLUMN_GAP = "    "
_PURPOSE_GAP = "  "
_INDENT = "  "
_NUMBER_WIDTH = 2

# exempt: opening text and the spare display row for the answer.
PROMPT = "Choose a number · ? help · q quit › "
_HELP_COMMAND = "gideon --help"
_EVERYTHING_ELSE = f"Everything else: {_HELP_COMMAND}, and the start-here card at "
_ENTER_ROWS = 1


@dataclass(frozen=True, slots=True)
class Opening:
    """The opening lines, their layout and wordmark, and the status entry number."""

    lines: tuple[str, ...]
    two_columns: bool
    mark: wordmark.MarkNumber | None
    status_number: int


@dataclass(frozen=True, slots=True)
class _Line:
    """A line's plain text, which its width is read from, and the text as drawn."""

    text: str
    drawn: str


def _hanging(text: str, columns: int, *, help_command: bool = False) -> list[str]:
    commands: tuple[tuple[int, int], ...] = ()
    if help_command:
        start = text.index(_HELP_COMMAND)
        commands = ((start, start + len(_HELP_COMMAND)),)
    return [
        (_INDENT if index else "") + line
        for index, line in enumerate(style.wrap(
            text, columns - len(_INDENT), commands=commands, inline=False, first_width=columns,
        ))
    ]


def _groups(
    situations: Sequence[startscreen.Situation], purposes: Mapping[str, str], columns: int, *, colour: bool,
) -> list[list[_Line]]:
    commands = {
        entry: f"gideon {entry.path} {entry.hint}".rstrip()
        for situation in situations for entry in situation.entries
    }
    command_width = max(map(len, commands.values()), default=0)
    numbers = count(1)
    groups = []
    for situation in situations:
        lines = [_Line(line, style.sgr(line, style.BOLD)) for line in _hanging(situation.heading, columns)]
        for entry in situation.entries:
            number = f"{next(numbers):>{_NUMBER_WIDTH}}"
            command = f"  {commands[entry]}"
            purpose = purposes.get(entry.path, "")
            if purpose:
                command = f"  {commands[entry].ljust(command_width)}{_PURPOSE_GAP}"
            lines.append(_Line(
                f"{_INDENT}{number}{command}{purpose}",
                f"{_INDENT}{style.sgr(number, style.CYAN if colour else None)}{command}{style.sgr(purpose, style.DIM)}",
            ))
        groups.append(lines)
    return groups


def _two_columns(groups: list[list[_Line]]) -> tuple[_Line, ...]:
    cumulative_rows = list(accumulate(map(len, groups)))
    split = min(
        range(1, len(groups)),
        key=lambda i: max(cumulative_rows[i - 1], cumulative_rows[-1] - cumulative_rows[i - 1]),
    )
    left = list(chain.from_iterable(groups[:split]))
    right = chain.from_iterable(groups[split:])
    right_column = max(len(line.text) for line in left) + len(_COLUMN_GAP)
    lines = []
    for left_line, right_line in zip_longest(left, right, fillvalue=_Line("", "")):
        if right_line.text:
            gap = " " * (right_column - len(left_line.text))
            lines.append(_Line(left_line.text + gap + right_line.text, left_line.drawn + gap + right_line.drawn))
        else:
            lines.append(left_line)
    return tuple(lines)


def _rows(text: str, columns: int) -> int:
    return max(1, (len(text) + columns - 1) // columns)


def _verdict_text(count: int | None, status_number: int) -> tuple[str, int]:
    if count is None:
        return f"? box status: could not check {style.DOT} choose {status_number} to see why", style.YELLOW
    if count == 0:
        return f"{style.PASS_SYMBOL} nothing needs attention", style.GREEN
    verb, object_word = ("needs", "it") if count == 1 else ("need", "them")
    return (
        f"{style.FAIL_SYMBOL} {count} {verb} attention {style.DOT} choose {status_number} to read {object_word}",
        style.RED,
    )


def verdict(count: int | None, status_number: int, columns: int, *, colour: bool) -> tuple[str, ...]:
    """Draw the box-status verdict with a hanging indent on continuation lines."""
    text, code = _verdict_text(count, status_number)
    return tuple(style.sgr(line, code if colour else None) for line in _hanging(text, columns))


def compose(
    situations: Sequence[startscreen.Situation], purposes: Mapping[str, str], window: style.Window,
    *, root: Path, version: str, hostname: str | None, can_encode: Callable[[str], bool], colour: bool,
) -> Opening:
    """Choose the column layout and draw the lines above the prompt."""
    columns = window.columns
    header = wordmark.header(version, hostname)
    footer = _hanging(f"{_EVERYTHING_ELSE}{root / tree.START_HERE_CARD}", columns, help_command=True)
    entries = (entry for situation in situations for entry in situation.entries)
    status_number = next(number for number, entry in enumerate(entries, 1) if entry.path == "status")
    # The verdict comes after the screen, so it reserves the could-not-check line, its longest.
    verdict_rows = sum(_rows(line, columns) for line in verdict(None, status_number, columns, colour=False))
    fixed_rows = sum(_rows(line, columns) for line in ("", "", "", *footer, PROMPT)) + verdict_rows + _ENTER_ROWS
    groups = _groups(situations, purposes if columns >= _PURPOSE_COLUMNS else {}, columns, colour=colour)
    body = tuple(chain.from_iterable(groups))
    body_rows = sum(_rows(line.text, columns) for line in body)
    rows = fixed_rows + body_rows + _rows(header, columns)
    two_columns = columns >= _TWO_COLUMN_MIN and rows > window.rows and len(groups) > 1
    if two_columns:
        body = _two_columns(_groups(situations, {}, columns, colour=colour))
        body_rows = sum(_rows(line.text, columns) for line in body)

    mark = wordmark.pick(columns, window.rows - fixed_rows - body_rows, can_encode=can_encode, colour=colour)
    header_rows = mark.lines if mark is not None else (style.sgr(header, style.CYAN if colour else style.BOLD),)
    lines = ("", *header_rows, "", *(line.drawn for line in body), "", *(style.sgr(line, style.DIM) for line in footer))
    return Opening(lines, two_columns, mark.number if mark is not None else None, status_number)
