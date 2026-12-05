"""The office ``feedback`` section: the window's ratings counted by model.

A ``rated`` row is never ``fired``: a thumbs-down becomes a person's step only
through the monthly packet, so the report's fired count and ``status``'s
waiting block pass these rows by.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from gideon.host.report import Problem
from gideon.improvement.feedback import DOWN_REASONS, NO_REASON, FeedbackReading
from gideon.improvement.sections import Context, Row, RowState, Scope, SectionReport

FEEDBACK_WINDOW_DAYS: Final[int] = 30
RATED_STATE: Final[RowState] = "rated"
HEADER_DETAIL: Final[str] = "{ratings} ratings in the last {days} days, {listed} listed"
ROW_DETAIL: Final[str] = "up {up}, down {down}{reasons}, newest {newest}"
_SECONDS_PER_DAY: Final[int] = 24 * 60 * 60
TIME_FORMAT: Final[str] = "%Y-%m-%dT%H:%M:%SZ"


@dataclass(frozen=True, slots=True)
class ModelRatings:
    """One model's recent up/down totals, newest time, and down counts by reason.

    ``down_by_reason`` lists each reason with a down rating, the closed list's
    order first and ``none`` last; its counts sum to ``down``.
    """

    up: int
    down: int
    newest: int
    down_by_reason: tuple[tuple[str, int], ...]


def summarise(reading: FeedbackReading, now: float) -> dict[str, ModelRatings]:
    """Count the window's ratings by model id, in id order."""

    cutoff = now - FEEDBACK_WINDOW_DAYS * _SECONDS_PER_DAY
    ups: Counter[str] = Counter()
    newest: dict[str, int] = {}
    downs: dict[str, Counter[str]] = {}
    for record in reading.records:
        if record.created_at < cutoff:
            continue
        model_id = record.model_id
        newest[model_id] = max(newest.get(model_id, record.created_at), record.created_at)
        if record.rating == "up":
            ups[model_id] += 1
        else:
            downs.setdefault(model_id, Counter())[record.reason or NO_REASON] += 1
    summaries: dict[str, ModelRatings] = {}
    for model_id in sorted(newest):
        reasons = downs.get(model_id, Counter())
        summaries[model_id] = ModelRatings(
            up=ups[model_id],
            down=reasons.total(),
            newest=newest[model_id],
            down_by_reason=tuple(
                (reason, reasons[reason]) for reason in (*DOWN_REASONS, NO_REASON) if reasons[reason]
            ),
        )
    return summaries


@dataclass(frozen=True, slots=True)
class RatingsSection:
    """Report the ratings the frontend lists, one row per rated model."""

    name: str = "feedback"
    scope: Scope = "office"

    def render(self, context: Context) -> SectionReport | Problem:
        """Read the seam once; a refused read is the section's refusal."""

        reading = context.feedback()
        if isinstance(reading, Problem):
            return reading

        summaries = summarise(reading, context.now())
        ratings = sum(summary.up + summary.down for summary in summaries.values())
        listed = len(reading.records) + reading.skipped
        detail = HEADER_DETAIL.format(
            ratings=ratings,
            days=FEEDBACK_WINDOW_DAYS,
            listed=listed,
        )
        if reading.skipped:
            detail += f", {reading.skipped} unreadable"

        rows = tuple(
            Row(
                model_id,
                RATED_STATE,
                ROW_DETAIL.format(
                    up=summary.up,
                    down=summary.down,
                    reasons=_reasons_detail(summary),
                    newest=datetime.fromtimestamp(summary.newest, UTC).strftime(TIME_FORMAT),
                ),
            )
            for model_id, summary in summaries.items()
        )
        return SectionReport(detail, rows)


def _reasons_detail(summary: ModelRatings) -> str:
    if not summary.down_by_reason:
        return ""
    return " [" + ", ".join(f"{reason} {count}" for reason, count in summary.down_by_reason) + "]"


FEEDBACK_SECTION: Final[RatingsSection] = RatingsSection()
