"""Run a bounded program inside a checked CI sibling container."""

from __future__ import annotations

import json
import re
import secrets
import shlex
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from gideon.evaluation.datafile import MAX_BYTES
from gideon.host.render.api import API_MOUNT_TARGET, API_SERVICE_NAME
from gideon.host.render.ci import CI_PROJECT
from gideon.host.render.worker import WORKER_DATABASE_NAME, WORKER_SERVICE_NAME
from gideon.host.report import Problem, StageResult
from gideon.host.sysio import BoundedOutputHost, Host

_SOURCE_SERVICES: Final = (API_SERVICE_NAME, WORKER_SERVICE_NAME, "gideon-parse-1", "gideon-parse-2")
SERVICES: Final = {
    "open-webui": "python",
    **dict.fromkeys(_SOURCE_SERVICES, "python"),
    "postgres": "postgres",
}
# exempt: guards against a program or output that does not end, never tuned.
TIMEOUT_SECONDS: Final = 300
MAX_OUTPUT_BYTES: Final = 1024 * 1024
DEADLINE_GRACE_SECONDS: Final = 10
UP_FIX: Final = "Run gideon-dev-ci-up with the same source, then retry."
PROGRAM_FIX: Final = "Check the program and the sibling service, then retry."
_PSQL: Final = ("psql", "-X", "-w", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", WORKER_DATABASE_NAME)
_CLEANUP_FIX: Final = "Run gideon-dev-ci-down, then gideon-dev-ci-up with the same source."

# The child uses the service's interpreter environment. Its pipes let the
# supervisor send the start line before any of the child's output.
PYTHON_SUPERVISOR: Final = f"""
import ctypes
import os
import select
import signal
import subprocess
import sys
import threading
import time
from contextlib import suppress

source = sys.stdin.buffer.read({MAX_BYTES} + 1)
if not source or len(source) > {MAX_BYTES}:
    raise SystemExit(1)

# Linux PR_SET_CHILD_SUBREAPER.
prctl = ctypes.CDLL(None).prctl
prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4
adopting = prctl(36, 1, 0, 0, 0) == 0
deadline = time.monotonic() + {TIMEOUT_SECONDS}
child = subprocess.Popen(
    [sys.executable, "-"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT, start_new_session=True,
)
reader = select.poll()
reader.register(sys.stdout.fileno(), 0)
output_failed = threading.Event()


def feed():
    with suppress(BrokenPipeError):
        with child.stdin:
            child.stdin.write(source)


def forward():
    try:
        with child.stdout:
            while block := child.stdout.read1(65536):
                pending = memoryview(block)
                while pending:
                    pending = pending[os.write(sys.stdout.fileno(), pending):]
    except OSError:
        output_failed.set()


def end_children():
    with suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGKILL)
    child.wait()
    if adopting:
        # Orphans may leave the child's session. Kill each newly adopted
        # child until the kernel reports that there are none left.
        while True:
            with open("/proc/self/task/" + str(os.getpid()) + "/children") as children:
                for pid in children.read().split():
                    with suppress(ProcessLookupError):
                        os.kill(int(pid), signal.SIGKILL)
            try:
                pid, _ = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            if pid == 0:
                time.sleep(0.05)


try:
    print(sys.argv[1], flush=True)
    threading.Thread(target=feed, daemon=True).start()
    output = threading.Thread(target=forward, daemon=True)
    output.start()
    while child.poll() is None:
        if reader.poll(0) or output_failed.is_set():
            raise SystemExit(1)
        if time.monotonic() >= deadline:
            code = 124
            break
        time.sleep(0.05)
    else:
        code = child.returncode
        if code < 0:
            code = 128 - code
finally:
    end_children()

output.join(timeout=max(0, deadline - time.monotonic()) + 1)
if output.is_alive() or output_failed.is_set() or not adopting:
    raise SystemExit(1)
raise SystemExit(code)
"""


@dataclass(frozen=True, slots=True)
class ProgramResult:
    """The status and output of a program that started inside its container."""

    status: int
    output: bytes


def _target(io: Host, checkout: Path, service: str) -> str | Problem:
    """Read the service's running container and its own source mount."""

    try:
        listing = io.run([
            "docker", "ps", "--quiet", "--no-trunc", "--filter", f"label=com.docker.compose.project={CI_PROJECT}",
        ])
        if listing.returncode != 0:
            raise ValueError("cannot list sibling containers")
        ids = listing.stdout.split()
        if not ids:
            return Problem("no running container for the service", UP_FIX)
        if any(re.fullmatch(r"[0-9a-f]{64}", container) is None for container in ids):
            raise ValueError("invalid container listing")
        inspection = io.run([
            "docker", "container", "inspect", "--format",
            '{{json (index .Config.Labels "com.docker.compose.service")}}\t{{json .Mounts}}', *ids,
        ])
        rows = inspection.stdout.splitlines()
        if inspection.returncode != 0 or len(rows) != len(ids):
            raise ValueError("cannot inspect sibling containers")
        targets = []
        for container, row in zip(ids, rows, strict=True):
            label_json, separator, mounts_json = row.partition("\t")
            if not separator:
                raise ValueError("invalid container inspection")
            label, mounts = json.loads(label_json), json.loads(mounts_json)
            if not isinstance(label, str) or not isinstance(mounts, list):
                raise ValueError("invalid container inspection")
            if label == service:
                targets.append((container, mounts))
        if len(targets) != 1:
            return Problem(f"expected one running container for the service; found {len(targets)}", UP_FIX)
        container, mounts = targets[0]
        if service in _SOURCE_SERVICES:
            sources = []
            for mount in mounts:
                if not isinstance(mount, Mapping) or not isinstance(mount.get("Destination"), str):
                    raise ValueError("invalid container mount")
                if mount["Destination"] == API_MOUNT_TARGET:
                    if mount.get("Type") != "bind":
                        raise ValueError("source mount is not a bind")
                    sources.append(mount.get("Source"))
            if sources != [str(checkout / "gideon")]:
                return Problem("the target does not mount the selected checkout", UP_FIX)
        return container
    except (OSError, ValueError, subprocess.SubprocessError, RecursionError):
        return Problem("the sibling's container listing or mounts could not be read", UP_FIX)


def _close_postgres(io: Host, target: str, client_name: str) -> StageResult:
    """End and count the sessions still carrying this program's client name."""

    # Fence the selected sessions before invoking the terminating function.
    sql = (
        "WITH sessions AS MATERIALIZED (SELECT pid FROM pg_catalog.pg_stat_activity "
        f"WHERE application_name = '{client_name}' AND pid <> pg_catalog.pg_backend_pid()), "
        "terminations AS MATERIALIZED (SELECT "
        f"pg_catalog.pg_terminate_backend(pid, {DEADLINE_GRACE_SECONDS * 1000}) AS ended FROM sessions) "
        "SELECT count(*) FILTER (WHERE ended), count(*) FROM terminations;"
    )
    try:
        result = io.run([
            "docker", "exec", "--user", "postgres", target, "timeout", f"{DEADLINE_GRACE_SECONDS}s",
            *_PSQL, "-tA", "-c", sql,
        ], timeout=2 * DEADLINE_GRACE_SECONDS)
    except (OSError, ValueError, subprocess.SubprocessError):
        return StageResult("program-cleanup", False, "postgres: could not end program sessions", _CLEANUP_FIX)
    if result.returncode != 0:
        return StageResult(
            "program-cleanup", False, f"postgres: ending program sessions exited {result.returncode}", _CLEANUP_FIX,
        )
    counts = re.fullmatch(r"([0-9]+)\|([0-9]+)", result.stdout.strip())
    if counts is None:
        return StageResult("program-cleanup", False, "postgres: could not read the ended session count", _CLEANUP_FIX)
    ended, total = counts.groups()
    ok = ended == total
    return StageResult("program-cleanup", ok, f"postgres: ended {ended} of {total} sessions", "" if ok else _CLEANUP_FIX)


def run_program(
    io: BoundedOutputHost, checkout: Path, service: str, source: bytes,
) -> tuple[ProgramResult | Problem, StageResult | None]:
    """Run the program by the checked container's full id.

    The second value is the Postgres closing row, present whenever a client
    was launched, so the caller prints it after the program's own row.
    """

    target = _target(io, checkout, service)
    if isinstance(target, Problem):
        return Problem(f"did not start: {target.problem}", target.fix), None
    start = secrets.token_hex(16)
    if SERVICES[service] != "postgres":
        argv = ["docker", "exec", "-i", target, "python", "-I", "-c", PYTHON_SUPERVISOR, start]
        return _launch(io, argv, source, start), None
    client_name = secrets.token_hex(16)
    launch = (
        f"PGAPPNAME='{client_name}' PGOPTIONS='-c statement_timeout={TIMEOUT_SECONDS}s' "
        f"exec timeout {TIMEOUT_SECONDS}s {shlex.join(_PSQL)} -c '\\echo {start}' -f - 2>&1"
    )
    argv = ["docker", "exec", "-i", "--user", "postgres", target, "sh", "-c", launch]
    try:
        outcome = _launch(io, argv, source, start)
    finally:
        closing = _close_postgres(io, target, client_name)
    return outcome, closing


def _launch(io: BoundedOutputHost, argv: list[str], source: bytes, start: str) -> ProgramResult | Problem:
    """Run one bounded client call and require its start line first."""

    line = (start + "\n").encode("ascii")
    try:
        result = io.run_bounded(
            argv, input=source, limit=MAX_OUTPUT_BYTES + len(line), timeout=TIMEOUT_SECONDS + DEADLINE_GRACE_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return Problem(
            "the host deadline passed",
            f"The container's {TIMEOUT_SECONDS}-second bound ends the program. {PROGRAM_FIX}",
        )
    except ValueError:
        return Problem(f"output exceeds the {MAX_OUTPUT_BYTES}-byte bound", PROGRAM_FIX)
    except (OSError, subprocess.SubprocessError):
        return Problem("did not start: could not run the container's program interpreter", PROGRAM_FIX)
    if len(result.stdout) > MAX_OUTPUT_BYTES + len(line):
        return Problem(f"output exceeds the {MAX_OUTPUT_BYTES}-byte bound", PROGRAM_FIX)
    if not result.stdout.startswith(line) or result.returncode < 0:
        return Problem("did not start: the container's program interpreter could not be started", UP_FIX)
    return ProgramResult(result.returncode, result.stdout[len(line):])
