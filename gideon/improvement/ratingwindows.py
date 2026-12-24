"""Read turn-shape rating counts and down shares over successive 30-day windows.

Windows extend back from the report clock, newest first, and include their
start but exclude their end, except the newest window has no upper bound.
Only whole windows within the source's configured retention interval count,
up to the largest number of runs the registry asks for. A recently extended
interval or newly enabled source may leave an older window partly empty,
understating its count.
Each row's series stops at the first window with no rating for that row.
Unreadable and unjoined ratings are outside every figure.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from gideon.guardrail.writer import bounded_id
from gideon.host.report import Problem
from gideon.improvement.sections import (
    FEEDBACK_WINDOW_DAYS,
    Context,
    shape,
    window_cutoff,
)
from gideon.improvement.triggers import TriggerRegistry

if TYPE_CHECKING:
    from gideon.improvement.measures import Figures


def _depth(registry: TriggerRegistry) -> int:
    return max((
        clause.runs
        for trigger in registry.triggers if trigger.measure == "ratings" and trigger.condition is not None
        for clause in trigger.condition.clauses
    ), default=1)


def read(context: Context) -> Figures | Problem:
    """Read the requested windows of rating figures through the shared shape summary."""

    reading = context.feedback()
    if isinstance(reading, Problem):
        return reading
    depth = min(reading.covered_days // FEEDBACK_WINDOW_DAYS, _depth(context.registry))
    if depth <= 0:
        return {}

    now = context.now()
    cutoff = window_cutoff(now, depth * FEEDBACK_WINDOW_DAYS)
    message_ids = {
        checked for record in reading.records
        if record.created_at >= cutoff and (checked := bounded_id(record.message_id)) is not None
    }
    lines = context.query(shape.statement(message_ids)) if message_ids else ()
    if isinstance(lines, Problem):
        return lines
    rows = shape.parse_rows(lines, message_ids)
    if isinstance(rows, Problem):
        return rows

    series: dict[str, list[tuple[int, int]]] = {name: [] for name in shape.ROW_NAMES}
    for window in range(depth):
        end = window_cutoff(now, window * FEEDBACK_WINDOW_DAYS)
        window_reading = reading
        if window:
            window_reading = replace(
                reading,
                records=tuple(record for record in reading.records if record.created_at < end),
                days=FEEDBACK_WINDOW_DAYS,
            )
        summary = shape.summarise(window_reading, rows, end)
        for figure in summary.figures:
            share = shape.down_share(figure.up, figure.down)
            values = series[figure.name]
            # A gap ends the series so a later rating cannot stand for a missing window.
            if share is not None and len(values) == window:
                values.append((figure.up + figure.down, share))

    figures: dict[str, tuple[int, ...]] = {}
    for name, values in series.items():
        if values:
            prefix = name.replace("/", "_")
            figures[f"{prefix}_rated"] = tuple(rated for rated, _ in values)
            figures[f"{prefix}_down_pct"] = tuple(share for _, share in values)
    return figures
