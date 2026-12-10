"""Read release runs for the unsupported share of source claims.

Each answerable slice contributes its newest qualifying run within a product
version. A version supplies a value when every slice holds a support reading,
none reports an attribution-missing claim, and at least one claim was graded.
A slice whose answers held no source claim is measured and adds zero to both
sums. A version missing a slice is never completed from another version. The
share pools claims across the slices and reads newest versions first by their
newest run.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Final

from gideon.host.report import Problem
from gideon.improvement import omissionruns
from gideon.improvement.sections import Context, parse_lines

if TYPE_CHECKING:
    from gideon.improvement.measures import Figures

SLICES: Final[tuple[str, ...]] = tuple(
    name for name in omissionruns.SLICES
    if name.startswith("research-qa-") and name != "research-qa-unanswerable"
)
DEFINITION_ID: Final[str] = "span-grounding@1"
PARSE_PROBLEM: Final[str] = "metrics reader returned {count} unreadable support run rows"

SUPPORT_STATEMENT: Final[str] = f"""
WITH run_results AS (
    SELECT run.run_id, run.started_at, run.slice, run.product_version,
           run.git_sha, run.overrides,
           CASE WHEN NOT (result.metrics ? 'problem') THEN result.run_id END AS result_run_id,
           CASE WHEN NOT (result.metrics ? 'problem')
                     AND result.support->>'definition' = '{DEFINITION_ID}'
                     AND jsonb_typeof(result.support->'claims') = 'array'
                THEN result.support->'claims' END AS support_claims
{omissionruns.qualifying_runs(SLICES)}
)
SELECT run_id, to_char(started_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
       slice, product_version, git_sha, overrides::text,
       count(result_run_id), count(support_claims), coalesce(sum(claims.graded), 0),
       coalesce(sum(claims.unsupported), 0), coalesce(sum(claims.attribution_missing), 0)
FROM run_results
CROSS JOIN LATERAL (
    SELECT count(*) FILTER (WHERE claim ? 'verdict') AS graded,
           count(*) FILTER (WHERE claim->>'verdict' = 'unsupported') AS unsupported,
           count(*) FILTER (WHERE claim->>'failed' = 'attribution-missing') AS attribution_missing
    FROM jsonb_array_elements(coalesce(support_claims, '[]'::jsonb)) AS entries(claim)
    WHERE jsonb_typeof(claim) = 'object'
) AS claims
GROUP BY run_id, started_at, slice, product_version, git_sha, overrides;
""".strip()

_SLICE_PATTERN: Final[str] = "|".join(map(re.escape, SLICES))
_RUN_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\|"
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z)\|"
    rf"({_SLICE_PATTERN})\|([A-Za-z0-9][A-Za-z0-9.+_-]*)\|([0-9a-f]{{40}})\|"
    r"(.*)\|([0-9]+)\|([0-9]+)\|([0-9]+)\|([0-9]+)\|([0-9]+)"
)


@dataclass(frozen=True, slots=True)
class RunRow:
    """One recorded evaluation run and its support aggregates."""

    run_id: str
    start: datetime
    slice: str
    product_version: str
    git_sha: str
    overrides: Mapping[str, object] = field(repr=False)
    result_rows: int
    measured_rows: int
    graded: int
    unsupported: int
    attribution_missing: int


def statement(now: float) -> str:
    """Build the per-run query with a UTC cutoff from the report clock."""

    return SUPPORT_STATEMENT.format(cutoff=omissionruns.run_cutoff(now))


def _parse_row(line: str) -> RunRow | None:
    match = _RUN_PATTERN.fullmatch(line)
    if match is None:
        return None

    run_id, start, slice_name, version, sha, overrides_text, *counts = match.groups()
    try:
        started_at = datetime.fromisoformat(start)
        overrides = json.loads(overrides_text)
        result_rows, measured_rows, graded, unsupported, attribution_missing = map(int, counts)
    except (ValueError, RecursionError):
        return None
    if not isinstance(overrides, dict):
        return None

    return RunRow(
        run_id, started_at, slice_name, version, sha, overrides,
        result_rows, measured_rows, graded, unsupported, attribution_missing,
    )


def parse_rows(lines: tuple[str, ...]) -> tuple[RunRow, ...] | Problem:
    """Parse the run columns and report unreadable lines by count only."""

    return parse_lines(lines, _parse_row, PARSE_PROBLEM)


def _figures(runs: list[RunRow]) -> Figures:
    by_version: dict[str, dict[str, RunRow]] = {}
    for run in sorted(runs, key=lambda row: (row.start, row.run_id), reverse=True):
        by_version.setdefault(run.product_version, {}).setdefault(run.slice, run)

    values: list[float] = []
    for slices in by_version.values():
        if len(slices) != len(SLICES):
            continue
        readings = slices.values()
        if any(run.measured_rows == 0 or run.attribution_missing for run in readings):
            continue
        graded = sum(run.graded for run in readings)
        if graded:
            values.append(round(sum(run.unsupported for run in readings) / graded, 4))
    return {"unsupported_claim_share": tuple(values)} if values else {}


def read(context: Context) -> Figures | Problem:
    """Read support aggregates and verify the release behind each candidate run."""

    lines = context.query(statement(context.now()))
    if isinstance(lines, Problem):
        return lines
    if not lines:
        return {}
    runs = parse_rows(lines)
    if isinstance(runs, Problem):
        return runs

    released = omissionruns.released_plain_runs(runs, context)
    return released if isinstance(released, Problem) else _figures(released)
