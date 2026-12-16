"""Record, withdraw, and show the office's maintenance window."""

import argparse
import http.client
import os
import pwd
import re
import sys
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Final, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml  # type: ignore[import-untyped]

from gideon.host import (
    announcements,
    backuplock,
    grafana,
    report,
    site,
    stack,
    windowrecord,
)
from gideon.host.render.grafana import GrafanaRulesArtifact
from gideon.host.render.systemd import NIGHTLY_CALENDAR, NIGHTLY_TIMEOUT_START_SECONDS
from gideon.host.report import Problem, StageResult
from gideon.host.stages import aware_now
from gideon.host.sysio import Host, LockingHost, PathLike, RealHost

_SET: Final = "window set"
_WITHDRAW: Final = "window withdraw"
_SHOW: Final = "window show"
_SITE_PATH: Final = "/etc/gideon/site.yaml"
_RENDERED_DIR: Final = "/etc/gideon/rendered"
_LOCAL_MINUTE: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}")
# exempt: operational starting value. One working day is 24 weekday hours.
_WORKING_DAY: Final = timedelta(hours=24)
# exempt: operational starting value. The announcement's dates omit the year.
_START_LIMIT: Final = timedelta(days=90)
# exempt: operational starting value. Allow cleared alerts time to stop sending resolved notifications.
_SILENCE_TAIL: Final = timedelta(minutes=20)
_HEARTBEAT_LABEL: Final = "heartbeat"
_INCIDENT_LABEL: Final = "incident"
_AUDIT_UNCONFIRMED_UID: Final = "gideon-audit-row-unconfirmed"
_NIGHTLY_OVERDUE_UID: Final = "gideon-nightly-run-overdue"
_SILENCE_CREATOR: Final = report.command_name(_SET)
_NOTICE_WARNING: Final = (
    "Warning: announce a maintenance window at least one working day ahead. "
    "See docs/runbooks/install-upgrade.md §2."
)


@dataclass(frozen=True, slots=True)
class _Rule:
    uid: str
    title: str
    labels: Mapping[str, str]


def _refuse(command_path: str, problem: Problem) -> int:
    print(report.refusal(command_path, problem.problem, problem.fix), file=sys.stderr)
    return 1


def _fail_stage(name: str, problem: Problem) -> int:
    report.print_stage(StageResult(name, False, problem.problem, problem.fix))
    return 1


def _site_clock(
    io: Host, site_path: PathLike, now: datetime | None, command_path: str,
) -> tuple[datetime, ZoneInfo, str] | Problem:
    if io.geteuid() != 0:
        return Problem(
            "root is required.",
            report.root_fix(command_path),
        )
    started = aware_now(now)
    if started is None:
        return Problem("the clock must be timezone-aware.", "Supply a timezone-aware clock value.")
    loaded = site.load_site(Path(site_path), host=io)
    if loaded.errors or loaded.config is None:
        return Problem(site.render_errors(loaded.errors), "Correct the site file, then retry.")
    try:
        zone = ZoneInfo(loaded.config.office.timezone)
    except ZoneInfoNotFoundError:
        return Problem("the office timezone could not be loaded.", f"Install timezone data or correct office.timezone in {site_path}, then retry.")
    return started, zone, loaded.config.hostname


def _account(io: Host, actor: str | None, command_path: str) -> str | Problem:
    if actor is None:
        try:
            actor = os.environ.get("SUDO_USER") or pwd.getpwuid(io.geteuid()).pw_name
        except (KeyError, OSError):
            return Problem(
                "the invoking account could not be resolved.",
                f"Use a named Unix account to run {report.command(command_path)}.",
            )
    if not actor or any(unicodedata.category(char) in {"Cc", "Zl", "Zp"} for char in actor):
        return Problem(
            "the invoking account name is empty or contains a control character.",
            f"Run {report.command(command_path)} with a valid Unix account.",
        )
    return actor


def _parse_minute(text: str, flag: str, zone: ZoneInfo) -> datetime | Problem:
    invalid = Problem(
        f"{flag} must be an office time in YYYY-MM-DD HH:MM form.",
        f"Run {report.command(_SET)} with a valid {flag} without seconds or an offset.",
    )
    if not _LOCAL_MINUTE.fullmatch(text):
        return invalid
    try:
        local = datetime.fromisoformat(text)
        first = local.replace(tzinfo=zone, fold=0).astimezone(UTC)
        second = local.replace(tzinfo=zone, fold=1).astimezone(UTC)
        round_trip = first.astimezone(zone).replace(tzinfo=None)
    except (ValueError, OverflowError):
        return invalid

    fix = f"Run {report.command(_SET)} with an unambiguous office time for {flag}."
    if round_trip != local:
        return Problem(f"{flag} does not exist in office time because the clock changes.", fix)
    if first != second:
        return Problem(f"{flag} occurs twice in office time because the clock changes.", fix)
    return first


def _parse_span(
    start_text: str, end_text: str, *, now: datetime, zone: ZoneInfo,
) -> tuple[datetime, datetime] | Problem:
    start = _parse_minute(start_text, "--start", zone)
    if isinstance(start, Problem):
        return start
    end = _parse_minute(end_text, "--end", zone)
    if isinstance(end, Problem):
        return end
    if end <= start:
        return Problem("--end must be after --start.", f"Run {report.command(_SET)} with a later --end.")
    if end <= now:
        return Problem("--end must be after now.", f"Run {report.command(_SET)} with a future --end.")
    if start - now > _START_LIMIT:
        return Problem(
            f"--start is more than {_START_LIMIT.days} days ahead.",
            f"Run {report.command(_SET)} with --start within {_START_LIMIT.days} days.",
        )
    return start, end


def _short_notice(now: datetime, start: datetime, zone: ZoneInfo) -> bool:
    if start <= now:
        return True
    local_now = now.astimezone(zone).replace(tzinfo=None)
    local_start = start.astimezone(zone).replace(tzinfo=None)
    notice = timedelta()
    while local_now.date() < local_start.date() and notice < _WORKING_DAY:
        midnight = datetime.combine(local_now.date() + timedelta(days=1), time.min)
        if local_now.weekday() < 5:
            notice += midnight - local_now
        local_now = midnight
    if local_now.date() == local_start.date() and local_now.weekday() < 5:
        notice += local_start - local_now
    return notice < _WORKING_DAY


def _span_text(start: datetime, end: datetime, zone: ZoneInfo) -> str:
    return f"from {announcements.office_time(start, zone)} until {announcements.office_time(end, zone)}"


def _read_rules(io: Host, rendered_dir: PathLike) -> tuple[_Rule, ...] | Problem:
    path = Path(rendered_dir) / GrafanaRulesArtifact.relative_path
    invalid = Problem("the rendered Grafana alert rules are invalid.", report.apply_fix())
    try:
        document = yaml.safe_load(io.read_text(path))
    except (OSError, UnicodeError):
        return Problem("the rendered Grafana alert rules could not be read.", report.apply_fix())
    except (yaml.YAMLError, RecursionError):
        return invalid
    if not isinstance(document, Mapping) or not isinstance(groups := document.get("groups"), list):
        return invalid

    rules: list[_Rule] = []
    for group in groups:
        if not isinstance(group, Mapping) or not isinstance(entries := group.get("rules"), list):
            return invalid
        for entry in entries:
            if not isinstance(entry, Mapping):
                return invalid
            uid, title, labels = entry.get("uid"), entry.get("title"), entry.get("labels", {})
            if (
                not isinstance(uid, str) or not uid.strip()
                or not isinstance(title, str) or not title.strip()
                or not isinstance(labels, Mapping)
                or not all(isinstance(key, str) and isinstance(value, str) for key, value in labels.items())
            ):
                return invalid
            rules.append(_Rule(uid, title, labels))
    return tuple(rules)


def _never_silenced(rule: _Rule) -> str | None:
    if _HEARTBEAT_LABEL in rule.labels:
        return "the channel heartbeat is never silenced."
    if _INCIDENT_LABEL in rule.labels:
        return (
            "the conflicts-wall incident rule is never silenced, "
            "because its email is how a refused request reaches a person."
        )
    if rule.uid == _AUDIT_UNCONFIRMED_UID:
        return (
            "the unconfirmed audit row rule is never silenced, "
            "because it is the only page for a refused request whose audit row was not kept."
        )
    return None


def _check_silence_titles(titles: Sequence[str], rules: Sequence[_Rule]) -> tuple[_Rule, ...] | Problem:
    by_title = {rule.title: rule for rule in rules}
    refusals = {rule.title: problem for rule in rules if (problem := _never_silenced(rule)) is not None}
    command = report.command(_SET)
    without_flag = f"Run {command} without --silence."
    admitted: list[_Rule] = []
    for title in dict.fromkeys(titles):
        if title in refusals:
            return Problem(refusals[title], without_flag)
        if title not in by_title:
            available = ", ".join(name for name in by_title if name not in refusals)
            fix = (
                f"Run {command} with --silence naming one of this server's alert rules: {available}."
                if available else without_flag
            )
            return Problem("--silence names no alert rule this server provisions.", fix)
        admitted.append(by_title[title])
    return tuple(admitted)


def _silence_comment(key: str) -> str:
    return f"GIDEON maintenance window {key}"


def _silence_end(rule: _Rule, end: datetime, zone: ZoneInfo) -> datetime:
    end = end.astimezone(UTC)
    if rule.uid != _NIGHTLY_OVERDUE_UID:
        return end + _SILENCE_TAIL
    timer_start = time.fromisoformat(NIGHTLY_CALENDAR.split()[-1])
    day = end.astimezone(zone).date()
    nightly = datetime.combine(day, timer_start, zone).astimezone(UTC)
    if nightly <= end:
        nightly = datetime.combine(day + timedelta(days=1), timer_start, zone).astimezone(UTC)
    return nightly + timedelta(seconds=NIGHTLY_TIMEOUT_START_SECONDS) + _SILENCE_TAIL


def _grafana_fix(error: grafana.GrafanaError | OSError | http.client.HTTPException, rendered_dir: PathLike) -> str:
    logs = stack.logs_fix(rendered_dir, "grafana")
    return grafana.failure_fix(error, logs) if isinstance(error, grafana.GrafanaError) else logs


def _silence_client(
    io: Host, rendered_dir: PathLike, hostname: str, client_factory: Callable[..., grafana.Client] | None,
) -> grafana.Client | Problem:
    services = stack.declared_services(io, rendered_dir)
    if isinstance(services, Problem):
        return services
    if "grafana" not in services:
        return Problem("rendered Compose has no grafana service.", report.apply_fix())
    admin = grafana.administrator(io, hostname, client_factory=client_factory)
    if isinstance(admin, Problem):
        return admin
    try:
        return admin.client()
    except (grafana.GrafanaError, OSError, http.client.HTTPException) as error:
        return Problem("the Grafana client could not be opened.", _grafana_fix(error, rendered_dir))


def _fail_silence(title: str, key: str, cause: str, fix: str, *, unconfirmed: bool = False) -> int:
    if unconfirmed:
        detail = f"the silence for {title} could not be confirmed. Grafana may hold it under window {key}."
    else:
        detail = f"window {key} stands without a silence for {title}."
    return _fail_stage("silence", Problem(f"{detail} {cause}", fix))


def _cause(error: grafana.GrafanaError | OSError | http.client.HTTPException) -> str:
    return error.problem if isinstance(error, grafana.GrafanaError) else "The request to Grafana failed."


def _fail_expire(key: str, cause: str, fix: str, *, silence_id: str | None = None) -> int:
    failed = f"Silence {silence_id} could not be expired. " if silence_id is not None else ""
    detail = (
        f"{failed}Silences for window {key} still stand, muting their rules until each one ends. "
        f"Expire them by hand on the Grafana silences page. {cause}"
    )
    return _fail_stage("expire", Problem(detail, fix))


def _expire_silences(client: grafana.Client, rendered_dir: PathLike, key: str) -> int:
    try:
        silences = client.get_silences()
    except (grafana.GrafanaError, OSError, http.client.HTTPException) as error:
        return _fail_expire(key, _cause(error), _grafana_fix(error, rendered_dir))

    comment = _silence_comment(key)
    owned = [silence for silence in silences if silence.comment == comment and silence.state in {"active", "pending"}]
    if not owned:
        report.print_stage(StageResult("expire", True, f"no active or pending silence carried window key {key}", ""))

    code = 0
    for silence in owned:
        try:
            client.expire_silence(silence.id)
        except (grafana.GrafanaError, OSError, http.client.HTTPException) as error:
            code = _fail_expire(key, _cause(error), _grafana_fix(error, rendered_dir), silence_id=silence.id)
        else:
            report.print_stage(StageResult("expire", True, f"expired silence {silence.id} for window {key}", ""))
    return code


def _create_silences(
    client: grafana.Client, rendered_dir: PathLike, *, zone: ZoneInfo, event: windowrecord.WindowEvent,
    rules: Sequence[_Rule],
) -> int:
    assert event.starts_at is not None and event.ends_at is not None
    code = 0
    comment = _silence_comment(event.key)
    for rule in rules:
        end = _silence_end(rule, event.ends_at, zone)
        try:
            silence_id = client.create_silence(rule.title, event.starts_at, end, comment, _SILENCE_CREATOR)
        except (grafana.GrafanaError, OSError, http.client.HTTPException) as error:
            unconfirmed = isinstance(error, (grafana.SilenceCreationUnconfirmed, OSError, http.client.HTTPException))
            code = _fail_silence(
                rule.title, event.key, _cause(error), _grafana_fix(error, rendered_dir), unconfirmed=unconfirmed,
            )
        else:
            detail = f"{rule.title} silenced until {announcements.office_time(end, zone)}, silence {silence_id}"
            report.print_stage(StageResult("silence", True, detail, ""))
    return code


def _edit_silences(
    io: Host, rendered_dir: PathLike, *, hostname: str, zone: ZoneInfo, event: windowrecord.WindowEvent,
    previous: windowrecord.Window | None, rules: Sequence[_Rule], client_factory: Callable[..., grafana.Client] | None,
) -> int:
    client = _silence_client(io, rendered_dir, hostname, client_factory)
    if isinstance(client, Problem):
        if previous is not None:
            _fail_expire(previous.key, client.problem, client.fix)
        for rule in rules:
            _fail_silence(rule.title, event.key, client.problem, client.fix)
        return 1

    expiry = _expire_silences(client, rendered_dir, previous.key) if previous is not None else 0
    creation = _create_silences(client, rendered_dir, zone=zone, event=event, rules=rules) if rules else 0
    return expiry or creation


def _edit_record(
    io: Host, rendered_dir: PathLike, *, now: datetime, zone: ZoneInfo, actor: str,
    span: tuple[datetime, datetime] | None,
) -> tuple[int, windowrecord.WindowEvent | None, windowrecord.Window | None]:
    newest = windowrecord.newest(io, rendered_dir)
    if isinstance(newest, Problem):
        return _fail_stage("window", newest), None, None
    previous = windowrecord.standing_window(newest, now)
    if span is None and previous is None:
        return _fail_stage("window", Problem(
            "no maintenance window stands.", f"Run {report.command(_SET)} to record a maintenance window.",
        )), None, None
    newest_key = newest.key if newest is not None else "none"
    report.print_stage(StageResult("window", True, f"office timezone {zone.key}, newest event {newest_key}", ""))

    key = str(uuid4())
    act: Literal["set", "withdraw"] = "withdraw" if span is None else "set"
    starts_at, ends_at = (None, None) if span is None else span
    problem = windowrecord.append(
        io, rendered_dir, key=key, act=act, actor=actor, starts_at=starts_at, ends_at=ends_at,
    )
    if problem is not None:
        return _fail_stage("record", problem), None, None
    event = windowrecord.landed(io, rendered_dir, key)
    # Once the edit lands, no later command reaches the replaced window's silences.
    replaced = "" if previous is None else (
        " If the edit landed, expire by hand on the Grafana silences page each active or pending "
        f"silence whose comment carries window {previous.key}."
    )
    if isinstance(event, Problem):
        # The append committed, so a retry would record a second event.
        return _fail_stage("record", Problem(
            f"event {key} was written but could not be read back: {event.problem}",
            f"Run {report.command(_SHOW)} before recording or withdrawing again.{replaced}",
        )), None, None
    if event is None or (event.key, event.act) != (key, act):
        return _fail_stage("record", Problem(
            f"event {key} could not be confirmed.",
            f"Run {report.command(_SHOW)} to check the record before retrying.{replaced}",
        )), None, None

    if event.starts_at is None or event.ends_at is None:
        assert previous is not None
        detail = f"event {event.key} withdrew {previous.key}"
    else:
        detail = f"event {event.key} {_span_text(event.starts_at, event.ends_at, zone)}"
        if previous is not None:
            detail += f", moved {previous.key}"
        if _short_notice(now, event.starts_at, zone):
            detail += f". {_NOTICE_WARNING}"
    report.print_stage(StageResult("record", True, detail, ""))
    return 0, event, previous


def _run_edit(
    io: LockingHost, rendered_dir: PathLike, site_path: PathLike, *, now: datetime | None,
    actor: str | None, times: tuple[str, str] | None, silence: Sequence[str],
    client_factory: Callable[..., grafana.Client] | None,
) -> int:
    command_path = _WITHDRAW if times is None else _SET
    context = _site_clock(io, site_path, now, command_path)
    if isinstance(context, Problem):
        return _refuse(command_path, context)
    started, zone, hostname = context
    account = _account(io, actor, command_path)
    if isinstance(account, Problem):
        return _refuse(command_path, account)
    span = None if times is None else _parse_span(*times, now=started, zone=zone)
    if isinstance(span, Problem):
        return _fail_stage("window", span)
    rules: tuple[_Rule, ...] = ()
    if silence:
        rendered_rules = _read_rules(io, rendered_dir)
        if isinstance(rendered_rules, Problem):
            return _fail_stage("window", rendered_rules)
        checked = _check_silence_titles(silence, rendered_rules)
        if isinstance(checked, Problem):
            return _fail_stage("window", checked)
        rules = checked

    claim = backuplock.claim(
        io, command=report.command_name(command_path), now=started, lock=backuplock.WINDOW_LOCK,
    )
    if claim.refusal is not None:
        return _refuse(command_path, Problem(claim.refusal.detail, claim.refusal.fix))
    if not claim.taken:
        return _refuse(command_path, Problem(
            "a maintenance window command in this process holds the lock.",
            f"Wait for it to finish, then run {report.command(command_path)} again.",
        ))
    try:
        code, event, previous = _edit_record(io, rendered_dir, now=started, zone=zone, actor=account, span=span)
        if code or (previous is None and not rules):
            return code
        assert event is not None
        return _edit_silences(
            io, rendered_dir, hostname=hostname, zone=zone, event=event, previous=previous,
            rules=rules, client_factory=client_factory,
        )
    finally:
        backuplock.release_claim(io, claim, lock=backuplock.WINDOW_LOCK)


def run_window_set(
    args: argparse.Namespace, *, host: LockingHost | None = None, rendered_dir: PathLike = _RENDERED_DIR,
    site_path: PathLike = _SITE_PATH, now: datetime | None = None, actor: str | None = None,
    client_factory: Callable[..., grafana.Client] | None = None,
) -> int:
    """Record a maintenance window or move the window that stands."""

    io = RealHost() if host is None else host
    return _run_edit(
        io, rendered_dir, site_path, now=now, actor=actor, times=(args.start, args.end),
        silence=args.silence, client_factory=client_factory,
    )


def run_window_withdraw(
    args: argparse.Namespace, *, host: LockingHost | None = None, rendered_dir: PathLike = _RENDERED_DIR,
    site_path: PathLike = _SITE_PATH, now: datetime | None = None, actor: str | None = None,
    client_factory: Callable[..., grafana.Client] | None = None,
) -> int:
    """Withdraw the standing maintenance window under the writer's lock."""

    io = RealHost() if host is None else host
    return _run_edit(
        io, rendered_dir, site_path, now=now, actor=actor, times=None,
        silence=(), client_factory=client_factory,
    )


def run_window_show(
    args: argparse.Namespace, *, host: Host | None = None, rendered_dir: PathLike = _RENDERED_DIR,
    site_path: PathLike = _SITE_PATH, now: datetime | None = None,
) -> int:
    """Read the standing window or print its release note sentence."""

    io = RealHost() if host is None else host
    context = _site_clock(io, site_path, now, _SHOW)
    if isinstance(context, Problem):
        return _refuse(_SHOW, context)
    started, zone, _ = context
    newest = windowrecord.newest(io, rendered_dir)
    if isinstance(newest, Problem):
        return _refuse(_SHOW, newest)

    window = windowrecord.standing_window(newest, started)
    if args.note:
        print(announcements.note_line(window, zone))
    elif window is None:
        print("No maintenance window is recorded.")
    else:
        phase = windowrecord.phase(window, started).replace("-", " ")
        recorded_at = announcements.office_time(window.recorded_at, zone)
        print(
            f"Maintenance window {window.key} is {phase} "
            f"{_span_text(window.starts_at, window.ends_at, zone)}, "
            f"recorded by {window.actor} on {recorded_at}."
        )
    return 0
