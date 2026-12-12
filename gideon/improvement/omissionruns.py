"""Read release evaluation runs for the omission trigger figures.

Each slice contributes its newest qualifying run per release. Its readings
stop at the first such run without measured rows. The re-plan totals use the
same reading position across slices, while both reranker figures come from
the same judgments run.

The nightly carries judgments, lookup, unanswerable, section attribution,
treatment, and existence. The weekly carries judgments, retrieval, trap,
poisoned premise, and synthesis in its shipped passes. Arm runs are excluded
from the release figures.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from itertools import takewhile
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol

from gideon.host.render.ci import PRODUCTION_STACK
from gideon.host.report import Problem
from gideon.host.sysio import Host
from gideon.improvement.sections import Context, parse_lines, utc_time, window_cutoff

if TYPE_CHECKING:
    from gideon.improvement.measures import Figures

SLICES: Final[tuple[str, ...]] = (
    "judgments",
    "research-qa-retrieval",
    "research-qa-synthesis",
    "research-qa-lookup",
    "research-qa-unanswerable",
    "research-qa-section-attribution",
    "research-qa-treatment",
    "research-qa-existence",
    "research-qa-trap",
    "research-qa-poisoned-premise",
)
KINDS: Final[tuple[str, ...]] = ("manual", "nightly", "weekly-off")
LOOKBACK_DAYS: Final[int] = 90
DEFINITION_ID: Final[str] = "omission@1"
TAG_ARGS: Final[tuple[str, ...]] = (
    "for-each-ref",
    "--format=%(refname:strip=2)%09%(objecttype)%09%(objectname)%09%(*objecttype)%09%(*objectname)",
    "refs/tags/v*",
)
TAG_PROBLEM: Final[str] = "release tags could not be read"
TAG_FIX: Final[str] = "Restore access to the git tags in the release checkout, then retry."
PARSE_PROBLEM: Final[str] = "metrics reader returned {count} unreadable omission run rows"

_KINDS_SQL: Final[str] = ", ".join(f"'{kind}'" for kind in KINDS)


def qualifying_runs(slices: tuple[str, ...]) -> str:
    """Join results to qualifying runs, with a shared UTC cutoff placeholder."""

    slices_sql = ", ".join(f"'{name}'" for name in slices)
    return f"""\
    FROM eval_runs AS run
    JOIN index_generations AS generation ON generation.gen_id = run.generation_id
    LEFT JOIN eval_results AS result ON result.run_id = run.run_id
                                   AND result.run_started_at = run.started_at
                                   AND result.run_started_at >= '{{cutoff}}'
    WHERE run.stack = '{PRODUCTION_STACK}' AND NOT run.partial
      AND run.kind IN ({_KINDS_SQL}) AND run.slice IN ({slices_sql})
      AND run.git_dirty IS FALSE AND run.git_sha IS NOT NULL
      AND generation.promoted_at <= run.started_at
      AND (generation.retired_at IS NULL OR generation.retired_at >= run.started_at)
      AND run.started_at >= '{{cutoff}}'"""


OMISSION_STATEMENT: Final[str] = f"""
WITH run_results AS (
    SELECT run.run_id, run.started_at, run.slice, run.product_version,
           run.git_sha, run.verdict, run.overrides, result.run_id AS result_run_id,
           CASE WHEN jsonb_typeof(result.metrics->'omission') = 'object'
                     AND result.metrics->'omission'->>'definition' = '{DEFINITION_ID}'
                THEN result.metrics->'omission' END AS omission
{qualifying_runs(SLICES)}
)
SELECT run_id, to_char(started_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
       slice, product_version, git_sha, verdict, overrides::text,
       count(result_run_id), count(omission),
       coalesce(sum((omission->>'outside_final_set_beyond_depth')::bigint), 0),
       count(*) FILTER (WHERE omission->'abstained' = 'true'::jsonb
                          AND (omission->>'absent_from_pool')::bigint > 0)
FROM run_results
GROUP BY run_id, started_at, slice, product_version, git_sha, verdict, overrides;
""".strip()

_SHA_PATTERN: Final[str] = r"[0-9a-f]{40}"
_SLICE_PATTERN: Final[str] = "|".join(map(re.escape, SLICES))
_RUN_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\|"
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z)\|"
    rf"({_SLICE_PATTERN})\|([A-Za-z0-9][A-Za-z0-9.+_-]*)\|({_SHA_PATTERN})\|"
    r"(pass|fail)\|(.*)\|([0-9]+)\|([0-9]+)\|([0-9]+)\|([0-9]+)"
)


@dataclass(frozen=True, slots=True)
class RunRow:
    """One recorded evaluation run and its omission aggregates."""

    run_id: str
    start: datetime
    slice: str
    product_version: str
    git_sha: str
    verdict: str
    overrides: Mapping[str, object] = field(repr=False)
    result_rows: int
    measured_rows: int
    gold_beyond_depth: int
    false_abstentions: int


def statement(now: float) -> str:
    """Build the per-run query with a UTC cutoff from the report clock."""

    return OMISSION_STATEMENT.format(cutoff=run_cutoff(now))


def run_cutoff(now: float) -> str:
    """Format the UTC cutoff shared by the release run readers."""

    return utc_time(window_cutoff(now, LOOKBACK_DAYS))


def _parse_row(line: str) -> RunRow | None:
    match = _RUN_PATTERN.fullmatch(line)
    if match is None:
        return None

    run_id, start, slice_name, version, sha, verdict, overrides_text, *counts = match.groups()
    try:
        started_at = datetime.fromisoformat(start)
        overrides = json.loads(overrides_text)
        result_rows, measured_rows, gold_beyond_depth, false_abstentions = map(int, counts)
    except (ValueError, RecursionError):
        return None
    if not isinstance(overrides, dict):
        return None

    return RunRow(
        run_id, started_at, slice_name, version, sha, verdict, overrides,
        result_rows, measured_rows, gold_beyond_depth, false_abstentions,
    )


def parse_rows(lines: tuple[str, ...]) -> tuple[RunRow, ...] | Problem:
    """Parse the run columns and report unreadable lines by count only."""

    return parse_lines(lines, _parse_row, PARSE_PROBLEM)


def tag_commits(stdout: str) -> dict[str, str]:
    """Read the commit of each lightweight or annotated release tag."""

    commits: dict[str, str] = {}
    for line in stdout.splitlines():
        columns = line.split("\t")
        if len(columns) != 5:
            continue
        tag, kind, sha, peeled_kind, peeled_sha = columns
        if kind == "tag":
            kind, sha = peeled_kind, peeled_sha
        if kind == "commit" and re.fullmatch(_SHA_PATTERN, sha):
            commits[tag] = sha
    return commits


def read_tag_commits(host: Host, checkout_root: Path) -> Mapping[str, str] | Problem:
    """List release tags from the checkout and read their commits."""

    from gideon.evaluation.command import git_argv

    try:
        result = host.run(git_argv(checkout_root, *TAG_ARGS))
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return Problem(TAG_PROBLEM, TAG_FIX)
    if result.returncode != 0:
        return Problem(TAG_PROBLEM, TAG_FIX)
    return tag_commits(result.stdout)


class _RunProvenance(Protocol):
    @property
    def slice(self) -> str: ...

    @property
    def product_version(self) -> str: ...

    @property
    def git_sha(self) -> str: ...

    @property
    def overrides(self) -> Mapping[str, object]: ...


def released_plain_runs[T: _RunProvenance](
    runs: tuple[T, ...], context: Context,
) -> list[T] | Problem:
    """Keep runs with the released commit and their slice's plain settings."""

    from gideon.evaluation.slices import SLICE_RUNNERS, is_plain_run

    commits = context.release_tags()
    if isinstance(commits, Problem):
        return commits
    return [
        run for run in runs
        if commits.get(f"v{run.product_version}") == run.git_sha
        and is_plain_run(SLICE_RUNNERS[run.slice], run.overrides)
    ]


def _figures(runs: list[RunRow]) -> Figures:
    by_slice: dict[str, dict[str, RunRow]] = {name: {} for name in SLICES}
    for run in sorted(runs, key=lambda row: (row.start, row.run_id), reverse=True):
        by_slice[run.slice].setdefault(run.product_version, run)

    readings = {
        name: tuple(takewhile(lambda run: run.measured_rows > 0, versions.values()))
        for name, versions in by_slice.items()
    }
    totals = tuple(
        sum(run.false_abstentions for run in position)
        for position in zip(*readings.values(), strict=False)
    )
    figures: dict[str, tuple[int, ...]] = {}
    if totals:
        figures["false_abstentions_absent_from_pool"] = totals
    judgments = readings["judgments"]
    if judgments:
        figures["judgments_gate_failed"] = tuple(int(run.verdict == "fail") for run in judgments)
        figures["judgments_gold_beyond_depth"] = tuple(run.gold_beyond_depth for run in judgments)
    return figures


def read(context: Context) -> Figures | Problem:
    """Read the metrics record and verify the release behind each candidate run."""

    lines = context.query(statement(context.now()))
    if isinstance(lines, Problem):
        return lines
    if not lines:
        return {}
    runs = parse_rows(lines)
    if isinstance(runs, Problem):
        return runs

    released = released_plain_runs(runs, context)
    return released if isinstance(released, Problem) else _figures(released)
