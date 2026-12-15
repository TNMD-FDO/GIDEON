"""Draw operator report rows and write them through line-buffered terminal streams.

Text wraps at spaces. Commands from other programs wrap as part of the prose.
"""

import io
import os
import re
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from threading import RLock
from typing import TextIO

from gideon.host import report

type CommandBound = Callable[[tuple[str, ...]], int]
type _Span = tuple[int, int]

# exempt: display columns for the default terminal and the readable maximum,
# the longest provision step name, the state field, the least room a detail
# keeps beside them, and the row's spacing.
_DEFAULT_WIDTH = 80
_MAX_WIDTH = 100
_NAME_WIDTH = 19
_STATE_WIDTH = 8
_MIN_DETAIL_WIDTH = 30
_ROW_INDENT = "  "
_COLUMN_GAP = "  "
_NARROW_DETAIL_INDENT = "    "

# exempt: terminal display codes for reset, emphasis, and base foregrounds.
_RESET = 0
_BOLD = 1
_DIM = 2
_CYAN = 36
_TONE_STYLES = {
    report.Tone.PASSING: ("√", 32),
    report.Tone.ATTENTION: ("!", 33),
    report.Tone.NEUTRAL: ("·", _DIM),
    report.Tone.FAILING: ("×", 31),
}
_SYMBOLS = "".join(symbol for symbol, _ in _TONE_STYLES.values())
_WORD = re.compile(r"[^ ]+")


def _sgr(text: str, code: int | None) -> str:
    return text if code is None else f"\x1b[{code}m{text}\x1b[{_RESET}m"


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
            parts.extend((text[offset:left], _sgr(text[left:right], code)))
            offset = right
            space = text.find(" ", right)
            end = len(text) if space == -1 else space
            command = next(spans, None)
        contains_command = bool(parts)
        parts.append(text[offset:end])
        yield start, end, "".join(parts), contains_command


def _wrap(
    text: str, width: int, *, commands: Iterable[_Span], inline: bool, code: int | None = None,
) -> Iterator[str]:
    """Wrap by visible width, keeping the spaces between units on the same line."""

    start = end = 0
    parts: list[str] = []
    for left, right, drawn, contains_command in _units(text, commands, code):
        if right - start > width and (parts or inline and contains_command):
            yield "".join(parts)
            parts.clear()
            start = end = left
        parts.extend((text[end:left], drawn))
        end = right
    if parts:
        yield "".join(parts)


def _labeled_lines(
    label: str, text: str, indent: str, width: int, *, commands: Iterable[_Span], code: int | None,
) -> Iterator[str]:
    hanging = indent + " " * (len(label) + 1)
    wrapped = _wrap(text, width - len(hanging), commands=commands, inline=True, code=code)
    heading = indent + _sgr(label, _BOLD)
    first = next(wrapped, "")
    yield f"{heading} {first}" if first else heading
    yield from (hanging + line for line in wrapped)


def draw_row(row: report.Row, width: int, *, colour: bool, bound: CommandBound) -> str:
    """Draw one report row and its continuation lines without a final newline."""

    width = min(width, _MAX_WIDTH)
    command_code = _CYAN if colour else None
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
    header = f"{_ROW_INDENT}{_sgr(symbol, emphasis)} {name}{_COLUMN_GAP}{_sgr(row.state, emphasis)}"
    lines = [header]
    detail_column = len(f"{_ROW_INDENT}{symbol} {name}{_COLUMN_GAP}{row.state}{state_gap}")
    # A long name that would squeeze the detail into a sliver sends it to the next line.
    wide = width >= _DEFAULT_WIDTH and width - detail_column >= _MIN_DETAIL_WIDTH
    indent = " " * detail_column if wide else _NARROW_DETAIL_INDENT

    if not wide and len(f"{_ROW_INDENT}{symbol} {name}{_COLUMN_GAP}{row.state}") > width:
        # The name wraps under its own first character, its state after the last word where it fits.
        hanging = " " * len(f"{_ROW_INDENT}{symbol} ")
        first, *rest = _wrap(row.name, width - len(hanging), commands=(), inline=False)
        lines = [f"{_ROW_INDENT}{_sgr(symbol, emphasis)} {first}", *(hanging + line for line in rest)]
        state = _sgr(row.state, emphasis)
        last = rest[-1] if rest else first
        if len(hanging + last + _COLUMN_GAP + row.state) <= width:
            lines[-1] += _COLUMN_GAP + state
        else:
            lines.append(hanging + state)

    detail = _wrap(row.detail, width - len(indent), commands=_commands(row.detail, bound), inline=wide)
    if wide and (first := next(detail, "")):
        lines[0] += state_gap + first
    lines.extend(indent + line for line in detail)

    if row.fix is not None:
        lines.extend(_labeled_lines(
            report.FIX_LABEL, row.fix, indent, width,
            commands=_commands(row.fix, bound), code=command_code,
        ))

    return "\n".join(lines)


def _can_style(stream: TextIO) -> bool:
    try:
        if stream.closed or not stream.isatty() or stream.encoding is None:
            return False
        _SYMBOLS.encode(stream.encoding)
    except (LookupError, OSError, ValueError):
        return False
    return True


def _terminal_width(stream: TextIO) -> int:
    try:
        columns = os.get_terminal_size(stream.fileno()).columns
    except (AttributeError, OSError, TypeError, ValueError):
        return _DEFAULT_WIDTH
    return columns if columns > 0 else _DEFAULT_WIDTH


class LineWriter(io.TextIOBase):
    """Wrap a terminal stream for the duration of a command."""

    def __init__(self, stream: TextIO, *, colour: bool, bound: CommandBound) -> None:
        super().__init__()
        self._stream = stream
        self._colour = colour
        self._bound = bound
        self._lock = RLock()
        self._pending = ""
        self._continued = False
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

    def _draw_line(self, line: str) -> str:
        try:
            row = report.read_row(line)
            if row is not None:
                return draw_row(row, _terminal_width(self._stream), colour=self._colour, bound=self._bound)
        except Exception:  # noqa: BLE001  # a display fault leaves the plain line available
            pass
        return line

    def write(self, text: str, /) -> int:
        with self._lock:
            if self.closed:
                raise ValueError("I/O operation on closed file.")
            *lines, tail = text.split("\n")
            for line in lines:
                line, self._pending = self._pending + line, ""
                continued, self._continued = self._continued, False
                self._stream.write((line if continued else self._draw_line(line)) + "\n")
            self._pending += tail
            return len(text)

    def _write_fragment(self) -> None:
        if self._pending:
            fragment, self._pending = self._pending, ""
            self._continued = True
            self._stream.write(fragment)

    def flush(self) -> None:
        with self._lock:
            if self.closed:
                raise ValueError("I/O operation on closed file.")
            self._write_fragment()
            self._stream.flush()

    def close(self) -> None:
        with self._lock:
            if not self.closed:
                try:
                    self._write_fragment()
                finally:
                    self._stream.close()

    def leave(self) -> None:
        """Drain the wrapper and release the terminal stream to its caller."""

        with self._lock:
            try:
                if not self.closed:
                    self.flush()
            finally:
                # TextIOBase finalization sees a closed wrapper and leaves the terminal open.
                self._left = True


@contextmanager
def styled_output(
    *, plain: bool, environment: Mapping[str, str], foreign_stdout: bool, bound: CommandBound,
) -> Iterator[None]:
    """Style each eligible stream while a command runs."""

    stdout, stderr = sys.stdout, sys.stderr
    try:
        with ExitStack() as writers:
            if not plain and environment.get("TERM") != "dumb":
                colour = not environment.get("NO_COLOR")
                for name, stream in (("stdout", stdout), ("stderr", stderr)):
                    if name == "stdout" and foreign_stdout:
                        continue
                    if stream is not None and _can_style(stream):
                        writer = LineWriter(stream, colour=colour, bound=bound)
                        writers.callback(writer.leave)
                        setattr(sys, name, writer)
            yield
    finally:
        sys.stdout, sys.stderr = stdout, stderr
