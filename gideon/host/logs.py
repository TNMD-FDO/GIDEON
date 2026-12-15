"""Read GIDEON's log lines from the host journal."""

import argparse
import json
import shlex
import string
import sys
import unicodedata
from collections.abc import Mapping, Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import PurePosixPath
from typing import Final, Literal

from gideon.host import cotenants, nogpu, report
from gideon.host.render import ARTIFACTS
from gideon.host.render.ci import (
    CI_PROJECT,
    CI_STACK,
    PRODUCTION_STACK,
    ci_service_names,
)
from gideon.host.render.compose import PROJECT_NAME, container_name
from gideon.host.render.drill import DRILL_PROJECT, drill_service_names
from gideon.host.render.services import all_service_names
from gideon.host.render.stackroots import DRILL_STACK
from gideon.host.report import Problem
from gideon.host.steps.network import DOCKER_USER_UNIT
from gideon.host.steps.services import REGISTRY_UNIT
from gideon.host.sysio import RealHost, StreamingHost

_COMMAND: Final = "logs"
_UNIT_SUFFIXES: Final = (".service", ".timer")
_UNIT_NAME_CHARS: Final = frozenset(string.ascii_letters + string.digits + ":-_.\\@")
_UNIT_NAME_LIMIT: Final = 255
_FULL_NAME_CHOICE: Final = ", or a GIDEON unit's full file name ending .service or .timer"
# SD_MESSAGE_COREDUMP_STR in systemd's sd-messages.h.
_COREDUMP_MESSAGE_ID: Final = "fc2e22bc6ee647b6b90729ab34a250b1"
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
_STACK_SOURCES: Final = {
    PRODUCTION_STACK: (PROJECT_NAME, all_service_names),
    CI_STACK: (CI_PROJECT, ci_service_names),
    DRILL_STACK: (DRILL_PROJECT, drill_service_names),
}

type _MatchGroup = tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class _Source:
    name: str
    kind: Literal["service", "unit"]
    match_groups: tuple[_MatchGroup, ...]


def _refuse(problem: Problem) -> int:
    print(report.refusal(_COMMAND, problem.problem, problem.fix), file=sys.stderr)
    return 1


def _unit_files() -> dict[str, tuple[str, ...]]:
    paths = (
        *(PurePosixPath(artifact.relative_path) for artifact in ARTIFACTS
          if artifact.relative_path.startswith("systemd/")),
        REGISTRY_UNIT,
        DOCKER_USER_UNIT,
    )
    files: dict[str, list[str]] = {}
    for path in paths:
        files.setdefault(path.stem.removeprefix("gideon-"), []).append(path.name)
    return {name: tuple(units) for name, units in files.items()}


def source_names(stack: str = PRODUCTION_STACK) -> tuple[tuple[str, ...], Mapping[str, tuple[str, ...]]]:
    """Return a stack's service names and unit files by name, in registry order."""

    _, services = _STACK_SOURCES[stack]
    return services(), _unit_files() if stack == PRODUCTION_STACK else {}


def unit_source_name(unit_file: str) -> str | None:
    """Return the log source name for a recognized unit file, or None."""

    for name, files in _unit_files().items():
        if unit_file in files:
            return name
    return None


def marked_unit_name(name: str) -> bool:
    """Whether a full service or timer file name carries GIDEON's ownership mark."""

    return (
        len(name) <= _UNIT_NAME_LIMIT
        and name.endswith(_UNIT_SUFFIXES)
        and cotenants.marked_name(name)
        and _UNIT_NAME_CHARS.issuperset(name)
    )


def _unit_match_groups(unit: str) -> tuple[_MatchGroup, ...]:
    return (
        (("_SYSTEMD_UNIT", unit),),
        (("UNIT", unit), ("_SYSTEMD_CGROUP", "/init.scope")),
        (("OBJECT_SYSTEMD_UNIT", unit), ("_UID", "0")),
        (("COREDUMP_UNIT", unit), ("MESSAGE_ID", _COREDUMP_MESSAGE_ID)),
    )


def _resolve_sources(names: Sequence[str], stack: str) -> list[_Source] | Problem:
    if not names:
        return Problem(
            "at least one source name is required.",
            f"Run {report.command(_COMMAND)} with a source name.",
        )
    services, units = source_names(stack)
    project, _ = _STACK_SOURCES[stack]
    sources: list[_Source] = []
    for name in dict.fromkeys(names):
        if name in services:
            group = (("CONTAINER_NAME", container_name(name, project=project)),)
            sources.append(_Source(name, "service", (group,)))
        elif name in units:
            groups = tuple(group for unit in units[name] for group in _unit_match_groups(unit))
            sources.append(_Source(name, "unit", groups))
        elif stack == PRODUCTION_STACK and marked_unit_name(name):
            sources.append(_Source(name, "unit", _unit_match_groups(name)))
        elif stack != PRODUCTION_STACK and (name in _unit_files() or marked_unit_name(name)):
            return Problem(
                f"{name} is one of the box's units, which --stack does not read.",
                f"Read it with {report.command(_COMMAND)} {shlex.quote(name)}, without --stack, "
                f"and the {stack} stack's services in a read of their own.",
            )
        else:
            choices = ", ".join((*services, *units))
            retry = report.command(_COMMAND)
            if stack != PRODUCTION_STACK:
                retry += f" --stack {stack}"
            full_name = _FULL_NAME_CHOICE if stack == PRODUCTION_STACK else ""
            return Problem(
                f"the source name is unknown for the {stack} stack.",
                f"Run {retry} with one of these names: {choices}{full_name}.",
            )
    return sources


def _journal_argv(match_groups: Sequence[_MatchGroup], args: argparse.Namespace) -> list[str]:
    argv = ["journalctl", "--no-pager", "--quiet", "--output=json", "--all"]
    if args.since is not None:
        argv.append(f"--since={args.since}")
    if args.grep is not None:
        argv.append(f"--grep={args.grep}")
    if args.follow:
        argv.append("--follow")
    for index, group in enumerate(match_groups):
        if index:
            argv.append("+")
        argv.extend(f"{field}={value}" for field, value in group)
    return argv


def _message(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(type(byte) is int for byte in value):
        return bytes(value).decode("utf-8", errors="replace")
    raise ValueError("expected a journal message")


def _escape_control(char: str) -> str:
    if char != "\t" and unicodedata.category(char) in {"Cc", "Cs", "Zl", "Zp"}:
        return char.encode("unicode_escape").decode("ascii")
    return char


def _field_matches(value: object, expected: str) -> bool:
    """Match a journal value, which can be an array when a field repeats."""

    return value == expected or (isinstance(value, list) and expected in value)


def _entry_label(entry: Mapping[str, object], sources: Sequence[_Source]) -> str:
    for kind in ("service", "unit"):
        for source in sources:
            if source.kind == kind and any(
                all(_field_matches(entry.get(field), value) for field, value in group)
                for group in source.match_groups
            ):
                return source.name
    raise ValueError("expected a matching journal source")


def _entry_lines(raw: str, sources: Sequence[_Source], zone: tzinfo | None) -> list[str]:
    entry = json.loads(raw.removesuffix("\n"))
    if not isinstance(entry, dict):
        raise ValueError("expected a journal object")
    micros = entry["__REALTIME_TIMESTAMP"]
    if not isinstance(micros, str) or not micros.isascii() or not micros.isdecimal():
        raise ValueError("expected a journal timestamp")
    at = (_EPOCH + timedelta(microseconds=int(micros))).astimezone(zone)
    label = _entry_label(entry, sources)
    prefix = f"{at.isoformat(timespec='milliseconds')} {label}: "
    message = _message(entry["MESSAGE"])
    return [
        prefix + "".join(map(_escape_control, line))
        for line in message.removesuffix("\n").split("\n")
    ]


def _child_failure(returncode: int, stderr: str) -> Problem:
    if stderr.startswith("Failed to parse timestamp"):
        return Problem(
            "the journal could not read the --since time.",
            f'Run {report.command(_COMMAND)} with a time like "2 hours ago" or "2026-12-08 14:00".',
        )
    if stderr.startswith("Bad pattern"):
        return Problem(
            "the journal could not read the --grep pattern.",
            f"Run {report.command(_COMMAND)} with a valid regular expression for --grep.",
        )
    if returncode == 127 and stderr.startswith("journalctl: command not found"):
        return Problem("journalctl is missing.", "Install systemd's journalctl, then retry.")
    return Problem(
        f"the journal reader failed (exit {returncode}).",
        "Check that the system journal is readable, then retry.",
    )


def _read(
    io: StreamingHost, args: argparse.Namespace, sources: Sequence[_Source], zone: tzinfo | None,
) -> int:
    match_groups = tuple(group for source in sources for group in source.match_groups)
    argv = _journal_argv(match_groups, args)
    saw_entry = False
    with ExitStack() as contexts:
        try:
            stream = contexts.enter_context(io.stream(argv))
        except OSError:
            return _refuse(Problem(
                "the journal reader could not run.",
                "Check that journalctl is installed and executable, then retry.",
            ))
        for raw in stream:
            saw_entry = True
            try:
                lines = _entry_lines(raw, sources, zone)
            except (KeyError, OverflowError, RecursionError, ValueError):
                return _refuse(Problem(
                    "the journal reader returned an unreadable entry.",
                    "Report this refusal with the output of journalctl --version.",
                ))
            for line in lines:
                print(line, flush=args.follow)

        assert stream.returncode is not None
        no_grep_matches = (
            args.grep is not None and not saw_entry and stream.returncode == 1 and not stream.stderr
        )
        if stream.returncode != 0 and not no_grep_matches:
            return _refuse(_child_failure(stream.returncode, stream.stderr))
    if not saw_entry and not args.follow:
        print("No log lines matched.")
    return 0


def run_logs(
    args: argparse.Namespace, *, host: StreamingHost | None = None, zone: tzinfo | None = None,
) -> int:
    """Print the selected log lines as the journal returns them."""

    io = RealHost() if host is None else host
    if io.geteuid() != 0:
        return _refuse(Problem("root is required.", report.root_fix(_COMMAND)))
    stack = args.stack or PRODUCTION_STACK
    sources = _resolve_sources(args.names, stack)
    if isinstance(sources, Problem):
        return _refuse(sources)
    if stack == CI_STACK and not nogpu.is_build_box(io):
        return _refuse(Problem(
            "the CI stack is available on the build box alone.",
            f"Run the same {report.command(_COMMAND)} --stack {CI_STACK} read on the build box.",
        ))
    try:
        return _read(io, args, sources, zone)
    except KeyboardInterrupt:
        return 0 if args.follow else 1
    except BrokenPipeError:
        # Close the broken stream so shutdown does not try to flush it again.
        with suppress(BrokenPipeError):
            sys.stdout.close()
        return 0
