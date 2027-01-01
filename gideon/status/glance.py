"""Read and format the independent facts in the at-a-glance block."""

import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import gideon
from gideon.evaluation import record
from gideon.host import announcements, backupset, report, stack, tls, windowrecord
from gideon.host.checks import format_gb
from gideon.host.checks.capacity import DATA_DF_ARGV, parse_size_and_available
from gideon.host.owuifeedbackshapes import ID_SHAPE
from gideon.host.render import worker
from gideon.host.report import Problem, one_line
from gideon.host.sysio import Host, PathLike
from gideon.improvement import sections


def _retry_fix(path: str) -> str:
    return f"Run {report.command(path)}, then retry."


def _data_fix() -> str:
    return f"Ensure /data is mounted and readable, then run {report.command('status')}."


_RECORDS_SQL: Final[str] = """\
SELECT DISTINCT ON (kind)
    kind,
    to_char(at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
    CASE
        WHEN kind = 'backup_push' THEN detail->>'newest_set'
        WHEN kind = 'backup_drill' THEN detail->>'result'
    END
FROM audit_log
WHERE kind IN ('backup_push', 'backup_drill')
ORDER BY kind, at DESC
"""

# exempt: display bound for the matters listed on one status line.
_MATTER_LIMIT: Final = 5
_UNOWNED_MATTERS_SQL: Final = f"""\
SELECT count(*) OVER (), kb_id,
       to_char(unowned_since AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
       to_char(expires_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
       CASE WHEN held_since IS NOT NULL THEN '1' ELSE '0' END
FROM public.unowned_matters
ORDER BY expires_at, kb_id
LIMIT {_MATTER_LIMIT}
"""
_SEARCH_ROOM_SQL: Final[str] = """\
SELECT COALESCE(r.valid_until > statement_timestamp(), false),
       public.room_left(r), r.reserved_chunks, r.matters_points,
       floor(extract(epoch FROM statement_timestamp() - r.read_at))::bigint
FROM public.search_room AS r;
"""


@dataclass(frozen=True, slots=True)
class Fact:
    """One at-a-glance label, its detail, and an optional corrective command."""

    name: str
    detail: str
    fix: str
    failed: bool = field(default=False, compare=False)


def age_text(now: datetime, then: datetime) -> str:
    """Render a non-negative age as minutes, hours, or days and hours."""

    return _age_seconds(int((now - then).total_seconds()))


def _age_seconds(seconds: int) -> str:
    seconds = max(0, seconds)
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86_400:
        return f"{seconds // 3600}h"
    days, remaining = divmod(seconds, 86_400)
    return f"{days}d {remaining // 3600}h"


def failure(name: str, problem: str, fix: str) -> Fact:
    """Render a reader's failure as one could-not-read fact with its fix."""

    return Fact(name, f"could not read — {one_line(problem)}", fix, failed=True)


def version_fact() -> Fact:
    """Report the version of the checkout running this command."""

    return Fact("version", gideon.__version__, "")


def _office_zone(name: str, timezone: str) -> ZoneInfo | Fact:
    try:
        return ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        return failure(
            name,
            "the office timezone could not be loaded.",
            "Install timezone data or correct office.timezone in the site file, "
            f"then run {report.command('status')}.",
        )


def window_fact(host: Host, rendered_dir: PathLike, timezone: str, now: datetime) -> Fact:
    """Report the standing maintenance window in office time."""

    name = "maintenance window"
    zone = _office_zone(name, timezone)
    if isinstance(zone, Fact):
        return zone
    event = windowrecord.newest(host, rendered_dir)
    if isinstance(event, Problem):
        return failure(name, event.problem, event.fix)
    window = windowrecord.standing_window(event, now)
    if window is None:
        return Fact(name, "none", "")
    if windowrecord.phase(window, now) == "ahead":
        return Fact(name, f"next from {announcements.office_time(window.starts_at, zone)}", "")
    return Fact(name, f"under way until {announcements.office_time(window.ends_at, zone)}", "")


def service_counts(
    host: Host, rendered_dir: PathLike
) -> tuple[tuple[str, ...], int, tuple[str, ...]] | Problem:
    """Count declared services that are running and name those missing."""

    declared = stack.declared_services(host, rendered_dir)
    if isinstance(declared, Problem):
        return declared
    running = stack.running_services(host, rendered_dir)
    if running is None:
        return Problem("Compose service status is unavailable.", report.apply_fix())
    active = set(running)
    missing = tuple(service for service in declared if service not in active)
    return declared, len(declared) - len(missing), missing


def services_fact(host: Host, rendered_dir: PathLike) -> Fact:
    """Compare running Compose services with those declared in rendered state."""

    counts = service_counts(host, rendered_dir)
    if isinstance(counts, Problem):
        return failure("services", counts.problem, counts.fix)
    declared, count, missing = counts
    detail = f"{count} of {len(declared)} up"
    if missing:
        detail += f"; not running: {', '.join(missing)}"
    return Fact("services", detail, "", failed=bool(missing))


def backup_set_fact(host: Host, staging: PathLike, now: datetime) -> Fact:
    """Report the age and label of the newest complete local backup set."""

    try:
        refs = backupset.list_sets(host, staging)
    except (OSError, subprocess.SubprocessError) as exc:
        return failure("backup set", str(exc), _retry_fix("backup run"))
    selected = backupset.select_set(refs)
    if isinstance(selected, Problem):
        return Fact("backup set", "none yet", _retry_fix("backup run"))
    if selected.finished is None:
        return Fact("backup set", "none yet", _retry_fix("backup run"))
    return Fact(
        "backup set",
        f"{selected.label}, {age_text(now, selected.finished)} ago",
        "",
    )


def _record_time(value: str) -> datetime | None:
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def _record_fact(
    name: str,
    kind: str,
    row: tuple[datetime, str] | None,
    now: datetime,
    fix: str,
) -> Fact:
    if row is None:
        return Fact(name, "none yet", fix)
    recorded_at, detail = row
    age = f"{age_text(now, recorded_at)} ago"
    if not detail:
        return Fact(name, age, "")
    if kind == "backup_push":
        return Fact(name, f"{detail} pushed {age}", "")
    return Fact(name, f"{detail}, {age}", "", failed=detail == "failed")


def record_facts(
    host: Host, rendered_dir: PathLike, now: datetime
) -> tuple[Fact, Fact]:
    """Read the newest verified push and drill rows in one metrics query."""

    def failed(problem: str) -> tuple[Fact, Fact]:
        fix = stack.logs_fix(rendered_dir, record.POSTGRES_SERVICE)
        return failure("off-box push", problem, fix), failure("drill", problem, fix)

    result = sections.read_rows(host, rendered_dir, _RECORDS_SQL)
    if isinstance(result, Problem):
        return failed(result.problem)
    push: tuple[datetime, str] | None = None
    drill: tuple[datetime, str] | None = None
    for line in result:
        fields = line.split("|", 2)
        recorded_at = _record_time(fields[1]) if len(fields) == 3 else None
        if recorded_at is None or fields[0] not in {"backup_push", "backup_drill"}:
            return failed("metrics reader returned an invalid audit row.")
        row = (recorded_at, fields[2])
        if fields[0] == "backup_push":
            push = row
        else:
            drill = row
    return (
        _record_fact("off-box push", "backup_push", push, now, _retry_fix("backup push")),
        _record_fact("drill", "backup_drill", drill, now, _retry_fix("backup drill")),
    )


def unowned_matters_fact(
    host: Host, rendered_dir: PathLike, timezone: str, now: datetime,
) -> Fact:
    """List the earliest unowned matters and their office-time delete dates."""

    name = "unowned matters"
    zone = _office_zone(name, timezone)
    if isinstance(zone, Fact):
        return zone
    logs = stack.logs_fix(rendered_dir, record.POSTGRES_SERVICE)
    rows = sections.read_rows(host, rendered_dir, _UNOWNED_MATTERS_SQL)
    if isinstance(rows, Problem):
        return failure(name, rows.problem, logs)
    if not rows:
        return Fact(name, "none", "")

    invalid = failure(name, "metrics reader returned an invalid unowned matter row.", logs)
    details: list[str] = []
    seen: set[str] = set()
    try:
        total = int(rows[0].partition("|")[0])
        if len(rows) != min(total, _MATTER_LIMIT):
            return invalid
        for line in rows:
            count, kb_id, marked, expiry, held = line.split("|")
            if held not in ("0", "1"):
                return invalid
            if count != str(total) or not ID_SHAPE.fullmatch(kb_id) or kb_id in seen:
                return invalid
            seen.add(kb_id)
            since = _record_time(marked)
            expires_at = _record_time(expiry)
            if since is None or expires_at is None or expires_at <= since:
                return invalid
            delete_date = expires_at.astimezone(zone).date()
            label = "held: would otherwise be deleted" if held == "1" else "delete date"
            details.append(f"{kb_id} unowned {age_text(now, since)}, {label} {delete_date}")
    except (ValueError, OverflowError):
        return invalid
    if total > len(rows):
        details.append(f"{total - len(rows)} more")
    fix = f"Run {report.command('matters reassign <matter-id> <address>')}."
    return Fact(name, f"{total} — {'; '.join(details)}", fix, failed=True)
def search_room_fact(host: Host, rendered_dir: PathLike) -> Fact:
    """Estimate pages left for uploads only while the store reading is fresh."""

    name = "search room"

    def failed(problem: str = "metrics reader returned an invalid search room row.") -> Fact:
        return failure(name, problem, stack.logs_fix(rendered_dir, record.POSTGRES_SERVICE))

    result = sections.read_rows(host, rendered_dir, _SEARCH_ROOM_SQL)
    if isinstance(result, Problem):
        return failed(result.problem)
    if len(result) != 1:
        return failed()
    fields = result[0].split("|")
    if len(fields) != 5:
        return failed()
    fresh, left, reserved, points, seconds = fields
    worker_fix = stack.logs_fix(rendered_dir, worker.WORKER_SERVICE_NAME)
    try:
        reserved_chunks = int(reserved)
        if reserved_chunks < 0:
            return failed()
        if fresh == "f" and left == points == seconds == "":
            return Fact(name, "no reading taken yet", worker_fix, failed=True)
        chunks = int(left)
        matters_points = int(points)
        age = _age_seconds(int(seconds))
    except ValueError:
        return failed()
    if fresh not in ("t", "f") or matters_points < 0:
        return failed()
    if fresh == "f":
        return Fact(name, f"reading expired ({age} old)", worker_fix, failed=True)
    pages = max(0, chunks) // worker.ROOM_CHUNKS_PER_PAGE
    return Fact(
        name,
        f"about {pages:,} pages left before uploads stop "
        f"(reading {age} old; {reserved_chunks:,} chunks reserved, {matters_points:,} matters points)",
        "",
    )


def tls_fact(host: Host, hostname: str, now: datetime) -> Fact:
    """Report the served ingress certificate's remaining days and expiry date."""

    try:
        expiry = tls.served_expiry(
            host,
            connect="127.0.0.1:443",
            hostname=hostname,
            cafile=tls.CA_PATH,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return failure(
            "TLS certificate",
            str(exc),
            stack.logs_fix("/etc/gideon/rendered", "caddy"),
        )
    if isinstance(expiry, Problem):
        return failure("TLS certificate", expiry.problem, expiry.fix)
    return Fact(
        "TLS certificate",
        f"{(expiry - now).days} days left, expires {expiry.date().isoformat()}",
        "",
    )


def data_fact(host: Host) -> Fact:
    """Report /data's free bytes and percentage using the preflight reader."""

    try:
        result = host.run(DATA_DF_ARGV)
    except (OSError, subprocess.SubprocessError) as exc:
        return failure("/data", str(exc), _data_fix())
    if result.returncode != 0:
        return failure("/data", "df could not measure the data volume.", _data_fix())
    measurement = parse_size_and_available(result.stdout)
    if measurement is None:
        return failure("/data", "df returned invalid size and free-space values.", _data_fix())
    size, available = measurement
    if size == 0:
        return failure("/data", "df returned a zero-sized data volume.", _data_fix())
    percent = available * 100 / size
    return Fact(
        "/data", f"{format_gb(available)} free of {format_gb(size)} ({percent:.1f}%)", ""
    )


def fact_line(fact: Fact) -> str:
    """Render one fact, appending its fix only when one is available."""

    line = f"{fact.name}: {fact.detail}"
    if fact.fix:
        line += f" Fix: {fact.fix}"
    return one_line(line)
