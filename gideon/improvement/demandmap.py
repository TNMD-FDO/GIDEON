"""Read post-snapshot case citation counts over consecutive user-turn windows."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

from gideon.guardrail.writer import USER_SOURCE
from gideon.host.report import Problem
from gideon.improvement.sections import Context, parse_lines
from gideon.improvement.triggers import MEASURES, TriggerRegistry

if TYPE_CHECKING:
    from gideon.improvement.measures import Figures

WINDOW_DAYS: Final = 30
# The report shares these words with the turn writer without loading its dependencies.
CASE_CITE_TYPE: Final = "case_cite"
SNAPSHOT_VERDICTS: Final = ("after", "before", "undecided")
PARSE_PROBLEM: Final = "metrics reader returned {count} unreadable demand map rows"

_FIGURE, = MEASURES["demand-map"]
_WINDOW = timedelta(days=WINDOW_DAYS)
_VERDICTS_SQL: Final = ", ".join(f"'{word}'" for word in SNAPSHOT_VERDICTS)

# An exact window boundary belongs to the older window because whole spans round down.
DEMAND_MAP_STATEMENT: Final = f"""
WITH windowed AS (
    SELECT floor(extract(epoch FROM ('{{clock}}'::timestamptz - at)) / {int(_WINDOW.total_seconds())})::bigint AS window_index,
           out_of_corpus_objects
    FROM public.turn_log
    WHERE source = '{USER_SOURCE}' AND at > '{{cutoff}}'::timestamptz AND at <= '{{clock}}'::timestamptz
)
SELECT json_build_object(
    'window', window_index,
    'after', count(*) FILTER (WHERE cite.entry->>'snapshot' = 'after'),
    'unverdicted', count(cite.entry) FILTER (WHERE coalesce(cite.entry->>'snapshot', '') NOT IN ({_VERDICTS_SQL}))
)::text
FROM windowed
LEFT JOIN LATERAL jsonb_array_elements(windowed.out_of_corpus_objects) AS cite(entry)
    ON cite.entry->>'type' = '{CASE_CITE_TYPE}'
GROUP BY window_index
ORDER BY window_index;
""".strip()


@dataclass(frozen=True, slots=True)
class WindowRow:
    """Counts for one populated window, numbered back from the report clock."""

    window: int = field(repr=False)
    after: int = field(repr=False)
    unverdicted: int = field(repr=False)


def _depth(registry: TriggerRegistry) -> int:
    return max((
        clause.runs
        for trigger in registry.triggers if trigger.condition is not None
        for clause in trigger.condition.clauses if clause.figure == _FIGURE
    ), default=1)


def statement(now: float, depth: int) -> str:
    """Build the aggregate read from the report clock and the requested depth."""

    clock = datetime.fromtimestamp(now, UTC)
    cutoff = clock - depth * _WINDOW
    return DEMAND_MAP_STATEMENT.format(clock=clock.isoformat(), cutoff=cutoff.isoformat())


def parse_rows(lines: tuple[str, ...], depth: int) -> tuple[WindowRow, ...] | Problem:
    """Parse distinct in-range windows and report unreadable lines by count."""

    seen: set[int] = set()

    def parse(line: str) -> WindowRow | None:
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            return None
        if not isinstance(row, dict) or row.keys() != {"window", "after", "unverdicted"}:
            return None
        window, after, unverdicted = row["window"], row["after"], row["unverdicted"]
        if not (
            type(window) is int and 0 <= window < depth and window not in seen
            and type(after) is int and after >= 0
            and type(unverdicted) is int and unverdicted >= 0
        ):
            return None
        seen.add(window)
        return WindowRow(window, after, unverdicted)

    return parse_lines(lines, parse, PARSE_PROBLEM)


def read(context: Context) -> Figures | Problem:
    """Read consecutive measurable windows, newest first."""

    depth = _depth(context.registry)
    lines = context.query(statement(context.now(), depth))
    if isinstance(lines, Problem):
        return lines
    rows = parse_rows(lines, depth)
    if isinstance(rows, Problem):
        return rows

    by_window = {row.window: row for row in rows}
    counts: list[int] = []
    for window in range(depth):
        row = by_window.get(window)
        if row is not None and row.unverdicted:
            break
        counts.append(0 if row is None else row.after)
    return {_FIGURE: tuple(counts)} if counts else {}
