"""Record matter owners and render the audited changes for users reconcile."""

import re
import subprocess
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Final

import gideon
from gideon.host import audit, keptturns, owuifeedbackshapes, report, stack
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike

OWNERS_ROLE: Final = "gideon_owners"
# E91 starting value: reopen at the deletion ticket's first reading of how
# long it takes an office to reassign a matter.
UNOWNED_MATTER_DAYS: Final = 90
_SQLSTATE: Final = re.compile(r"^(?:psql:<stdin>:[0-9]+: )?(?:ERROR|FATAL):[ \t]+([0-9A-Z]{5})[ \t]*$", re.MULTILINE)
# One wire and journal form for an instant, in UTC and marked so, since the
# status fact and the mail show the same instants as office-time dates.
_INSTANT: Final = "%Y-%m-%dT%H:%M:%SZ"
_STATEMENT: Final = """SELECT kb_id, event,
       to_char(unowned_since AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'),
       to_char(expires_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')
FROM public.matter_owners_record(:'v_run_id'::uuid, :'v_release', $1::jsonb, :'v_days'::integer)"""


def _check_id(value: str) -> None:
    if not isinstance(value, str) or not owuifeedbackshapes.ID_SHAPE.fullmatch(value):
        raise ValueError("invalid matter or owner id")


@dataclass(frozen=True, slots=True)
class Owner:
    """One knowledge base and its owner's standing after role corrections."""

    kb_id: str
    owner_user_id: str
    unowned: bool

    def __post_init__(self) -> None:
        _check_id(self.kb_id)
        _check_id(self.owner_user_id)
        if not isinstance(self.unowned, bool):
            raise ValueError("invalid ownership flag")


@dataclass(frozen=True, slots=True)
class Event:
    """One audited change with the mark's instants, including the mark just ended."""

    kb_id: str
    event: str
    unowned_since: datetime | None
    expires_at: datetime | None

    def __post_init__(self) -> None:
        _check_id(self.kb_id)
        if self.event not in ("matter_owner_changed", "matter_unowned", "matter_unowned_ended"):
            raise ValueError("invalid matter event")
        if self.event == "matter_owner_changed" and self.unowned_since is None and self.expires_at is None:
            return
        for value in (self.unowned_since, self.expires_at):
            if not isinstance(value, datetime) or value.tzinfo is not UTC:
                raise ValueError("invalid mark dates")


def event_line(event: Event) -> str:
    """Render one reconcile journal line."""

    line = f"{event.event} {event.kb_id}"
    if event.unowned_since is not None and event.expires_at is not None:
        line += (
            f" unowned_since={event.unowned_since.strftime(_INSTANT)}"
            f" expires_at={event.expires_at.strftime(_INSTANT)}"
        )
    return line


def _script(run_id: str, owners: Sequence[Owner]) -> str:
    # keptturns.bind_script alone quotes a bound parameter, so one escape rule holds.
    statement = "\n".join((
        audit.set_variable("v_run_id", run_id),
        audit.set_variable("v_release", gideon.__version__),
        audit.set_variable("v_days", str(UNOWNED_MATTER_DAYS)),
        _STATEMENT,
    ))
    return keptturns.bind_script(statement, [asdict(owner) for owner in owners])


def _instant(value: str) -> datetime | None:
    if not value:
        return None
    parsed = datetime.strptime(value, _INSTANT).replace(tzinfo=UTC)
    if parsed.strftime(_INSTANT) != value:
        raise ValueError("invalid instant format")
    return parsed


def record(host: Host, rendered_dir: PathLike, run_id: str, owners: Sequence[Owner]) -> tuple[Event, ...] | Problem:
    """Write the whole reading in one call and return its events in audit order."""

    fix = f"Run {stack.logs_fix(rendered_dir, keptturns.POSTGRES_SERVICE)}, then retry."
    if any(char in run_id for char in "\r\n\x00"):
        return Problem("invalid matter ownership run id", fix)
    argv = keptturns.psql_argv(rendered_dir, OWNERS_ROLE, keptturns.KEEPER_DATABASE, "-v", "VERBOSITY=sqlstate")
    try:
        result = host.run(argv, input=_script(run_id, owners))
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return Problem("matter ownership command could not run", fix)
    if result.returncode != 0:
        detail = f"matter ownership record failed with exit code {result.returncode}"
        match = _SQLSTATE.search(result.stderr)
        if match:
            detail += f" (SQLSTATE {match[1]})"
            if match[1] in ("42883", "42P01"):
                fix = report.apply_fix()
        return Problem(detail, fix)

    events = []
    try:
        for line in result.stdout.splitlines():
            kb_id, event, since, expiry = line.split("|")
            events.append(Event(kb_id, event, _instant(since), _instant(expiry)))
    except ValueError:
        return Problem("matter ownership record returned invalid rows", fix)
    return tuple(events)
