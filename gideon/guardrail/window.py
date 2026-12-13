"""The guardrail's lag window: ``StreamState`` and ``StreamCheck`` for text in
and released text out, ``WindowScan`` for incremental form scans, and
``record_stream_trip``, the one recorder the service calls for a trip on any path.

Built over every module before it; General's service feeds it a stream.
"""

import contextlib
import re
from collections.abc import Callable, Mapping
from dataclasses import KW_ONLY, dataclass, field

from gideon.guardrail.families import Trip
from gideon.guardrail.grammar import (
    FORM_READ_CHARS,
    LAG_CHARS,
    MAX_MATCH_CHARS,
    RESTATEMENT_LOOKAHEAD_CHARS,
)
from gideon.guardrail.judge import Constraint, judge_floor
from gideon.guardrail.writer import USER_SOURCE, record_trip


@dataclass(slots=True, repr=False, eq=False)
class _FormScan:
    text: str = ""
    settled: list[re.Match[str]] = field(default_factory=list)
    resume: int = 0


class WindowScan:
    """One stream's whole-window form scans, each form's settled matches kept between calls.

    A form's matches over a window depend on the window's characters alone,
    and an attempt starting ``FORM_READ_CHARS`` or more before the window's
    end has the same outcome whatever is appended. So while the window grows
    by extension, the matches and failed attempts before that point stand and
    each call scans from there; a window that is not an extension, as when the
    floor moves, is scanned afresh. Every form consumes at least one
    character, so the next attempt starts at a kept match's end.
    """

    __slots__ = ("_entries",)

    def __init__(self) -> None:
        self._entries: dict[re.Pattern[str], _FormScan] = {}

    def __repr__(self) -> str:
        settled = sum(len(entry.settled) for entry in self._entries.values())
        return f"WindowScan(forms={len(self._entries)}, settled={settled})"

    __str__ = __repr__

    def __call__(self, form: re.Pattern[str], text: str) -> list[re.Match[str]]:
        entry = self._entries.get(form)
        if entry is None or not text.startswith(entry.text):
            entry = self._entries[form] = _FormScan()

        settled_until = len(text) - FORM_READ_CHARS
        fresh: list[re.Match[str]] = []
        for match in form.finditer(text, entry.resume):
            if not fresh and match.start() <= settled_until:
                entry.settled.append(match)
                entry.resume = match.end()
            else:
                fresh.append(match)
        first_fresh = fresh[0].start() if fresh else len(text)
        entry.resume = max(entry.resume, min(first_fresh, settled_until + 1))
        entry.text = text
        return entry.settled + fresh


@dataclass(slots=True, repr=False, eq=False)
class TextState:
    """Accumulated text and release positions for one stream."""

    text: str = ""
    released: int = 0
    decided: int = 0
    constraints: list[Constraint] = field(default_factory=list)
    finished: bool = False
    scans: WindowScan = field(default_factory=WindowScan)

    def __repr__(self) -> str:
        status = "finished" if self.finished else "open"
        return f"{len(self.text)}/{self.released}/{self.decided}/{status}"

    __str__ = __repr__


@dataclass(slots=True, repr=False, eq=False)
class StreamState:
    """The request's own state in General's service for its scope.

    Supplied figures and confirmation context guide the judge; branch, source,
    and chat id feed the trip row. Content, trip, and finished track release.
    No character of the stream or of the user's dates may reach a log.
    """

    supplied: Mapping[str, frozenset[str]]
    confirmation: frozenset[str]
    _: KW_ONLY
    branch: str | None = None
    source: str = USER_SOURCE
    chat_id: str | None = None
    content: TextState = field(default_factory=TextState)
    trip: Trip | None = None
    finished: bool = False

    def __repr__(self) -> str:
        return (
            f"StreamState(content={self.content!r}, tripped={self.trip is not None}, "
            f"finished={self.finished})"
        )

    __str__ = __repr__


def record_stream_trip(state: StreamState, trip: Trip) -> None:
    """Record the stream's trip once; the texts are discarded from here on."""

    if state.trip is not None:
        return
    state.trip = trip
    # Trip recording cannot affect the refusal; its writer stays silent on any
    # failure so a logging problem never changes the judged response.
    with contextlib.suppress(Exception):
        record_trip(trip, state.branch, state.source, state.chat_id)
    state.content.text = ""
    state.content.constraints = []
    state.content.scans = WindowScan()


Judge = Callable[..., "Trip | tuple[Constraint, ...] | None"]


class StreamCheck:
    """The bounded release of one streamed text: judge the window, release all but the tail.

    The mechanism knows no family — the judge is a parameter —
    so another bounded-regex check (the citation stamp) can copy
    it.  A released hit always carries the context that exempted it: the lag
    point never lands inside a constraint the judge reported.
    """

    def __init__(self, state: StreamState, *, judge: Judge) -> None:
        self.state = state
        self._judge_function = judge

    def _judge(
        self, text: str, decided: int, *, prefix: bool
    ) -> Trip | tuple[Constraint, ...] | None:
        floor = judge_floor(text, decided)
        opening = text[:MAX_MATCH_CHARS]
        result = self._judge_function(
            (text[floor:],),
            opening,
            self.state.supplied,
            self.state.confirmation,
            prefix=prefix,
            since=max(0, decided - floor),
            scan=self.state.content.scans,
        )
        if isinstance(result, tuple):
            return tuple(
                Constraint(item.start + floor, item.end + floor, open=item.open)
                for item in result
            )
        return result

    def append(self, delta: str) -> str:
        """Append generated text and return what may now be released."""

        if self.state.trip is not None:
            return ""
        self.state.content.text += delta
        return self.judge()

    def judge(self) -> str:
        """Judge the bounded window and return the text that may now be released."""

        if self.state.trip is not None:
            return ""
        entry = self.state.content
        text, released, decided = entry.text, entry.released, entry.decided
        result = self._judge(text, decided, prefix=True)
        if isinstance(result, Trip):
            record_stream_trip(self.state, result)
            return ""
        fresh = tuple(result) if isinstance(result, tuple) else ()
        # Closed constraints persist until release passes them. Open runs are
        # re-judged, so fresh constraints replace every earlier open one.
        active = {
            (item.start, item.end): item
            for item in entry.constraints
            if not item.open
        }
        for item in fresh:
            active[(item.start, item.end)] = item
        constraints = [item for item in active.values() if item.end > released]
        entry.decided = max(
            decided,
            min(
                (
                    len(text) - RESTATEMENT_LOOKAHEAD_CHARS,
                    *(item.start for item in fresh if item.open),
                )
            ),
        )
        target = max(0, len(text) - LAG_CHARS)
        moved = True
        while moved:
            moved = False
            for item in constraints:
                # A constraint may start before the released point (a run
                # whose top rows an exclusion released): it holds the target
                # there, and the loop repeats only on a move.
                if item.start < target < item.end and target != max(released, item.start):
                    target = max(released, item.start)
                    moved = True
        target = max(released, min(target, len(text)))
        entry.constraints = [item for item in constraints if item.end > target]
        entry.released = target
        return text[released:target]

    def finish(self) -> str:
        """Judge the complete text in ordinary mode and return its held tail."""

        if self.state.trip is not None:
            return ""
        entry = self.state.content
        text, released, decided = entry.text, entry.released, entry.decided
        if entry.finished:
            return ""
        result = self._judge(text, decided, prefix=False)
        if isinstance(result, Trip):
            record_stream_trip(self.state, result)
            return ""
        entry.released = len(text)
        entry.decided = len(text)
        entry.constraints = []
        entry.finished = True
        return text[released:]
