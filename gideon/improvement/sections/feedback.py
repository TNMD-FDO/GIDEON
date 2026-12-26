"""The office ``feedback`` section counts Legal's ratings in the source's window.

Each down rating is joined to its logged turn by message id, so a guardrail
refusal is counted by family from the turn's record and never from its text.
The refusals list the guardrail's families alphabetically, then ``unnamed``
and ``unlisted``, and each counts toward the refused total.

A ``rated`` row is never ``fired``: a thumbs-down becomes a person's step only
through the review queue, so the report's fired count and ``status``'s
waiting block pass these rows by.
"""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from gideon.guardrail.writer import bounded_id
from gideon.host.report import Problem
from gideon.improvement import turnjoin
from gideon.improvement.feedback import DOWN_REASONS, NO_REASON, SectionRatings
from gideon.improvement.sections import (
    RATED_STATE,
    RATINGS_SOURCE_WORDS,
    Context,
    Row,
    Scope,
    SectionReport,
    utc_time,
    window_cutoff,
)

HEADER_DETAIL: Final[str] = "{ratings} ratings in the last {days} days from {source}, {read} read"
ROW_DETAIL: Final[str] = "up {up}, down {down}{down_detail}, newest {newest}"


@dataclass(frozen=True, slots=True)
class ModelRatings:
    """One model's recent rating totals, newest time, and down-rating counts.

    ``down_by_reason`` lists each reason with a down rating, the closed list's
    order first and ``none`` last; its counts sum to ``down``.
    ``refused_by_family`` counts listed families alphabetically, then ``unnamed``
    and ``unlisted``. All counts contribute to the refused total.
    """

    up: int
    down: int
    newest: int
    down_by_reason: tuple[tuple[str, int], ...]
    refused_by_family: tuple[tuple[str, int], ...]
    unjoined: int


def summarise(
    reading: SectionRatings, records: Mapping[str, turnjoin.TurnRecord], now: float,
) -> dict[str, ModelRatings]:
    """Count the window's ratings by model id, in id order."""

    cutoff = window_cutoff(now, reading.days)
    ups: Counter[str] = Counter()
    newest: dict[str, int] = {}
    downs: dict[str, Counter[str]] = {}
    refusals: dict[str, Counter[str]] = {}
    unjoined: Counter[str] = Counter()
    for record in reading.records:
        if record.created_at < cutoff:
            continue
        model_id = record.model_id
        newest[model_id] = max(newest.get(model_id, record.created_at), record.created_at)
        if record.rating == "up":
            ups[model_id] += 1
        else:
            downs.setdefault(model_id, Counter())[record.reason or NO_REASON] += 1
            matched = turnjoin.match_record(records, bounded_id(record.message_id), record.chat_id)
            refusal = turnjoin.read_refusal(matched)
            if not refusal.joined:
                unjoined[model_id] += 1
            elif refusal.family is not None:
                refusals.setdefault(model_id, Counter())[refusal.family] += 1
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
            refused_by_family=tuple(sorted(
                refusals.get(model_id, Counter()).items(),
                key=lambda item: (item[0] == turnjoin.UNLISTED_FAMILY, item[0] == turnjoin.UNNAMED_FAMILY, item[0]),
            )),
            unjoined=unjoined[model_id],
        )
    return summaries


@dataclass(frozen=True, slots=True)
class FeedbackSection:
    """Report Legal's ratings from the kept turns or the frontend."""

    name: str = "feedback"
    scope: Scope = "office"

    def render(self, context: Context) -> SectionReport | Problem:
        """Read the ratings and their logged outcomes, passing through either refusal."""

        reading = context.feedback()
        if isinstance(reading, Problem):
            return reading

        now = context.now()
        cutoff = window_cutoff(now, reading.days)
        message_ids = (
            message_id for record in reading.records
            if record.rating == "down" and record.created_at >= cutoff
            and (message_id := bounded_id(record.message_id)) is not None
        )
        records = turnjoin.read_records(context.host, context.rendered_dir, message_ids)
        if isinstance(records, Problem):
            return records

        summaries = summarise(reading, records, now)
        ratings = sum(summary.up + summary.down for summary in summaries.values())
        detail = HEADER_DETAIL.format(
            ratings=ratings,
            days=reading.days,
            source=RATINGS_SOURCE_WORDS[reading.source],
            read=reading.read,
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
                    down_detail=_reasons_detail(summary),
                    newest=utc_time(summary.newest),
                ),
            )
            for model_id, summary in summaries.items()
        )
        return SectionReport(detail, rows)


def _reasons_detail(summary: ModelRatings) -> str:
    if not summary.down:
        return ""
    reasons = ", ".join(f"{reason} {count}" for reason, count in summary.down_by_reason)
    refused = sum(count for _, count in summary.refused_by_family)
    refusal_detail = f"refused {refused}"
    if refused:
        families = ", ".join(f"{family} {count}" for family, count in summary.refused_by_family)
        refusal_detail += f" ({families})"
    return f" [{reasons}; {refusal_detail}, unjoined {summary.unjoined}]"


FEEDBACK_SECTION: Final[FeedbackSection] = FeedbackSection()
