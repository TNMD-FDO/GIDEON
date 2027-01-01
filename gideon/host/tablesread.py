"""Read GIDEON's tables as the session reader and print bounded CSV."""

import argparse
import base64
import re
import secrets as token_secrets
import subprocess
import sys
from collections.abc import Callable, Sequence
from typing import Final, TextIO

from gideon.host import report, stack
from gideon.host.render.worker import WORKER_DATABASE_HOST, WORKER_DATABASE_NAME
from gideon.host.report import Problem, Timeout
from gideon.host.sysio import Host, PathLike, RealHost

_COMMAND: Final = "tables read"
_RENDERED_DIR: Final = "/etc/gideon/rendered"
_SESSION_ROLE: Final = "gideon_ro_session"
# An entry holds ids, counts, times, states, or the public corpus's text, never a user's or a
# matter's text. eval_results also holds the judge's reasons, written over the eval set's questions.
READABLE_TABLES: Final = (
    "anchors",
    "audit_log",
    "build_reports",
    "chunk_embeddings",
    "chunks",
    "citation_picks",
    "citation_signals",
    "citations",
    "cluster_treatment",
    "corpus_lockfiles",
    "documents",
    "dupe_clusters",
    "dupe_later_copies",
    "dupe_members",
    "eval_results",
    "eval_runs",
    "generation_documents",
    "generation_gold",
    "guardrail_trips",
    "held_matters",
    "index_generations",
    "known_overruled",
    "lockfile_sources",
    "maintenance_window_events",
    "opinions",
    "panel_claims",
    "panel_grades",
    "search_room",
    "search_turns",
    "section_authors",
    "section_forms",
    "sections",
    "source_snapshots",
    "stage_counts",
    "turn_log",
    "unowned_matters",
    "upload_deadline_hits",
    "upstream_observations",
)
# exempt: operational starting value. End a statement within a typical tool call.
# Revisit if a legitimate diagnostic query hits this limit.
_STATEMENT_TIMEOUT: Final = 60
# exempt: operational starting value. Leave time for Compose exec and CSV output.
# Revisit if a legitimate diagnostic script hits this limit.
_HOST_TIMEOUT: Final = 75
# exempt: operational starting value. Allow diagnostic rows while keeping host memory bounded.
# Revisit if a legitimate diagnostic result hits this limit.
_OUTPUT_BOUND: Final = 1024 * 1024
# exempt: a batch size, not a tuned figure. Let psql stream rows without buffering a whole result.
# Revisit if a legitimate diagnostic query needs a different fetch size.
_FETCH_COUNT: Final = 1000

_BINDING_NAME: Final = re.compile(r"[a-z][a-z0-9_]*")
_SQLSTATE: Final = re.compile(
    r"^(?:psql:<stdin>:[0-9]+: )?ERROR:[ \t]+([0-9A-Z]{5})[ \t]*$", re.MULTILINE
)
_MISSING_ROLE: Final = re.compile(rf'\bFATAL:[ \t]+role "{_SESSION_ROLE}" does not exist\b')

# exempt: a diagnostic's size, not a tuned figure. The refusal reads only the
# last error line, so the tail of psql's stderr is all the host keeps.
_STDERR_BOUND: Final = 64 * 1024

# Exit 4 is reserved for overflow in the wrapper. It differs from psql and Docker errors.
_OVERFLOW_STATUS: Final = 4
# The wrapper bounds stdout inside the container, keeps only the tail of
# stderr, and sends the result base64-encoded, so the host's text capture
# cannot translate a carriage return inside a CSV field.
_BOUNDED_OUTPUT: Final = """\
bound=$1
error_bound=$2
shift 2
work=$(mktemp -d) || exit 1
trap 'rm -rf -- "$work"' EXIT
{
    { "$@" 2>&1 1>&3 3>&-; printf '%s\\n' "$?" > "$work/status"; } | tail -c "$error_bound" > "$work/errors"
} 3>&1 | head -c "$((bound + 1))" > "$work/output"
written=$?
cat -- "$work/errors" >&2
size=$(stat -c %s -- "$work/output") || exit 1
if (( size > bound )); then
    exit 4
fi
if (( written != 0 )); then
    exit 1
fi
read -r code < "$work/status" || exit 1
base64 -w 0 -- "$work/output" || exit 1
exit "$code"
"""


def _refuse(problem: Problem) -> int:
    print(report.refusal(_COMMAND, problem.problem, problem.fix), file=sys.stderr)
    return 1


def _read_sql(source: TextIO) -> str | Problem:
    fix = f"Run {report.command(_COMMAND)} < file.sql with a plain SQL file."
    try:
        if source.isatty():
            return Problem("plain SQL must come from a file or pipe.", fix)
        sql = source.read()
        # A text stream can preserve undecodable bytes as surrogate characters.
        sql.encode("utf-8")
    except UnicodeError:
        return Problem("the SQL script could not be decoded as text.", fix)
    except OSError:
        return Problem("the SQL script could not be read.", fix)
    if not sql.strip():
        return Problem("the SQL script is empty.", fix)
    return sql


def _bindings(values: Sequence[str]) -> list[str] | Problem:
    names: set[str] = set()
    argv: list[str] = []
    for binding in values:
        name, equals, value = binding.partition("=")
        invalid_value = "\x00" in value or value.splitlines() not in ([], [value])
        if not equals or not _BINDING_NAME.fullmatch(name) or name in names or invalid_value:
            return Problem(
                "invalid or repeated --set binding.",
                f"Run {report.command(_COMMAND)} with --set NAME=VALUE for each variable. "
                "Use distinct names starting with a lowercase letter and containing only lowercase "
                "letters, digits, or underscores. Values must contain no NULs or line breaks.",
            )
        names.add(name)
        argv.extend(("-v", binding))
    return argv


def _status_problem(detail: str) -> Problem:
    return Problem(detail, f"Check the Postgres service with {report.command('status')}, then retry.")


def _read_failure(status: int, stderr: str) -> Problem:
    if status == _OVERFLOW_STATUS:
        return Problem(
            "the CSV result exceeded the output limit.",
            f"Use a LIMIT, an aggregate, or a narrower query, then run {report.command(_COMMAND)} again.",
        )
    if status in {125, 126, 127}:
        return _status_problem(f"the Postgres reader could not run (exit {status}).")
    if status == 2:
        if _MISSING_ROLE.search(stderr):
            return Problem(
                "the session reader role is missing.",
                report.apply_fix(),
            )
        return _status_problem("the Postgres connection failed (exit 2).")

    match = _SQLSTATE.search(stderr)
    state = match[1] if match else None
    detail = f"the Postgres reader failed with exit {status}"
    if state == "57014":
        return Timeout(
            "a SQL statement timed out (SQLSTATE 57014).",
            f"Narrow the query or split the script, then run {report.command(_COMMAND)} again.",
        )
    if state in {"42P01", "42501", "3F000"}:
        return Problem(
            f"the script named a relation the read-only role cannot see or read (SQLSTATE {state}).",
            f"Check the table name against the tables the read-only role can read: {', '.join(READABLE_TABLES)}. "
            f"If this release should grant access, run {report.command('apply')}, then retry.",
        )
    if state is not None:
        return Problem(
            f"{detail} (SQLSTATE {state}).",
            f"Check the SQL script, then run {report.command(_COMMAND)} again.",
        )
    if status == 3:
        return Problem(
            f"{detail}.",
            f"Use plain SQL without backslash commands, then run {report.command(_COMMAND)} again.",
        )
    return _status_problem(f"{detail}.")


def _read_csv(
    io: Host, rendered_dir: PathLike, bindings: list[str], sql: str, restrict_key: str
) -> str | Problem:
    argv = stack.exec_argv(
        rendered_dir, WORKER_DATABASE_HOST, "bash", "-c", _BOUNDED_OUTPUT, "bash",
        str(_OUTPUT_BOUND), str(_STDERR_BOUND),
        "psql", "-X", "-q", "--csv", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=sqlstate",
        "-v", f"FETCH_COUNT={_FETCH_COUNT}", *bindings, "-U", _SESSION_ROLE,
        "-d", f"dbname={WORKER_DATABASE_NAME} options='-c statement_timeout={_STATEMENT_TIMEOUT}s'",
        "-f", "-",
    )
    try:
        result = io.run(argv, input=f"\\restrict {restrict_key}\n{sql}", timeout=_HOST_TIMEOUT)
    except subprocess.TimeoutExpired:
        command = report.command(_COMMAND)
        return Timeout(
            "the Postgres reader timed out.",
            f"Narrow the query or split the script, then run {command} again. "
            f"If a statement may still be running, read pg_stat_activity with {command}.",
        )
    except UnicodeDecodeError:
        return _status_problem("the Postgres reader returned an unreadable result.")
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return _status_problem("the Postgres reader could not run.")
    if result.returncode != 0:
        return _read_failure(result.returncode, result.stderr)
    try:
        return base64.b64decode(result.stdout, validate=True).decode("utf-8")
    except (ValueError, UnicodeError):
        return _status_problem("the Postgres reader returned an unreadable result.")


def run_tables_read(
    args: argparse.Namespace, *, host: Host | None = None, rendered_dir: PathLike | None = None,
    stdin: TextIO | None = None, key: Callable[[], str] | None = None,
) -> int:
    """Run a plain SQL script as the session reader and print its CSV on success."""

    io = RealHost() if host is None else host
    if io.geteuid() != 0:
        return _refuse(Problem(
            "root is required.",
            report.root_fix(_COMMAND),
        ))
    sql = _read_sql(sys.stdin if stdin is None else stdin)
    if isinstance(sql, Problem):
        return _refuse(sql)
    bindings = _bindings(args.set)
    if isinstance(bindings, Problem):
        return _refuse(bindings)

    restrict_key = token_secrets.token_hex() if key is None else key()
    output = _read_csv(io, _RENDERED_DIR if rendered_dir is None else rendered_dir, bindings, sql, restrict_key)
    if isinstance(output, Problem):
        return _refuse(output)
    sys.stdout.write(output)
    return 0
