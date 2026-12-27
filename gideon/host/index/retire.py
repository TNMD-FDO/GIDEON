"""Retire a generation by name in the record for the next index gc sweep."""

import argparse
import sys
from collections.abc import Callable
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path

from gideon.host import report
from gideon.host.index import lexical, matterslayout, promote, record
from gideon.host.render.ci import CI_ROOT, CI_STACK, PRODUCTION_STACK
from gideon.host.report import Problem, StageResult
from gideon.host.sysio import Host, LockingHost, PathLike, RealHost

COMMAND_PATH = "index retire"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _candidate(
    host: Host, rendered_dir: PathLike, name: str, target: promote.Target, command_path: str,
    *, checkout: Path, site_path: PathLike,
) -> tuple[record.GenerationRow, str] | Problem:
    collection = target.collection
    if collection is None:
        selected = promote.release_profile(host, checkout, site_path, command_path)
        if isinstance(selected, Problem):
            return selected
        _, release = selected
        setup = promote.setup_command(sibling=target.sibling)
        if name == release:
            return Problem(
                f"{name}: the release's own matters generation cannot be retired",
                f"Run {setup} to check the release's stores.",
            )
        # Read the held candidate and the serving row in one snapshot. Losing the
        # held row before the switch would bypass the next fill check.
        rows = record.read_generations(host, rendered_dir, command_path=command_path)
        if isinstance(rows, Problem):
            return rows
        switch = f"index promote {release}" + (" --stack ci" if target.sibling else "")
        if not any(item.collection == matterslayout.COLLECTION_NAME and item.state == "live" for item in rows):
            return Problem(
                "matters has no live generation",
                f"Run {report.command(switch)} to finish the fill, then run {report.command(command_path)} again.",
            )
        row = next((item for item in rows if item.gen_id == name), None)
        if row is None:
            return Problem(f"generation {name} is not recorded", f"Run {setup} to check the release's stores.")
    else:
        found = record.read_generation(host, rendered_dir, name, command_path=command_path)
        if isinstance(found, Problem):
            return found
        if found is None:
            if target.sample:
                fix = (
                    f"Run {report.command(f'index build {collection} --sample')}, "
                    f"then run {report.command(command_path)} again."
                )
            else:
                fix = f"Run {report.command('index report')} to list the recorded generations, then name one."
            return Problem(f"generation {name} is not recorded", fix)
        row = found
        switch = "index promote <generation>" + (" --stack ci" if "--stack ci" in command_path else "")
    if row.state == "live":
        subject = "the release's generation" if target.is_matters else f"a built generation of {row.collection}"
        return Problem(
            f"{name}: generation is live and retires only when another is promoted",
            f"Run {report.command(switch)} over {subject}; the live one retires at that flip.",
        )
    if row.state == "retired":
        return row, f"{name}: already retired at {row.retired_at}; nothing to do"
    counts = ", ".join(f"{key} {value}" for key, value in sorted(row.counts.items())) or "none"
    reason = f" ({row.failure_reason})" if row.failure_reason is not None else ""
    return row, f"{name}: state {row.state}{reason}; counts {counts}; bytes {row.bytes}"


def run_index_retire(
    args: argparse.Namespace, *, host: LockingHost | None = None,
    rendered_dir: PathLike = "/etc/gideon/rendered", checkout: PathLike | None = None,
    site_path: PathLike = "/etc/gideon/site.yaml", clock: Callable[[], datetime] = _utc_now,
) -> int:
    """Check the candidate, retire its record, then name the sweep."""

    io = RealHost() if host is None else host
    name = args.gen
    requested = getattr(args, "stack", None)
    command_path = f"{COMMAND_PATH} {name}" + (" --stack ci" if requested == CI_STACK else "")
    state_fix = f"Run {report.command(command_path)} again to read its state and confirm retirement."
    active_stage = "preconditions"
    cleanup = ExitStack()
    retired = False
    try:
        if io.geteuid() != 0:
            problem = Problem("root privileges are required.", report.root_fix(command_path))
            print(report.refusal(COMMAND_PATH, problem.problem, problem.fix), file=sys.stderr)
            return 2
        target = promote.select_target(name, requested, COMMAND_PATH)
        if target is None:
            return 1
        if target.sibling:
            rendered_dir = CI_ROOT
        else:
            state_fix = f"Run {report.command(f'index report {name}')}, then run {report.command(command_path)} again."
        lock_detail = promote.lock_stack(io, cleanup, COMMAND_PATH, command_path, clock(), sibling=target.sibling, reseed=False)
        if isinstance(lock_detail, Problem):
            return promote.refuse(active_stage, lock_detail, command_path)
        if target.collection is not None:
            build_command = f"index build {target.collection}"
            if target.sample:
                build_command += " --sample"
            build_command += f" --lockfile {name.split('__')[1]}"
            if target.sibling:
                job = lexical.live_index_job(io, rendered_dir, report.command(command_path))
                if isinstance(job, Problem):
                    return promote.refuse(active_stage, job, command_path)
                if job is not None:
                    return promote.refuse(active_stage, Problem(
                        f"a sample build is running on the sibling (job {job})",
                        f"Wait for the job or rejoin it with {report.command(build_command)}, "
                        f"then run {report.command(command_path)} again.",
                    ), command_path)
            for prefix, subject in lexical.JOB_SUBJECTS.items():
                job = lexical.live_job(io, rendered_dir, f"{prefix}{name}", prefix=prefix, command_path=command_path)
                if isinstance(job, Problem):
                    return promote.refuse(active_stage, job, command_path)
                if job is not None:
                    return promote.refuse(active_stage, Problem(
                        f"{name}: {subject} job {job} is queued or running",
                        f"Wait for the job or rejoin it with {report.command(build_command)}, "
                        f"then run {report.command(command_path)} again.",
                    ), command_path)
        stack_name = CI_STACK if target.sibling else PRODUCTION_STACK
        report.print_stage(StageResult(active_stage, True, f"{stack_name}; {lock_detail}", ""))

        active_stage = "candidate"
        candidate = _candidate(
            io, rendered_dir, name, target, command_path,
            checkout=Path(checkout) if checkout is not None else Path(__file__).parents[3], site_path=site_path,
        )
        if isinstance(candidate, Problem):
            return promote.refuse(active_stage, candidate, command_path, retry=not target.is_matters)
        row, detail = candidate
        converge = row.state == "retired"
        report.print_stage(StageResult(active_stage, True, detail, ""))

        active_stage = "retire"
        if converge:
            report.print_stage(StageResult(active_stage, True, "already retired; skipped record retirement", ""))
            retired = True
        else:
            outcome = record.retire_generation(io, rendered_dir, name, command_path=command_path)
            if isinstance(outcome, Problem):
                # index report reads production alone; re-run retirement to read the sibling's state.
                if target.sibling and report.command(f"index report {name}") in outcome.fix:
                    outcome = Problem(outcome.problem, state_fix)
                return promote.refuse(active_stage, outcome, command_path)
            retired = True
            reason = f" ({outcome.failure_reason})" if outcome.failure_reason is not None else ""
            report.print_stage(StageResult(
                active_stage, True,
                f"{name}: retired at {outcome.retired_at} from {outcome.previous_state}{reason}; stores untouched", "",
            ))

        active_stage = "next"
        gc_command = "index gc --stack ci" if target.sibling else "index gc"
        detail = f"{name}: {report.command(gc_command)} drops its index and collection"
        if not target.is_matters:
            detail = (
                f"{name}: never rebuilt in place; a new lockfile by {report.command('corpus cut')} "
                f"is the path; {report.command(gc_command)} drops its index and collection"
            )
        report.print_stage(StageResult(active_stage, True, detail, ""))
        print(report.next_step(gc_command))
        return 0
    except KeyboardInterrupt:
        if retired:
            detail = "interrupted; the generation is retired"
        elif active_stage == "retire":
            detail = "interrupted during retirement; read the record before retrying"
        else:
            detail = "interrupted; nothing was retired"
        return promote.refuse(active_stage, Problem(detail, state_fix), command_path)
    finally:
        cleanup.close()
