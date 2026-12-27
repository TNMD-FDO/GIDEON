"""Expire operational partitions through the audited retention function."""

import json
import math
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Final

import gideon
from gideon.host import audit, keptturns, report, stack
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike

RETENTION_ROLE: Final = "gideon_retention"
PARTITIONED_TABLES: Final = (
    "audit_log", "guardrail_trips", "eval_runs", "eval_results", "search_turns",
    "turn_log", "panel_grades", "panel_claims", "maintenance_window_events",
    "upload_deadline_hits",
)
# exempt: office policy, the operational record's one-year retention.
YEAR_DAYS: Final = 365
_DAY_SECONDS: Final = 24 * 60 * 60
_IDENTIFIER: Final = re.compile(r"[a-z_][a-z0-9_]{0,62}")
_REFUSALS: Final = ("not-listed", "not-a-partition", "not-past")


def year_cutoff(start_second: int) -> int:
    """The second a year before the run's start, the one cutoff of both retention stages."""

    return start_second - YEAR_DAYS * _DAY_SECONDS


_CATALOGUE: Final = """WITH parents AS (
    SELECT parent.oid, parent.relname, parent.relnamespace
    FROM pg_partitioned_table AS partitioned
    JOIN pg_class AS parent ON parent.oid = partitioned.partrelid
    JOIN pg_namespace AS ns ON ns.oid = parent.relnamespace
    WHERE ns.nspname = 'public'
), bounds AS (
    SELECT parent.relname AS table_name, child.relname AS partition_name, child.relkind,
           CASE WHEN child.relnamespace = parent.relnamespace THEN
               substring(pg_get_expr(child.relpartbound, child.oid) FROM
                         '^FOR VALUES FROM [(]''[^'']+''[)] TO [(]''([^'']+)''[)]$')
           END AS upper_text
    FROM parents AS parent
    JOIN pg_inherits AS inheritance ON inheritance.inhparent = parent.oid
    JOIN pg_class AS child ON child.oid = inheritance.inhrelid
    WHERE child.relispartition
), instants AS (
    SELECT table_name, partition_name, relkind,
           CASE WHEN pg_input_is_valid(upper_text, 'timestamp with time zone')
                THEN upper_text::timestamptz END AS upper_bound
    FROM bounds
)
SELECT json_build_object('table', relname, 'partition', NULL, 'kind', 'p', 'upper_bound', NULL)
FROM parents
UNION ALL
SELECT json_build_object('table', table_name, 'partition', partition_name, 'kind', relkind,
                         'upper_bound', CASE WHEN isfinite(upper_bound)
                                             THEN extract(epoch FROM upper_bound) END)
FROM instants;
"""
_DROP: Final = "SELECT public.operational_partition_drop(:'v_table', :'v_partition', :'v_run_id'::uuid, :'v_release');\n"


@dataclass(frozen=True, slots=True)
class ListingEntry:
    """One catalogue parent or direct partition and its upper bound as epoch seconds."""

    table: str
    partition: str | None
    kind: str
    upper_bound: int | float | None


@dataclass(frozen=True, slots=True)
class Selection:
    """Expired partitions in table order, and discrepancies in the catalogue."""

    cutoff: int
    by_table: dict[str, tuple[str, ...]]
    unlisted: tuple[str, ...]
    missing: tuple[str, ...]
    unreadable: int


@dataclass(frozen=True, slots=True)
class DropResult:
    """The partition stage's counts and first problems."""

    tables: int = 0
    partitions: int = 0
    selected: int = 0
    dropped: int = 0
    busy: int = 0
    refused: int = 0
    unreadable: int = 0
    unlisted: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    audit_written: int = 0
    problem: Problem | None = field(default=None, repr=False)
    audit_problem: Problem | None = field(default=None, repr=False)


def _logs_fix(rendered_dir: PathLike) -> str:
    return f"Run {stack.logs_fix(rendered_dir, keptturns.POSTGRES_SERVICE)}, then retry."


def _run_psql(host: Host, rendered_dir: PathLike, sql: str, action: str) -> str | Problem:
    argv = keptturns.psql_argv(rendered_dir, RETENTION_ROLE, keptturns.KEEPER_DATABASE, "-v", "VERBOSITY=sqlstate")
    fix = _logs_fix(rendered_dir)
    try:
        result = host.run(argv, input=sql)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return Problem(f"partition {action} command could not run", fix)
    if result.returncode != 0:
        states = result.stderr.split()
        if "42883" in states:  # undefined_function
            return Problem(f"partition {action} failed: a database function is missing", report.apply_fix())
        if "42P01" in states:  # undefined_table
            return Problem(f"partition {action} failed: a database table is missing", report.apply_fix())
        return Problem(f"partition {action} failed with exit code {result.returncode}", fix)
    return result.stdout


def read_catalogue(host: Host, rendered_dir: PathLike) -> tuple[ListingEntry, ...] | Problem:
    """Read all public partitioned parents and their children in one statement."""

    result = _run_psql(host, rendered_dir, _CATALOGUE, "catalogue read")
    if isinstance(result, Problem):
        return result
    entries: list[ListingEntry] = []
    seen: set[tuple[str, str | None]] = set()
    try:
        for line in result.splitlines():
            row = json.loads(line)
            if not isinstance(row, dict) or row.keys() != {"table", "partition", "kind", "upper_bound"}:
                raise ValueError
            table, partition, kind, bound = (row[key] for key in ("table", "partition", "kind", "upper_bound"))
            if not isinstance(table, str) or not _IDENTIFIER.fullmatch(table):
                raise ValueError
            if partition is None:
                if kind != "p" or bound is not None:
                    raise ValueError
            elif not isinstance(partition, str) or not _IDENTIFIER.fullmatch(partition) or kind not in ("r", "p", "f"):
                raise ValueError
            if bound is not None and (
                not isinstance(bound, (int, float)) or isinstance(bound, bool) or not math.isfinite(bound)
            ):
                raise ValueError
            if (table, partition) in seen:
                raise ValueError
            seen.add((table, partition))
            entries.append(ListingEntry(table, partition, kind, bound))
        if any((entry.table, None) not in seen for entry in entries):
            raise ValueError
    except (ValueError, OverflowError, RecursionError):
        return Problem("partition catalogue read returned invalid rows", _logs_fix(rendered_dir))
    return tuple(entries)


def select_partitions(
    listing: Sequence[ListingEntry], start_second: int, tables: Sequence[str] = PARTITIONED_TABLES,
) -> Selection:
    """Select only whole expired ranges, oldest first within each listed table."""

    cutoff = year_cutoff(start_second)
    present = {entry.table for entry in listing if entry.partition is None}
    candidates: dict[str, list[tuple[int | float, str]]] = {table: [] for table in tables}
    unreadable = 0
    for entry in listing:
        if entry.partition is None:
            continue
        if entry.kind != "r" or entry.upper_bound is None:
            unreadable += 1
        elif entry.table in candidates and entry.upper_bound <= cutoff:
            candidates[entry.table].append((entry.upper_bound, entry.partition))
    return Selection(
        cutoff=cutoff,
        by_table={table: tuple(name for _, name in sorted(choices)) for table, choices in candidates.items() if choices},
        unlisted=tuple(sorted(present - candidates.keys())),
        missing=tuple(table for table in tables if table not in present),
        unreadable=unreadable,
    )


def _selection_problem(selection: Selection, rendered_dir: PathLike) -> Problem | None:
    issues = []
    if selection.unlisted:
        issues.append(f"unlisted tables: {', '.join(selection.unlisted)}")
    if selection.missing:
        issues.append(f"missing tables: {', '.join(selection.missing)}")
    if selection.unreadable:
        issues.append(f"unreadable partitions: {selection.unreadable}")
    if not issues:
        return None
    if selection.missing:
        fix = report.apply_fix()
    elif selection.unlisted:
        # The release's list names every table its migrations partition, so an
        # unlisted one was made outside the release and only its maker can judge it.
        fix = "Drop the unlisted table if it was made by hand, or upgrade to a release that lists it."
    else:
        fix = _logs_fix(rendered_dir)
    return Problem(". ".join(issues), fix)


def _drop(host: Host, rendered_dir: PathLike, table: str, partition: str, run_id: str) -> str | Problem:
    sql = "\n".join((
        audit.set_variable("v_table", table), audit.set_variable("v_partition", partition),
        audit.set_variable("v_run_id", run_id), audit.set_variable("v_release", gideon.__version__),
        _DROP,
    ))
    answer = _run_psql(host, rendered_dir, sql, f"drop for {table}")
    if isinstance(answer, Problem):
        return answer
    outcome = answer.strip()
    if outcome not in ("dropped", "busy", *_REFUSALS):
        return Problem(f"partition drop for {table} returned an invalid outcome", _logs_fix(rendered_dir))
    return outcome


def run(host: Host, rendered_dir: PathLike, *, run_id: str, start_second: int) -> DropResult:
    """Record the intent and call the drop function once per selected partition."""

    listing = read_catalogue(host, rendered_dir)
    if isinstance(listing, Problem):
        return DropResult(problem=listing)
    selection = select_partitions(listing, start_second)
    table_count = sum(entry.partition is None for entry in listing)
    result = DropResult(
        tables=table_count, partitions=len(listing) - table_count,
        selected=sum(map(len, selection.by_table.values())), unreadable=selection.unreadable,
        unlisted=selection.unlisted, missing=selection.missing,
        problem=_selection_problem(selection, rendered_dir),
    )
    if not result.selected:
        return result
    row = audit.AuditRow(
        run_id=run_id, kind="partition_drop", actor_user_id=None, user_id=None, chat_id=None, kb_ids=(),
        detail={"cutoff": selection.cutoff, "days": YEAR_DAYS, "partitions": selection.by_table},
    )
    try:
        audit_failure = audit.write_rows(host, rendered_dir, (row,))
    except (OSError, subprocess.SubprocessError, UnicodeError):
        audit_failure = "command could not run"
    if audit_failure is not None:
        problem = Problem("Retention partition drop intent audit write failed.", _logs_fix(rendered_dir))
        return replace(result, problem=problem, audit_problem=problem)
    result = replace(result, audit_written=1)
    for table, partitions in selection.by_table.items():
        for partition in partitions:
            answer = _drop(host, rendered_dir, table, partition, run_id)
            if isinstance(answer, Problem):
                return replace(result, problem=result.problem or answer)
            if answer == "dropped":
                result = replace(result, dropped=result.dropped + 1, audit_written=result.audit_written + 1)
            elif answer == "busy":
                result = replace(result, busy=result.busy + 1)
            else:
                detail = f"partition drop for {table} returned {answer}"
                fix = report.apply_fix()
                if answer == "not-past":
                    detail += ". The database clock disagrees with the retention cutoff."
                    fix = "Check the host and Postgres clocks, then retry."
                result = replace(result, refused=result.refused + 1, problem=result.problem or Problem(detail, fix))
    return result


def counts_text(result: DropResult) -> str:
    """Render the partition stage's counts for the sweep's counted row."""

    return (
        f"tables={result.tables}, partitions={result.partitions}, selected={result.selected}, "
        f"dropped={result.dropped}, busy={result.busy}, refused={result.refused}, unreadable={result.unreadable}, "
        f"unlisted={len(result.unlisted)}, missing={len(result.missing)}"
    )
