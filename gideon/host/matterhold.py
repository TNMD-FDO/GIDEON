"""Set, lift, and list litigation holds on matters."""

import argparse
import re
import subprocess
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import gideon
from gideon.host import audit, keptturns, owuifeedbackshapes, report, site, stack
from gideon.host.render.worker import (
    METRICS_ROLE,
    WORKER_DATABASE_HOST,
    WORKER_DATABASE_NAME,
)
from gideon.host.report import Problem
from gideon.host.stages import site_problem
from gideon.host.sysio import Host, PathLike, RealHost

COMMAND_PATH: Final = "matters hold"
HOLDS_ROLE: Final = "gideon_holds"
# The host cannot import evaluation.evalset. An asker must be a known role.
ASKER_PATTERN: Final = re.compile(
    r"(?:CHU-attorney|CHU-investigator|CHU-paralegal|TRAD-attorney|"
    r"TRAD-investigator|TRAD-legal-assistant|support|CSA)-[1-9][0-9]*"
)
_SITE_PATH: Final = "/etc/gideon/site.yaml"
_RENDERED_DIR: Final = "/etc/gideon/rendered"
_SQLSTATE: Final = re.compile(r"^(?:psql:<stdin>:[0-9]+: )?(?:ERROR|FATAL):[ \t]+([0-9A-Z]{5})[ \t]*$", re.MULTILINE)
_START: Final = """to_char(held_since AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')"""
_LIST: Final = f"""SELECT kb_id, {_START}
FROM public.held_matters
ORDER BY held_since, kb_id;
"""


@dataclass(frozen=True, slots=True)
class Outcome:
    """One decision, carrying the start even when the hold just ended."""

    kb_id: str
    outcome: str
    held_since: datetime | None

    def __post_init__(self) -> None:
        if not _valid_id(self.kb_id):
            raise ValueError("invalid matter id")
        if self.outcome in ("no_matter", "not_held") and self.held_since is None:
            return
        if (
            self.outcome in ("set", "already_held", "lifted")
            and isinstance(self.held_since, datetime) and self.held_since.tzinfo is UTC
        ):
            return
        raise ValueError("invalid hold outcome")


@dataclass(frozen=True, slots=True)
class HeldMatter:
    """One matter on the held list."""

    kb_id: str
    held_since: datetime

    def __post_init__(self) -> None:
        if not _valid_id(self.kb_id):
            raise ValueError("invalid matter id")
        if not isinstance(self.held_since, datetime) or self.held_since.tzinfo is not UTC:
            raise ValueError("invalid hold start")


def _valid_id(value: str) -> bool:
    return isinstance(value, str) and owuifeedbackshapes.ID_SHAPE.fullmatch(value) is not None


def _refuse(problem: Problem) -> int:
    print(report.refusal(COMMAND_PATH, problem.problem, problem.fix), file=sys.stderr)
    return 1


def _arguments(args: argparse.Namespace) -> Problem | None:
    list_command = report.command(f"{COMMAND_PATH} --list")
    if args.list:
        if args.kb_id is not None or args.lift or args.asked_by is not None:
            return Problem("--list takes no matter id, --lift, or --asked-by.", f"Run {list_command} alone.")
    elif args.kb_id is None:
        return Problem(
            "a matter id is required without --list.",
            f"Run {report.command(f'{COMMAND_PATH} <kb-id>')} or {list_command}.",
        )
    elif not _valid_id(args.kb_id):
        return Problem("the matter id is invalid.", "Use the knowledge base's id from its address in the frontend.")
    elif args.asked_by is not None and not ASKER_PATTERN.fullmatch(args.asked_by):
        return Problem("the --asked-by role ID is invalid.", "Use a role ID such as CSA-1.")
    return None


def _query(host: Host, argv: list[str], sql: str, fix: str) -> list[str] | Problem:
    try:
        result = host.run(argv, input=sql)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return Problem("the litigation hold query could not run.", fix)
    if result.returncode != 0:
        detail = f"hold query failed with exit code {result.returncode}"
        match = _SQLSTATE.search(result.stderr)
        if match:
            detail += f" (SQLSTATE {match[1]})"
            if match[1] in ("42883", "42P01"):
                fix = report.apply_fix()
        return Problem(detail, fix)
    return result.stdout.splitlines()


def _instant(text: str) -> datetime:
    form = "%Y-%m-%dT%H:%M:%SZ"
    instant = datetime.strptime(text, form).replace(tzinfo=UTC)
    if instant.strftime(form) != text:
        raise ValueError("invalid hold instant")
    return instant


def _record(host: Host, rendered_dir: PathLike, kb_id: str, lift: bool, asked_by: str | None) -> Outcome | Problem:
    bindings = [
        audit.set_variable("v_run_id", str(uuid.uuid4())),
        audit.set_variable("v_release", gideon.__version__),
        audit.set_variable("v_kb_id", kb_id),
        audit.set_variable("v_act", "lift" if lift else "set"),
    ]
    if asked_by is not None:
        bindings.append(audit.set_variable("v_asked_by", asked_by))
    asker = ":'v_asked_by'" if asked_by is not None else "NULL"
    sql = "\n".join((
        *bindings,
        f"SELECT outcome, {_START}",
        f"FROM public.matter_hold_record(:'v_run_id'::uuid, :'v_release', :'v_kb_id', :'v_act', {asker});",
        "",
    ))
    argv = keptturns.psql_argv(rendered_dir, HOLDS_ROLE, keptturns.KEEPER_DATABASE, "-v", "VERBOSITY=sqlstate")
    fix = f"Run {stack.logs_fix(rendered_dir, keptturns.POSTGRES_SERVICE)}, then retry."
    rows = _query(host, argv, sql, fix)
    if isinstance(rows, Problem):
        return rows
    try:
        row, = rows
        word, start = row.split("|")
        expected = ("lifted", "not_held") if lift else ("set", "already_held")
        if word == "no_matter" or word in expected:
            return Outcome(kb_id, word, _instant(start) if start else None)
    except ValueError:
        pass
    return Problem("the hold function returned an invalid reply.", fix)


def _read(host: Host, rendered_dir: PathLike) -> list[HeldMatter] | Problem:
    argv = stack.exec_argv(
        rendered_dir, WORKER_DATABASE_HOST, "psql", "-U", METRICS_ROLE,
        "-d", WORKER_DATABASE_NAME, "-X", "-v", "ON_ERROR_STOP=1",
        "-v", "VERBOSITY=sqlstate", "-tA", "-f", "-",
    )
    fix = f"Check the Postgres service with {report.command('status')}, then retry."
    rows = _query(host, argv, _LIST, fix)
    if isinstance(rows, Problem):
        return rows
    matters = []
    try:
        for row in rows:
            kb_id, start = row.split("|")
            matters.append(HeldMatter(kb_id, _instant(start)))
    except ValueError:
        return Problem("the held matters reader returned an invalid row.", fix)
    return matters


def _since(instant: datetime, zone: ZoneInfo) -> str:
    return f"held since {instant.astimezone(zone):%Y-%m-%d %H:%M}"


def _line(result: Outcome, zone: ZoneInfo) -> str:
    prefix = f"matter {result.kb_id}: "
    if result.held_since is None:
        return prefix + "not held; nothing written"
    since = _since(result.held_since, zone)
    if result.outcome == "already_held":
        return f"{prefix}already {since}; nothing written"
    if result.outcome == "lifted":
        return f"{prefix}hold lifted, {since}"
    return prefix + since


def run_matters_hold(
    args: argparse.Namespace, *, host: Host | None = None, rendered_dir: PathLike | None = None,
    site_path: PathLike | None = None,
) -> int:
    """Report the database's decision or list the standing holds in office time."""

    io = RealHost() if host is None else host
    if io.geteuid() != 0:
        return _refuse(Problem("root is required.", report.root_fix(COMMAND_PATH)))
    problem = _arguments(args)
    if problem:
        return _refuse(problem)
    path = Path(_SITE_PATH if site_path is None else site_path)
    loaded = site.load_site(path, host=io)
    if loaded.errors or loaded.config is None:
        return _refuse(Problem(
            site_problem(loaded) or "the site file is invalid.",
            f"Correct the site file, then run {report.command(COMMAND_PATH)} again.",
        ))
    try:
        zone = ZoneInfo(loaded.config.office.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        return _refuse(Problem(
            "the office timezone could not be loaded.",
            f"Install timezone data or correct office.timezone in {path}, then run {report.command(COMMAND_PATH)} again.",
        ))

    directory = _RENDERED_DIR if rendered_dir is None else rendered_dir
    if args.list:
        matters = _read(io, directory)
        if isinstance(matters, Problem):
            return _refuse(matters)
        print("\n".join(f"{item.kb_id} {_since(item.held_since, zone)}" for item in matters) or "no matter is held")
    else:
        result = _record(io, directory, args.kb_id, args.lift, args.asked_by)
        if isinstance(result, Problem):
            return _refuse(result)
        if result.outcome == "no_matter":
            return _refuse(Problem(
                "no matter has this id.",
                "Use the knowledge base's id from its address in the frontend. "
                "A knowledge base with no file yet has no record to hold.",
            ))
        print(_line(result, zone))
    return 0
