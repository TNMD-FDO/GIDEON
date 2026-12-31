"""Gate a built generation, promote its record, and converge both store aliases."""

import argparse
import re
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

from gideon.host import backuplock, derivedstores, models, owui, report, secrets, stack
from gideon.host.index import (
    aliases,
    bindingcheck,
    build,
    buildreport,
    coveragestage,
    generations,
    guards,
    inventory,
    lexical,
    matters,
    matterslayout,
    record,
    sample,
    serving,
)
from gideon.host.render.ci import CI_ROOT, CI_SECRETS_DIR, CI_STACK, PRODUCTION_STACK
from gideon.host.render.worker import (
    CLUSTER_BUDGET_SECONDS,
    GENERATION_PATTERN,
    MATTERS_GENERATION_PATTERN,
    WORKER_SERVICE_NAME,
)
from gideon.host.report import Problem, StageResult
from gideon.host.sysio import Host, LockingHost, PathLike, ReadBytesHost, RealHost

COMMAND_PATH = "index promote"
_CI_UP = "sudo python3 -m tools.cistack up"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def refuse(stage: str, problem: Problem, command_path: str, *, retry: bool = True) -> int:
    """Keep the retry and recovery commands on the selected stack."""

    # Some shared store and profile refusals name the production repair.
    # Keep their detail, but give the sibling its own recovery command.
    if "--stack ci" in command_path and any(
        "--sample" not in words and not ("--stack" in words and CI_STACK in words)
        for words in report.command_runs(problem.fix)
    ):
        problem = Problem(problem.problem, f"Check the CI sibling and run {_CI_UP}.")
    if retry and report.command(command_path) not in problem.fix:
        problem = Problem(problem.problem, f"{problem.fix} Then run {report.command(command_path)} again.")
    report.print_stage(StageResult(stage, False, problem.problem, problem.fix))
    return 1


def _candidate(
    host: Host, rendered_dir: PathLike, name: str, is_sample: bool, command_path: str,
) -> tuple[record.GenerationRow, str] | Problem:
    row = record.read_generation(host, rendered_dir, name, command_path=command_path)
    if isinstance(row, Problem):
        return row
    if row is None:
        return Problem(
            f"generation {name} is not recorded",
            f"Run {report.command('index report')} to list the recorded generations, then name one.",
        )
    build_command = f"index build {row.collection}"
    if is_sample:
        build_command += " --sample"
    build_command += f" --lockfile {row.corpus_lockfile}"
    build_fix = f"Run {report.command(build_command)}, then run {report.command(command_path)} again."
    if row.state in {"building", "failed"}:
        return Problem(f"{name}: generation is {row.state}", build_fix)
    if row.state == "retired":
        return Problem(
            f"{name}: generation is retired and cannot be promoted again",
            f"Make a new lockfile with {report.command('corpus cut')}, "
            f"then run {report.command('corpus install <label>')} and promote its new generation.",
        )
    written_at: str | None = None
    if row.state == "built":
        if "dense_bytes" not in row.counts:
            return Problem(f"{name}: dense footprint is not recorded", build_fix)
        build_report = buildreport.read_report(host, rendered_dir, name, command_path=command_path)
        if isinstance(build_report, Problem):
            return build_report
        if build_report is None:
            return Problem(f"{name}: generation has no build report", build_fix)
        if build_report.failed_stage is not None:
            return Problem(f"{name}: newest build report failed at {build_report.failed_stage}", build_fix)
        cluster = build_report.gates.get("cluster")
        if cluster is None:
            return Problem(
                f"{name}: build report has no cluster gate (budget {CLUSTER_BUDGET_SECONDS} s)",
                build_fix,
            )
        if not cluster.passed:
            return Problem(
                f"{name}: cluster gate failed ({cluster.seconds} s, budget {cluster.budget} s)", build_fix,
            )
        if build_report.treatment is None:
            return Problem(f"{name}: build report has no treatment", build_fix)
        written_at = build_report.written_at
    promoted = record.read_promoted(host, rendered_dir, command_path=command_path)
    if isinstance(promoted, Problem):
        return promoted
    current = serving.select_serving(promoted, row.collection)
    if isinstance(current, serving.AmbiguousGeneration):
        return Problem(
            f"collection {current.collection} has multiple live generations",
            f"Run {stack.logs_fix(rendered_dir, 'postgres')}, "
            f"then run {report.command(command_path)} again.",
        )
    counts = ", ".join(f"{key} {value}" for key, value in sorted(row.counts.items())) or "none"
    detail = f"{name}: state {row.state}; counts {counts}; bytes {row.bytes}"
    if row.state == "live":
        detail += f"; already live since {row.promoted_at}; the aliases converged"
    else:
        retiring = current.gen_id if current is not None else "none live"
        detail += f"; build report {written_at}; retiring {retiring}"
    return row, detail


def setup_command(*, sibling: bool) -> str:
    """Name the stores setup for the selected stack."""

    return _CI_UP if sibling else report.command("apply")


def release_profile(
    host: Host, checkout: Path, site_path: PathLike, command_path: str,
) -> tuple[models.HardwareProfile, str] | Problem:
    """Read the release's matters generation from the selected embedding space."""

    profile = build.selected_profile(host, checkout, site_path, command_path)
    if isinstance(profile, Problem):
        return profile
    space = profile.embedding_space
    if space is None:
        return Problem("the selected profile has no embedding space", "Restore the embedding space in models.lock.")
    try:
        return profile, matters.generation_name(space.id)
    except ValueError:
        return Problem("invalid matters generation name", "Restore a valid embedding space id in models.lock.")


def _matters_row(
    host: Host, rendered_dir: PathLike, name: str, command_path: str, *, ci: bool,
) -> record.GenerationRow | None:
    row = record.read_generation(host, rendered_dir, name, command_path=command_path)
    if isinstance(row, Problem):
        refuse("candidate", row, command_path)
        return None
    if row is None or row.state in ("retired", "failed"):
        reason = "is not recorded" if row is None else f"is {row.state}"
        refuse("candidate", Problem(
            f"{name}: generation {reason}", f"Run {setup_command(sibling=ci)} to check the release's stores.",
        ), command_path, retry=False)
        return None
    return row


def _matter_detail(row: record.GenerationRow) -> str:
    detail = f"{row.gen_id}: state {row.state}"
    if fill := inventory.fill_clause(row):
        detail += f"; {fill}"
    return detail


def _matters(
    host: Host, rendered_dir: PathLike, checkout: Path, site_path: PathLike,
    name: str, command_path: str, lock_detail: str, *, ci: bool,
) -> int:
    """Retry the release's fill and serving switch under the selected stack's lock."""

    selected_profile = release_profile(host, checkout, site_path, command_path)
    if isinstance(selected_profile, Problem):
        return refuse("preconditions", selected_profile, command_path)
    profile, release = selected_profile
    if name != release:
        retire = f"index retire {name}" + (" --stack ci" if ci else "")
        report.print_stage(StageResult(
            "preconditions", False, f"{name}: the release's matters generation is {release}",
            f"Run {report.command(retire)} to retire the other generation.",
        ))
        return 1

    selected = CI_STACK if ci else PRODUCTION_STACK
    report.print_stage(StageResult("preconditions", True, f"{selected}; {lock_detail}", ""))
    row = _matters_row(host, rendered_dir, name, command_path, ci=ci)
    if row is None:
        return 1
    report.print_stage(StageResult("candidate", True, _matter_detail(row), ""))
    return _switch(host, rendered_dir, checkout, site_path, row, profile, command_path, ci=ci)


def _switch(
    host: Host, rendered_dir: PathLike, checkout: Path, site_path: PathLike,
    row: record.GenerationRow, profile: models.HardwareProfile, command_path: str, *,
    ci: bool, before_guard: matters.BeforeGuard | None = None,
) -> int:
    from gideon.host import backupset

    name = row.gen_id
    unattended = before_guard is not None
    # The sibling runner's up and wipe fixes are private to tools.cistack.
    repair = (
        f"Run sudo python3 -m tools.cistack down --wipe, then {_CI_UP}. "
        f"Run {report.command('index build caselaw --sample')}, then "
        f"{report.command('index promote <generation> --stack ci')} with the generation the build names."
    ) if ci else None

    try:
        result = matters.ensure_generation(
            host, rendered_dir, checkout, site_path, command_path=command_path, profile=profile,
            retry_command=_CI_UP if ci else None, repair_fix=repair, finish_switch=True,
            unattended=unattended, before_guard=before_guard,
            # A restore's unchecked mark is production's; the check clears it after the asks.
            unchecked_marker=None if ci else backupset.UNCHECKED_MATTERS_MARKER,
        )
    except KeyboardInterrupt:
        return refuse("switch", Problem(
            f"{name}: switch interrupted", f"Run {report.command(command_path)} again to finish the switch.",
        ), command_path)
    if unattended:
        if result.outcome == "apply" or result.reason in ("jobs", "busy", "work", "corpus"):
            return _wait(result.clause)
        report.print_stage(StageResult("preconditions", True, CI_STACK if ci else PRODUCTION_STACK, ""))
        report.print_stage(StageResult("candidate", True, _matter_detail(row), ""))
        if result.reason in ("failed", "room"):
            reason = "fill failed" if result.reason == "failed" else "room refused"
            fix = _fill_fix(rendered_dir, name, reason, ci=ci)
            return refuse("switch", Problem(f"{reason}; {result.clause}", fix), command_path, retry=False)
    if result.problem is not None:
        return refuse("switch", result.problem, command_path)
    if result.outcome not in ("switched", "made-live", "live"):
        if result.held_problem is not None:
            fix = result.held_problem.fix
        else:
            fix = f"Wait for the jobs to finish, then run {report.command(command_path)} again."
        return refuse("switch", Problem(result.clause, fix), command_path)
    report.print_stage(StageResult("switch", True, result.clause, ""))
    if ci:
        report.print_stage(StageResult("next", True, "the sibling's stores are outside every backup set", ""))
    elif result.outcome in ("switched", "made-live"):
        report.print_stage(StageResult("next", True, f"{name}: a full backup run snapshots both stores after the switch", ""))
        print(report.next_step("backup run --full"))
    return 0


def _wait(detail: str) -> int:
    report.print_stage(StageResult("switch", True, detail, ""))
    return 0


def _nothing_owed(host: Host, rendered_dir: PathLike, name: str, command_path: str, *, ci: bool) -> bool:
    """Only a complete read can settle the switch before claiming a lock."""

    from gideon.host import backupset

    # The mark is a local file, so it is read before any store is asked.
    try:
        if not ci and host.exists(backupset.UNCHECKED_MATTERS_MARKER):
            return False
    except OSError:
        return False
    rows = record.read_generations(host, rendered_dir, command_path=command_path)
    if isinstance(rows, Problem):
        return False
    collection = matterslayout.COLLECTION_NAME
    live = serving.select_serving((row for row in rows if row.state == "live"), collection)
    if not isinstance(live, serving.ServingGeneration) or live.gen_id != name:
        return False
    targets = aliases.read_aliases(host, rendered_dir, collection, command_path=command_path)
    if isinstance(targets, Problem) or targets.lexical != (name,) or targets.dense != (name,):
        return False
    return bindingcheck.switch_recorded(host, rendered_dir, name, command_path=command_path) is True


def _fill_fix(rendered_dir: PathLike, name: str, reason: str, *, ci: bool) -> str:
    if reason == "room refused":
        check = report.command(f"index report {name}")
    elif reason == "fill failed":
        check = stack.logs_fix(rendered_dir, WORKER_SERVICE_NAME)
    else:
        check = report.command("logs matters-switch")
    promote = report.command(f"index promote {name}" + (" --stack ci" if ci else ""))
    return f"Run {check}, then run {promote} to check the fill again."


def _claim_once(
    host: LockingHost, cleanup: ExitStack, lock: backuplock.Lock, command_path: str, now: datetime,
) -> matters.GuardWait | Problem | None:
    """Distinguish contention from an inaccessible lock and release only our claim."""

    claim = backuplock.claim(host, command=report.command_name(command_path), now=now, lock=lock)
    if claim.held:
        # A holder between its flock and its record's write is still a holder.
        return matters.GuardWait(claim.holder.command if claim.holder else "another gideon command")
    if claim.refusal is not None:
        return Problem(claim.refusal.detail, claim.refusal.fix)
    if claim.taken:
        cleanup.callback(backuplock.release_claim, host, claim, lock=lock)
    return None


def _unattended(
    host: LockingHost, rendered_dir: PathLike, checkout: Path, site_path: PathLike, name: str,
    command_path: str, cleanup: ExitStack, clock: Callable[[], datetime], *, ci: bool,
) -> int:
    """Finish a live switch or check the release candidate once for the timer."""

    from gideon.host import backupset

    selected = release_profile(host, checkout, site_path, command_path)
    if isinstance(selected, Problem):
        return refuse("preconditions", selected, command_path)
    profile, release = selected
    if name != release:
        return _wait(f"{name}: stale timer unit; the release's matters generation is {release}")
    if _nothing_owed(host, rendered_dir, name, command_path, ci=ci):
        return _wait(f"{name}: live, aliases converged and switch ask recorded; nothing owed")

    # Hold the stack's lock from the generation read through the switch.
    lock = backuplock.ENGINE_LOCK if ci else backuplock.MATTERS_LOCK
    stack_claim = _claim_once(host, cleanup, lock, command_path, clock())
    if isinstance(stack_claim, Problem):
        return refuse("preconditions", stack_claim, command_path)
    if isinstance(stack_claim, matters.GuardWait):
        return _wait(f"{lock.noun} lock held by {stack_claim.holder}")
    if ci:
        job = lexical.live_index_job(host, rendered_dir, report.command(command_path))
        if isinstance(job, Problem):
            return refuse("preconditions", job, command_path)
        if job is not None:
            return _wait(f"a sibling index build is running (job {job})")

    # A restored record may predate the release's row, so the mark is read before the row.
    if not ci:
        try:
            if host.exists(backupset.UNCHECKED_MATTERS_MARKER):
                return _wait(matters.EnsureResult(name, "apply").clause)
        except OSError:
            return refuse("candidate", Problem(
                "the restore's unchecked mark could not be read", "Repair access to /etc/gideon.",
            ), command_path)
    row = _matters_row(host, rendered_dir, name, command_path, ci=ci)
    if row is None:
        return 1
    if row.state == "building":
        rows = record.read_generations(host, rendered_dir, command_path=command_path)
        if isinstance(rows, Problem):
            return refuse("candidate", rows, command_path)
        if not any(
            other.collection == matterslayout.COLLECTION_NAME and other.gen_id != name and other.state in ("building", "live")
            for other in rows
        ):
            return _wait(matters.EnsureResult(name, "apply").clause)

    def before_guard() -> Literal["proceed"] | matters.GuardWait | Problem:
        if ci:
            return "proceed"
        claim = _claim_once(host, cleanup, backuplock.CORPUS_LOCK, command_path, clock())
        if claim is not None:
            return claim
        return derivedstores.unfinished_reseed(host, command_path=command_path) or "proceed"

    if row.state == "live":
        decision = before_guard()
        if isinstance(decision, Problem):
            return refuse("preconditions", decision, command_path)
        if isinstance(decision, matters.GuardWait):
            return _wait(f"corpus lock held by {decision.holder}")
    else:
        reason = inventory.fill_reason(row)
        if reason in ("check unfinished", "room refused", "fill failed"):
            fix = _fill_fix(rendered_dir, name, reason, ci=ci)
            detail = _matter_detail(row)
            if reason == "check unfinished":
                detail += f"; automatic retry limit {inventory.FILL_BEGUN_LIMIT}"
            return refuse("candidate", Problem(detail, fix), command_path, retry=False)
        if not ci:
            try:
                holding = backuplock.held_by(host, lock=backuplock.CORPUS_LOCK)
            except OSError:
                return refuse("preconditions", Problem(
                    "the corpus lock could not be read", "Repair access to the corpus lock.",
                ), command_path)
            if holding.held:
                holder = holding.record.command if holding.record else "another gideon command"
                return _wait(f"corpus lock held by {holder}")
            problem = derivedstores.unfinished_reseed(host, command_path=command_path)
            if problem is not None:
                return refuse("preconditions", problem, command_path)
    return _switch(host, rendered_dir, checkout, site_path, row, profile, command_path, ci=ci, before_guard=before_guard)


@dataclass(frozen=True, slots=True)
class Target:
    """A validated generation and the stack that owns it."""

    collection: str | None
    sibling: bool

    def select_record(self, rendered_dir: PathLike) -> PathLike:
        """Select the record and matching secrets for this command."""

        if self.sibling:
            secrets.select_directory(Path(CI_SECRETS_DIR))
            return CI_ROOT
        return rendered_dir

    @property
    def sample(self) -> bool:
        return self.collection is not None and self.sibling

    @property
    def is_matters(self) -> bool:
        return self.collection is None


def select_target(name: str, requested: str | None, command: str) -> Target | None:
    """Route by suffix or selected stack, printing the precondition refusal on invalid input."""

    is_matters = re.fullmatch(MATTERS_GENERATION_PATTERN, name) is not None
    match = re.fullmatch(GENERATION_PATTERN, name)
    if (not is_matters and match is None) or len(name.encode()) >= 255:
        fix = (
            "Name a matters generation or a corpus generation ending in __sample from the sibling."
            if requested == CI_STACK else
            f"Run {report.command('index report')} to list the recorded generations, then name one."
        )
        if requested != CI_STACK:
            retry = report.command(f"{command} {name}")
            fix += f" Then run {retry} again."
        report.print_stage(StageResult("preconditions", False, "generation name is invalid", fix))
        return None
    if is_matters:
        return Target(None, requested == CI_STACK)
    assert match is not None
    is_sample = name.endswith(f"__{sample.SAMPLE_SUFFIX}")
    if requested == CI_STACK and not is_sample:
        report.print_stage(StageResult(
            "preconditions", False, "a CI corpus name must end in __sample",
            f"Run {report.command(f'{command} {sample.sample_name(name)} --stack ci')} for the sample.",
        ))
        return None
    if is_sample and requested == PRODUCTION_STACK:
        report.print_stage(StageResult(
            "preconditions", False, "a sample belongs to the CI sibling", f"Run {report.command(f'{command} {name} --stack ci')}.",
        ))
        return None
    return Target(match.group(1), is_sample)


def lock_stack(
    io: LockingHost, cleanup: ExitStack, command: str, command_path: str, now: datetime, *, sibling: bool, reseed: bool,
) -> str | Problem:
    """Keep the stack's lock until the command exits; production refuses an unfinished reseed when asked."""

    if sibling:
        try:
            engine_lock = backuplock.take(
                io, command=report.command_name(command_path), now=now, lock=backuplock.ENGINE_LOCK,
            )
        except OSError:
            return Problem(
                "engine lock could not be taken",
                f"Repair access to the engine lock, then run {report.command(command_path)} again.",
            )
        if engine_lock.state is backuplock.State.REFUSED:
            assert engine_lock.problem is not None
            return engine_lock.problem
        if engine_lock.state is backuplock.State.HELD:
            cleanup.callback(backuplock.release, io, lock=backuplock.ENGINE_LOCK)
            return "engine lock taken"
        return "engine lock held by this process"

    # The corpus lock's holder is the command, never one generation.
    claim = backuplock.claim(io, command=report.command_name(command), now=now, lock=backuplock.CORPUS_LOCK)
    cleanup.callback(backuplock.release_claim, io, claim, lock=backuplock.CORPUS_LOCK)
    if claim.refusal is not None:
        return Problem(claim.refusal.detail, claim.refusal.fix)
    if not claim.taken:
        return Problem(
            "a corpus command is already running in this process",
            f"Wait, then run {report.command(command_path)} again.",
        )
    if reseed:
        return derivedstores.unfinished_reseed(io, command_path=command_path) or claim.detail
    return claim.detail


def run_index_promote(
    args: argparse.Namespace, *, run_gates: Callable[..., int],
    host: LockingHost | None = None, rendered_dir: PathLike = "/etc/gideon/rendered",
    checkout: PathLike | None = None, site_path: PathLike = "/etc/gideon/site.yaml",
    clock: Callable[[], datetime] = _utc_now,
    sleep: Callable[[float], None] = time.sleep,
    client_factory: Callable[..., owui.Client] | None = None,
) -> int:
    """Promote the record, converge the aliases, and refresh production caselaw coverage."""

    io = RealHost() if host is None else host
    root = Path(checkout) if checkout is not None else Path(__file__).parents[3]
    name = args.gen
    requested = getattr(args, "stack", None)
    command_path = f"{COMMAND_PATH} {name}" + (" --stack ci" if requested == CI_STACK else "")
    unattended = getattr(args, "unattended", False)
    active_stage = "preconditions"
    cleanup = ExitStack()
    flipped = False
    is_matters = False
    try:
        if io.geteuid() != 0:
            retry_path = command_path + (" --unattended" if unattended else "")
            problem = Problem("root privileges are required.", report.root_fix(retry_path))
            print(report.refusal(COMMAND_PATH, problem.problem, problem.fix), file=sys.stderr)
            return 2
        target = select_target(name, requested, COMMAND_PATH)
        if target is None:
            return 1
        is_matters = target.is_matters
        is_sample = target.sample
        sibling = target.sibling
        if unattended:
            if not is_matters:
                fix = f"Run {report.command(command_path)} without --unattended."
                return refuse(active_stage, Problem("--unattended requires a matters generation", fix), command_path, retry=False)
            return _unattended(
                io, target.select_record(rendered_dir), root, site_path, name, command_path + " --unattended",
                cleanup, clock, ci=sibling,
            )
        if target.collection is not None:
            build_command = f"index build {target.collection}"
            if is_sample:
                build_command += " --sample"
        rendered_dir = target.select_record(rendered_dir)
        lock_detail = lock_stack(io, cleanup, COMMAND_PATH, command_path, clock(), sibling=sibling, reseed=True)
        if isinstance(lock_detail, Problem):
            return refuse(active_stage, lock_detail, command_path)
        if sibling:
            job = lexical.live_index_job(io, rendered_dir, report.command(command_path))
            if isinstance(job, Problem):
                return refuse(active_stage, job, command_path)
            if job is not None:
                wait = f"Wait for the job, then run {report.command(command_path)} again."
                if target.collection is not None:
                    wait = (
                        f"Wait for the job or rejoin it with {report.command(build_command)}, "
                        f"then run {report.command(command_path)} again."
                    )
                return refuse(active_stage, Problem(
                    f"a sibling index build is running (job {job})" if is_matters else
                    f"a sample build is running on the sibling (job {job})",
                    wait,
                ), command_path)
        if is_matters:
            if not sibling:
                # A restore holds the backup lock from its hold to its check; a check here
                # between them would read the stores before their recovery.
                for lock in (backuplock.BACKUP_LOCK, backuplock.MATTERS_LOCK):
                    claim = backuplock.claim(io, command=report.command_name(COMMAND_PATH), now=clock(), lock=lock)
                    cleanup.callback(backuplock.release_claim, io, claim, lock=lock)
                    if claim.refusal is not None:
                        fix = claim.refusal.fix
                        if lock == backuplock.MATTERS_LOCK and claim.holder is not None:
                            fix = f"Wait for {claim.holder.command} to finish, then run {report.command(command_path)} again."
                        return refuse(active_stage, Problem(claim.refusal.detail, fix), command_path)
                    if not claim.taken:
                        subject = "a backup or restore" if lock == backuplock.BACKUP_LOCK else "a matters check"
                        return refuse(active_stage, Problem(
                            f"{subject} is already running in this process",
                            f"Wait, then run {report.command(command_path)} again.",
                        ), command_path)
                    lock_detail = f"{lock_detail}; {claim.detail}"
            return _matters(io, rendered_dir, root, site_path, name, command_path, lock_detail, ci=sibling)
        stack_name = CI_STACK if sibling else PRODUCTION_STACK
        assert target.collection is not None
        for prefix, subject in lexical.JOB_SUBJECTS.items():
            job = lexical.live_job(io, rendered_dir, f"{prefix}{name}", prefix=prefix, command_path=command_path)
            if isinstance(job, Problem):
                return refuse(active_stage, job, command_path)
            if job is not None:
                return refuse(active_stage, Problem(
                    f"{name}: {subject} job {job} is queued or running",
                    f"Wait for the job or rejoin it with {report.command(build_command)}, "
                    f"then run {report.command(command_path)} again.",
                ), command_path)
        report.print_stage(StageResult(active_stage, True, f"{stack_name}; {lock_detail}", ""))

        active_stage = "candidate"
        candidate = _candidate(io, rendered_dir, name, is_sample, command_path)
        if isinstance(candidate, Problem):
            return refuse(active_stage, candidate, command_path)
        row, detail = candidate
        converge = row.state == "live"
        report.print_stage(StageResult(active_stage, True, detail, ""))

        active_stage = "aliases"
        targets = aliases.read_aliases(io, rendered_dir, row.collection, command_path=command_path)
        if isinstance(targets, Problem):
            return refuse(active_stage, targets, command_path)
        report.print_stage(StageResult(
            active_stage, True,
            f"{row.collection}: lexical {', '.join(targets.lexical) or 'none'}; "
            f"dense {', '.join(targets.dense) or 'none'}", "",
        ))

        active_stage = "memory"
        if converge:
            report.print_stage(StageResult(active_stage, True, "already live; skipped memory check", ""))
        else:
            chunk_guards = build.chunk_guards(io, root, site_path, command_path)
            if isinstance(chunk_guards, Problem):
                return refuse(active_stage, chunk_guards, command_path)
            resident = guards.read_resident(io, rendered_dir, candidate=name, command_path=command_path)
            if isinstance(resident, Problem):
                return refuse(active_stage, resident, command_path)
            verdict = guards.judge_promotion(resident.rows, chunk_guards)
            figures = (
                f"{name}: {guards.counted_text(verdict.counted)}; "
                f"{verdict.resident} ≤ serving ceiling {verdict.ceiling}"
            )
            if verdict.kind == "refused":
                # The flip retires the live row of the candidate's collection alone.
                live = next((
                    item.name for item in verdict.counted
                    if item.state == "live" and item.name.startswith(f"{row.collection}__")
                ), None)
                others = tuple(item for item in verdict.counted if item.name != name)
                fix = guards.resident_fix(others, live=live, command_path=command_path)
                fix += guards.matters_fix(io, rendered_dir, verdict.counted, command_path=command_path)
                if live is not None:
                    gc_command = "index gc --stack ci" if is_sample else "index gc"
                    fix += (
                        f"The live generation {live} retires at this flip and stays resident "
                        f"for seven days until {report.command(gc_command)} drops it. "
                    )
                fix += (
                    "Select a larger hardware_profile in /etc/gideon/site.yaml; the guards derive "
                    "from the profile's RAM, as docs/runbooks/release-files.md §4 says; then run "
                    f"{report.command(command_path)} again."
                )
                return refuse(active_stage, Problem(f"{figures}; {verdict.reason}", fix), command_path)
            report.print_stage(StageResult(active_stage, True, figures, ""))

        active_stage = "gates"
        if converge:
            report.print_stage(StageResult(active_stage, True, "already live; skipped build-gates", ""))
        else:
            run_id = str(uuid4())
            code = run_gates(
                argparse.Namespace(
                    slice="build-gates", stack=stack_name, generation=name, kind="manual",
                    set=None, ranked=None, decision=False, against=None, force=False, challenger=False,
                ),
                host=io, checkout_root=checkout, run_id_factory=lambda: run_id,
            )
            if code != 0:
                return refuse(active_stage, Problem(
                    f"build-gates run {run_id} failed (exit {code})",
                    "Read the run's rows above, starting with the failing part; fix the build or pipeline, "
                    f"then run {report.command(command_path)} again.",
                ), command_path)
            report.print_stage(StageResult(active_stage, True, f"build-gates run {run_id} passed", ""))

        active_stage = "flip"
        if converge:
            report.print_stage(StageResult(active_stage, True, "already live; skipped record promotion", ""))
            flipped = True
        else:
            outcome = record.promote_generation(io, rendered_dir, name, row.collection, command_path=command_path)
            if isinstance(outcome, Problem):
                return refuse(active_stage, outcome, command_path)
            flipped = True
            report.print_stage(StageResult(
                active_stage, True,
                f"{name}: promoted at {outcome.promoted_at}; retired {', '.join(outcome.retired) or 'none'}; "
                "kept seven days, dropped by index gc", "",
            ))

        stores: tuple[Literal["lexical", "dense"], ...] = ("lexical", "dense")
        for store in stores:
            active_stage = store
            current = targets.lexical if store == "lexical" else targets.dense
            pointed = aliases.point_alias(io, rendered_dir, store, row.collection, name, current, command_path=command_path)
            if isinstance(pointed, Problem):
                return refuse(active_stage, pointed, command_path)
            report.print_stage(StageResult(active_stage, True, pointed, ""))

        coverage_ok = True
        if not sibling and row.collection == generations.COLLECTIONS[0].name:
            active_stage = "coverage"
            if isinstance(io, ReadBytesHost):
                try:
                    result = coveragestage.coverage_stage(
                        io, rendered_dir, root, site_path, name, clock, sleep, client_factory,
                    )
                except KeyboardInterrupt:
                    # The generation is live, so the backup direction still prints.
                    result = StageResult(
                        active_stage, False,
                        f"interrupted; {name} is live and both aliases point to it; "
                        "Legal's description may not be written",
                        f"Run {report.command('apply')} or run {report.command(command_path)} again.",
                    )
            else:
                result = StageResult(
                    active_stage, False,
                    f"{name} is live and Legal's description was not written because this host cannot read lockfile bytes",
                    f"Run {report.command('apply')} to write and verify Legal's description.",
                )
            report.print_stage(result)
            coverage_ok = result.ok

        active_stage = "next"
        if is_sample:
            report.print_stage(StageResult(active_stage, True, "the sibling's stores are outside every backup set", ""))
        else:
            report.print_stage(StageResult(
                active_stage, True,
                f"{name}: serving generation promoted; a full backup run snapshots both stores with the promoted generation",
                "",
            ))
            print(report.next_step("backup run --full"))
        return int(not coverage_ok)
    except KeyboardInterrupt:
        if is_matters:
            return refuse(active_stage, Problem("interrupted", f"Run {report.command(command_path)} again."), command_path)
        if flipped:
            detail = "interrupted; the generation is live; rerun to converge both aliases"
        elif active_stage == "flip":
            detail = "interrupted during promotion; read the record before retrying"
        else:
            detail = "interrupted; nothing was promoted or retired"
        return refuse(active_stage, Problem(
            detail,
            f"Run {report.command(f'index report {name}')}, then run {report.command(command_path)} again.",
        ), command_path)
    finally:
        cleanup.close()
