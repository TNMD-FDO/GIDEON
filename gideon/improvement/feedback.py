"""The content-free feedback seam: a user's rating of one answer, by id.

A record carries six fields and never a user's text: its one optional reason
is a fixed word from a closed list. Comments, tags, raters, messages, and
chats stay outside the seam. This module names no frontend, route, or key; a
frontend swap keeps it and the section and replaces only the adapter.
"""

from dataclasses import dataclass
from typing import Final, Literal, Protocol, get_args

from gideon.host.report import Problem

type Rating = Literal["up", "down"]
type RatingsSource = Literal["kept", "listed"]
RATINGS_SOURCES: Final[tuple[RatingsSource, ...]] = get_args(RatingsSource.__value__)

# The pinned frontend's thumbs-down form offers these eight words, in this order.
type DownReason = Literal[
    "dont_like_the_style",
    "too_verbose",
    "not_helpful",
    "not_factually_correct",
    "didnt_fully_follow_instructions",
    "refused_when_it_shouldnt_have",
    "being_lazy",
    "other",
]
DOWN_REASONS: Final[tuple[DownReason, ...]] = get_args(DownReason.__value__)
NO_REASON: Final = "none"


@dataclass(frozen=True, slots=True)
class FeedbackRecord:
    """One rating with its direction, three ids, epoch-second time, and optional reason.

    A reason is one fixed word from the closed down-rating list. Comments,
    tags, raters, messages, and chats are excluded.
    """

    rating: Rating
    chat_id: str
    message_id: str
    model_id: str
    created_at: int
    reason: DownReason | None = None


@dataclass(frozen=True, slots=True)
class FeedbackReading:
    """The records read and the count of items that were not a readable rating."""

    records: tuple[FeedbackRecord, ...]
    skipped: int


@dataclass(frozen=True, slots=True)
class SectionRatings:
    """Legal's ratings, with ``days`` the sections' window and ``covered_days``
    the span the source covers whole, back from the run.

    The read count includes the kept records in the sections' window or all
    listed records, plus the unreadable rows.
    """

    records: tuple[FeedbackRecord, ...]
    skipped: int
    read: int
    source: RatingsSource
    days: int
    covered_days: int = 0


class FeedbackSource(Protocol):
    """One frontend's feedback, read as records or refused with a fix."""

    def read(self) -> FeedbackReading | Problem: ...
