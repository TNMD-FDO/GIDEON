"""Shared panel intake validation, record publication, and share formatting."""

import errno
import re
import stat
from collections.abc import Callable, Collection
from contextlib import suppress
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import BinaryIO, Final, TextIO

from gideon.evaluation import datafile, kepthome, panel_claims, panel_record
from gideon.host import report
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike
from tools import kits
from tools.panel import DIGEST_PREFIX_LENGTH

ALREADY_RECORDED_FIX: Final = "Use the existing record for this packet, or build a different packet for a new sitting."


def _date(text: str) -> date | None:
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text) is None:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def read_lines(path: Path, *, stage: str, fix: str, stdin: BinaryIO | None = None) -> list[str]:
    """Read a bounded returned file, with a bare dash selecting standard input."""
    data = datafile.read(path, stdin=stdin)
    if isinstance(data, str):
        detail = f"{stage} file cannot be read as UTF-8" if data == "file cannot be read" else f"{stage} {data}"
        raise kits.IntakeError(stage, detail, fix)
    try:
        return data.decode("utf-8-sig").splitlines()
    except UnicodeDecodeError as error:
        raise kits.IntakeError(stage, f"{stage} file cannot be read as UTF-8", fix) from error


def home_manifest(home: kepthome.Home, digest: str) -> Path:
    """Locate a private manifest before reading its format."""
    packet = home.find_packet(digest)
    if isinstance(packet, Problem):
        raise kits.IntakeError("manifest", packet.problem, packet.fix)
    path = packet / kepthome.MANIFEST
    try:
        info = path.lstat()
    except OSError as error:
        raise kits.IntakeError(
            "manifest", "packet manifest unavailable", "Check the packet digest and the manifest's availability.",
        ) from error
    if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
            or (info.st_uid, info.st_gid) != (home.uid, home.gid)):
        raise kits.IntakeError("manifest", "unsafe packet manifest", "Have an administrator check ownership and permissions.")
    return path


def _absent(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def cleanup(run: kepthome.Run, manifest: Path, stdout: TextIO) -> None:
    """Retire a confirmed packet after close. Leave a busy run for the next close."""
    remaining = "manifest"
    try:
        if not _absent(run.answers):
            return
        with run.lock() as lock:
            if lock is kepthome.Lock.GONE:
                return
            if lock is kepthome.Lock.HELD:
                print("cleanup: run lock held, manifest left for the next close", file=stdout)
                return
            if isinstance(lock, Problem):
                raise OSError
            if not _absent(run.answers):
                return
            packets = run.packet_directories()
            if isinstance(packets, Problem):
                raise OSError
            if manifest.parent.name not in packets:
                return
            manifest.unlink()
            for level, directory in (
                ("packet directory", manifest.parent), ("packets directory", run.packets), ("run directory", run.directory),
            ):
                try:
                    remaining = level
                    directory.rmdir()
                except OSError as error:
                    if error.errno == errno.ENOTEMPTY:
                        return
                    raise
    except FileNotFoundError:
        return
    except OSError:
        close = report.command(f"eval cross-judge --close --run {run.directory.name}")
        print(f"cleanup: {remaining} left. Fix: Repeat the close with {close}.", file=stdout)


def header_date(fields: list[str], reader: str, digest: str, findings: list[str]) -> date | None:
    if len(fields) != 4 or fields[0] != "panel:":
        findings.append("invalid panel header")
        return None
    _, named_reader, prefix, raw_date = fields
    if named_reader != reader:
        findings.append("header reader differs from the manifest")
    if prefix != digest[:DIGEST_PREFIX_LENGTH]:
        findings.append("header digest prefix differs from the manifest")
    sat_on = _date(raw_date)
    if sat_on is None:
        findings.append("header date is not a valid YYYY-MM-DD date")
    return sat_on


def packet_ordinal(text: str, number: int, expected: Collection[int], seen: set[int], findings: list[str]) -> int | None:
    ordinal = None
    if text.isascii() and text.isdecimal():
        with suppress(ValueError):
            ordinal = int(text)
    if ordinal is None:
        findings.append(f"line {number} has an invalid ordinal")
        return None
    if ordinal in seen:
        findings.append(f"ordinal {ordinal} appears more than once")
    if ordinal not in expected:
        findings.append(f"ordinal {ordinal} is outside this packet")
    seen.add(ordinal)
    return ordinal


def share(count: int, items: int, *, interval: tuple[float, float] | None = None) -> str:
    if not items:
        return "not measurable"
    fraction = f"{count / items:.1%} ({count}/{items})"
    if interval is None:
        return fraction
    low, high = interval
    return f"{fraction}, 95% Wilson interval {low:.1%} to {high:.1%}"


def write_and_check[S: (panel_record.Sitting, panel_claims.Sitting)](
    host: Host, production_dir: PathLike, sitting: S, stdout: TextIO, *,
    write: Callable[[Host, PathLike, S], Problem | None],
    read: Callable[[Host, PathLike, str], S | Problem | None],
    table: str, count: int, label: str,
) -> S:
    problem = write(host, production_dir, sitting)
    if problem is not None:
        existing = read(host, production_dir, sitting.packet_digest)
        if existing is not None and not isinstance(existing, Problem):
            raise kits.IntakeError("write", "packet is already recorded", ALREADY_RECORDED_FIX)
        raise kits.IntakeError("write", problem.problem, problem.fix)
    print(f"write: ok → {count} {label}", file=stdout)

    recorded = read(host, production_dir, sitting.packet_digest)
    if isinstance(recorded, Problem):
        raise kits.IntakeError("read-back", recorded.problem, recorded.fix)
    if recorded is None or replace(recorded, at=None) != sitting:
        raise kits.IntakeError(
            "read-back", "recorded sitting differs from the write",
            f"Check this packet digest in {table} with {report.command('tables read')} before retrying.",
        )
    print(f"read-back: ok → {count} {label} match", file=stdout)
    return recorded
