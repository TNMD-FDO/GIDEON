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
from dataclasses import replace
from threading import Event, RLock, Thread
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

# exempt: live display cadence, shutdown bound, and the bar's cell limits.
_REDRAW_HZ = 10
_JOIN_TIMEOUT = 1.0
_MAX_BAR_WIDTH = 28
_MIN_BAR_WIDTH = 3
_SPINNER = "|/-\\"
_BAR_FILLED = "█"
_BAR_EMPTY = "░"
_ERASE_LINE = "\r\x1b[K"

# exempt: the panel's readable minimum and the columns its edges and padding take.
_MIN_PANEL_WIDTH = 20
_PANEL_MARGIN = 4
_TOP_LEFT, _TOP_RIGHT, _BOTTOM_LEFT, _BOTTOM_RIGHT, _HORIZONTAL, _VERTICAL = "┌┐└┘─│"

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
_SGR = re.compile(r"\x1b\[[0-9]+m")
_WORD = re.compile(r"[^ ]+")


def _sgr(text: str, code: int | None) -> str:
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
    wrapped = _wrap(text, width - len(hanging), commands=commands, inline=True, code=code)
    heading = indent + _sgr(label, _BOLD)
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
    header_width = len(f"{_ROW_INDENT}{symbol} {name}{_COLUMN_GAP}{row.state}")
    lines = [header]
    detail_column = header_width + len(state_gap)
    # A long name that would squeeze the detail into a sliver sends it to the next line.
    wide = width >= _DEFAULT_WIDTH and width - detail_column >= _MIN_DETAIL_WIDTH
    indent = " " * detail_column if wide else _NARROW_DETAIL_INDENT

    if not wide and header_width > width:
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

    duration = "" if elapsed is None else _format_elapsed(elapsed)
    time_room = width - len(duration) - len(_COLUMN_GAP)
    time_inline = bool(duration) and header_width <= time_room
    detail = _wrap(
        row.detail, width - len(indent), commands=_commands(row.detail, bound), inline=wide,
        first_width=time_room - detail_column if wide and time_inline else None,
    )
    if wide and (first := next(detail, "")):
        lines[0] += state_gap + first
    if time_inline:
        visible = len(_SGR.sub("", lines[0]))
        lines[0] += " " * (width - len(duration) - visible) + _sgr(duration, _DIM)
    elif duration:
        lines.append(" " * (width - len(duration)) + _sgr(duration, _DIM))
    lines.extend(indent + line for line in detail)

    if row.fix is not None:
        lines.extend(_labeled_lines(
            report.FIX_LABEL, row.fix, indent, width,
            commands=_commands(row.fix, bound), code=command_code,
        ))

    return "\n".join(lines)


def draw_panel(
    title: str, right: str, body: Iterable[str], width: int, tone: report.Tone, *, colour: bool,
) -> str:
    """Frame a title and body, moving the right text to the bottom when the top is full."""

    width = min(width, _MAX_WIDTH)
    rule_width = width - 2
    if width < _MIN_PANEL_WIDTH or len(right) + 4 > rule_width:
        raise ValueError("The terminal is too narrow for the panel.")
    body_width = width - _PANEL_MARGIN
    edge = _TONE_STYLES[tone][1] if colour else None
    heading = edge if colour else _BOLD
    right_field = f" {_sgr(right, _DIM)} {_sgr(_HORIZONTAL, edge)}" if right else ""
    right_width = len(right) + 3 if right else 0

    top = _sgr(_TOP_LEFT, edge)
    top_room = rule_width
    title_lines: list[str] = []
    if len(title) + 4 <= top_room:
        top += f"{_sgr(_HORIZONTAL, edge)} {_sgr(title, heading)} "
        top_room -= len(title) + 3
        if right_width < top_room:
            top += _sgr(_HORIZONTAL * (top_room - right_width), edge) + right_field
            top_room = right_width = 0
            right_field = ""
    else:
        title_lines.extend(_sgr(line, heading) for line in _wrap(title, body_width, commands=(), inline=False))
    top += _sgr(_HORIZONTAL * top_room + _TOP_RIGHT, edge)

    lines = [top]
    side = _sgr(_VERTICAL, edge)
    for line in (*title_lines, *body):
        padding = body_width - len(_SGR.sub("", line))
        line_end = f"{' ' * padding} {side}" if padding >= 0 else ""
        lines.append(f"{side} {line}{line_end}")
    bottom = _sgr(_BOTTOM_LEFT + _HORIZONTAL * (rule_width - right_width), edge)
    lines.append(bottom + right_field + _sgr(_BOTTOM_RIGHT, edge))
    return "\n".join(lines)


def _can_style(stream: TextIO) -> bool:
    try:
        if stream.closed or not stream.isatty() or stream.encoding is None:
            return False
        "".join((
            _SYMBOLS, _BAR_FILLED, _BAR_EMPTY,
            _TOP_LEFT, _TOP_RIGHT, _BOTTOM_LEFT, _BOTTOM_RIGHT, _HORIZONTAL, _VERTICAL,
        )).encode(stream.encoding)
    except (LookupError, OSError, ValueError):
        return False
    return True


def _terminal_width(stream: TextIO) -> int:
    try:
        columns = os.get_terminal_size(stream.fileno()).columns
    except (AttributeError, OSError, TypeError, ValueError):
        return _DEFAULT_WIDTH
    return columns if columns > 0 else _DEFAULT_WIDTH


class _Screen:
    """The terminal the two writers share: its lock, its live run, and its unfinished lines."""

    def __init__(self) -> None:
        self.lock = RLock()
        self.run: _LiveRun | None = None
        self.fragments: list[LineWriter] = []


class LineWriter(io.TextIOBase):
    """Wrap a terminal stream for the duration of a command."""

    def __init__(
        self, stream: TextIO, *, colour: bool, bound: CommandBound, screen: _Screen,
    ) -> None:
        super().__init__()
        self._stream = stream
        self._colour = colour
        self._bound = bound
        self._screen = screen
        self._pending = ""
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

    def _write_line(self, line: str, run: _LiveRun | None) -> bool:
        """Draw and write one line, returning whether it reached the stream."""

        drawn = line
        continued = self in self._screen.fragments
        if not continued:
            try:
                row = report.read_row(line)
                if row is not None:
                    elapsed = None
                    if run is not None and run._writer is self:
                        if row.kind == "next":
                            run._next_steps.append((row, line))
                            return False
                        elapsed = run._finish_stage(row)
                    refused = (
                        run is not None and elapsed is not None and row.name in run._stages
                        and report.STATE_TONES[row.state] is report.Tone.FAILING
                    )
                    drawn = draw_row(
                        replace(row, detail="refused, below", fix=None) if refused else row,
                        _terminal_width(self._stream), colour=self._colour, bound=self._bound, elapsed=elapsed,
                    )
                    if run is not None and refused:
                        # Held before the short row is written, so an interrupt between them loses nothing.
                        run._refusals.append((row, line))
            except Exception:  # noqa: BLE001  # a display fault leaves the plain line available
                pass
        if run is not None:
            run._erase()
        self._stream.write(drawn + "\n")
        if continued:
            self._screen.fragments.remove(self)
        return True

    def write(self, text: str, /) -> int:
        with self._screen.lock:
            if self.closed:
                raise ValueError("I/O operation on closed file.")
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
        """Drain the wrapper and release the terminal stream to its caller."""

        with self._screen.lock:
            try:
                self._stop_live_line()
                if not self.closed:
                    self.flush()
            finally:
                # TextIOBase finalization sees a closed wrapper and leaves the terminal open.
                self._left = True

    def _stop_live_line(self) -> None:
        run = self._screen.run
        if run is not None and run._writer is self:
            run._stop.set()
            run._erase()


def _live_line(name: str, done: int, total: int, elapsed: float, width: int, *, colour: bool) -> str:
    """Draw the stage under way in the row's columns, giving up the bar first and then the name."""

    accent = _CYAN if colour else None
    spinner = _SPINNER[int(elapsed * _REDRAW_HZ) % len(_SPINNER)]
    figures = f"{done}/{total}{_COLUMN_GAP}{_format_elapsed(elapsed)}"
    room = width - len(f"{_ROW_INDENT}{spinner} {_COLUMN_GAP}{figures}")
    if room < 1:
        return f"{_ROW_INDENT}{spinner} {figures}"[:max(0, width)].rstrip()
    padded = name.ljust(_NAME_WIDTH)
    bar = ""
    cells = min(_MAX_BAR_WIDTH, room - len(padded) - len(_COLUMN_GAP))
    if cells >= _MIN_BAR_WIDTH:
        filled = cells * done // total
        bar = _sgr(_BAR_FILLED * filled, accent) + _sgr(_BAR_EMPTY * (cells - filled), _DIM) + _COLUMN_GAP
    shown = padded if len(padded) <= room else name[:room]
    return f"{_ROW_INDENT}{_sgr(spinner, accent)} {shown}{_COLUMN_GAP}{bar}{_sgr(figures, _DIM)}"


class _LiveRun:
    """One command's progress on the styled stdout; without a writer it does nothing."""

    def __init__(
        self, writer: LineWriter | None, command: str, outcome: str, stages: tuple[str, ...],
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
        self._last_stage: str | None = None
        self._run_started = clock()
        self._stage_started = 0.0
        self._done = 0
        self._visible = False
        self._refusals: list[tuple[report.Row, str]] = []
        self._next_steps: list[tuple[report.Row, str]] = []
        self._stop = Event()
        self._thread: Thread | None = None

    def finish(self, exit_code: int) -> int:
        """Record the command's result and return its exit code."""

        if self._writer is not None:
            self.exit_code = exit_code
        return exit_code

    def _start_stage(self, name: str) -> None:
        writer = self._writer
        if writer is None:
            return
        with writer._screen.lock:
            if writer._screen.run is not self:
                return
            self._stage_started = self._clock()
            self._stage = name
            if name in self._stages:
                self._last_stage = name
                self._done = self._stages.index(name)
            self.tick()
            if self._threaded and self._thread is None and not self._stop.is_set():
                try:
                    self._thread = Thread(target=self._redraw, daemon=True)
                    self._thread.start()
                except Exception:  # noqa: BLE001  # a failed start leaves the stage running
                    self._stop.set()
                    self._erase()

    def _finish_stage(self, row: report.Row) -> float | None:
        if row.kind != "stage" or row.name != self._stage:
            return None
        self._stage = None
        if row.name in self._stages and report.STATE_TONES[row.state] is report.Tone.PASSING:
            self._done += 1
        return self._clock() - self._stage_started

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
        code = _CYAN if writer._colour else None
        for row, _ in self._refusals:
            part = list(_wrap(row.detail, width, commands=_commands(row.detail, writer._bound), inline=False))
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
        for row, _ in self._next_steps:
            body.extend(_labeled_lines(
                report.NEXT_LABEL, row.command, "", width, commands=((0, len(row.command)),), code=code,
            ))
        return body

    def _write_verdict(self, writer: LineWriter) -> None:
        """Write the closing panel or restore held output as plain lines."""

        held = self._refusals + self._next_steps
        show_panel = self._last_stage is not None and (self.exit_code is not None or bool(self._refusals))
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
                    width = min(_terminal_width(stream), _MAX_WIDTH)
                    panel = draw_panel(
                        title, right, self._panel_body(width - _PANEL_MARGIN, writer),
                        width, tone, colour=writer._colour,
                    )
                    stream.write(panel + "\n")
                    stream.flush()
                    shown = True
        finally:
            self._last_stage = None
            self._refusals.clear()
            self._next_steps.clear()
            if held and not shown:
                for _, line in held:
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


@contextmanager
def live_run(
    command: str, outcome: str, stages: tuple[str, ...], *,
    enabled: bool = True, clock: Callable[[], float] = time.monotonic, threaded: bool = True,
) -> Iterator[_LiveRun]:
    """Show stage progress on the current styled stdout for one command."""

    stdout = sys.stdout
    writer = stdout if enabled and isinstance(stdout, LineWriter) and not stdout.closed else None
    run = _LiveRun(writer, command, outcome, stages, clock=clock, threaded=threaded)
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
                screen = _Screen()
                for name, stream in (("stdout", stdout), ("stderr", stderr)):
                    if name == "stdout" and foreign_stdout:
                        continue
                    if stream is not None and _can_style(stream):
                        writer = LineWriter(stream, colour=colour, bound=bound, screen=screen)
                        writers.callback(writer.leave)
                        setattr(sys, name, writer)
            yield
    finally:
        sys.stdout, sys.stderr = stdout, stderr
