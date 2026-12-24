"""Join Legal ratings to logged user turns and count them by turn shape.

Each figure splits its ratings up and down. The report prints only figure
names and counts, including counts of ratings that could not join a turn. The
read keeps every user row for a message id, so an id with two rows is counted
apart rather than joined to the newest. Its rows are ``counted`` and never
``fired``, so the report's fired count and ``status``'s waiting block pass them
by. An unreadable reply line is counted and never quoted.
"""

import json
from collections import Counter, defaultdict
from collections.abc import Set
from dataclasses import dataclass
from itertools import batched
from typing import Final

from gideon.guardrail.writer import USER_SOURCE, bounded_id
from gideon.host.report import Problem
from gideon.host.worker import bind
from gideon.improvement.feedback import FeedbackRecord, Rating, SectionRatings
from gideon.improvement.sections import (
    RATINGS_SOURCE_WORDS,
    Context,
    Row,
    RowState,
    Scope,
    SectionReport,
    parse_lines,
    window_cutoff,
)

# Held equal to the turn writer's vocabularies and the pool reader's batch size
# by test; importing them would load the turn and evaluation packages' chains
# into the report.
TURN_LOG_TABLE: Final[str] = "turn_log"
ROUTES: Final[tuple[str, ...]] = ("lookup", "doctrinal", "standard", "existence")
UNROUTED: Final[str] = "unrouted"
SUPPORT_LEVELS: Final[tuple[str, ...]] = ("none", "thin", "ok")
UNSET: Final[str] = "unset"
ABSTAINED: Final[str] = "abstained"
OUTCOMES: Final[tuple[str, ...]] = (
    "reply", "complete", "truncated", "tripped", ABSTAINED, "unverified", "failed", "disconnected",
)
FLOOR_ABSTENTION: Final[str] = "floor"
SCOPE_ABSTENTION: Final[str] = "scope"
BATCH_SIZE: Final[int] = 500
COUNTED_STATE: Final[RowState] = "counted"

REMOVED: Final[str] = "removed"
CITATIONS: Final[str] = "citations"
ROW_NAMES: Final[tuple[str, ...]] = (
    *(f"route/{route}" for route in (*ROUTES, UNROUTED)),
    *(f"support/{level}" for level in (*SUPPORT_LEVELS, UNSET)),
    f"abstention/{FLOOR_ABSTENTION}",
    f"abstention/{SCOPE_ABSTENTION}",
    REMOVED,
    CITATIONS,
)

SHAPE_STATEMENT: Final[str] = f"""SELECT json_build_object(
    'message_id', message_id,
    'chat_id', chat_id,
    'outcome', outcome,
    'route', provenance->>'route',
    'support_level', support_level,
    'scope', provenance -> 'support' -> 'out_of_corpus_scope',
    'has_report', gate_report IS NOT NULL AND gate_report <> 'null'::jsonb,
    'removed', gate_report -> 'hold' -> 'sentences' -> 'removed',
    'full', gate_report -> 'citations' -> 'full',
    'short', gate_report -> 'citations' -> 'short'
)::text
FROM public.{TURN_LOG_TABLE}
WHERE message_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
  AND source = '{USER_SOURCE}';"""
PARSE_PROBLEM: Final[str] = "metrics reader returned {count} unreadable shape rows"
HEADER_DETAIL: Final[str] = (
    "{ratings} ratings in the last {days} days from {source}, "
    "{joined} joined to one turn (up {up}, down {down}), "
    "{no_row} with no turn_log row, {many} with two or more, {no_counts} without gate counts"
)
UNREADABLE_DETAIL: Final[str] = ", {n} unreadable"
FIGURE_DETAIL: Final[str] = "up {up}, down {down}, down share {share}"
REMOVED_DETAIL: Final[str] = FIGURE_DETAIL + "; sentences up {n}, down {m}"
CITATIONS_DETAIL: Final[str] = "citing none " + FIGURE_DETAIL + "; citations up {n}, down {m}"


@dataclass(frozen=True, slots=True)
class ShapeRow:
    """One logged turn's join keys, categories, and available gate counts."""

    message_id: str
    chat_id: str | None
    outcome: str
    route: str | None
    support_level: str | None
    scope: bool
    removed: int | None
    citations: int | None


@dataclass(frozen=True, slots=True)
class Figure:
    """One row's rating counts and optional totals, ordered up then down."""

    name: str
    up: int
    down: int
    totals: tuple[int, int] | None


@dataclass(frozen=True, slots=True)
class Summary:
    """The ordered figures and the window's rating and join counts."""

    figures: tuple[Figure, ...]
    ratings: int
    up: int
    down: int
    no_row: int
    many: int
    no_counts: int

    @property
    def joined(self) -> int:
        return self.up + self.down


def statement(message_ids: Set[str]) -> str:
    """Build one metrics script from the set of bounded message ids."""

    return "".join(
        f"{bind('v_ids', json.dumps(batch, separators=(',', ':')))}\n{SHAPE_STATEMENT}\n"
        for batch in batched(sorted(message_ids), BATCH_SIZE)
    )


def _parse_row(line: str, message_ids: Set[str]) -> ShapeRow | None:
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(row, dict) or row.keys() != {
        "message_id", "chat_id", "outcome", "route", "support_level",
        "scope", "has_report", "removed", "full", "short",
    }:
        return None

    message_id = bounded_id(row["message_id"])
    chat_id = bounded_id(row["chat_id"])
    outcome, route, level = row["outcome"], row["route"], row["support_level"]
    scope, has_report = row["scope"], row["has_report"]
    removed, full, short = row["removed"], row["full"], row["short"]
    if (
        message_id is None or message_id not in message_ids
        or (row["chat_id"] is not None and chat_id is None)
        or outcome not in OUTCOMES
        or (route is not None and route not in ROUTES)
        or (level is not None and level not in SUPPORT_LEVELS)
        or (scope is not None and not isinstance(scope, bool))
        or not isinstance(has_report, bool)
        or any(value is not None and (type(value) is not int or value < 0) for value in (removed, full, short))
    ):
        return None

    if has_report and removed is not None and full is not None and short is not None:
        return ShapeRow(message_id, chat_id, outcome, route, level, scope is True, removed, full + short)
    return ShapeRow(message_id, chat_id, outcome, route, level, scope is True, None, None)


def parse_rows(lines: tuple[str, ...], message_ids: Set[str]) -> tuple[ShapeRow, ...] | Problem:
    """Decode the requested turns, refusing unreadable lines by count."""

    return parse_lines(lines, lambda line: _parse_row(line, message_ids), PARSE_PROBLEM)


def _window_ratings(reading: SectionRatings, now: float) -> tuple[FeedbackRecord, ...]:
    cutoff = window_cutoff(now, reading.days)
    return tuple(record for record in reading.records if record.created_at >= cutoff)


def summarise(reading: SectionRatings, rows: tuple[ShapeRow, ...], now: float) -> Summary:
    """Count each in-window rating against the shape of its uniquely joined turn."""

    ratings = _window_ratings(reading, now)
    by_message: dict[str, list[ShapeRow]] = defaultdict(list)
    for row in rows:
        by_message[row.message_id].append(row)

    joined: Counter[Rating] = Counter()
    counts: Counter[tuple[str, Rating]] = Counter()
    totals: Counter[tuple[str, Rating]] = Counter()
    no_row = many = no_counts = 0
    for record in ratings:
        message_id = bounded_id(record.message_id)
        matches = by_message.get(message_id) if message_id is not None else None
        if not matches:
            no_row += 1
            continue
        if len(matches) > 1:
            many += 1
            continue
        (row,) = matches
        if record.chat_id is not None and row.chat_id is not None and record.chat_id != row.chat_id:
            no_row += 1
            continue

        direction = record.rating
        joined[direction] += 1
        counts[f"route/{row.route or UNROUTED}", direction] += 1
        counts[f"support/{row.support_level or UNSET}", direction] += 1
        if row.outcome == ABSTAINED:
            kind = SCOPE_ABSTENTION if row.scope else FLOOR_ABSTENTION
            counts[f"abstention/{kind}", direction] += 1

        if row.removed is None or row.citations is None:
            no_counts += 1
            continue
        if row.removed > 0:
            counts[REMOVED, direction] += 1
            totals[REMOVED, direction] += row.removed
        totals[CITATIONS, direction] += row.citations
        if row.citations == 0:
            counts[CITATIONS, direction] += 1

    figures = tuple(
        Figure(
            name, counts[name, "up"], counts[name, "down"],
            (totals[name, "up"], totals[name, "down"]) if name in (REMOVED, CITATIONS) else None,
        )
        for name in ROW_NAMES
    )
    return Summary(figures, len(ratings), joined["up"], joined["down"], no_row, many, no_counts)


def down_share(up: int, down: int) -> int | None:
    """Return the down share rounded half up to a whole percent, if rated."""

    total = up + down
    if not total:
        return None
    return (100 * down + total // 2) // total


def _rows(result: Summary) -> tuple[Row, ...]:
    details = {REMOVED: REMOVED_DETAIL, CITATIONS: CITATIONS_DETAIL}
    rows: list[Row] = []
    for figure in result.figures:
        total_up, total_down = figure.totals or (0, 0)
        share = down_share(figure.up, figure.down)
        detail = details.get(figure.name, FIGURE_DETAIL).format(
            up=figure.up, down=figure.down, share=f"{share}%" if share is not None else "-",
            n=total_up, m=total_down,
        )
        rows.append(Row(figure.name, COUNTED_STATE, detail))
    return tuple(rows)


@dataclass(frozen=True, slots=True)
class ShapeSection:
    """Render the office's rating figures grouped by turn shape."""

    name: str = "shape"
    scope: Scope = "office"

    def render(self, context: Context) -> SectionReport | Problem:
        """Read ratings and their logged turns, then report the join and figures."""

        reading = context.feedback()
        if isinstance(reading, Problem):
            return reading
        now = context.now()
        message_ids = {
            checked for record in _window_ratings(reading, now)
            if (checked := bounded_id(record.message_id)) is not None
        }
        lines = context.query(statement(message_ids)) if message_ids else ()
        if isinstance(lines, Problem):
            return lines
        rows = parse_rows(lines, message_ids)
        if isinstance(rows, Problem):
            return rows

        result = summarise(reading, rows, now)
        detail = HEADER_DETAIL.format(
            ratings=result.ratings,
            days=reading.days,
            source=RATINGS_SOURCE_WORDS[reading.source],
            joined=result.joined,
            up=result.up,
            down=result.down,
            no_row=result.no_row,
            many=result.many,
            no_counts=result.no_counts,
        )
        if reading.skipped:
            detail += UNREADABLE_DETAIL.format(n=reading.skipped)
        return SectionReport(detail, _rows(result))


SHAPE_SECTION: Final[ShapeSection] = ShapeSection()
