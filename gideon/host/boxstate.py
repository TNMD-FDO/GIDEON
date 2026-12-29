"""Read bounded box state through fixed, root-owned wrappers.

Each installed text binds one verb and its release facts. The caller must be
root and every argument must fit the verb's grammar before a child runs.
Children use absolute tool paths, an empty environment and stdin, and a fixed
timeout. Journal starts are read once in short ISO form and matched against
the supported run vectors at the start of sudo's command field. Rows carry
only a registered name, a minute and whether that sudo session later closed.
Nightly rows fold the service's entries since its start into bounded suite
labels, outcomes and verdict counts. The service's timestamp and state are
checked before any suite is reported. Container rows project only state,
repository digests and mounts from the chosen Compose project's containers.
Log counts request the priority field alone, with a checked time value, for
the mapped production container names or a counted job's fixed match words.
A job's row counts journal levels and never streams, since a unit's two
streams share one level. Nightly timer changes hold one lock. A stop arms its
return before stopping the timer, and a replacement arms a bridge before
cancelling the old return. A start confirms the timer active before clearing
either transient unit.
Rendered rows report the units directory's state and count, each service in
name order, the records' agreement and rendered time, then the sibling's source
mounts. Only absolute working directories and mount sources inside the path
grammar are printed, with counts of the other values.
Every refusal names the bound wrapper and its fix on one line, with exit 2
for arguments or caller and exit 1 for a wrapper failure. No child's output
or journal message reaches a refusal.
"""

import fcntl
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from functools import partial
from pathlib import Path
from typing import Final, TypedDict
from zoneinfo import ZoneInfo

# The lister's run shapes and interpreter grammar, held by tests/test_proofs.py.
TURN_WRAPPERS: Final = frozenset({"gideon-dev-turns", "gideon-dev-turns-browser"})
RUN_SHAPES: Final[dict[str, tuple[str, ...]]] = {
    "turns": ("-m", "tools.turns"),
    "cistack smoke": ("-m", "tools.cistack", "smoke"),
    "cistack turns": ("-m", "tools.cistack", "turns"),
    "cistack eval-run": ("-m", "tools.cistack", "eval-run"),
    "cistack sample-build": ("-m", "tools.cistack", "sample-build"),
    "eval run": ("-m", "gideon", "eval", "run"),
    "engine verify": ("-m", "gideon", "engine", "verify"),
    "apply": ("-m", "gideon", "apply"),
    "host provision": ("-m", "gideon", "host", "provision"),
    "upgrade": ("-m", "gideon", "upgrade"),
    "install": ("-m", "gideon", "install"),
    "restore": ("-m", "gideon", "restore"),
    "secrets rotate": ("-m", "gideon", "secrets", "rotate"),
    "models pull": ("-m", "gideon", "models", "pull"),
}
SCRIPT_RUNS: Final[dict[str, str]] = {"upgrade.sh": "upgrade", "install.sh": "install"}
SHELLS: Final[frozenset[str]] = frozenset(("bash", "sh"))
WRAPPER_PYTHON_FLAGS: Final[tuple[str, ...]] = ("-B", "-s")
CHILD_TIMEOUT: Final[int] = 30  # exempt: a workflow tool's wait rule, no product figure
JOURNAL_SINCE: Final[str] = "-15min"
WRAPPER_HOME: Final = Path("/usr/local/sbin")
_MINUTE_PATTERN: Final = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d")
_JOURNAL_COMMAND: Final = re.compile(r"(?:^|; )COMMAND=(.*)$")
_JOURNAL_SESSION_CLOSE: Final = re.compile(r"^pam_unix\(sudo:session\): session closed(?:\s|$)")
_JOURNAL_TAG: Final = re.compile(r"sudo\[\d+\]:")

# The brief's nightly grammar, held by tests/test_briefing.py.
NIGHTLY_START = "InactiveExitTimestamp"
NIGHTLY_STATE = "ActiveState"
NIGHTLY_STATES = frozenset({
    "active", "reloading", "inactive", "failed", "activating", "deactivating", "maintenance", "refreshing",
})
SUITE_PREFIX = "suite:"
PRECONDITIONS_PREFIX = "preconditions:"
RUN_PREFIX = "run:"
PASSED = "passed"
VERDICTS = {"verdict pass": PASSED, "verdict FAIL": "red"}
QUIET_REFUSAL = f"{PRECONDITIONS_PREFIX} refuse — outside the quiet window"
SUITE_FIELD_LIMIT = 128  # exempt: bound on the identifiers the wrapper can emit
SUITE_POSITION = re.compile(r"[0-9]+ of [0-9]+")
SUITE_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]+")
SUITE_LABEL = re.compile(rf"(?P<position>{SUITE_POSITION.pattern}): (?P<name>{SUITE_IDENTIFIER.pattern})")
SUITE_RUN = re.compile(rf"(?:, .+)?, run (?P<id>{SUITE_IDENTIFIER.pattern})")
SUITE_DEADLINE = re.compile(r"(?:, .+)? did not start before the deadline ")
REPEATS_COMPLETED = re.compile(r"\b([0-9]+) of ([0-9]+) repeats completed\b")
START_TIMESTAMP = re.compile(
    r"(?:[A-Za-z]{3} )?[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?: [A-Za-z0-9_+/:.-]+)?"
)

_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
_CONTAINER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_CONTAINER_NAME_LIMIT = 255  # exempt: bound on the name the wrapper can emit
_CONTAINER_STATES = frozenset({"created", "running", "paused", "restarting", "removing", "exited", "dead"})
_HEALTH_STATES = frozenset({"starting", "healthy", "unhealthy", "none"})
_MOUNT_TYPES = frozenset({"bind", "volume", "tmpfs", "npipe", "cluster", "image"})
_IMAGE_REFERENCE = re.compile(r"[^\s@]+@(sha256:[0-9a-f]{64})")
_SINCE = re.compile(r"[A-Za-z0-9 :.-]+")

NIGHTLY_REARM_TIMER: Final = "gideon-eval-nightly-rearm.timer"
NIGHTLY_BRIDGE_TIMER: Final = NIGHTLY_REARM_TIMER.removesuffix(".timer") + "-bridge.timer"
NIGHTLY_LOCK: Final = Path("/run/gideon-dev-nightly.lock")
STOP_CAP_HOURS: Final = 144  # exempt: the dev seat's workflow bound covering the longest recorded stop
# A return this far out cannot elapse between its arming and the timer's stop.
RETURN_LEAD: Final = timedelta(minutes=2)  # exempt: the dev seat's workflow bound, no product figure
_RETURN_DESCRIPTION: Final = "Restore the nightly evaluation timer"
_LOCAL_MINUTE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}")
_UNIT_TIMESTAMP = re.compile(
    r"(?:[A-Za-z]{3} )?(?P<local>[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"(?: (?P<zone>[A-Za-z0-9_+/:.-]+))?"
)
_UNIT_PROPERTIES = "LoadState,ActiveState,InactiveEnterTimestamp,NextElapseUSecRealtime"
_LOAD_STATES = frozenset({"loaded", "not-found", "masked", "error", "bad-setting", "stub", "merged"})
_SYSTEMD_FIX = "Restore systemd access for root, then retry the wrapper."

# exempt: a workflow tool's bounds, no product figure
UNIT_LIMIT: Final = 128
UNIT_BYTES: Final = 65536
RECORD_BYTES: Final = 1 << 20
COMPOSE_BYTES: Final = 1 << 20
UNIT_NAME_LIMIT: Final = 255
PATH_LIMIT: Final = 4096
UNIT_NAME: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]*\.service")
PATH_COMPONENT: Final = re.compile(r"[A-Za-z0-9._+-]+")
SOURCE_MOUNT: Final = r"""^[ \t]*-[ \t]+["']?([^"'\n]*?):{target}(?::[\w,-]+)?["']?[ \t]*$"""


class Facts(TypedDict, total=False):
    wrapper_runs: dict[str, tuple[str, ...]]
    nightly_service: str
    nightly_timer: str
    production_project: str
    ci_project: str
    service_containers: dict[str, str]
    job_matches: dict[str, tuple[str, ...]]
    rendered_root: str
    units_dir: str
    manifest_name: str
    applied_name: str
    sibling_compose: str
    source_mount_target: str


class Refusal(Exception):
    def __init__(self, problem: str, fix: str, code: int = 2):
        super().__init__(problem)
        self.problem = problem
        self.fix = fix
        self.code = code


@dataclass(frozen=True, slots=True)
class _JournalStart:
    position: int
    tag: str
    name: str
    minute: str


def _python_arguments(arguments: Sequence[str]) -> tuple[str, ...] | None:
    if not arguments or Path(arguments[0]).name not in ("python", "python3"):
        return None
    words = tuple(arguments[1:])
    start = max(len(flags) for flags in (WRAPPER_PYTHON_FLAGS, ("-B",), ()) if words[:len(flags)] == flags)
    return words[start:]


def _argv_shape(arguments: Sequence[str], wrapper_runs: Mapping[str, tuple[str, ...]]) -> str | None:
    """Match a supported command only at the start of its argument vector."""

    if not arguments:
        return None
    position = 1 if Path(arguments[0]).name in SHELLS and len(arguments) > 1 else 0
    base = Path(arguments[position]).name
    if base in SCRIPT_RUNS:
        return SCRIPT_RUNS[base]
    vector: tuple[str, ...] | None
    if base in wrapper_runs and arguments[position] == str(WRAPPER_HOME / base):
        vector = (*wrapper_runs[base], *arguments[position + 1:])
    else:
        vector = _python_arguments(arguments)
    if vector is None:
        return None
    return next((name for name, shape in RUN_SHAPES.items() if vector[:len(shape)] == shape), None)


def _journal_starts(text: str, wrapper_runs: Mapping[str, tuple[str, ...]]) -> Iterator[dict[str, str | bool]]:
    starts: list[_JournalStart] = []
    closes: dict[str, int] = {}
    for position, line in enumerate(text.splitlines()):
        fields = line.split(maxsplit=3)
        if len(fields) != 4 or not fields[2].startswith("sudo") or not _MINUTE_PATTERN.match(fields[0]):
            continue
        command = _JOURNAL_COMMAND.search(fields[3])
        name = None if command is None else _argv_shape(command.group(1).split(), wrapper_runs)
        if name is not None:
            starts.append(_JournalStart(position, fields[2], name, fields[0][:16]))
        elif _JOURNAL_SESSION_CLOSE.match(fields[3]) and _JOURNAL_TAG.fullmatch(fields[2]):
            closes[fields[2]] = position
    for start in starts:
        yield {"name": start.name, "minute": start.minute, "closed": closes.get(start.tag, -1) > start.position}


def _read_command(
    arguments: Sequence[str], *, run: Callable[..., subprocess.CompletedProcess[str]], timeout: int, fix: str,
) -> str:
    tool = Path(arguments[0]).name
    try:
        result = run(arguments, cwd="/", env={}, stdin=subprocess.DEVNULL, capture_output=True,
                     text=True, encoding="utf-8", check=False, timeout=timeout)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise Refusal(f"cannot run {tool}.", fix, 1) from exc
    if result.returncode != 0:
        raise Refusal(f"{tool} failed.", fix, 1)
    return result.stdout


def _no_words(words: Sequence[str], fix: str) -> None:
    if words:
        raise Refusal("arguments are outside the permitted grammar.", fix)


def _read_journal_starts(
    facts: Facts, words: Sequence[str], fix: str, *, journalctl: Path, since: str,
    run: Callable[..., subprocess.CompletedProcess[str]], timeout: int,
) -> Iterator[dict[str, str | bool]]:
    _no_words(words, fix)
    text = _read_command(
        (str(journalctl), "--since", since, "-o", "short-iso", "-q"), run=run, timeout=timeout,
        fix="Restore journald so root can list recent entries, then retry the wrapper.",
    )
    return _journal_starts(text, facts["wrapper_runs"])


@dataclass(slots=True)
class _Suite:
    position: str
    name: str
    run_id: str | None
    pid: str
    repeats: tuple[str, str] | None = None
    verdict: str | None = None
    skipped: bool = False

    def row(self, *, running: bool = False) -> dict[str, object]:
        return {"position": self.position, "name": self.name, "run_id": self.run_id, "verdict": self.verdict,
                "repeats": self.repeats, "skipped": self.skipped, "running": running}


def _suite_row(message: str, pid: str) -> _Suite | dict[str, object]:
    stage, _, detail = message.removeprefix(SUITE_PREFIX).lstrip().partition(" — ")
    label = SUITE_LABEL.match(detail)
    if label is None:
        return {"unreadable": True}
    position, name = label.groups()
    if max(len(position), len(name)) > SUITE_FIELD_LIMIT:
        return {"unreadable": True}
    suffix = detail[label.end():]
    if stage == "ok" and (run := SUITE_RUN.fullmatch(suffix)) is not None and len(run["id"]) <= SUITE_FIELD_LIMIT:
        return _Suite(position, name, run["id"], pid)
    if stage == "refuse" and SUITE_DEADLINE.match(suffix) is not None:
        return _Suite(position, name, None, pid, skipped=True)
    return {"unreadable": True, "position": position, "name": name}


def _journal_rows(text: str) -> list[tuple[str, str]] | None:
    rows: list[tuple[str, str]] = []
    for line in text.splitlines():
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            return None
        if not isinstance(entry, dict):
            return None
        message = entry.get("MESSAGE")
        if not isinstance(message, str):
            continue
        if message not in VERDICTS and not message.startswith((SUITE_PREFIX, PRECONDITIONS_PREFIX, RUN_PREFIX)):
            continue
        pid = str(entry.get("_PID", ""))
        if not pid.isdecimal():
            return None
        rows.append((pid, message))
    return rows


def _fold_night(rows: Sequence[tuple[str, str]], state: str) -> tuple[list[dict[str, object]], dict[str, int]]:
    suites: list[dict[str, object]] = []
    outside = dict.fromkeys(VERDICTS, 0)
    suite: _Suite | None = None
    for pid, message in rows:
        if suite is not None and (pid != suite.pid or message.startswith(SUITE_PREFIX)):
            suites.append(suite.row())
            suite = None
        if message.startswith(SUITE_PREFIX):
            row = _suite_row(message, pid)
            if isinstance(row, dict):
                suites.append(row)
            elif row.skipped:
                suites.append(row.row())
            else:
                suite = row
        elif message in VERDICTS:
            if suite is None:
                outside[message] += 1
            else:
                suite.verdict = VERDICTS[message]
                suites.append(suite.row())
                suite = None
        elif suite is not None:
            if message.startswith(RUN_PREFIX) and (repeats := REPEATS_COMPLETED.search(message)) is not None:
                suite.repeats = repeats[1], repeats[2]
            elif message.startswith(QUIET_REFUSAL):
                suite.skipped = True
    if suite is not None:
        suites.append(suite.row(running=state == "activating"))
    return suites, outside


def _read_nightly_rows(
    facts: Facts, words: Sequence[str], fix: str, *, systemctl: Path, journalctl: Path,
    run: Callable[..., subprocess.CompletedProcess[str]], timeout: int,
) -> list[dict[str, object]]:
    _no_words(words, fix)
    service = facts["nightly_service"]
    unit = _read_command(
        (str(systemctl), "show", f"--property={NIGHTLY_START},{NIGHTLY_STATE}", service), run=run, timeout=timeout,
        fix="Restore systemd access for root, then retry the wrapper.",
    )
    properties = dict(line.split("=", 1) for line in unit.splitlines() if "=" in line)
    start, state = properties.get(NIGHTLY_START), properties.get(NIGHTLY_STATE)
    suites: list[dict[str, object]] = []
    outside = dict.fromkeys(VERDICTS, 0)
    if state is None or state not in NIGHTLY_STATES or start is None:
        start, state, status = None, None, "journal unreadable"
    elif START_TIMESTAMP.fullmatch(start) is None:
        start, status = None, "start unknown"
    else:
        text = _read_command(
            (str(journalctl), "--unit", service, "--since", start, "--output=json", "--no-pager", "--quiet"),
            run=run, timeout=timeout, fix="Restore journald so root can list the nightly entries, then retry the wrapper.",
        )
        rows = _journal_rows(text)
        if rows is None:
            status = "journal unreadable"
        else:
            suites, outside = _fold_night(rows, state)
            status = "ok" if suites else "no suite line"
    return [{"start": start, "state": state, "status": status}, *suites, {"outside": outside}]


def _mount_row(mount: object) -> dict[str, object]:
    if not isinstance(mount, dict):
        raise ValueError
    kind, source, destination, writable = (mount.get(key) for key in ("Type", "Source", "Destination", "RW"))
    if (
        not isinstance(kind, str) or kind not in _MOUNT_TYPES
        or not isinstance(source, str) or (source and not Path(source).is_absolute())
        or not isinstance(destination, str) or not Path(destination).is_absolute()
        or not isinstance(writable, bool)
    ):
        raise ValueError
    return {"type": kind, "source": source, "destination": destination, "writable": writable}


def _container_row(document: object) -> dict[str, object]:
    if not isinstance(document, dict):
        raise ValueError
    name, state, config = (document.get(key) for key in ("Name", "State", "Config"))
    restarts, mounts = document.get("RestartCount"), document.get("Mounts")
    if not isinstance(name, str) or not isinstance(state, dict) or not isinstance(config, dict):
        raise ValueError
    name = name.removeprefix("/")
    status, health, reference = state.get("Status"), state.get("Health"), config.get("Image")
    if (
        len(name) > _CONTAINER_NAME_LIMIT or _CONTAINER_NAME.fullmatch(name) is None
        or not isinstance(status, str) or status not in _CONTAINER_STATES
        or not isinstance(reference, str) or not reference
        or type(restarts) is not int or restarts < 0 or not isinstance(mounts, list)
    ):
        raise ValueError
    health_status = None
    if health is not None:
        if not isinstance(health, dict) or not isinstance(health.get("Status"), str) or health["Status"] not in _HEALTH_STATES:
            raise ValueError
        if health["Status"] != "none":
            health_status = health["Status"]
    digest = _IMAGE_REFERENCE.fullmatch(reference)
    return {"name": name, "state": status, "health": health_status, "restarts": restarts,
            "image_digest": digest[1] if digest is not None else None, "mounts": [_mount_row(mount) for mount in mounts]}


def _read_containers(
    facts: Facts, words: Sequence[str], fix: str, *, docker: Path,
    run: Callable[..., subprocess.CompletedProcess[str]], timeout: int,
) -> list[dict[str, object]]:
    if not words:
        project = facts["production_project"]
    elif tuple(words) == ("--stack", "ci"):
        project = facts["ci_project"]
    else:
        raise Refusal("arguments are outside the permitted grammar.", fix)
    tool_fix = "Restore Docker access for root, then retry the wrapper."
    ids = _read_command(
        (str(docker), "ps", "--all", "--quiet", "--no-trunc", "--filter", f"label=com.docker.compose.project={project}"),
        run=run, timeout=timeout, fix=tool_fix,
    ).split()
    if not ids:
        return []
    if any(_CONTAINER_ID.fullmatch(container) is None for container in ids):
        raise Refusal("Docker returned an unreadable container listing.", tool_fix, 1)
    text = _read_command((str(docker), "container", "inspect", *ids), run=run, timeout=timeout, fix=tool_fix)
    try:
        documents = json.loads(text)
        if not isinstance(documents, list) or len(documents) != len(ids):
            raise ValueError
        return [_container_row(document) for document in documents]
    except (ValueError, RecursionError) as exc:
        raise Refusal("Docker returned an unreadable container document.", tool_fix, 1) from exc


def _absolute_path(value: str) -> str | None:
    if len(value) > PATH_LIMIT or not value.startswith("/"):
        return None
    path = value.rstrip("/")
    if not path or any(part in {".", ".."} or not PATH_COMPONENT.fullmatch(part) for part in path[1:].split("/")):
        return None
    return path


def _rendered_file(directory: int, name: str, limit: int) -> tuple[bytes, int]:
    """Read a bounded regular file and its mtime from the same descriptor."""

    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
    with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("expected a regular rendered file")
        content = file.read(limit + 1)
    if len(content) > limit:
        raise ValueError("rendered file exceeds the read bound")
    return content, info.st_mtime_ns // 1_000_000_000


def _unit_row(directory: int, name: str) -> dict[str, object]:
    content, _ = _rendered_file(directory, name, UNIT_BYTES)
    directories = []
    other = 0
    for line in content.decode("utf-8").split("\n"):
        if line.startswith("WorkingDirectory="):
            path = _absolute_path(line.removeprefix("WorkingDirectory=").removesuffix("\r"))
            if path is None:
                other += 1
            else:
                directories.append(path)
    return {"unit": name, "directories": directories, "other": other}


def _rendered_units(root: int, units_dir: str) -> list[dict[str, object]]:
    try:
        directory = os.open(units_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
    except FileNotFoundError:
        return [{"units": "absent", "count": 0}]
    try:
        names: list[str] = []
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name.endswith(".service"):
                    if len(names) >= UNIT_LIMIT:
                        raise ValueError("too many service files")
                    names.append(entry.name)
        rows: list[dict[str, object]] = [{"units": "listed", "count": len(names)}]
        for name in sorted(names):
            if len(name) > UNIT_NAME_LIMIT or not UNIT_NAME.fullmatch(name):
                raise ValueError("invalid service name")
            rows.append(_unit_row(directory, name))
        return rows
    finally:
        os.close(directory)


def _records_row(root: int, facts: Facts) -> dict[str, object]:
    try:
        manifest, rendered_at = _rendered_file(root, facts["manifest_name"], RECORD_BYTES)
    except FileNotFoundError:
        manifest = None
    try:
        applied, _ = _rendered_file(root, facts["applied_name"], RECORD_BYTES)
    except FileNotFoundError:
        applied = None
    if manifest is None or applied is None:
        return {"records": "missing", "rendered_at": None}
    return {"records": "agree" if manifest == applied else "differ", "rendered_at": rendered_at}


def _sibling_row(facts: Facts) -> dict[str, object]:
    compose = Path(facts["sibling_compose"])
    try:
        directory = os.open(compose.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            content, _ = _rendered_file(directory, compose.name, COMPOSE_BYTES)
        finally:
            os.close(directory)
    except FileNotFoundError:
        return {"sibling": "absent", "sources": [], "other": 0}
    pattern = re.compile(SOURCE_MOUNT.format(target=re.escape(facts["source_mount_target"])), re.MULTILINE)
    sources: set[str] = set()
    other = 0
    for match in pattern.finditer(content.decode("utf-8")):
        path = _absolute_path(match[1])
        if path is None:
            other += 1
        else:
            sources.add(path)
    return {"sibling": "listed", "sources": sorted(sources), "other": other}


def _rendered_tree(facts: Facts) -> list[dict[str, object]]:
    try:
        root = os.open(facts["rendered_root"], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return [{"units": "absent", "count": 0}, {"records": "missing", "rendered_at": None}]
    try:
        rows = _rendered_units(root, facts["units_dir"])
        rows.append(_records_row(root, facts))
        return rows
    finally:
        os.close(root)


def _read_rendered(facts: Facts, words: Sequence[str], fix: str) -> list[dict[str, object]]:
    _no_words(words, fix)
    try:
        rows = _rendered_tree(facts)
        rows.append(_sibling_row(facts))
        return rows
    except (OSError, ValueError) as exc:
        raise Refusal("cannot read the rendered state.", "Check the rendered files and their permissions, then retry.", 1) from exc


def _priority_counts(text: str) -> dict[str, int]:
    # One digit and a newline per entry. Every newline after a digit, and the length twice the
    # newlines, leaves no other character; str.count checks it without a copy of the reply.
    entries = text.count("\n")
    by_digit = {digit: text.count(f"{digit}\n") for digit in "0123456789"}
    if len(text) != 2 * entries or sum(by_digit.values()) != entries:
        raise ValueError
    return {digit: count for digit, count in by_digit.items() if count}


def _read_log_counts(
    facts: Facts, words: Sequence[str], fix: str, *, journalctl: Path,
    run: Callable[..., subprocess.CompletedProcess[str]], timeout: int,
) -> list[dict[str, object]]:
    if len(words) < 3 or words[-2] != "--since":
        raise Refusal("arguments are outside the permitted grammar.", fix)
    names, since = words[:-2], words[-1]
    if (
        not since.strip() or since.lstrip().startswith("-") or _SINCE.fullmatch(since) is None
        or any(not name or name.startswith("-") or "/" in name for name in names)
    ):
        raise Refusal("arguments are outside the permitted grammar.", fix)
    containers = facts["service_containers"]
    jobs = facts.get("job_matches", {})
    if any(name not in containers and name not in jobs for name in names):
        raise Refusal("a name is neither a production service nor a counted job.",
                      f"{fix} Use sudo {WRAPPER_HOME / 'gideon-dev-logs'} for listed jobs or the CI sibling.")
    tool_fix = "Restore journald access for root and supply a valid --since time, then retry the wrapper."
    rows: list[dict[str, object]] = []
    for name in dict.fromkeys(names):
        matches = jobs[name] if name in jobs else (f"CONTAINER_NAME={containers[name]}",)
        text = _read_command(
            (str(journalctl), "--no-pager", "--quiet", "--output=cat", "--output-fields=PRIORITY",
             "--since", since, *matches), run=run, timeout=timeout, fix=tool_fix,
        )
        try:
            counts = _priority_counts(text)
        except ValueError as exc:
            raise Refusal("The journal returned an unreadable priority.", tool_fix, 1) from exc
        lines = sum(counts.values())
        if name in jobs:
            rows.append({"job": name, "lines": lines, **counts})
        else:
            rows.append({"service": name, "lines": lines, "stdout": counts.pop("6", 0),
                         "stderr": counts.pop("3", 0), **counts})
    return rows


@contextmanager
def _nightly_lock(path: Path) -> Iterator[None]:
    fix = "Restore access to the nightly wrapper's lock as root, then retry."
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as exc:
        raise Refusal("cannot open the nightly lock.", fix, 1) from exc
    try:
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
                raise Refusal("the nightly lock is unsafe.", fix, 1)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Refusal("another nightly wrapper holds the lock.", "Wait for it to finish, then retry.", 1) from exc
        except OSError as exc:
            raise Refusal("cannot take the nightly lock.", fix, 1) from exc
        yield
    finally:
        os.close(fd)


def _local_instants(local: datetime, zone: tzinfo) -> tuple[datetime, ...]:
    instants = dict.fromkeys(local.replace(tzinfo=zone, fold=fold).astimezone(UTC) for fold in (0, 1))
    return tuple(instant for instant in instants if instant.astimezone(zone).replace(tzinfo=None) == local)


def _parse_until(word: str, zone: tzinfo, fix: str) -> datetime:
    try:
        if _LOCAL_MINUTE.fullmatch(word) is None:
            raise ValueError
        local = datetime.fromisoformat(word)
        instants = _local_instants(local, zone)
        if len(instants) != 1:
            later = (local + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")
            raise Refusal("the return time is ambiguous or absent because the local clock changes.",
                          fix.replace("YYYY-MM-DD HH:MM", later))
    except (ValueError, OverflowError) as exc:
        raise Refusal("--until must be a local minute in YYYY-MM-DD HH:MM form.", fix) from exc
    return instants[0]


def _unit_instant(text: str, zone: tzinfo) -> datetime | None:
    if text in {"", "n/a"}:
        return None
    match = _UNIT_TIMESTAMP.fullmatch(text)
    if match is None:
        raise ValueError
    instants = _local_instants(datetime.fromisoformat(match["local"]), zone)
    if len(instants) == 1:
        return instants[0]
    matches = [instant for instant in instants if instant.astimezone(zone).tzname() == match["zone"]]
    if len(matches) == 1:
        return matches[0]
    raise ValueError


@dataclass(frozen=True, slots=True)
class _Unit:
    load: str
    state: str
    stopped_at: datetime | None
    next_elapse: datetime | None

    def standing(self, now: datetime) -> bool:
        return self.load == "loaded" and self.state == "active" and self.next_elapse is not None and self.next_elapse > now


@dataclass(frozen=True, slots=True)
class _NightlyControl:
    timer: str
    systemctl: Path
    systemd_run: Path
    run: Callable[..., subprocess.CompletedProcess[str]]
    timeout: int
    zone: tzinfo
    now: Callable[[], datetime]

    def command(self, *words: str) -> str:
        return _read_command((str(self.systemctl), *words), run=self.run, timeout=self.timeout, fix=_SYSTEMD_FIX)

    def unit(self, name: str) -> _Unit:
        text = self.command("show", f"--property={_UNIT_PROPERTIES}", name)
        try:
            properties = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
            load, state = properties["LoadState"], properties["ActiveState"]
            if load not in _LOAD_STATES or state not in NIGHTLY_STATES:
                raise ValueError
            return _Unit(load, state, _unit_instant(properties.get("InactiveEnterTimestamp", ""), self.zone),
                         _unit_instant(properties.get("NextElapseUSecRealtime", ""), self.zone))
        except (KeyError, ValueError, OverflowError) as exc:
            raise Refusal("systemd returned unreadable unit state.", _SYSTEMD_FIX, 1) from exc

    def nightly(self) -> _Unit:
        timer = self.unit(self.timer)
        if timer.load != "loaded":
            raise Refusal("the nightly timer is absent or unavailable.", "Restore the nightly timer, then retry the wrapper.", 1)
        if timer.state not in {"active", "inactive", "failed"}:
            raise Refusal("the nightly timer is changing state.", "Wait for the timer to settle, then retry.", 1)
        return timer

    def clear(self, name: str) -> bool:
        """Clear a transient timer and its service, including elapsed or failed leftovers."""

        found = False
        # Stopping a transient timer unloads its service with it, and systemd refuses
        # a call that names an unloaded unit. Each unit is read again before each call.
        for unit in (name, name.removesuffix(".timer") + ".service"):
            for verb in ("stop", "reset-failed"):
                if self.unit(unit).load == "not-found":
                    break
                found = True
                try:
                    self.command(verb, unit)
                except Refusal:
                    if self.unit(unit).load != "not-found":
                        raise
        return found

    def arm(self, name: str, until: datetime) -> None:
        self.clear(name)
        calendar = until.astimezone(self.zone).strftime("%Y-%m-%d %H:%M")
        _read_command(
            (str(self.systemd_run), f"--unit={name.removesuffix('.timer')}", f"--description={_RETURN_DESCRIPTION}",
             f"--on-calendar={calendar}", "--timer-property=AccuracySec=1us", str(self.systemctl), "start", self.timer),
            run=self.run, timeout=self.timeout, fix=_SYSTEMD_FIX,
        )
        armed = self.unit(name)
        if not armed.standing(self.now()) or armed.next_elapse != until:
            raise Refusal("systemd did not arm the requested return.", "Use a future return time and retry the wrapper.", 1)

    def result(self, action: str) -> list[dict[str, object]]:
        timer, rearm = self.nightly(), self.unit(NIGHTLY_REARM_TIMER)

        def minute(instant: datetime | None) -> str | None:
            return instant.astimezone(self.zone).strftime("%Y-%m-%d %H:%M") if instant is not None else None

        return [{"action": action, "state": timer.state, "next_elapse": minute(timer.next_elapse),
                 "return": minute(rearm.next_elapse) if rearm.standing(self.now()) else None}]


def _stop_nightly(control: _NightlyControl, until: datetime, fix: str, cap_hours: int) -> list[dict[str, object]]:
    now = control.now()
    if until - now < RETURN_LEAD:
        raise Refusal(f"the return time must be at least {RETURN_LEAD.seconds // 60} minutes in the future.", fix)
    timer = control.nightly()
    rearm, bridge = control.unit(NIGHTLY_REARM_TIMER), control.unit(NIGHTLY_BRIDGE_TIMER)
    returning, bridging = rearm.standing(now), bridge.standing(now)
    active = timer.state == "active"
    start_fix = f"Run sudo {WRAPPER_HOME / 'gideon-dev-nightly-start'}, then retry the stop."
    if active and returning:
        raise Refusal("the nightly timer is active with a return standing.", start_fix, 1)
    stopped = now if active else timer.stopped_at
    if stopped is None or stopped > now:
        raise Refusal("the nightly timer's stop time is unknown.", start_fix, 1)
    if until - stopped > timedelta(hours=cap_hours):
        raise Refusal(f"the return exceeds the {cap_hours}-hour cap from the stop.", fix)

    if active:
        control.clear(NIGHTLY_BRIDGE_TIMER)
        control.arm(NIGHTLY_REARM_TIMER, until)
        if until - control.now() < RETURN_LEAD / 2:
            # The arming took most of the lead, so the return might elapse before the stop.
            control.clear(NIGHTLY_REARM_TIMER)
            raise Refusal("the return came too near while it was armed; nothing is stopped.", fix, 1)
        try:
            control.command("stop", control.timer)
        except Refusal:
            # A failed or timed-out stop may already have stopped the timer.
            if control.nightly().state == "active":
                control.clear(NIGHTLY_REARM_TIMER)
            raise
        action = "stopped"
    elif returning:
        control.arm(NIGHTLY_BRIDGE_TIMER, until)
        control.clear(NIGHTLY_REARM_TIMER)
        control.arm(NIGHTLY_REARM_TIMER, until)
        control.clear(NIGHTLY_BRIDGE_TIMER)
        action = "replaced return"
    else:
        if not bridging and any(
            control.unit(name.removesuffix(".timer") + ".service").state in {"active", "activating", "reloading"}
            for name in (NIGHTLY_REARM_TIMER, NIGHTLY_BRIDGE_TIMER)
        ):
            raise Refusal("a nightly return is firing.", "Wait for the return to finish, then retry.", 1)
        control.arm(NIGHTLY_REARM_TIMER, until)
        control.clear(NIGHTLY_BRIDGE_TIMER)
        action = "replaced return" if bridging else "armed return"
    rows = control.result(action)
    if rows[0]["state"] != "active" and rows[0]["return"] is None:
        # A very near return can elapse while the stop is being made.
        control.command("start", control.timer)
        if control.nightly().state != "active":
            raise Refusal("the timer did not become active after its return elapsed.", start_fix, 1)
        raise Refusal("the return elapsed during the stop.", fix, 1)
    return rows


def _start_nightly(control: _NightlyControl) -> list[dict[str, object]]:
    timer = control.nightly()
    action = "already active"
    if timer.state != "active":
        control.command("start", control.timer)
        if control.nightly().state != "active":
            raise Refusal("the nightly timer did not become active.", _SYSTEMD_FIX, 1)
        action = "started"
    cancelled = control.clear(NIGHTLY_REARM_TIMER)
    if control.clear(NIGHTLY_BRIDGE_TIMER) or cancelled:
        action += " and cancelled return"
    return control.result(action)


def _change_nightly(
    facts: Facts, words: Sequence[str], fix: str, *, stop: bool, systemctl: Path, systemd_run: Path,
    run: Callable[..., subprocess.CompletedProcess[str]], timeout: int, lock_path: Path, localtime: Path,
    now: Callable[[], datetime], cap_hours: int,
) -> list[dict[str, object]]:
    if stop:
        if len(words) != 2 or words[0] != "--until" or _LOCAL_MINUTE.fullmatch(words[1]) is None:
            raise Refusal("arguments are outside the permitted grammar.", fix)
    else:
        _no_words(words, fix)
    try:
        with localtime.open("rb") as stream:
            zone = ZoneInfo.from_file(stream)
    except (OSError, ValueError) as exc:
        raise Refusal("the box's local time zone is unreadable.", "Restore the box's time zone, then retry.", 1) from exc
    control = _NightlyControl(facts["nightly_timer"], systemctl, systemd_run, run, timeout, zone, now)
    with _nightly_lock(lock_path):
        if stop:
            return _stop_nightly(control, _parse_until(words[1], zone, fix), fix, cap_hours)
        return _start_nightly(control)


def main(
    verb: str, words: Sequence[str], facts: Facts, *, journalctl: Path = Path("/usr/bin/journalctl"),
    systemctl: Path = Path("/usr/bin/systemctl"), docker: Path = Path("/usr/bin/docker"),
    systemd_run: Path = Path("/usr/bin/systemd-run"), lock_path: Path = NIGHTLY_LOCK,
    localtime: Path = Path("/etc/localtime"), now: Callable[[], datetime] = lambda: datetime.now(UTC),
    cap_hours: int = STOP_CAP_HOURS,
    geteuid: Callable[[], int] = os.geteuid, run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    timeout: int = CHILD_TIMEOUT, since: str = JOURNAL_SINCE,
) -> int:
    """Run the bound verb, with fixed defaults for host access."""

    timer_change = partial(_change_nightly, facts, systemctl=systemctl, systemd_run=systemd_run, run=run,
                           timeout=timeout, lock_path=lock_path, localtime=localtime, now=now, cap_hours=cap_hours)
    verbs: dict[str, tuple[str, Callable[[Sequence[str], str], Iterable[Mapping[str, object]]]]] = {
        "journal-starts": ("", partial(_read_journal_starts, facts, journalctl=journalctl, since=since, run=run, timeout=timeout)),
        "nightly-rows": ("", partial(_read_nightly_rows, facts, systemctl=systemctl, journalctl=journalctl, run=run, timeout=timeout)),
        "containers": (" [--stack ci]", partial(_read_containers, facts, docker=docker, run=run, timeout=timeout)),
        "log-counts": (" NAME [NAME ...] --since TIME", partial(_read_log_counts, facts, journalctl=journalctl, run=run, timeout=timeout)),
        "nightly-stop": (' --until "YYYY-MM-DD HH:MM"', partial(timer_change, stop=True)),
        "nightly-start": ("", partial(timer_change, stop=False)),
        "rendered": ("", partial(_read_rendered, facts)),
    }
    entry = verbs.get(verb)
    wrapper = f"gideon-dev-{verb}" if entry is not None else "boxstate"
    usage = entry[0] if entry is not None else ""
    fix = f"Run sudo {WRAPPER_HOME / (wrapper if entry is not None else 'gideon-dev-journal-starts')}{usage}."
    try:
        if entry is None:
            raise Refusal("no supported verb is bound.", fix)
        if geteuid() != 0:
            raise Refusal("caller is not root.", fix)
        for row in entry[1](words, fix):
            print(json.dumps(row))
        return 0
    except Refusal as exc:
        print(f"{wrapper}: {exc.problem} Fix: {exc.fix}", file=sys.stderr)
        return exc.code
    except KeyboardInterrupt:
        print(f"{wrapper}: interrupted. Fix: Retry the wrapper.", file=sys.stderr)
        return 1


if __name__ == "__main__" and Path(__file__).name == "boxstate.py":
    raise SystemExit(main("", sys.argv[1:], {}))
