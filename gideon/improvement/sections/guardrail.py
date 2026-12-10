"""The office ``guardrail`` section joins Legal's trips to its down ratings
by chat id and reports ids and figures.

A thumbs-down in a tripped chat is a user's report of a false trip, which a
person reads and rules on at the monthly review. Its rows are ``rated`` or
``not fired`` and never ``fired``, so the report's fired count and ``status``'s
waiting block pass them by. The eval identity's deliberate trips are outside it.
"""

import re
from dataclasses import dataclass
from typing import Final

from gideon.guardrail.writer import (
    GUARDRAIL_TRIPS_TABLE,
    SOURCE_VOCABULARY,
    TRIP_CHAT_ID_PATTERN,
)
from gideon.host.render.owui import LEGAL_PIPE_ID
from gideon.host.report import Problem
from gideon.improvement.feedback import SectionRatings
from gideon.improvement.sections import (
    FEEDBACK_WINDOW_DAYS,
    RATED_STATE,
    RATINGS_SOURCE_WORDS,
    Context,
    Row,
    RowState,
    Scope,
    SectionReport,
    parse_lines,
    utc_time,
    window_cutoff,
)

TRIPS_STATEMENT: Final[str] = (
    f"SELECT family, pattern_id, chat_id, count(*) FROM {GUARDRAIL_TRIPS_TABLE} "
    f"WHERE at >= '{{cutoff}}' AND source = '{SOURCE_VOCABULARY[0]}' "
    f"AND branch = '{LEGAL_PIPE_ID}' "
    "GROUP BY family, pattern_id, chat_id "
    "ORDER BY family, pattern_id, chat_id"
)
# A family name or a pattern id (``deadline/days-elapsed@1``) as the reader
# prints it; anything else is an unreadable row, never quoted.
_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_./@-]+")
NOT_FIRED_STATE: Final[RowState] = "not fired"
PARSE_PROBLEM: Final[str] = "metrics reader returned {count} unreadable trip rows"
HEADER_DETAIL: Final[str] = (
    "{trips} trips in the last {trip_days} days, {rated} rated down in tripped chats, "
    "{elsewhere} rated down in other chats, {unkeyed} trips without a chat id; "
    "down ratings from {source} over the last {days} days"
)
PATTERN_DETAIL: Final[str] = "{trips} trips, {rated} rated down"
REPORT_DETAIL: Final[str] = "message {message_id}, down {created_at}, {pattern_ids}"


@dataclass(frozen=True, slots=True)
class TripCount:
    """The count for one family, pattern, and chat in the query window."""

    family: str
    pattern_id: str
    chat_id: str | None
    trips: int


@dataclass(frozen=True, slots=True)
class PatternTrips:
    """The trip and joined rating counts for one pattern id."""

    pattern_id: str
    trips: int
    rated_down: int


@dataclass(frozen=True, slots=True)
class Report:
    """One down rating joined to the patterns that tripped in its chat."""

    chat_id: str
    message_id: str
    created_at: int
    pattern_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Review:
    """The ordered trip summaries and the down ratings joined to them."""

    patterns: tuple[PatternTrips, ...]
    reports: tuple[Report, ...]
    trips: int
    elsewhere: int
    unkeyed: int


def statement(now: float) -> str:
    """Build the Legal trip query with a UTC cutoff from the caller's clock."""

    return TRIPS_STATEMENT.format(cutoff=utc_time(window_cutoff(now)))


def _read_row(line: str) -> TripCount | None:
    columns = line.split("|")
    if len(columns) != 4:
        return None
    family, pattern_id, chat_text, trips_text = columns
    if (
        not _NAME_PATTERN.fullmatch(family)
        or not _NAME_PATTERN.fullmatch(pattern_id)
        or (chat_text and not TRIP_CHAT_ID_PATTERN.fullmatch(chat_text))
        or not trips_text.isascii()
        or not trips_text.isdecimal()
        or int(trips_text) < 1
    ):
        return None
    return TripCount(family, pattern_id, chat_text or None, int(trips_text))


def parse_rows(lines: tuple[str, ...]) -> tuple[TripCount, ...] | Problem:
    """Parse the reader's grouped rows; any unreadable row refuses the read,
    naming how many and never quoting one."""

    return parse_lines(lines, _read_row, PARSE_PROBLEM)


def review(
    trips: tuple[TripCount, ...], reading: SectionRatings, now: float
) -> Review:
    """Join recent down ratings to trips by chat id, without reading text."""

    cutoff = window_cutoff(now, reading.days)
    pattern_trips: dict[str, int] = {}
    pattern_rated: dict[str, int] = {}
    chat_patterns: dict[str, set[str]] = {}
    trip_total = 0
    unkeyed = 0
    for trip in trips:
        trip_total += trip.trips
        pattern_trips[trip.pattern_id] = (
            pattern_trips.get(trip.pattern_id, 0) + trip.trips
        )
        if trip.chat_id is None:
            unkeyed += trip.trips
        else:
            chat_patterns.setdefault(trip.chat_id, set()).add(trip.pattern_id)

    reports: list[Report] = []
    elsewhere = 0
    for record in reading.records:
        if record.rating != "down" or record.created_at < cutoff:
            continue
        pattern_ids = chat_patterns.get(record.chat_id)
        if not pattern_ids:
            elsewhere += 1
            continue
        ordered_patterns = tuple(sorted(pattern_ids))
        reports.append(
            Report(
                record.chat_id,
                record.message_id,
                record.created_at,
                ordered_patterns,
            )
        )
        for pattern_id in ordered_patterns:
            pattern_rated[pattern_id] = pattern_rated.get(pattern_id, 0) + 1

    patterns = tuple(
        PatternTrips(pattern_id, count, pattern_rated.get(pattern_id, 0))
        for pattern_id, count in sorted(pattern_trips.items())
    )
    ordered_reports = tuple(
        sorted(reports, key=lambda item: (item.chat_id, item.created_at, item.message_id))
    )
    return Review(patterns, ordered_reports, trip_total, elsewhere, unkeyed)


def _rows(result: Review) -> tuple[Row, ...]:
    patterns = tuple(
        Row(
            item.pattern_id,
            RATED_STATE if item.rated_down else NOT_FIRED_STATE,
            PATTERN_DETAIL.format(trips=item.trips, rated=item.rated_down),
        )
        for item in result.patterns
    )
    reports = tuple(
        Row(
            item.chat_id,
            RATED_STATE,
            REPORT_DETAIL.format(
                message_id=item.message_id,
                created_at=utc_time(item.created_at),
                pattern_ids=", ".join(item.pattern_ids),
            ),
        )
        for item in result.reports
    )
    return patterns + reports


@dataclass(frozen=True, slots=True)
class GuardrailSection:
    """Render grouped trip counts and their joined down ratings."""

    name: str = "guardrail"
    scope: Scope = "office"

    def render(self, context: Context) -> SectionReport | Problem:
        """Read trips, then ratings, and return ids and figures only."""

        now = context.now()
        trip_lines = context.query(statement(now))
        if isinstance(trip_lines, Problem):
            return trip_lines
        trip_counts = parse_rows(trip_lines)
        if isinstance(trip_counts, Problem):
            return trip_counts
        reading = context.feedback()
        if isinstance(reading, Problem):
            return reading

        result = review(trip_counts, reading, now)
        detail = HEADER_DETAIL.format(
            trips=result.trips,
            trip_days=FEEDBACK_WINDOW_DAYS,
            rated=len(result.reports),
            elsewhere=result.elsewhere,
            unkeyed=result.unkeyed,
            source=RATINGS_SOURCE_WORDS[reading.source],
            days=reading.days,
        )
        if reading.skipped:
            detail += f", {reading.skipped} unreadable"
        return SectionReport(detail, _rows(result))


GUARDRAIL_SECTION: Final[GuardrailSection] = GuardrailSection()
