"""Record keeping state changes and read the start of the current notice."""

import re
import subprocess
from dataclasses import dataclass
from typing import Final, Literal

from gideon.host import keptturns, stack
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike

# The table's OID identifies the lock shared by all keepers in this database.
_SWITCH_LOCK: Final = "pg_advisory_xact_lock('public.keeping_switches'::regclass::bigint)"

# Keep the first on even if a later row repeats it. Round toward fewer copies.
_READ: Final = """SELECT COALESCE((
    SELECT ceil(extract(epoch FROM switched_at))::bigint::text
    FROM public.keeping_switches
    WHERE state = 'on' AND id > COALESCE((
        SELECT id FROM public.keeping_switches WHERE state = 'off' ORDER BY id DESC LIMIT 1
    ), 0)
    ORDER BY id LIMIT 1
), 'none');
"""


def _statement(state: Literal["on", "off"]) -> str:
    # Take a fresh snapshot after waiting for the previous writer to commit.
    return rf"""SELECT to_regclass('public.keeping_switches') IS NOT NULL AS present \gset
\if :present
SELECT {_SWITCH_LOCK} AS locked \gset
INSERT INTO public.keeping_switches (state, switched_at)
SELECT '{state}', clock_timestamp()
WHERE (SELECT state FROM public.keeping_switches ORDER BY id DESC LIMIT 1)
      IS DISTINCT FROM '{state}';
\if :ROW_COUNT
\echo written
\else
\echo unchanged
\endif
{_READ if state == "on" else ""}\else
\echo absent
\endif
"""


_RECORD: Final = {"on": _statement("on"), "off": _statement("off")}


@dataclass(frozen=True, slots=True)
class Recording:
    """The recording outcome and the first eligible second while keeping."""

    outcome: Literal["written", "unchanged", "absent"]
    since: int | None = None


def _fix(rendered_dir: PathLike) -> str:
    return f"Run {stack.logs_fix(rendered_dir, keptturns.POSTGRES_SERVICE)}, then retry."


def _run(host: Host, rendered_dir: PathLike, sql: str, timeout: float | None) -> list[str] | Problem:
    argv = keptturns.psql_argv(
        rendered_dir, keptturns.KEEPER_ROLE, keptturns.KEEPER_DATABASE, "--single-transaction",
    )
    fix = _fix(rendered_dir)
    try:
        result = host.run(argv, input=sql, timeout=timeout)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return Problem("keeping record command could not run", fix)
    if result.returncode != 0:
        return Problem(f"keeping record failed with exit code {result.returncode}", fix)
    return result.stdout.removesuffix("\n").split("\n")


def _second(line: str) -> int | None:
    if re.fullmatch(r"[1-9][0-9]{0,18}", line):
        return int(line)
    return None


def record(
    host: Host, rendered_dir: PathLike, state: Literal["on", "off"], *, timeout: float | None = None,
) -> Recording | Problem:
    """Append a transition under the transaction lock, tolerating pre-migration off."""

    lines = _run(host, rendered_dir, _RECORD[state], timeout)
    if isinstance(lines, Problem):
        return lines
    match lines:
        case ["absent"]:
            return Recording("absent")
        case [("written" | "unchanged") as outcome] if state == "off":
            return Recording(outcome)
        case [("written" | "unchanged") as change, stamp] if state == "on":
            if (since := _second(stamp)) is not None:
                return Recording(change, since)
    return Problem("keeping switch could not be recorded", _fix(rendered_dir))


def read(host: Host, rendered_dir: PathLike, *, timeout: float | None = None) -> int | None | Problem:
    """Read the first whole second of the current on period, if any."""

    lines = _run(host, rendered_dir, _READ, timeout)
    if isinstance(lines, Problem):
        return lines
    if lines == ["none"]:
        return None
    if len(lines) == 1 and (since := _second(lines[0])) is not None:
        return since
    return Problem("keeping switch could not be read", _fix(rendered_dir))
