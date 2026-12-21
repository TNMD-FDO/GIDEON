"""Draw operator report rows and write them through line-buffered terminal streams.

Text wraps at spaces. Commands from other programs wrap as part of the prose.
"""

from __future__ import annotations

import io
import os
import re
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field, replace
from threading import Event, RLock, Thread
from typing import NamedTuple, TextIO

from gideon.host import report

type CommandBound = Callable[[tuple[str, ...]], int]
type _Span = tuple[int, int]

# exempt: default terminal dimensions and display columns for the readable
# maximum, the longest provision step name, the state field, the least room a
# detail keeps beside them, and the row's spacing.
_DEFAULT_WIDTH = 80
_DEFAULT_ROWS = 24
_MAX_WIDTH = 100
_NAME_WIDTH = 19
_STATE_WIDTH = 8
_MIN_DETAIL_WIDTH = 30
_ROW_INDENT = "  "
_COLUMN_GAP = "  "
_NARROW_DETAIL_INDENT = "    "

# exempt: live display cadence, shutdown bound, and the bar's cell limits.
_REDRAW_HZ = 10
_JOIN_TIMEOUT = 1.0
_MAX_BAR_WIDTH = 28
_MIN_BAR_WIDTH = 3
_SPINNER = "|/-\\"
_BAR_FILLED = "█"
_BAR_EMPTY = "░"
_ERASE_LINE = "\r\x1b[K"

# exempt: the panel's readable minimum and the columns its title and body margins take.
_MIN_PANEL_WIDTH = 20
_PANEL_MARGIN = 4
_PANEL_TITLE_MARGIN = 6
_TOP_LEFT, _TOP_RIGHT, _BOTTOM_LEFT, _BOTTOM_RIGHT, _HORIZONTAL, _VERTICAL = "┌┐└┘─│"

# exempt: terminal display codes for reset, emphasis, and base foregrounds.
_RESET = 0
BOLD = 1
DIM = 2
CYAN = 36
YELLOW = 33
GREEN = 32
RED = 31
PASS_SYMBOL = "√"
FAIL_SYMBOL = "×"
DOT = "·"
_TONE_STYLES = {
    report.Tone.PASSING: (PASS_SYMBOL, GREEN),
    report.Tone.ATTENTION: ("!", YELLOW),
    report.Tone.NEUTRAL: (DOT, DIM),
    report.Tone.FAILING: (FAIL_SYMBOL, RED),
}
_SYMBOLS = "".join(symbol for symbol, _ in _TONE_STYLES.values())
_SGR = re.compile(r"\x1b\[[0-9]+m")
_WORD = re.compile(r"[^ ]+")
_CHECK_STATES = ("pass", "inert", "warn", "refuse")


def sgr(text: str, code: int | None) -> str:
    """Apply a terminal display code to non-empty text."""
    return text if code is None or not text else f"\x1b[{code}m{text}\x1b[{_RESET}m"


def _commands(text: str, bound: CommandBound) -> Iterator[_Span]:
    end = 0
    for run in report.positioned_command_runs(text):
        if run.prefix_start < end:
            continue
        count = bound(run.words) if run.words else 0
        end = run.word_ends[count - 1] if count else run.prefix_end
        yield run.prefix_start, end


def _units(
    text: str, commands: Iterable[_Span], code: int | None,
) -> Iterator[tuple[int, int, str, bool]]:
    """Keep each command and its attached punctuation in the same wrapping unit."""

    spans = iter(commands)
    command = next(spans, None)
    end = 0
    while word := _WORD.search(text, end):
        start, end = word.span()
        offset = start
        parts: list[str] = []
        while command is not None and command[0] < end:
            left, right = command
            parts.extend((text[offset:left], sgr(text[left:right], code)))
            offset = right
            space = text.find(" ", right)
            end = len(text) if space == -1 else space
            command = next(spans, None)
        contains_command = bool(parts)
        parts.append(text[offset:end])
        yield start, end, "".join(parts), contains_command


def wrap(
    text: str, width: int, *, commands: Iterable[_Span], inline: bool, code: int | None = None,
    first_width: int | None = None,
) -> Iterator[str]:
    """Wrap by visible width, keeping the spaces between units on the same line.

    A first line narrower than the rest stays empty when its first unit does not fit.
    """

    start = end = 0
    parts: list[str] = []
    for left, right, drawn, contains_command in _units(text, commands, code):
        limit = width if first_width is None else first_width
        if right - start > limit and (parts or inline and (contains_command or first_width is not None)):
            yield "".join(parts)
            parts.clear()
            start = end = left
            first_width = None
        parts.extend((text[end:left], drawn))
        end = right
    if parts:
        yield "".join(parts)


def _labeled_lines(
    label: str, text: str, indent: str, width: int, *, commands: Iterable[_Span], code: int | None,
) -> Iterator[str]:
    hanging = indent + " " * (len(label) + 1)
    wrapped = wrap(text, width - len(hanging), commands=commands, inline=True, code=code)
    heading = indent + sgr(label, BOLD)
    first = next(wrapped, "")
    yield f"{heading} {first}" if first else heading
    yield from (hanging + line for line in wrapped)


def _format_elapsed(elapsed: float) -> str:
    minutes, seconds = divmod(int(elapsed), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes:02}m {seconds:02}s"
    if minutes:
        return f"{minutes}m {seconds:02}s"
    return f"{seconds}s"


def draw_row(
    row: report.Row, width: int, *, colour: bool, bound: CommandBound, elapsed: float | None = None,
) -> str:
    """Draw one report row and its continuation lines without a final newline."""

    width = min(width, _MAX_WIDTH)
    command_code = CYAN if colour else None
    if row.kind == "next":
        return "\n".join(_labeled_lines(
            report.NEXT_LABEL, row.command, _ROW_INDENT, width,
            commands=((0, len(row.command)),), code=command_code,
        ))
    if row.kind == "fix":
        fix = row.fix or ""
        return "\n".join(_labeled_lines(
            report.FIX_LABEL, fix, _ROW_INDENT, width,
            commands=_commands(fix, bound), code=command_code,
        ))

    tone = report.STATE_TONES[row.state]
    symbol, code = _TONE_STYLES[tone]
    emphasis = code if colour or tone is report.Tone.NEUTRAL else None
    name = row.name.ljust(_NAME_WIDTH)
    state_gap = " " * max(0, _STATE_WIDTH - len(row.state)) + _COLUMN_GAP
    header = f"{_ROW_INDENT}{sgr(symbol, emphasis)} {name}{_COLUMN_GAP}{sgr(row.state, emphasis)}"
    header_width = len(f"{_ROW_INDENT}{symbol} {name}{_COLUMN_GAP}{row.state}")
    lines = [header]
    detail_column = header_width + len(state_gap)
    # A long name that would squeeze the detail into a sliver sends it to the next line.
    wide = width >= _DEFAULT_WIDTH and width - detail_column >= _MIN_DETAIL_WIDTH
    indent = " " * detail_column if wide else _NARROW_DETAIL_INDENT

    if not wide and header_width > width:
        # The name wraps under its own first character, its state after the last word where it fits.
        hanging = " " * len(f"{_ROW_INDENT}{symbol} ")
        first, *rest = wrap(row.name, width - len(hanging), commands=(), inline=False)
        lines = [f"{_ROW_INDENT}{sgr(symbol, emphasis)} {first}", *(hanging + line for line in rest)]
        state = sgr(row.state, emphasis)
        last = rest[-1] if rest else first
        if len(hanging + last + _COLUMN_GAP + row.state) <= width:
            lines[-1] += _COLUMN_GAP + state
        else:
            lines.append(hanging + state)

    duration = "" if elapsed is None else _format_elapsed(elapsed)
    time_room = width - len(duration) - len(_COLUMN_GAP)
    time_inline = bool(duration) and header_width <= time_room
    detail = wrap(
        row.detail, width - len(indent), commands=_commands(row.detail, bound), inline=wide,
        first_width=time_room - detail_column if wide and time_inline else None,
    )
    if wide and (first := next(detail, "")):
        lines[0] += state_gap + first
    if time_inline:
        visible = len(_SGR.sub("", lines[0]))
        lines[0] += " " * (width - len(duration) - visible) + sgr(duration, DIM)
    elif duration:
        lines.append(" " * (width - len(duration)) + sgr(duration, DIM))
    lines.extend(indent + line for line in detail)

    if row.fix is not None:
        lines.extend(_labeled_lines(
            report.FIX_LABEL, row.fix, indent, width,
            commands=_commands(row.fix, bound), code=command_code,
        ))

    return "\n".join(lines)


def tone_symbol(tone: report.Tone) -> str:
    """Return the symbol for a report tone."""

    return _TONE_STYLES[tone][0]


@dataclass(frozen=True, slots=True)
class FactRow:
    """A panel row with a name, detail, and optional mark and fix."""

    tone: report.Tone | None
    name: str
    detail: str
    fix: str = ""


def draw_fact_rows(rows: Iterable[FactRow], width: int, *, colour: bool, bound: CommandBound) -> list[str]:
    """Align the rows as a group, stacking names over details in a narrow body."""

    facts = tuple(replace(row, name=report.one_line(row.name).strip()) for row in rows)
    name_indent = "  "  # exempt: one column for the mark and one for spacing
    name_width = max((len(row.name) for row in facts), default=0)
    detail_column = len(name_indent) + name_width + len(_COLUMN_GAP)
    wide = width - detail_column >= _MIN_DETAIL_WIDTH
    lines: list[str] = []
    for row in facts:
        mark = name_indent
        detail_code = None
        if row.tone is not None:
            symbol, code = _TONE_STYLES[row.tone]
            mark = sgr(symbol, code if colour or row.tone is report.Tone.NEUTRAL else None) + " "
            if colour and row.tone is report.Tone.FAILING:
                detail_code = code

        if not row.name:
            indent, prefix = name_indent, mark
        elif wide:
            indent = " " * detail_column
            padding = " " * (name_width - len(row.name)) + _COLUMN_GAP
            prefix = mark + sgr(row.name, DIM) + padding
        else:
            names = wrap(row.name, width - len(name_indent), commands=_commands(row.name, bound), inline=False)
            lines.append(mark + sgr(next(names), DIM))
            lines.extend(name_indent + sgr(name, DIM) for name in names)
            indent = prefix = _NARROW_DETAIL_INDENT

        detail = report.one_line(row.detail)
        wrapped = wrap(detail, width - len(indent), commands=_commands(detail, bound), inline=False)
        first = next(wrapped, "")
        if first or prefix.strip():
            lines.append(prefix + sgr(first, detail_code) if first else prefix.rstrip())
        lines.extend(indent + sgr(line, detail_code) for line in wrapped)
        if row.fix:
            fix = report.one_line(row.fix)
            lines.extend(_labeled_lines(
                report.FIX_LABEL, fix, indent, width,
                commands=_commands(fix, bound), code=CYAN if colour else None,
            ))
    return lines


@dataclass(frozen=True, slots=True)
class PageEntry:
    """A page's heading, firing state, and supporting text."""

    tone: report.Tone | None
    heading: str
    right: str = ""
    summary: str = ""
    runbook: str = ""


def draw_page_entry(entry: PageEntry, width: int, *, colour: bool, bound: CommandBound) -> list[str]:
    """Lay out a page inside a panel's body width."""

    prefix = ""
    if entry.tone is not None:
        symbol, code = _TONE_STYLES[entry.tone]
        emphasis = code if colour or entry.tone is report.Tone.NEUTRAL else None
        prefix = sgr(symbol, emphasis) + " "
    indent = " " * len(_SGR.sub("", prefix))
    room = width - len(indent)
    heading, summary = report.one_line(entry.heading), report.one_line(entry.summary)
    if not heading.strip():
        heading, summary = summary, ""
    wrapped = wrap(heading, room, commands=_commands(heading, bound), inline=False)
    first = next(wrapped, "")
    lines = [prefix.rstrip() if not first else prefix + sgr(first, BOLD)]
    lines.extend(indent + sgr(line, BOLD) for line in wrapped)
    if right := report.one_line(entry.right):
        gap = width - len(_SGR.sub("", lines[0])) - len(right)
        if len(lines) == 1 and gap >= len(_COLUMN_GAP):
            lines[0] += " " * gap + sgr(right, DIM)
        else:
            lines.extend(
                " " * (width - len(line)) + sgr(line, DIM) for line in wrap(right, width, commands=(), inline=False)
            )
    lines.extend(indent + line for line in wrap(summary, room, commands=_commands(summary, bound), inline=False))
    if runbook := report.one_line(entry.runbook).strip():
        label = "Runbook:"
        if max(map(len, runbook.split())) <= room - len(label) - 1:
            lines.extend(_labeled_lines(label, runbook, indent, width, commands=(), code=None))
        else:
            # A path too long to share the label's line may still fit whole under it.
            lines.append(indent + sgr(label, BOLD))
            lines.extend(indent + line for line in wrap(runbook, room, commands=(), inline=False))
    return lines


def draw_closing_line(
    line: str, exit_code: int, symbol: str, tone: report.Tone, width: int, *, colour: bool,
) -> str:
    """Draw the result whole and move the exit code down when it needs room."""

    width = min(width, _MAX_WIDTH)
    right = f"exit {exit_code}"
    gap = width - len(symbol) - 1 - len(line) - len(right)
    separator = " " * gap if gap >= len(_COLUMN_GAP) else "\n" + " " * (width - len(right))
    mark = sgr(symbol, _TONE_STYLES[tone][1] if colour else None)
    return f"{mark} {line}{separator}{sgr(right, DIM)}"


def panel_body_width(width: int) -> int:
    """Return the columns available inside the panel's edges and padding."""

    return min(width, _MAX_WIDTH) - _PANEL_MARGIN


def panel_text_widths(width: int) -> tuple[int, int]:
    """Return the columns available to the title on the top edge and to the body."""
    return min(width, _MAX_WIDTH) - _PANEL_TITLE_MARGIN, panel_body_width(width)


def draw_panel(
    title: str, right: str, body: Iterable[str], width: int, tone: report.Tone | None = None, *, colour: bool,
) -> str:
    """Frame a title and body, moving the right text to the bottom when the top is full."""

    width = min(width, _MAX_WIDTH)
    rule_width = width - 2
    if width < _MIN_PANEL_WIDTH or len(right) + 4 > rule_width:
        raise ValueError("The terminal is too narrow for the panel.")
    if not (title + right).isprintable():
        raise ValueError("The panel's edge text holds a control character.")
    title_width, body_width = panel_text_widths(width)
    edge = (CYAN if tone is None else _TONE_STYLES[tone][1]) if colour else None
    heading = BOLD if edge is None or tone in (None, report.Tone.NEUTRAL) else edge
    right_field = f" {sgr(right, DIM)} {sgr(_HORIZONTAL, edge)}" if right else ""
    right_width = len(right) + 3 if right else 0

    top = sgr(_TOP_LEFT, edge)
    top_room = rule_width
    title_lines: list[str] = []
    if len(title) <= title_width:
        top += f"{sgr(_HORIZONTAL, edge)} {sgr(title, heading)} "
        top_room -= len(title) + 3
        if right_width < top_room:
            top += sgr(_HORIZONTAL * (top_room - right_width), edge) + right_field
            top_room = right_width = 0
            right_field = ""
    else:
        title_lines.extend(sgr(line, heading) for line in wrap(title, body_width, commands=(), inline=False))
    top += sgr(_HORIZONTAL * top_room + _TOP_RIGHT, edge)

    lines = [top]
    side = sgr(_VERTICAL, edge)
    for line in (*title_lines, *body):
        padding = body_width - len(_SGR.sub("", line))
        line_end = f"{' ' * padding} {side}" if padding >= 0 else ""
        lines.append(f"{side} {line}{line_end}")
    bottom = sgr(_BOTTOM_LEFT + _HORIZONTAL * (rule_width - right_width), edge)
    lines.append(bottom + right_field + sgr(_BOTTOM_RIGHT, edge))
    return "\n".join(lines)


def can_encode(stream: TextIO, text: str) -> bool:
    """Check whether the stream's encoding supports the text."""
    try:
        encoding = stream.encoding
        if encoding is None:
            return False
        text.encode(encoding)
    except (LookupError, OSError, ValueError):
        return False
    return True


def can_style(stream: TextIO, environment: Mapping[str, str]) -> bool:
    """Check whether the stream is a terminal eligible for styled output."""
    if environment.get("TERM") == "dumb":
        return False
    try:
        if stream.closed or not stream.isatty():
            return False
    except (OSError, ValueError):
        return False
    return can_encode(stream, "".join((
        _SYMBOLS, _BAR_FILLED, _BAR_EMPTY, "→",
        _TOP_LEFT, _TOP_RIGHT, _BOTTOM_LEFT, _BOTTOM_RIGHT, _HORIZONTAL, _VERTICAL,
    )))


def use_colour(environment: Mapping[str, str]) -> bool:
    """Allow colour unless NO_COLOR is non-empty."""
    return not environment.get("NO_COLOR")


class Window(NamedTuple):
    """The columns and rows available on a terminal."""

    columns: int
    rows: int


def terminal_window(stream: TextIO) -> Window:
    """Read the stream's window, supplying defaults for unavailable dimensions."""
    try:
        size = os.get_terminal_size(stream.fileno())
    except (AttributeError, OSError, TypeError, ValueError):
        return Window(_DEFAULT_WIDTH, _DEFAULT_ROWS)
    return Window(
        size.columns if size.columns > 0 else _DEFAULT_WIDTH,
        size.lines if size.lines > 0 else _DEFAULT_ROWS,
    )


def _terminal_width(stream: TextIO) -> int:
    return terminal_window(stream).columns


class _Screen:
    """The terminal the two writers share: its lock, its live run, its unfinished lines, and its plain copy."""

    def __init__(self, copier: Callable[[str], None] | None) -> None:
        self.lock = RLock()
        self.copier = copier
        self.run: LiveRun | None = None
        self.fragments: list[LineWriter] = []


class _CopyingWriter(io.TextIOBase):
    """Wrap a stream and copy the text written to it."""

    def __init__(self, stream: TextIO, *, screen: _Screen) -> None:
        super().__init__()
        self._stream = stream
        self._screen = screen
        self._left = False

    # TextIOBase exposes read-only descriptors for these two attributes at runtime.
    @property
    def encoding(self) -> str:  # type: ignore[override]
        return self._stream.encoding

    @property
    def errors(self) -> str | None:  # type: ignore[override]
        return self._stream.errors

    @property
    def closed(self) -> bool:
        return self._left or self._stream.closed

    def isatty(self) -> bool:
        return self._stream.isatty()

    def fileno(self) -> int:
        return self._stream.fileno()

    def writable(self) -> bool:
        return self._stream.writable()

    def write(self, text: str, /) -> int:
        with self._screen.lock:
            if self.closed:
                raise ValueError("I/O operation on closed file.")
            if self._screen.copier is not None:
                self._screen.copier(text)
            return self._write_text(text)

    def _write_text(self, text: str) -> int:
        return self._stream.write(text)

    def _write_fragment(self) -> None:
        """Write any buffered text before flushing or closing."""

    def _stop_live_line(self) -> None:
        """Stop the live line if this writer owns it."""

    def flush(self) -> None:
        with self._screen.lock:
            if self.closed:
                raise ValueError("I/O operation on closed file.")
            self._write_fragment()
            self._stream.flush()

    def close(self) -> None:
        with self._screen.lock:
            if not self.closed:
                try:
                    self._stop_live_line()
                    self._write_fragment()
                finally:
                    self._stream.close()

    def leave(self) -> None:
        """Drain the wrapper and release the stream to its caller."""

        with self._screen.lock:
            try:
                self._stop_live_line()
                if not self.closed:
                    self.flush()
            finally:
                # TextIOBase finalization sees a closed wrapper and leaves the stream open.
                self._left = True


class LineWriter(_CopyingWriter):
    """Wrap a terminal stream for the duration of a command."""

    def __init__(
        self, stream: TextIO, *, colour: bool, bound: CommandBound, screen: _Screen,
    ) -> None:
        super().__init__(stream, screen=screen)
        self._colour = colour
        self._bound = bound
        self._pending = ""

    def _write_line(self, line: str, run: LiveRun | None) -> bool:
        """Draw and write one line, returning whether it reached the stream."""

        drawn = line
        folded = None
        continued = self in self._screen.fragments
        if not continued:
            try:
                if run is not None and run._writer is self:
                    run._note_stage_refusal(line)
                row = report.read_row(line)
                if run is not None and run._writer is self and run._fold_line(line, row):
                    return False
                if row is not None:
                    elapsed, refused = None, False
                    if run is not None and run._writer is self:
                        if row.kind == "next" and run._hold_next(row, line):
                            return False
                        elapsed, refused, folded = run._finish_stage(row)
                    display = replace(row, detail="refused, below", fix=None) if refused else row
                    if folded is not None:
                        display = replace(display, detail=folded.detail(refused))
                    drawn = draw_row(
                        display,
                        _terminal_width(self._stream), colour=self._colour, bound=self._bound, elapsed=elapsed,
                    )
                    if run is not None and refused:
                        # Held before the short row is written, so an interrupt between them loses nothing.
                        run._refusals.append((row, line))
            except Exception:  # noqa: BLE001  # a display fault leaves the plain line available
                if run is not None:
                    run._release_fold(folded)
        if run is not None:
            run._erase()
        self._stream.write(drawn + "\n")
        if continued:
            self._screen.fragments.remove(self)
        return True

    def _write_text(self, text: str) -> int:
        *lines, tail = text.split("\n")
        run = self._screen.run
        wrote = False
        for line in lines:
            line, self._pending = self._pending + line, ""
            if self._write_line(line, run):
                wrote = True
        if wrote and run is not None:
            self._stream.flush()
            run.tick()
        self._pending += tail
        return len(text)

    def _write_fragment(self) -> None:
        if self._pending:
            if self._screen.run is not None:
                self._screen.run._erase()
            fragment, self._pending = self._pending, ""
            if self not in self._screen.fragments:
                self._screen.fragments.append(self)
            self._stream.write(fragment)

    def _stop_live_line(self) -> None:
        run = self._screen.run
        if run is not None and run._writer is self:
            run._stop.set()
            run._erase()


def styled_stdout() -> LineWriter | None:
    """Return stdout's writer when the command is using styled output."""

    stdout = sys.stdout
    return stdout if isinstance(stdout, LineWriter) and not stdout.closed else None


def draw_block(plain: tuple[str, ...], draw: Callable[[int, bool, CommandBound], str]) -> None:
    """Finish the live stage and write one complete block, with plain lines as fallback."""

    text = "\n".join(plain) + "\n"
    writer = styled_stdout()
    if writer is None:
        sys.stdout.write(text)
        return
    screen = writer._screen
    with screen.lock:
        if screen.copier is not None:
            screen.copier(text)
        if screen.run is not None:
            screen.run._end_stage()
        if not any(report._LINE_CONTROL.search(line) for line in plain):
            with suppress(Exception):  # a drawing fault leaves the plain block available
                text = draw(_terminal_width(writer._stream), writer._colour, writer._bound) + "\n"
        # Unfinished text keeps its place above the block, on a line of its own.
        for fragment in dict.fromkeys((*screen.fragments, writer)):
            if not fragment.closed:
                fragment._write_fragment()
                if fragment in screen.fragments:
                    fragment._stream.write("\n")
                    fragment._stream.flush()
                    screen.fragments.remove(fragment)
        writer._stream.write(text)
        writer._stream.flush()


def _spinner(elapsed: float) -> str:
    return _SPINNER[int(elapsed * _REDRAW_HZ) % len(_SPINNER)]


def _live_line(name: str, done: int, total: int, elapsed: float, width: int, *, colour: bool) -> str:
    """Draw the stage under way in the row's columns, giving up the bar first and then the name."""

    accent = CYAN if colour else None
    spinner = _spinner(elapsed)
    figures = f"{done}/{total}{_COLUMN_GAP}{_format_elapsed(elapsed)}"
    room = width - len(f"{_ROW_INDENT}{spinner} {_COLUMN_GAP}{figures}")
    if room < 1:
        return f"{_ROW_INDENT}{spinner} {figures}"[:max(0, width)].rstrip()
    padded = name.ljust(_NAME_WIDTH)
    bar = ""
    cells = min(_MAX_BAR_WIDTH, room - len(padded) - len(_COLUMN_GAP))
    if cells >= _MIN_BAR_WIDTH:
        filled = cells * done // total
        bar = sgr(_BAR_FILLED * filled, accent) + sgr(_BAR_EMPTY * (cells - filled), DIM) + _COLUMN_GAP
    shown = padded if len(padded) <= room else name[:room]
    return f"{_ROW_INDENT}{sgr(spinner, accent)} {shown}{_COLUMN_GAP}{bar}{sgr(figures, DIM)}"


def _next_step_parts(command: str) -> Iterator[str]:
    """Read a chain of next steps joined before each subsequent command."""

    joint = ", then "
    start = 0
    for run in report.positioned_command_runs(command):
        end = run.prefix_start - len(joint)
        if end > start and command.startswith(joint, end):
            yield command[start:end]
            start = run.prefix_start
    yield command[start:]


def _whole_command(text: str) -> bool:
    runs = report.positioned_command_runs(text)
    return (
        len(runs) == 1 and runs[0].prefix_start == 0
        and bool(runs[0].word_ends) and runs[0].word_ends[-1] == len(text)
    )


class _NextStep(NamedTuple):
    command: str
    line: str
    prose: bool = False


def _stage_opening(line: str) -> tuple[str, str] | None:
    """Read a stage name and state even when its detail contains control characters."""

    header, separator, _ = line.partition(" — ")
    name, colon, state = header.rpartition(": ")
    if separator and colon and name and not name[0].isspace() and not report._LINE_CONTROL.search(header):
        return name, state
    return None


@dataclass(frozen=True, slots=True)
class Fold:
    """The summary label and command path for a set of checks."""

    summary_label: str
    command_path: str


@dataclass(slots=True)
class _CheckFold:
    spec: Fold
    counts: dict[str, int] = field(default_factory=dict)
    held: list[str] = field(default_factory=list)
    summarized: bool = False

    def take(self, line: str, row: report.Row | None) -> bool:
        if self.summarized:
            return False
        if line.startswith(self.spec.summary_label):
            self.summarized = bool(self.counts)
            return self.summarized
        if row is None:
            opening = _stage_opening(line)
            state = opening[1] if opening is not None else ""
        else:
            state = row.state if row.kind == "stage" else ""
        if state not in _CHECK_STATES:
            return False
        self.counts[state] = self.counts.get(state, 0) + 1
        if row is not None and state in ("pass", "inert"):
            self.held.append(line)
            return True
        return False

    def detail(self, refused: bool) -> str:
        count = sum(self.counts.values())
        noun = "check" if count == 1 else "checks"
        states = ", ".join(f"{self.counts[state]} {state}" for state in _CHECK_STATES if state in self.counts)
        ending = "refused, below" if refused else f"{report.command(self.spec.command_path)} lists them"
        return f"{count} {noun}: {states} {DOT} {ending}"


@dataclass(frozen=True, slots=True)
class _Nested:
    omit_next: tuple[str, ...]
    fold: _CheckFold | None


class LiveRun:
    """One command's progress on the styled stdout; without a writer it does nothing."""

    def __init__(
        self, writer: LineWriter | None, command: str, outcome: str | None, stages: tuple[str, ...],
        *, clock: Callable[[], float], threaded: bool,
    ) -> None:
        self.command = command
        self.outcome = outcome
        self.exit_code: int | None = None
        self._writer = writer
        self._clock = clock
        self._threaded = threaded
        self._stages = stages
        self._stage: str | None = None
        self._stage_declared = False
        self._next_place = 0
        self._last_stage: str | None = None
        self._stage_refused = False
        self._run_started = clock()
        self._stage_started = 0.0
        self._nested: _Nested | None = None
        self._folded: _CheckFold | None = None
        self._done = 0
        self._visible = False
        self._refusals: list[tuple[report.Row, str]] = []
        self._next_steps: list[_NextStep] = []
        self._stop = Event()
        self._thread: Thread | None = None

    @classmethod
    def inert(cls, command: str) -> LiveRun:
        """Return a run that leaves the caller's streams alone."""

        return cls(None, command, None, (), clock=time.monotonic, threaded=False)

    @property
    def drawing(self) -> bool:
        """Return whether the run has a terminal writer."""

        return self._writer is not None

    @contextmanager
    def nested(self, *, omit_next: str = "", fold: Fold | None = None) -> Iterator[None]:
        """Keep the parent stage open while a nested command prints its output."""

        writer = self._writer
        if writer is None:
            yield
            return
        previous = self._nested
        folding = _CheckFold(fold) if fold is not None and self._stage is not None else None
        try:
            with writer._screen.lock:
                self._nested = _Nested(tuple(omit_next.split()), folding)
            yield
        finally:
            with writer._screen.lock:
                self._nested = previous
                if folding is not None:
                    if folding.summarized:
                        self._release_fold(self._folded)
                        self._folded = folding
                    else:
                        self._release_fold(folding)

    def heading(self, title: str) -> None:
        """Draw a ruled heading above the stage line."""

        writer = self._writer
        if writer is None:
            return
        screen = writer._screen
        with screen.lock, suppress(Exception):  # a display fault leaves the heading out
            if screen.run is not self or screen.fragments or not title.isprintable():
                return
            width = min(_terminal_width(writer._stream), _MAX_WIDTH)
            edge = _HORIZONTAL * 2
            room = width - len(edge) - len(title) - 2
            if room > 0:
                text = f"{sgr(edge, DIM)} {sgr(title, BOLD)} {sgr(_HORIZONTAL * room, DIM)}"
            else:
                text = "\n".join(sgr(line, BOLD) for line in wrap(title, width, commands=(), inline=False))
            self._erase()
            if self._visible:
                return
            writer._stream.write(text + "\n")
            writer._stream.flush()
            self.tick()

    def finish(self, exit_code: int, *, stopped_at: str | None = None) -> int:
        """Record the command's result and return its exit code.

        ``stopped_at`` names a step after the last stage that stopped a run whose stages all passed.
        """

        if self._writer is not None:
            self.exit_code = exit_code
            if stopped_at is not None and self._last_stage is not None and not self._stage_refused:
                self._last_stage = stopped_at
        return exit_code

    def _start_stage(self, name: str) -> None:
        writer = self._writer
        if writer is None:
            return
        with writer._screen.lock:
            if writer._screen.run is not self or self._nested is not None:
                return
            self._release_fold(self._folded)
            self._folded = None
            self._stage_started = self._clock()
            self._stage = name
            try:
                place = self._stages.index(name, self._next_place)
            except ValueError:
                self._stage_declared = False
            else:
                self._stage_declared = True
                self._next_place = place + 1
                if not self._stage_refused:
                    self._last_stage = name
                    self._done = place
            self.tick()
            if self._threaded and self._thread is None and not self._stop.is_set():
                try:
                    self._thread = Thread(target=self._redraw, daemon=True)
                    self._thread.start()
                except Exception:  # noqa: BLE001  # a failed start leaves the stage running
                    self._stop.set()
                    self._erase()

    def _note_stage_refusal(self, line: str) -> None:
        if self._stage_refused or self._nested is not None or not self._stage_declared:
            return
        if opening := _stage_opening(line):
            name, state = opening
            if name == self._stage and report.STATE_TONES.get(state) is report.Tone.FAILING:
                self._stage_refused = True

    def _fold_line(self, line: str, row: report.Row | None) -> bool:
        return self._nested is not None and self._nested.fold is not None and self._nested.fold.take(line, row)

    def _finish_stage(self, row: report.Row) -> tuple[float | None, bool, _CheckFold | None]:
        if self._nested is not None or row.kind != "stage" or row.name != self._stage:
            return None, False, None
        self._stage = None
        tone = report.STATE_TONES[row.state]
        if not self._stage_refused and self._stage_declared and tone is report.Tone.PASSING:
            self._done += 1
        refused = self.outcome is not None and self._stage_declared and tone is report.Tone.FAILING
        elapsed = self._clock() - self._stage_started
        folded, self._folded = self._folded, None
        if not refused and tone is report.Tone.FAILING:
            self._release_fold(folded)
            folded = None
        return elapsed, refused, folded

    def _release_fold(self, fold: _CheckFold | None) -> None:
        writer = self._writer
        if writer is None or fold is None or not fold.held:
            return
        with self.nested(), suppress(Exception):  # replay under the screen lock without timing the rows
            for line in fold.held:
                writer._write_line(line, self)
            writer._stream.flush()
            self.tick()

    def _hold_next(self, row: report.Row, line: str) -> bool:
        if self._nested is None:
            if self.outcome is None:
                return False
            self._next_steps.append(_NextStep(row.command, line))
        else:
            for step in _next_step_parts(row.command):
                whole = _whole_command(step)
                if whole and self._nested.omit_next and report.command_runs(step) == (self._nested.omit_next,):
                    continue
                plain = report.write_row(replace(row, command=step))
                self._next_steps.append(_NextStep(step, plain, prose=not whole))
        return True

    def _end_stage(self) -> None:
        """Clear a stage under the screen lock."""

        self._stage = None
        self._erase()

    def _redraw(self) -> None:
        while not self._stop.wait(1 / _REDRAW_HZ):
            self.tick()

    def tick(self) -> None:
        """Draw the current frame when the screen has room for it."""

        writer = self._writer
        if writer is None:
            return
        screen = writer._screen
        with screen.lock:
            if screen.run is not self or self._stop.is_set() or screen.fragments or self._stage is None:
                return
            try:
                width = min(_terminal_width(writer._stream), _MAX_WIDTH) - 1
                frame = _live_line(
                    self._stage, self._done, len(self._stages), self._clock() - self._stage_started, width,
                    colour=writer._colour,
                )
                if frame or self._visible:
                    line = (_ERASE_LINE if self._visible else "") + frame
                    self._visible = True
                    writer._stream.write(line)
                    writer._stream.flush()
                    self._visible = bool(frame)
            except Exception:  # noqa: BLE001  # a drawing fault stops the redraws
                self._stop.set()
                self._erase()

    def _erase(self) -> None:
        if self._visible and self._writer is not None:
            try:
                # The other stream may write next, so the erase must reach the terminal first.
                self._writer._stream.write(_ERASE_LINE)
                self._writer._stream.flush()
                self._visible = False
            except Exception:  # noqa: BLE001  # the terminal may already have closed
                self._stop.set()

    def _panel_body(self, width: int, writer: LineWriter) -> list[str]:
        """Wrap the held refusals and next steps within the panel's edges."""

        body: list[str] = []
        code = CYAN if writer._colour else None
        for row, _ in self._refusals:
            part = list(wrap(row.detail, width, commands=_commands(row.detail, writer._bound), inline=False))
            if row.fix:
                if part:
                    part.append("")
                part.extend(_labeled_lines(
                    report.FIX_LABEL, row.fix, "", width, commands=_commands(row.fix, writer._bound), code=code,
                ))
            if part:
                if body:
                    body.append("")
                body.extend(part)
        if body and self._next_steps:
            body.append("")
        for step in self._next_steps:
            commands: Iterable[_Span] = ((0, len(step.command)),)
            if step.prose:
                room = width - len(report.NEXT_LABEL) - 1
                commands = tuple(
                    (start, end) for start, end in _commands(step.command, writer._bound) if end - start <= room
                )
            body.extend(_labeled_lines(
                report.NEXT_LABEL, step.command, "", width, commands=commands, code=code,
            ))
        return body

    def _write_verdict(self, writer: LineWriter) -> None:
        """Write the closing panel or restore held output as plain lines."""

        held = [line for _, line in self._refusals] + [step.line for step in self._next_steps]
        show_panel = self.outcome is not None and self._last_stage is not None and (
            self.exit_code is not None or bool(self._refusals)
        )
        if not held and not show_panel:
            return
        stream = writer._stream
        shown = False
        try:
            with suppress(Exception):  # the original lines survive a display fault
                if fragments := writer._screen.fragments:
                    for fragment in fragments:
                        fragment.flush()
                    stream.write("\n")
                if show_panel:
                    tone = report.Tone.PASSING if self.exit_code == 0 else report.Tone.FAILING
                    symbol, _ = _TONE_STYLES[tone]
                    if self.exit_code == 0:
                        elapsed = _format_elapsed(self._clock() - self._run_started)
                        title = f"{symbol} {self.outcome} in {elapsed}"
                    else:
                        title = f"{symbol} {self.command} stopped at {self._last_stage}"
                    right = "" if self.exit_code is None else f"exit {self.exit_code}"
                    width = _terminal_width(stream)
                    _, body_width = panel_text_widths(width)
                    body = self._panel_body(body_width, writer)
                    panel = draw_panel(title, right, body, width, tone, colour=writer._colour)
                    stream.write(panel + "\n")
                    stream.flush()
                    shown = True
        finally:
            self._last_stage = None
            self._refusals.clear()
            self._next_steps.clear()
            if held and not shown:
                for line in held:
                    with suppress(Exception):
                        stream.write(line + "\n")
                with suppress(Exception):
                    stream.flush()

    def _detach(self) -> None:
        """Release the screen and finish its output before another writer can use it."""

        if self._writer is not None:
            screen = self._writer._screen
            with screen.lock:
                if screen.run is self:
                    screen.run = None
                self._release_fold(self._folded)
                self._folded = None
                self._erase()
                self._write_verdict(self._writer)

    def _leave(self) -> None:
        try:
            self._stop.set()
            self._detach()
        except KeyboardInterrupt:
            self.exit_code = None
            self._stop.set()
            self._detach()
            raise
        finally:
            if self._thread is not None:
                # An interrupt can arrive after creating the thread and before starting it.
                with suppress(RuntimeError):
                    self._thread.join(timeout=_JOIN_TIMEOUT)


def print_stage_update(result: report.StageResult) -> None:
    """Print an untimed row without ending the stage under way."""

    stdout = sys.stdout
    if isinstance(stdout, LineWriter):
        with stdout._screen.lock:
            run = stdout._screen.run
            if run is not None and run._writer is stdout:
                with run.nested():
                    report.print_stage(result)
                return
    report.print_stage(result)


@contextmanager
def live_run(
    command: str, outcome: str | None = None, stages: tuple[str, ...] = (), *,
    enabled: bool = True, clock: Callable[[], float] = time.monotonic, threaded: bool = True,
) -> Iterator[LiveRun]:
    """Show stage progress on the current styled stdout for one command."""

    writer = styled_stdout() if enabled else None
    run = LiveRun(writer, command, outcome, stages, clock=clock, threaded=threaded)
    if writer is None:
        yield run
        return
    try:
        with writer._screen.lock:
            writer._screen.run = run
        with report.observe_stages(run._start_stage):
            yield run
    except BaseException:
        run.exit_code = None
        raise
    finally:
        run._leave()


def spinner_wait[T](
    stream: TextIO, work: Callable[[], T], label: str, *, timeout: float, colour: bool,
) -> T | None:
    """Show a spinner while waiting for work on a daemon thread."""

    done = Event()
    started = time.monotonic()
    deadline = started + timeout
    result: T | None = None

    def run() -> None:
        nonlocal result
        try:
            value = work()
            if time.monotonic() <= deadline:
                result = value
        except BaseException:  # noqa: BLE001  # a failed worker reports no result and writes nothing
            pass
        finally:
            done.set()

    try:
        try:
            Thread(target=run, daemon=True).start()
        except Exception:  # noqa: BLE001  # the read could not start
            return None

        while not done.is_set():
            now = time.monotonic()
            if now >= deadline:
                break
            try:
                width = _terminal_width(stream) - 1
                spinner = _spinner(now - started)
                room = width - len(_ROW_INDENT) - len(spinner) - 1
                if room > 0:
                    frame = f"{_ROW_INDENT}{sgr(spinner, CYAN if colour else None)} {sgr(label[:room], DIM)}"
                else:
                    frame = f"{_ROW_INDENT}{spinner}"[:width].rstrip()
                stream.write(_ERASE_LINE + frame)
                stream.flush()
            except Exception:  # noqa: BLE001  # a drawing fault cannot interrupt the read
                done.wait(max(0, deadline - time.monotonic()))
                break
            done.wait(max(0, min(1 / _REDRAW_HZ, deadline - time.monotonic())))
        return result
    finally:
        with suppress(Exception):  # the terminal may already have closed
            stream.write(_ERASE_LINE)
            stream.flush()


@contextmanager
def styled_output(
    *, plain: bool, environment: Mapping[str, str], foreign_stdout: bool, bound: CommandBound,
    copier: Callable[[str], None] | None = None,
) -> Iterator[None]:
    """Style each eligible stream and copy output while a command runs."""

    stdout, stderr = sys.stdout, sys.stderr
    try:
        with ExitStack() as writers:
            if not plain or copier is not None:
                colour = not plain and use_colour(environment)
                screen = _Screen(copier)
                for name, stream in (("stdout", stdout), ("stderr", stderr)):
                    if stream is None:
                        continue
                    if not plain and (name != "stdout" or not foreign_stdout) and can_style(stream, environment):
                        writer: _CopyingWriter = LineWriter(stream, colour=colour, bound=bound, screen=screen)
                    elif copier is not None:
                        writer = _CopyingWriter(stream, screen=screen)
                    else:
                        continue
                    writers.callback(writer.leave)
                    setattr(sys, name, writer)
            yield
    finally:
        sys.stdout, sys.stderr = stdout, stderr
