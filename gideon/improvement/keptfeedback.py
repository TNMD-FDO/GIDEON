"""Read kept ratings for counting and define the metrics role's grant on kept turns."""

from collections.abc import Callable
from typing import Final, cast, get_args

from gideon.host import keptturns, owuifeedbackshapes
from gideon.host.report import Problem
from gideon.improvement import sections
from gideon.improvement.feedback import (
    DOWN_REASONS,
    DownReason,
    FeedbackReading,
    FeedbackRecord,
    Rating,
)

PROJECTED_COLUMNS: Final = ("thumb", "chat_id", "message_id", "model_id", "created_at", "reason")
RATING_COLUMNS: Final = ("rating_id", "chat_id", "message_id", "model_id", "thumb", "reason", "created_at")
REVIEW_COLUMNS: Final = ("reviewed_at", "review", "content_changed_at", "reviewed_content_at")
GRANTED_COLUMNS: Final = RATING_COLUMNS + REVIEW_COLUMNS
_RATINGS: Final[tuple[Rating, ...]] = get_args(Rating.__value__)


def statement(now: float, days: int) -> str:
    """Build the windowed read, including missing times so they can be counted."""

    cutoff = int(sections.window_cutoff(now, days))
    return f"""SELECT {', '.join(PROJECTED_COLUMNS)}
FROM {keptturns.KEPT_TURNS_TABLE}
WHERE created_at >= {cutoff} OR created_at IS NULL
ORDER BY created_at, rating_id;"""


def _epoch_second(value: str) -> int | None:
    return int(value) if value.isascii() and value.isdecimal() else None


def _decode(line: str) -> FeedbackRecord | None:
    columns = line.split("|")
    if len(columns) != len(PROJECTED_COLUMNS):
        return None
    thumb, chat_id, message_id, model_id, created_at, reason = columns
    stamp = _epoch_second(created_at)
    if (
        thumb not in _RATINGS
        or (reason and (thumb != "down" or reason not in DOWN_REASONS))
        or not all(owuifeedbackshapes.ID_SHAPE.fullmatch(value) for value in (chat_id, message_id, model_id))
        or stamp is None
    ):
        return None
    return FeedbackRecord(
        cast(Rating, thumb), chat_id, message_id, model_id, stamp,
        cast(DownReason, reason) if reason else None,
    )


def read(query: Callable[[str], tuple[str, ...] | Problem], now: float, days: int) -> FeedbackReading | Problem:
    """Read kept ratings over the given span, counting unreadable rows in the sections' window."""

    lines = query(statement(now, days))
    if isinstance(lines, Problem):
        return lines
    records: list[FeedbackRecord] = []
    cutoff = int(sections.window_cutoff(now))
    skipped = 0
    for line in lines:
        record = _decode(line)
        if record is not None:
            records.append(record)
            continue
        columns = line.split("|")
        stamp = _epoch_second(columns[4]) if len(columns) > 4 else None
        if stamp is None or stamp >= cutoff:
            skipped += 1
    return FeedbackReading(tuple(records), skipped)
