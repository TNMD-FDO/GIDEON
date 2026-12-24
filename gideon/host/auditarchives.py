"""Expire rotated frontend audit archives by last-write time."""

import re
import stat
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from gideon.host import audit, partitiondrops, report, stack
from gideon.host.render.owui import AUDIT_LOG_FILE
from gideon.host.report import Problem
from gideon.host.sysio import LstatHost, PathLike

_LIVE_FILE: Final = Path(AUDIT_LOG_FILE).name
_TIME: Final = r"[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}_[0-9]{6}"
_COLLISION: Final = r"(?:[2-9]|[1-9][0-9]+)"
_ARCHIVE_NAME: Final = re.compile(
    rf"{re.escape(Path(_LIVE_FILE).stem)}\.{_TIME}"
    rf"(?:\.(?:{_COLLISION}|{_TIME}(?:\.{_COLLISION})?))?"
    rf"{re.escape(Path(_LIVE_FILE).suffix)}(?:\.zip)?"
)


@dataclass(frozen=True, slots=True)
class ArchivesResult:
    """Counts and the first problems encountered by the archive sweep."""

    listed: int = 0
    removed: int = 0
    kept: int = 0
    failed: int = 0
    audit_written: int = 0
    problem: Problem | None = field(default=None, repr=False)
    audit_problem: Problem | None = field(default=None, repr=False)


def _write_audit(
    host: LstatHost, rendered_dir: PathLike, run_id: str, kind: str, detail: Mapping[str, object],
) -> Problem | None:
    row = audit.AuditRow(
        run_id=run_id, kind=kind, actor_user_id=None, user_id=None, chat_id=None, kb_ids=(), detail=detail,
    )
    try:
        if audit.write_rows(host, rendered_dir, (row,)) is None:
            return None
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pass
    return Problem(f"Retention {kind} audit write failed.", f"Run {stack.logs_fix(rendered_dir, 'postgres')}, then retry.")


def run(
    host: LstatHost, rendered_dir: PathLike, *, run_id: str, start_second: int, archives_dir: PathLike,
) -> ArchivesResult:
    """Audit the selection and remove regular archive files older than the cutoff."""

    directory = Path(archives_dir)
    fix = f"Correct ownership and permissions for {directory}, then re-run {report.command('retention sweep')}."
    try:
        names = host.listdir(directory)
    except FileNotFoundError:
        # The frontend's data mount binds this directory, so its absence is a fault.
        return ArchivesResult(problem=Problem(
            "Retention archive directory is missing.",
            f"Check the frontend's data directory {directory}, then re-run {report.command('retention sweep')}.",
        ))
    except OSError:
        return ArchivesResult(problem=Problem("Retention archive directory is unreadable.", fix))

    cutoff = partitiondrops.year_cutoff(start_second)
    selected: list[Path] = []
    kept = failed = 0
    for name in sorted(names):
        if not _ARCHIVE_NAME.fullmatch(name):
            continue
        path = directory / name
        try:
            info = host.lstat(path)
        except OSError:
            failed += 1
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        if info.st_mtime < cutoff:
            selected.append(path)
        else:
            kept += 1

    listed = len(selected) + kept + failed
    if not selected:
        problem = Problem(f"Retention archive sweep failed for {failed} candidates.", fix) if failed else None
        return ArchivesResult(listed=listed, kept=kept, failed=failed, problem=problem)

    intent_problem = _write_audit(host, rendered_dir, run_id, "audit_archives_sweep", {
        "cutoff": cutoff, "count": len(selected),
    })
    if intent_problem is not None:
        return ArchivesResult(
            listed=listed, kept=kept + len(selected), failed=failed, problem=intent_problem, audit_problem=intent_problem,
        )

    removed = 0
    for path in selected:
        try:
            # Rotation may have replaced an archive while the intent was being written.
            info = host.lstat(path)
            if not stat.S_ISREG(info.st_mode) or info.st_mtime >= cutoff:
                kept += 1
                continue
            host.unlink(path)
        except OSError:
            failed += 1
        else:
            removed += 1

    problem = Problem(f"Retention archive sweep failed for {failed} candidates.", fix) if failed else None
    audit_problem = _write_audit(host, rendered_dir, run_id, "audit_archives_swept", {"removed": removed, "failed": failed})
    return ArchivesResult(
        listed=listed, removed=removed, kept=kept, failed=failed, audit_written=1 + int(audit_problem is None),
        problem=problem or audit_problem, audit_problem=audit_problem,
    )


def counts_text(result: ArchivesResult) -> str:
    """Render the archive stage's counts for the sweep's counted row."""

    return f"listed={result.listed}, removed={result.removed}, kept={result.kept}, failed={result.failed}"
