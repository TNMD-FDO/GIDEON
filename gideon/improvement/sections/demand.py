"""The office ``demand`` section: what the Legal chat's users asked for that the
corpus lacks, over the shared feedback window.

Each out-of-corpus object is counted by its type, resolved form, and route; each
court a turn named outside the corpus by its id and route, in turns; and the
turns that ended at ``thin`` or ``none`` by route. A row prints only words
that passed a closed vocabulary or the writer's id pattern, never a citation a
user typed, and an unreadable reply line is counted and never quoted. Its rows
are ``counted`` and never ``fired``, so the report's fired count and
``status``'s waiting block pass them by. The eval identity's turns are outside it.
"""

import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Final

from gideon.extraction import contract
from gideon.guardrail.writer import TRIP_CHAT_ID_PATTERN, USER_SOURCE
from gideon.host.report import Problem
from gideon.improvement.sections import (
    FEEDBACK_WINDOW_DAYS,
    Context,
    Row,
    RowState,
    Scope,
    SectionReport,
    parse_lines,
    utc_time,
    window_cutoff,
)

# Held equal to the turn writer's by test; importing them would load the turn
# package's chain into the report.
TURN_LOG_TABLE: Final[str] = "turn_log"
ROUTES: Final[tuple[str, ...]] = ("lookup", "doctrinal", "standard", "existence")
SUPPORT_LEVELS: Final[tuple[str, ...]] = ("none", "thin", "ok")
COURT_TYPE: Final[str] = "court"
OBJECT_TYPES: Final[tuple[str, ...]] = (*contract.OBJECT_TYPES, COURT_TYPE, "unknown")
LOW_SUPPORT_LEVELS: Final[tuple[str, ...]] = ("none", "thin")
UNROUTED: Final[str] = "unrouted"
COUNTED_STATE: Final[RowState] = "counted"


def _alternatives(words: tuple[str, ...]) -> str:
    return "|".join(map(re.escape, words))


# Every name a row may print: an object's type, resolved form, and route, a
# court's id and route, or a low support level and route.
ROW_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(
    rf"(?:(?:{_alternatives(OBJECT_TYPES)})/{TRIP_CHAT_ID_PATTERN.pattern}"
    rf"|support/(?:{_alternatives(LOW_SUPPORT_LEVELS)}))"
    rf"/(?:{_alternatives((*ROUTES, UNROUTED))})"
)

DEMAND_STATEMENT: Final[str] = (
    "SELECT json_build_object('route', provenance->>'route', "
    "'support_level', support_level, 'out_of_corpus_objects', out_of_corpus_objects, "
    f"'turns', count(*))::text FROM {TURN_LOG_TABLE} "
    f"WHERE at >= '{{cutoff}}' AND source = '{USER_SOURCE}' "
    "GROUP BY provenance->>'route', support_level, out_of_corpus_objects"
)
PARSE_PROBLEM: Final[str] = "metrics reader returned {count} unreadable demand rows"
HEADER_DETAIL: Final[str] = (
    "{turns} turns in the last {days} days, {turns_with_objects} turns with out-of-corpus "
    "objects, {objects} objects, {court_turns} turns naming an out-of-corpus court, "
    "{none} at none, {thin} at thin, "
    "{no_support} without a support level"
)
OBJECT_DETAIL: Final[str] = "{objects} objects in {turns} turns"
TURNS_DETAIL: Final[str] = "{turns} turns"


@dataclass(frozen=True, slots=True)
class DemandGroup:
    """Turns sharing a route, support level, and list of object pairs."""

    route: str | None
    support_level: str | None
    objects: tuple[tuple[str, str], ...]
    turns: int


@dataclass(frozen=True, slots=True)
class ObjectCount:
    """Occurrences of an object and the turns naming it on one route."""

    object_type: str
    resolved: str
    route: str
    objects: int
    turns: int

    @property
    def name(self) -> str:
        return f"{self.object_type}/{self.resolved}/{self.route}"


@dataclass(frozen=True, slots=True)
class CourtCount:
    """Turns naming one out-of-corpus court on one route."""

    court: str
    route: str
    turns: int

    @property
    def name(self) -> str:
        return f"{COURT_TYPE}/{self.court}/{self.route}"


@dataclass(frozen=True, slots=True)
class SupportCount:
    """Turns sharing one low support level and route."""

    level: str
    route: str
    turns: int

    @property
    def name(self) -> str:
        return f"support/{self.level}/{self.route}"


@dataclass(frozen=True, slots=True)
class Summary:
    """The window's ordered demand counts and totals."""

    object_counts: tuple[ObjectCount, ...]
    court_counts: tuple[CourtCount, ...]
    support_counts: tuple[SupportCount, ...]
    turns: int
    turns_with_objects: int
    objects: int
    court_turns: int
    none: int
    thin: int
    no_support: int


def statement(now: float) -> str:
    """Build the grouped read with a UTC cutoff from the caller's clock."""

    return DEMAND_STATEMENT.format(cutoff=utc_time(window_cutoff(now)))


def _parse_objects(value: object) -> tuple[tuple[str, str], ...] | None:
    if value is None:
        return ()
    if not isinstance(value, list):
        return None

    objects: list[tuple[str, str]] = []
    for entry in value:
        if not isinstance(entry, dict):
            return None
        object_type = entry.get("type")
        resolved = entry.get("resolved")
        if (
            not isinstance(object_type, str)
            or object_type not in OBJECT_TYPES
            or not isinstance(resolved, str)
            or not TRIP_CHAT_ID_PATTERN.fullmatch(resolved)
        ):
            return None
        objects.append((object_type, resolved))
    return tuple(objects)


def _parse_row(line: str) -> DemandGroup | None:
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(row, dict) or row.keys() != {
        "route", "support_level", "out_of_corpus_objects", "turns",
    }:
        return None

    route = row["route"]
    level = row["support_level"]
    turns = row["turns"]
    if (
        (route is not None and route not in ROUTES)
        or (level is not None and level not in SUPPORT_LEVELS)
        or type(turns) is not int
        or turns < 1
    ):
        return None

    objects = _parse_objects(row["out_of_corpus_objects"])
    if objects is None:
        return None
    return DemandGroup(route, level, objects, turns)


def parse_rows(lines: tuple[str, ...]) -> tuple[DemandGroup, ...] | Problem:
    """Read grouped rows and refuse with the count of unreadable lines."""

    return parse_lines(lines, _parse_row, PARSE_PROBLEM)


def summarise(groups: tuple[DemandGroup, ...]) -> Summary:
    """Count occurrences and turns separately, then order each set of rows.

    A stated scope's out-of-corpus courts are counted apart from the objects, in
    turns, so a turn naming a court is never in the object figures for it.
    """

    object_totals: Counter[tuple[str, str, str]] = Counter()
    object_turns: Counter[tuple[str, str, str]] = Counter()
    court_turns: Counter[tuple[str, str]] = Counter()
    support_turns: Counter[tuple[str, str]] = Counter()
    turns = turns_with_objects = turns_naming_courts = no_support = 0
    for group in groups:
        route = group.route or UNROUTED
        turns += group.turns
        objects = tuple(pair for pair in group.objects if pair[0] != COURT_TYPE)
        courts = {resolved for object_type, resolved in group.objects if object_type == COURT_TYPE}
        if objects:
            turns_with_objects += group.turns
        if courts:
            turns_naming_courts += group.turns
        for court in courts:
            court_turns[court, route] += group.turns
        for (object_type, resolved), occurrences in Counter(objects).items():
            key = (object_type, resolved, route)
            object_totals[key] += occurrences * group.turns
            object_turns[key] += group.turns

        if group.support_level is None:
            no_support += group.turns
        elif group.support_level in LOW_SUPPORT_LEVELS:
            support_turns[group.support_level, route] += group.turns

    object_counts = (
        ObjectCount(*key, count, object_turns[key]) for key, count in object_totals.items()
    )
    court_counts = (CourtCount(court, route, count) for (court, route), count in court_turns.items())
    support_counts = tuple(
        SupportCount(level, route, count) for (level, route), count in support_turns.items()
    )
    return Summary(
        object_counts=tuple(sorted(object_counts, key=lambda item: (-item.objects, item.name))),
        court_counts=tuple(sorted(court_counts, key=lambda item: (-item.turns, item.name))),
        support_counts=tuple(sorted(support_counts, key=lambda item: (-item.turns, item.name))),
        turns=turns,
        turns_with_objects=turns_with_objects,
        objects=object_totals.total(),
        court_turns=turns_naming_courts,
        none=sum(item.turns for item in support_counts if item.level == "none"),
        thin=sum(item.turns for item in support_counts if item.level == "thin"),
        no_support=no_support,
    )


def _rows(result: Summary) -> tuple[Row, ...]:
    objects = tuple(
        Row(item.name, COUNTED_STATE, OBJECT_DETAIL.format(objects=item.objects, turns=item.turns))
        for item in result.object_counts
    )
    counts: tuple[CourtCount | SupportCount, ...] = (*result.court_counts, *result.support_counts)
    turns = tuple(
        Row(item.name, COUNTED_STATE, TURNS_DETAIL.format(turns=item.turns)) for item in counts
    )
    return objects + turns


@dataclass(frozen=True, slots=True)
class DemandSection:
    """Render the grouped demand counts for one office."""

    name: str = "demand"
    scope: Scope = "office"

    def render(self, context: Context) -> SectionReport | Problem:
        """Read the window's grouped turns and return words and counts only."""

        lines = context.query(statement(context.now()))
        if isinstance(lines, Problem):
            return lines
        groups = parse_rows(lines)
        if isinstance(groups, Problem):
            return groups

        result = summarise(groups)
        detail = HEADER_DETAIL.format(
            turns=result.turns,
            days=FEEDBACK_WINDOW_DAYS,
            turns_with_objects=result.turns_with_objects,
            objects=result.objects,
            court_turns=result.court_turns,
            none=result.none,
            thin=result.thin,
            no_support=result.no_support,
        )
        return SectionReport(detail, _rows(result))


DEMAND_SECTION: Final[DemandSection] = DemandSection()
