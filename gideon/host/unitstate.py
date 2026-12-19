"""Read systemd unit activity and clear failed state after a matching command succeeds."""

import argparse
import shlex
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final

from gideon.host.report import Problem, StageResult, command_detail, print_stage
from gideon.host.sysio import Host

type Parse = Callable[[Sequence[str]], argparse.Namespace | None]

_UNIT_DIR = Path("/etc/gideon/rendered/systemd")
_ACTIVE_STATES = frozenset({
    "active", "reloading", "inactive", "failed", "activating", "deactivating",
    "maintenance", "refreshing",
})
# Dispatch callbacks and output style do not affect which command the unit runs.
_UNCOMPARED: Final = frozenset({"handler", "plain", "clear_unit"})
# The row a clear prints, after the command's own last stage.
STAGE: Final = "unit"


def own_unit(host: Host) -> str | None:
    """Return the last service component in this process's cgroup, if readable."""

    try:
        cgroup = host.read_text("/proc/self/cgroup")
    except (OSError, UnicodeError):
        return None
    unit = None
    for line in cgroup.splitlines():
        fields = line.split(":", 2)
        if len(fields) != 3:
            continue
        for component in fields[2].split("/"):
            if component.endswith(".service"):
                unit = component
    return unit


def _reset_fix(unit: str) -> str:
    return f"Run sudo systemctl reset-failed {shlex.quote(unit)}."


def active_state(host: Host, unit: str) -> str | Problem:
    """Read a unit's ActiveState, reporting both command and invalid reply failures."""

    fix = f"Run systemctl status {shlex.quote(unit)}, correct the cause, then retry."
    try:
        result = host.run(["systemctl", "show", "--property=ActiveState", "--value", unit])
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        return Problem(f"could not read the state of {unit}: {exc}", fix)
    if result.returncode != 0:
        return Problem(f"could not read the state of {unit}: {command_detail(result)}", fix)
    state = result.stdout.strip()
    if state not in _ACTIVE_STATES:
        return Problem(f"could not read the state of {unit}: missing or unknown ActiveState", fix)
    return state


def is_active(host: Host, unit: str) -> bool | Problem:
    """Read whether a unit is active, including while a oneshot is activating."""

    state = active_state(host, unit)
    if isinstance(state, Problem):
        return state
    return state not in {"inactive", "failed"}


def _unit_words(text: str) -> list[str]:
    command = ""
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "ExecStart" and not value.lstrip().startswith("-"):
            command = value
    try:
        words = shlex.split(command)
        module = words.index("-m") + 1
    except ValueError:
        return []
    return words[module + 1:] if words[module:module + 1] == ["gideon"] else []


def _arguments(args: argparse.Namespace) -> dict[str, object]:
    return {key: value for key, value in vars(args).items() if key not in _UNCOMPARED}


def _matching_unit(host: Host, args: argparse.Namespace, parse: Parse) -> str | None:
    # A successful command can run before any readable units have been rendered.
    try:
        names = set(host.listdir(_UNIT_DIR))
        services = {
            name: host.read_text(_UNIT_DIR / name)
            for name in sorted(names)
            if name.endswith(".service") and f"{Path(name).stem}.timer" in names
        }
    except Exception:  # noqa: BLE001 - discovery is optional even when a host read fails unexpectedly.
        return None

    path = args.command_path.split()
    arguments = _arguments(args)
    for unit, content in services.items():
        words = _unit_words(content)
        if words[:len(path)] != path:
            continue
        parsed = parse(words)
        if parsed is not None and _arguments(parsed) == arguments:
            return unit
    return None


def _reset_failed(host: Host, unit: str) -> Problem | None:
    try:
        result = host.run(["systemctl", "reset-failed", unit])
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        detail = str(exc)
    else:
        if result.returncode == 0:
            return None
        detail = command_detail(result)
    return Problem(f"could not clear the failed state of {unit}: {detail}", _reset_fix(unit))


def clear_failed(host: Host, args: argparse.Namespace, parse: Parse) -> int:
    """Clear the failed unit whose scheduled command matches this successful run.

    ``parse`` reads a unit's words as the command line does, printing nothing and
    returning none for words it refuses.
    """

    unit = _matching_unit(host, args, parse)
    if unit is None or unit == own_unit(host):
        return 0
    state = active_state(host, unit)
    if state == "failed":
        problem = _reset_failed(host, unit)
    elif isinstance(state, Problem):
        problem = Problem(state.problem, _reset_fix(unit))
    else:
        return 0
    if problem is None:
        print_stage(StageResult(STAGE, True, f"cleared an earlier run's failed state for {unit}", ""))
        return 0
    print_stage(StageResult(STAGE, False, problem.problem, problem.fix))
    return 1
