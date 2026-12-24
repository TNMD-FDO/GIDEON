"""Count the kept turns waiting for review and the recent review verdicts.

Every kept turn is read through the metrics role using its rating time, review
word and time, and a flag for changed content. The rows carry counts alone,
including the age of the oldest waiting turn when known. A malformed line is
counted unreadable and never quoted.
"""

from collections import Counter
from dataclasses import dataclass
from typing import Final

from gideon.host.keptturns import KEPT_TURNS_TABLE
from gideon.host.report import Problem
from gideon.improvement.keptreview import VERDICTS
from gideon.improvement.sections import (
    FEEDBACK_WINDOW_DAYS,
    Context,
    Row,
    RowState,
    Scope,
    SectionReport,
    window_cutoff,
)

COUNTED_STATE: Final[RowState] = "counted"
REVIEW_STATEMENT: Final[str] = f"""SELECT kept.created_at, kept.review,
    floor(extract(epoch FROM kept.reviewed_at))::bigint,
    kept.content_changed_at IS DISTINCT FROM kept.reviewed_content_at
FROM {KEPT_TURNS_TABLE} AS kept;"""
PARSE_PROBLEM: Final[str] = "{count} unreadable review rows"
HEADER_DETAIL: Final[str] = (
    "{turns} kept turns read, {waiting} waiting, {reviewed} reviewed in the last {days} days"
)
WAITING_DETAIL: Final[str] = "{waiting} turns"
REVIEWED_DETAIL: Final[str] = (
    "accepted {accepted}, edited {edited}, rejected {rejected} in the last {days} days"
)


@dataclass(frozen=True, slots=True)
class ReviewTurn:
    """One kept turn's times, verdict, and content-change flag."""

    created_at: int | None
    review: str | None
    reviewed_at: int | None
    content_changed: bool


@dataclass(frozen=True, slots=True)
class Summary:
    """The queue's waiting count and age, the window's verdicts, and unreadable rows."""

    turns: int
    waiting: int
    oldest_waiting_days: int | None
    accepted: int
    edited: int
    rejected: int
    unreadable: int

    @property
    def reviewed(self) -> int:
        return self.accepted + self.edited + self.rejected


def _parse_row(line: str) -> ReviewTurn | None:
    columns = line.split("|")
    if len(columns) != 4:
        return None
    created_at, review, reviewed_at, changed = columns
    if (
        any(value and (not value.isascii() or not value.isdecimal()) for value in (created_at, reviewed_at))
        or (review and review not in VERDICTS)
        or changed not in ("t", "f")
    ):
        return None
    return ReviewTurn(
        int(created_at) if created_at else None,
        review or None,
        int(reviewed_at) if reviewed_at else None,
        changed == "t",
    )


def summarise(lines: tuple[str, ...], now: float) -> Summary:
    """Count never-reviewed and changed turns, then the remaining recent verdicts."""

    cutoff = window_cutoff(now)
    waiting = unreadable = 0
    oldest: int | None = None
    verdicts: Counter[str] = Counter()
    for line in lines:
        turn = _parse_row(line)
        if turn is None:
            unreadable += 1
            continue
        if turn.reviewed_at is None or turn.content_changed:
            waiting += 1
            if turn.created_at is not None and (oldest is None or turn.created_at < oldest):
                oldest = turn.created_at
        elif turn.reviewed_at >= cutoff:
            if turn.review is None:
                unreadable += 1
            else:
                verdicts[turn.review] += 1

    oldest_days = max(0, int(now) - oldest) // (24 * 60 * 60) if oldest is not None else None
    return Summary(
        len(lines), waiting, oldest_days, verdicts["accepted"], verdicts["edited"],
        verdicts["rejected"], unreadable,
    )


def _rows(result: Summary) -> tuple[Row, ...]:
    waiting = WAITING_DETAIL.format(waiting=result.waiting)
    if result.waiting:
        age = result.oldest_waiting_days
        waiting += ", oldest unknown" if age is None else f", oldest {age} days"
    return (
        Row("waiting", COUNTED_STATE, waiting),
        Row("reviewed", COUNTED_STATE, REVIEWED_DETAIL.format(
            accepted=result.accepted, edited=result.edited, rejected=result.rejected,
            days=FEEDBACK_WINDOW_DAYS,
        )),
    )


@dataclass(frozen=True, slots=True)
class ReviewSection:
    """Render the office's waiting and reviewed kept-turn counts."""

    name: str = "review"
    scope: Scope = "office"

    def render(self, context: Context) -> SectionReport | Problem:
        kept_turns = context.kept_turns()
        if isinstance(kept_turns, Problem):
            return kept_turns
        lines = context.query(REVIEW_STATEMENT)
        if isinstance(lines, Problem):
            return lines

        result = summarise(lines, context.now())
        detail = HEADER_DETAIL.format(
            turns=result.turns, waiting=result.waiting, reviewed=result.reviewed,
            days=FEEDBACK_WINDOW_DAYS,
        )
        if result.unreadable:
            detail += ", " + PARSE_PROBLEM.format(count=result.unreadable)
        if kept_turns == "off":
            detail += ", keeping is off"
        return SectionReport(detail, _rows(result), counts={"waiting": result.waiting})


REVIEW_SECTION: Final[ReviewSection] = ReviewSection()
