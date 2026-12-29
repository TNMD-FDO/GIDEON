"""Check the matters generation against the record and repair it under the backup, engine and matters locks."""

import argparse
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path

from gideon.host import (
    apply,
    backuplock,
    backupset,
    derivedstores,
    models,
    report,
    stack,
)
from gideon.host.corpus.snapshots import retry_fix
from gideon.host.index import bindingcheck, build, matters, record
from gideon.host.render.compose import STORE_SERVICES
from gideon.host.render.opensearch import OPENSEARCH_PASSWORD_SECRET_NAME
from gideon.host.render.qdrant import QDRANT_SECRET_NAME
from gideon.host.report import Problem, StageResult
from gideon.host.sysio import Host, LockingHost, PathLike, RealHost

COMMAND_PATH = "index level"
_REPAIR_PATH = f"{COMMAND_PATH} --repair"


def _preconditions(
    host: Host, rendered_dir: PathLike, checkout: Path, site_path: PathLike, command_path: str,
) -> tuple[str, models.HardwareProfile] | Problem:
    profile = build.selected_profile(host, checkout, site_path, command_path)
    if isinstance(profile, Problem):
        return profile
    space = profile.embedding_space
    if space is None:
        return Problem("the selected profile has no embedding space", "Restore the embedding space in models.lock.")
    try:
        name = matters.generation_name(space.id)
    except ValueError:
        return Problem("invalid matters generation name", "Restore a valid embedding space id in models.lock.")
    for secret in (QDRANT_SECRET_NAME, OPENSEARCH_PASSWORD_SECRET_NAME):
        credential = derivedstores.store_secret(host, secret)
        if isinstance(credential, Problem):
            return credential
    ready, detail, service = apply.wait_for_services(
        host, rendered_dir, STORE_SERVICES, time.sleep,
        exact=False, require_healthy=True, attempts=1, fail_on_command_error=True,
    )
    if not ready:
        return Problem(detail, f"Check Docker Compose access and run {stack.logs_fix(rendered_dir, service)}.")
    return name, profile


def _refuse(stage: str, problem: Problem, command_path: str = COMMAND_PATH) -> int:
    fix = problem.fix
    if report.command(command_path) not in fix:
        fix = retry_fix(fix, command_path=command_path)
    report.print_stage(StageResult(stage, False, problem.problem, fix))
    return 1


def _level(
    io: Host, rendered_dir: PathLike, root: Path, site_path: PathLike,
    row: record.GenerationRow, profile: models.HardwareProfile,
) -> int:
    stage = "hold"
    name = row.gen_id
    try:
        if row.state != "building":
            held = record.hold_matters(io, rendered_dir, name)
            if isinstance(held, Problem):
                return _refuse(stage, held, _REPAIR_PATH)
        report.print_stage(StageResult(stage, True, f"matters {name}: building", ""))
        stage = "level"
        result = matters.ensure_generation(
            io, rendered_dir, root, site_path, command_path=_REPAIR_PATH, profile=profile,
            unchecked_marker=backupset.UNCHECKED_MATTERS_MARKER,
        )
        if result.problem is not None:
            return _refuse(stage, result.problem, _REPAIR_PATH)
        if result.outcome == "filling":
            fix = f"Run {report.command(f'index promote {name}')} when the jobs finish."
            if result.held_problem is not None:
                fix = f"{result.held_problem.fix} {fix}"
            return _refuse(stage, Problem(result.clause, fix), f"index promote {name}")
        if result.outcome == "building":
            # The live generation is another layout's, which no check reads.
            return _refuse(stage, Problem(
                f"matters {name} is building beside another live matters generation; no points were checked",
                f"Run {report.command('index report')} to read both generations.",
            ), _REPAIR_PATH)
        report.print_stage(StageResult(stage, True, result.clause, ""))
        return 0
    except KeyboardInterrupt:
        # Promotion may have committed before the aliases or job requests finished.
        held = record.hold_matters(io, rendered_dir, name)
        if isinstance(held, Problem):
            return _refuse(stage, Problem(f"interrupted holding {name}: {held.problem}", held.fix), _REPAIR_PATH)
        return _refuse(stage, Problem(f"interrupted; matters {name} left building", "Retry the repair."), _REPAIR_PATH)


def _check(io: Host, rendered_dir: PathLike, name: str, state: str) -> int:
    try:
        result = bindingcheck.confirmed_read(io, rendered_dir, name, command_path=COMMAND_PATH)
    except KeyboardInterrupt:
        return _refuse("read", Problem("interrupted; nothing was written", f"Run {report.command(COMMAND_PATH)} again."))
    if isinstance(result, Problem):
        return _refuse("read", result)
    detail = f"{name}: {state}"
    if state == "building":
        detail += f"; run {report.command('apply')} to finish the generation."
    report.print_stage(StageResult("read", True, detail, ""))

    fix = "" if result.agrees else f"Run {report.command(_REPAIR_PATH)}."
    report.print_stage(StageResult("verdict", result.agrees, bindingcheck.binding_clause(result), fix))
    for line in bindingcheck.matter_lines(result):
        print(report.one_line(line))
    return 0 if result.agrees else 1


def run_index_level(
    args: argparse.Namespace, *, host: LockingHost | None = None, rendered_dir: PathLike = "/etc/gideon/rendered",
    checkout: PathLike | None = None, site_path: PathLike = "/etc/gideon/site.yaml",
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Check the stores twice on disagreement, or hold and repair the generation."""

    io = RealHost() if host is None else host
    path = _REPAIR_PATH if args.repair else COMMAND_PATH
    if io.geteuid() != 0:
        print(report.refusal(COMMAND_PATH, "root privileges are required.", report.root_fix(path)), file=sys.stderr)
        return 2

    root = Path(checkout) if checkout is not None else Path(__file__).parents[3]
    stage = "preconditions"
    with ExitStack() as locks:
        try:
            if args.repair:
                for lock in (backuplock.BACKUP_LOCK, backuplock.ENGINE_LOCK):
                    claim = backuplock.claim(io, command=report.command_name(path), now=datetime.now(UTC), lock=lock)
                    if claim.refusal is not None:
                        return _refuse(stage, Problem(claim.refusal.detail, claim.refusal.fix), path)
                    if not claim.taken:
                        return _refuse(stage, Problem(claim.detail, "Wait for the current command to finish."), path)
                    locks.callback(backuplock.release_claim, io, claim, lock=lock)
                outcome = apply.take_matters_lock(io, command_path=path, now=datetime.now(UTC), sleep=sleep)
                if outcome.problem is not None:
                    return _refuse(stage, outcome.problem, path)
                if outcome.state is backuplock.State.HELD:
                    locks.callback(backuplock.release, io, lock=backuplock.MATTERS_LOCK)
            ready = _preconditions(io, rendered_dir, root, site_path, path)
            if isinstance(ready, Problem):
                return _refuse(stage, ready, path)
            name, profile = ready
            report.print_stage(StageResult(stage, True, f"matters {name}, stores healthy", ""))

            stage = "hold" if args.repair else "read"
            row = record.read_generation(io, rendered_dir, name, command_path=path)
            if isinstance(row, Problem):
                return _refuse(stage, row, path)
        except KeyboardInterrupt:
            return _refuse(stage, Problem("interrupted", f"Run {report.command(path)} again."), path)

        if row is None:
            report.print_stage(StageResult(
                stage, True, f"{name} is not recorded; run {report.command('apply')} to create it.", "",
            ))
            if args.repair:
                report.print_stage(StageResult("level", True, "no generation to repair", ""))
            else:
                report.print_stage(StageResult("verdict", True, "no generation to check", ""))
            return 0
        if args.repair:
            return _level(io, rendered_dir, root, site_path, row, profile)
        return _check(io, rendered_dir, name, row.state)
