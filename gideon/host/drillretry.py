"""Queue the scheduled restore drill after an engine-lock refusal."""

import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from gideon.host import backuplock, drill, report, site, stack, unitstate
from gideon.host.render.systemd import DRILL_SERVICE_UNIT, NIGHTLY_SERVICE_UNIT
from gideon.host.render.worker import (
    METRICS_ROLE,
    WORKER_DATABASE_HOST,
    WORKER_DATABASE_NAME,
)
from gideon.host.report import Problem, StageResult, print_stage
from gideon.host.stages import aware_now, run_stage, site_problem
from gideon.host.sysio import Host, PathLike, RealHost

_COMMAND: Final = "backup drill --retry"
_SITE_PATH: Final = "/etc/gideon/site.yaml"
_RENDERED_DIR: Final = "/etc/gideon/rendered"
_AUDIT_READ_TIMEOUT_SECONDS: Final = 15.0


def _latest_was_refused(io: Host, rendered_dir: PathLike) -> bool | Problem:
    sql = f"""SELECT (detail->>'{drill.REFUSED_LOCK_KEY}') IS NOT DISTINCT FROM '{drill.ENGINE_LOCK_CODE}'
FROM public.audit_log
WHERE kind = '{drill.AUDIT_KIND}'
ORDER BY id DESC LIMIT 1;
"""
    argv = stack.exec_argv(
        rendered_dir, WORKER_DATABASE_HOST, "psql", "-U", METRICS_ROLE,
        "-d", WORKER_DATABASE_NAME, "-X", "-v", "ON_ERROR_STOP=1",
        "-v", "VERBOSITY=sqlstate", "-tA", "-f", "-",
    )
    fix = f"Check the Postgres service with {report.command('status')}, then retry."
    try:
        result = io.run(argv, input=sql, timeout=_AUDIT_READ_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return Problem("the audit log read timed out.", fix)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return Problem("the audit log reader could not run.", fix)
    if result.returncode != 0:
        if "42P01" in result.stderr.split():  # undefined_table
            return Problem("the audit log table is missing.", report.apply_fix())
        return Problem(f"the audit log reader failed with exit {result.returncode}.", fix)
    answer = result.stdout.strip()
    if answer not in {"", "t", "f"}:
        return Problem("the audit log reader returned an unreadable result.", fix)
    return answer == "t"


def _fail(stage: str, problem: Problem) -> int:
    print_stage(StageResult(stage, False, problem.problem, problem.fix))
    return 1


def run_backup_drill_retry(
    args: object,
    *,
    host: Host | None = None,
    rendered_dir: PathLike = _RENDERED_DIR,
    site_path: PathLike = _SITE_PATH,
    now: datetime | None = None,
) -> int:
    """Read the latest drill result and queue a retry if the box is ready."""

    del args
    io = host if host is not None else RealHost()
    if io.geteuid() != 0:
        print(report.refusal(_COMMAND, "root is required.", report.root_fix(_COMMAND)), file=sys.stderr)
        return 1
    loaded = site.load_site(Path(site_path), host=io)
    if loaded.errors or loaded.config is None:
        return _fail("preconditions", Problem(site_problem(loaded), f"Correct {site_path}, then retry."))
    try:
        zone = ZoneInfo(loaded.config.office.timezone)
    except ZoneInfoNotFoundError:
        return _fail("preconditions", Problem(
            "the office timezone could not be loaded.",
            f"Install timezone data or correct office.timezone in {site_path}, then retry.",
        ))
    print_stage(StageResult("preconditions", True, f"office timezone {zone.key}", ""))

    refused = _latest_was_refused(io, rendered_dir)
    if isinstance(refused, Problem):
        return _fail("last-drill", refused)
    if not refused:
        print_stage(StageResult("last-drill", True, "nothing to retry", ""))
        return 0
    print_stage(StageResult("last-drill", True, "the last drill was refused on the engine lock", ""))

    active = unitstate.is_active(io, NIGHTLY_SERVICE_UNIT)
    if isinstance(active, Problem):
        return _fail("nightly", active)
    if active:
        checked_at = aware_now(now)
        if checked_at is None:
            return _fail("nightly", Problem("the clock must be timezone-aware.", "Supply a timezone-aware clock value."))
        retry = drill.next_drill_retry(checked_at, zone)
        print_stage(StageResult(
            "nightly", True, f"{NIGHTLY_SERVICE_UNIT} is active. The retry looks again at {retry:%Y-%m-%d %H:%M %Z}", "",
        ))
        return 0
    print_stage(StageResult("nightly", True, "the nightly evaluation is idle", ""))

    try:
        holding = backuplock.held_by(io, lock=backuplock.DRILL_LOCK)
    except (OSError, UnicodeError):
        return _fail("drill", Problem(
            "could not read the drill lock.",
            f"Check access to {backuplock.DRILL_LOCK.path} and {backuplock.LOCK_TABLE}, then retry.",
        ))
    if holding.held:
        holder = holding.record
        who = "another drill" if holder is None else f"{holder.command} (pid {holder.pid})"
        print_stage(StageResult("drill", True, f"the drill lock is held by {who}", ""))
        return 0
    print_stage(StageResult("drill", True, "the drill lock is free", ""))

    started = run_stage(
        io, "start", ["systemctl", "start", "--no-block", DRILL_SERVICE_UNIT],
        f"systemd start request for {DRILL_SERVICE_UNIT}",
        f"Run systemctl status {DRILL_SERVICE_UNIT}, correct the cause, then retry.",
    )
    print_stage(started)
    return int(not started.ok)
