"""Cross-judge kept answers, regrade them for self-agreement, or close the kept file.

Without --kept, read the run's kept answers from the box's root-only home.

research-qa-synthesis uses cross-judge@2 and admits self-agreement.
research-qa-trap and research-qa-poisoned-premise use cross-judge-premise@1.
"""

import argparse
import os
import stat
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, cast
from uuid import uuid4

from gideon.evaluation import (
    cross_judge,
    judge,
    keeping,
    kept_answers,
    kepthome,
    panel_claims,
    panel_record,
    record,
    research_qa_slice,
    sampling,
    self_agreement,
    window,
)
from gideon.evaluation.command import git_fix, provenance
from gideon.evaluation.conditions import (
    ConditionsReader,
    EngineConditions,
    describe,
    read_engine_conditions,
)
from gideon.host import backuplock, models, report, stack, weights
from gideon.host.report import Problem, StageResult, print_stage, refusal
from gideon.host.sysio import Host, LockingHost, PathLike, RealHost

_COMMAND: Final = "eval cross-judge"
_SLOTS: Final = ("question", "reference", "candidate")


def _flag_problem(args: argparse.Namespace) -> Problem | None:
    decoding, seed = args.self_agreement, args.seed
    if args.close:
        if decoding is not None or seed is not None:
            return Problem(
                "--close cannot be combined with --self-agreement or --seed",
                "Remove --self-agreement and --seed when using --close, then retry.",
            )
        if args.judge is not None or args.force:
            return Problem("--close cannot be combined with --judge or --force", "Remove --judge and --force when using --close.")
        return None
    if decoding is None and seed is not None:
        return Problem("--seed requires --self-agreement", "Add --self-agreement with a decoding or remove --seed, then retry.")
    if decoding is not None:
        seeds = self_agreement.seed_range(decoding)
        fix = f"Supply --seed from {seeds.start} to {seeds.stop - 1} for {decoding}, then retry."
        if seed is None:
            return Problem("--self-agreement requires --seed", fix)
        if seed not in seeds:
            detail = "--seed 0 is the seed the recorded run's retry used" if seed == 0 else f"--seed is out of range for {decoding}"
            return Problem(detail, fix)
    if args.judge is None:
        return Problem("grading requires --judge", "Add --judge <repository> naming the running judge, then retry.")
    if models.HF_REPO.fullmatch(args.judge) is None:
        return Problem("--judge requires an owner/name repository", "Supply the running judge's repository with --judge, then retry.")
    return None


def _stage_refusal(stage: str, problem: Problem) -> int:
    print_stage(StageResult(stage, False, problem.problem, problem.fix))
    return 1


def _read_kept(
    path: Path, run_id: str, decoding: str | None, *, home: bool,
) -> tuple[kept_answers.KeptReadResult, judge.JudgePrompt] | Problem:
    kept = kept_answers.read(path)
    if kept.findings:
        if home:
            return Problem(
                f"kept answers findings: {len(kept.findings)}",
                "Have an administrator check the kept answers and retry.",
            )
        for finding in kept.findings:
            print(finding, file=sys.stderr)
        return Problem("the kept answers file has findings", "Use an intact kept answers file and correct the listed findings, then retry.")
    assert kept.header is not None and kept.pin is not None
    if kept.header.run_id != run_id:
        fix = "Check the source run id and retry." if home else "Use --run and --kept for the same source run, then retry."
        return Problem("the kept header names a different run", fix)
    if kept.header.slice not in cross_judge.SLICES:
        return Problem(
            "the kept header names a different slice",
            f"Use kept answers from one of {', '.join(cross_judge.SLICES)}, then retry.",
        )
    prompt = judge.PROMPT_REGISTRY.get(kept.header.judge_prompt)
    if (
        prompt is None or prompt.schema is not cross_judge.verdict_schema(kept.header.slice)
        or set(prompt.slots) != set(_SLOTS)
    ):
        return Problem(
            "the kept header does not name a prompt with the slice's verdict schema and slots",
            "Use kept answers graded with a registered prompt for the selected slice, then retry.",
        )
    if decoding is not None and kept.header.slice in cross_judge.PREMISE_SLICES:
        return Problem(
            "--self-agreement requires kept synthesis answers",
            "Remove --self-agreement and --seed for a cross-judge, then retry.",
        )
    print_stage(StageResult(
        "kept", True,
        f"{kept.pin.lines} lines, SHA-256 {kept.pin.sha256}, "
        f"answering generator {kept.header.generator_repo}@{kept.header.generator_revision}", "",
    ))
    return kept, prompt


def _remove(io: Host, path: Path, checked: os.stat_result) -> str | Problem:
    try:
        # Recheck the file after the record read in case the path was reused.
        current = io.stat(path)
        if not os.path.samestat(current, checked) or (current.st_ctime_ns, current.st_mtime_ns) != (
            checked.st_ctime_ns, checked.st_mtime_ns,
        ):
            return Problem("the kept file changed during the check", "Verify the kept path and retry.")
        io.unlink(path)
        outcome = "removed kept file"
    except FileNotFoundError:
        outcome = "kept file already absent"
    except OSError:
        return Problem("the kept file could not be removed", "Check access to the kept file and its directory, then retry.")

    return outcome


def _sweep(io: Host, rendered_dir: PathLike, run: kepthome.Run, outcome: str) -> int:
    packets = run.packet_directories()
    if isinstance(packets, Problem):
        return _stage_refusal("close", packets)
    recorded: set[str] = set()
    failures = 0
    for digest in sorted(packets):
        readings = (
            panel_record.read_sitting(io, rendered_dir, digest),
            panel_claims.read_sitting(io, rendered_dir, digest),
        )
        failed = sum(isinstance(reading, Problem) for reading in readings)
        if failed:
            failures += failed
        elif any(reading is not None for reading in readings):
            recorded.add(digest)
    sweep = run.sweep(recorded)
    if isinstance(sweep, Problem):
        return _stage_refusal("close", sweep)
    detail = (
        f"{outcome}, sets removed {sweep.sets_removed}, pages removed {sweep.pages_removed}, "
        f"manifests removed {sweep.manifests_removed}, manifests left {sweep.manifests_left}, "
        f"staging removed {sweep.staging_removed}, other entries left {sweep.entries_left}, "
        f"record reads failed {failures}"
    )
    print_stage(StageResult("close", True, detail, ""))
    return 0


def _absent() -> int:
    print_stage(StageResult("kept", True, "already absent", ""))
    return 0


def _missing_answers() -> int:
    keep = report.command(f"eval run --slice {cross_judge.SLICE} --keep")
    return _stage_refusal("kept", Problem("no kept answers for this run", f"Start a new run with {keep}, then retry with its run id."))


def _check_answers(
    args: argparse.Namespace, io: Host, rendered_dir: PathLike, path: Path, run: kepthome.Run | None,
) -> tuple[kept_answers.KeptReadResult, judge.JudgePrompt, cross_judge.SourceRun | None] | int:
    """Return checked inputs for grading or the exit code of a refusal or close."""
    file_stat = None
    if args.close or run is not None:
        try:
            file_stat = io.stat(path) if run is None else path.lstat()
        except FileNotFoundError:
            if run is None:
                return _absent()
            if not args.close:
                return _missing_answers()
            print_stage(StageResult("kept", True, "already absent", ""))
            return _sweep(io, rendered_dir, run, "kept file already absent")
        except OSError:
            return _stage_refusal("kept", Problem("the kept file could not be checked", "Check access to the kept file, then retry."))
        if run is not None and (
            not stat.S_ISREG(file_stat.st_mode) or stat.S_IMODE(file_stat.st_mode) != 0o600
            or (file_stat.st_uid, file_stat.st_gid) != (run.home.uid, run.home.gid)
        ):
            return _stage_refusal("kept", Problem("unsafe kept file", "Have an administrator check ownership and permissions."))

    decoding: str | None = args.self_agreement
    read = _read_kept(path, args.run, decoding, home=run is not None)
    if isinstance(read, Problem):
        return _stage_refusal("kept", read)
    kept, prompt = read
    assert kept.header is not None and kept.pin is not None

    source = cross_judge.read_source_run(io, rendered_dir, kept.header.run_id)
    if isinstance(source, Problem):
        return _stage_refusal("read", source)
    if problem := cross_judge.hold_source_run(
        source, kept.header, kept.answers, kept.pin, rehearsal=args.rehearsal, grading=not args.close,
    ):
        return _stage_refusal("read", problem)
    if source is None:
        read_detail = "source run unrecorded, admitted for rehearsal"
    elif source.kept_pin is None:
        read_detail = "source run has no recorded kept pin, admitted for rehearsal"
    else:
        read_detail = f"source run {source.run_id} matches the kept pin and gradings"
    print_stage(StageResult("read", True, read_detail, ""))

    if args.close:
        assert file_stat is not None
        outcome = _remove(io, path, file_stat)
        if isinstance(outcome, Problem):
            return _stage_refusal("close", outcome)
        count = 0 if source is None else source.cross_judge_count
        runs = "run" if count == 1 else "runs"
        detail = f"{outcome} ({kept.pin.lines} lines, SHA-256 {kept.pin.sha256}), {count} recorded cross-judge {runs}"
        if run is not None:
            return _sweep(io, rendered_dir, run, detail)
        print_stage(StageResult("close", True, detail, ""))
        return 0
    return kept, prompt, source


def _grade(
    io: Host, rendered_dir: PathLike, answers: Sequence[kept_answers.KeptAnswer], *,
    served_model_name: str, prompt: judge.JudgePrompt, first_attempt: sampling.HeldSet | None, retry: sampling.HeldSet,
    checkpoint: Callable[[], None], regrade: bool,
) -> tuple[dict[tuple[str, int], judge.Grading], StageResult]:
    gradings: dict[tuple[str, int], judge.Grading] = {}
    try:
        for answer in answers:
            checkpoint()
            grading = judge.grade(
                io, rendered_dir, served_model_name=served_model_name, prompt=prompt, retry=retry,
                first_attempt=first_attempt,
                slots=dict(zip(_SLOTS, (
                    answer.question, answer.reference, research_qa_slice.strip_closing_block(answer.answer),
                ), strict=True)),
            )
            checkpoint()
            gradings[answer.case_id, answer.repeat] = grading
            if grading.failure is not None:
                detail = f"failed {grading.failure.code}"
            else:
                assert grading.verdict is not None
                if prompt.schema is judge.PREMISE_CORRECTION_VERDICT_SCHEMA:
                    detail = f"premise {grading.verdict.document['premise']}"
                else:
                    detail = f"score {grading.verdict.document['score']}"
            print(f"{answer.case_id} repeat {answer.repeat} {detail}", flush=True)
    except window.WindowOverrun as error:
        attempt = "regrade" if regrade else "grading"
        operation = "regrade" if regrade else "cross-judge"
        return gradings, StageResult(
            "grade", False, f"{error} after {len(gradings)} of {len(answers)} {attempt} attempts",
            f"Start the {operation} at the next quiet window, then retry.",
        )

    if not answers:
        detail = "the kept file has no answers to regrade" if regrade else "the kept file has no answers"
        return gradings, StageResult("grade", False, detail, "Use a kept file with answers, then retry.")
    failed = sum(grading.failure is not None for grading in gradings.values())
    action = "regraded" if regrade else "graded"
    detail = f"{action} {len(gradings) - failed} of {len(answers)} answers, failed {failed}"
    fix = "Check the judge's regrade failures, then retry." if regrade else "Check the judge's grading failures and retry."
    return gradings, StageResult("grade", failed == 0, detail, fix if failed else "")


def _self_agreement_lines(
    answers: Sequence[kept_answers.KeptAnswer], gradings: Mapping[tuple[str, int], judge.Grading],
) -> tuple[str, ...]:
    pairs: list[tuple[int | None, int | None]] = []
    retried = 0
    for answer in answers:
        grading = gradings.get((answer.case_id, answer.repeat))
        if grading is None:
            continue
        # The kept reader and the synthesis verdict schema have validated the scores.
        recorded = cast(int | None, answer.judge.get("score"))
        regraded = None if grading.verdict is None else cast(int, grading.verdict.document["score"])
        pairs.append((recorded, regraded))
        retried += "retry_seed" in answer.judge
    return self_agreement.lines(self_agreement.compare_grades(pairs, retried=retried))


def _record(
    io: Host, rendered_dir: PathLike, run: record.RunRow, results: Sequence[record.ResultRow], conditions: EngineConditions,
) -> StageResult:
    problem = record.write_rows(io, rendered_dir, run, results)
    if problem is not None:
        return StageResult("record", False, problem, stack.logs_fix(rendered_dir, record.POSTGRES_SERVICE))
    detail = f"run {run.run_id} recorded (1 run row, {len(results)} result rows), {describe(conditions)}"
    if run.partial:
        detail += ", partial run"
    return StageResult("record", True, detail, "")


def run_cross_judge(
    args: argparse.Namespace, *, host: LockingHost | None = None, checkout_root: PathLike | None = None,
    rendered_dir: PathLike = "/etc/gideon/rendered", site_path: PathLike = "/etc/gideon/site.yaml",
    models_path: PathLike | None = None, models_root: PathLike = weights.MODELS_ROOT,
    clock: Callable[[], datetime] | None = None, sleep: Callable[[float], None] = time.sleep,
    conditions: ConditionsReader | None = None, kept_home: kepthome.Home | None = None,
) -> int:
    """Check the kept file, then close it or grade and record under the engine lock."""

    if problem := _flag_problem(args):
        print(refusal(_COMMAND, problem.problem, problem.fix), file=sys.stderr)
        return 2

    io = RealHost() if host is None else host
    checkout = Path(__file__).parents[2] if checkout_root is None else Path(checkout_root)
    if io.geteuid() != 0:
        return _stage_refusal("kept", Problem("root privileges are required", report.root_fix(_COMMAND)))
    path: Path | Problem
    with ExitStack() as locks:
        if args.kept is None:
            home = kepthome.Home() if kept_home is None else kept_home
            run_paths = home.run(args.run)
            if isinstance(run_paths, Problem):
                return _stage_refusal("kept", run_paths)
            if args.close:
                lock = locks.enter_context(run_paths.lock())
                if isinstance(lock, Problem):
                    return _stage_refusal("kept", lock)
                if lock is kepthome.Lock.GONE:
                    return _absent()
                if lock is kepthome.Lock.HELD:
                    close = report.command(
                        f"eval cross-judge --close --rehearsal --run {args.run}" if args.rehearsal
                        else f"eval cross-judge --close --run {args.run}"
                    )
                    return _stage_refusal("kept", Problem("the run lock is held", f"Retry with {close}."))
            else:
                checked = run_paths.check()
                if isinstance(checked, Problem):
                    return _stage_refusal("kept", checked)
                if checked is None:
                    return _missing_answers()
            path = run_paths.answers
        else:
            run_paths = None
            path = keeping.kept_path(io, Path(args.kept), checkout)
            if isinstance(path, Problem):
                return _stage_refusal("kept", path)
        read = _check_answers(args, io, rendered_dir, path, run_paths)
    if isinstance(read, int):
        return read
    kept, prompt, source = read
    assert kept.header is not None and kept.pin is not None
    decoding: str | None = args.self_agreement
    premise = kept.header.slice in cross_judge.PREMISE_SLICES
    now = clock if clock is not None else lambda: datetime.now(UTC)
    lock_path = checkout / "models.lock" if models_path is None else models_path
    tool = report.command(_COMMAND)
    target = sampling.check_target(
        io, rendered_dir, site_path, lock_path,
        tool=tool, work="cross-judging" if decoding is None else "regrading", instant=now(), force=args.force, sleep=sleep,
    )
    if isinstance(target, Problem):
        return _stage_refusal("preconditions", target)

    claim = backuplock.claim(io, command=report.command_name(_COMMAND), now=now(), lock=backuplock.ENGINE_LOCK)
    try:
        if claim.refusal is not None:
            detail = "the engine lock cannot be claimed" if claim.holder is None else f"the engine lock is held by pid {claim.holder.pid}"
            return _stage_refusal("preconditions", Problem(detail, claim.refusal.fix))
        pin = sampling.check_pin(io, rendered_dir, lock_path, target.target.profile_name, tool=tool)
        if isinstance(pin, Problem):
            return _stage_refusal("preconditions", pin)
        repository, revision = pin
        if args.judge != repository:
            return _stage_refusal("preconditions", Problem(
                f"--judge names {args.judge}, but the running repository is {repository}",
                f"Use --judge {repository} or apply the checkout for the intended judge, then retry.",
            ))
        self_grade = pin == (kept.header.generator_repo, kept.header.generator_revision)
        if decoding is None:
            if self_grade and not args.rehearsal:
                return _stage_refusal("preconditions", Problem(
                    "the running judge is the generator that wrote these answers",
                    "Serve a different judge pin and name its repository with --judge, or add --rehearsal, then retry.",
                ))
            held = sampling.hold_snapshot(io, repository, revision, sampling.DEFAULT_SEED, models_root=models_root)
        else:
            if not self_grade:
                return _stage_refusal("preconditions", Problem(
                    "the running judge is not the generator that wrote these answers",
                    "Apply the checkout that pins the answering generator, or remove --self-agreement and --seed "
                    "for a cross-judge, then retry.",
                ))
            held = sampling.hold(io, repository, revision, args.seed, models_root=models_root)
        if isinstance(held, Problem):
            return _stage_refusal("preconditions", held)

        if decoding is None:
            first_attempt, retry = None, held
            sampling_detail = f"retry seed {retry.seed}"
        else:
            first_attempt, retry = self_agreement.held_sets(decoding, held)
            sampling_detail = f"{self_agreement.KIND} {decoding}, seed {held.seed}, retry seed {retry.seed}"

        git: tuple[str | None, bool | None] = (None, None)
        mode_detail = ""
        if args.rehearsal:
            mode_detail = ", rehearsal with the answering generator as judge" if self_grade else ", rehearsal"
        else:
            git_read, git_problem_fix = provenance(io, checkout)
            if git_read is None:
                return _stage_refusal("preconditions", Problem(
                    "git provenance could not be read", git_problem_fix or git_fix(str(checkout)),
                ))
            git = git_read
            if probe_problem := record.probe(io, rendered_dir):
                return _stage_refusal("preconditions", Problem(probe_problem, stack.logs_fix(rendered_dir, record.POSTGRES_SERVICE)))
        print_stage(StageResult(
            "preconditions", True,
            f"{target.window_detail}, {claim.detail}, judge {repository}@{revision}, {sampling_detail}{mode_detail}", "",
        ))

        started_at = now()
        gradings, grade = _grade(
            io, rendered_dir, kept.answers, served_model_name=target.target.served_model_name, prompt=prompt,
            first_attempt=first_attempt, retry=retry, checkpoint=window.deadline_checkpoint(now, target.end),
            regrade=decoding is not None,
        )
        finished_at = now()
        print_stage(grade)
        if args.rehearsal:
            recorded = StageResult("record", True, "skipped for rehearsal", "")
        else:
            assert source is not None
            read_conditions = read_engine_conditions if conditions is None else conditions
            engine_conditions = read_conditions(started_at, finished_at)
            if decoding is None:
                kind = cross_judge.KIND
                definition = cross_judge.PREMISE_DEFINITION_ID if premise else cross_judge.DEFINITION_ID
                overrides = cross_judge.build_overrides(
                    source.run_id, kept.header, kept.pin, pin, retry.seed, definition=definition,
                )
            else:
                kind = self_agreement.KIND
                overrides = self_agreement.build_overrides(
                    source.run_id, kept.header, kept.pin, pin, decoding=decoding, seed=held.seed, retry_seed=retry.seed,
                )
            run = cross_judge.build_run_row(
                source, run_id=str(uuid4()), started_at=started_at, finished_at=finished_at,
                hardware_profile=target.target.profile_name, git=git, kind=kind, overrides=overrides,
                forced=args.force, partial=len(gradings) < len(kept.answers), complete=grade.ok,
                engine_conditions=engine_conditions,
            )
            recorded = _record(io, rendered_dir, run, cross_judge.build_result_rows(run, kept.answers, gradings), engine_conditions)
        print_stage(recorded)
        if source is None:
            lines: tuple[str, ...] = (
                "source run unrecorded: its definition is unverified, so no paired figure is printed",
            )
        elif premise:
            lines = cross_judge.premise_lines(cross_judge.compare_premises(kept.answers, gradings))
        elif decoding is None:
            lines = cross_judge.lines(cross_judge.compare_grades(kept.answers, gradings))
        else:
            lines = _self_agreement_lines(kept.answers, gradings)
        for line in lines:
            print(line)
        complete = grade.ok and recorded.ok
        print("verdict pass" if complete else "verdict FAIL")
        return 0 if complete else 1
    finally:
        backuplock.release_claim(io, claim, lock=backuplock.ENGINE_LOCK)
