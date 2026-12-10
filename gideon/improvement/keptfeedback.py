"""Read kept ratings for counting, using only ids, times, and closed words."""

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
GRANTED_COLUMNS: Final = ("rating_id", "chat_id", "message_id", "model_id", "thumb", "reason", "created_at")
_RATINGS: Final[tuple[Rating, ...]] = get_args(Rating.__value__)


def statement(now: float) -> str:
    """Build the windowed read, including missing times so they can be counted."""

    cutoff = int(sections.window_cutoff(now))
    return f"""SELECT {', '.join(PROJECTED_COLUMNS)}
FROM {keptturns.KEPT_TURNS_TABLE}
WHERE created_at >= {cutoff} OR created_at IS NULL
ORDER BY created_at, rating_id;"""


def _decode(line: str) -> FeedbackRecord | None:
    columns = line.split("|")
    if len(columns) != len(PROJECTED_COLUMNS):
        return None
    thumb, chat_id, message_id, model_id, created_at, reason = columns
    if (
        thumb not in _RATINGS
        or (reason and (thumb != "down" or reason not in DOWN_REASONS))
        or not all(owuifeedbackshapes.ID_SHAPE.fullmatch(value) for value in (chat_id, message_id, model_id))
        or not created_at.isascii()
        or not created_at.isdecimal()
    ):
        return None
    return FeedbackRecord(
        cast(Rating, thumb), chat_id, message_id, model_id, int(created_at),
        cast(DownReason, reason) if reason else None,
    )


def read(query: Callable[[str], tuple[str, ...] | Problem], now: float) -> FeedbackReading | Problem:
    """Read kept ratings and report unreadable lines by count to keep their contents private."""

    lines = query(statement(now))
    if isinstance(lines, Problem):
        return lines
    records = tuple(record for line in lines if (record := _decode(line)) is not None)
    return FeedbackReading(records, len(lines) - len(records))
