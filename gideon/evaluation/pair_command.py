"""Read and report paired comparisons of recorded judgments or synthesis runs."""

import argparse
from pathlib import Path

from gideon.evaluation import (
    answer_record,
    assessments,
    graded,
    pairing,
    pooled,
    record,
    stacks,
)
from gideon.evaluation.command import active_slice_ids, load_set_with_courts
from gideon.evaluation.evalset import SET_ROOT, LoadedSet, print_findings
from gideon.host import courts
from gideon.host.report import Problem, StageResult, print_stage
from gideon.host.sysio import Host, PathLike, RealHost


def _stage_refusal(stage: str, problem: Problem) -> int:
    print_stage(StageResult(stage, False, problem.problem, problem.fix))
    return 1


def run_pair(
    args: argparse.Namespace,
    *,
    host: Host | None = None,
    checkout_root: PathLike | None = None,
    rendered_dir: PathLike = "/etc/gideon/rendered",
    court_path: PathLike | None = None,
) -> int:
    """Validate inputs before reading the record and dispatch on the tested slice."""

    checkout = Path(__file__).parents[2] if checkout_root is None else Path(checkout_root)
    io = RealHost() if host is None else host
    selected_court_path = courts.default_courts_path() if court_path is None else Path(court_path)

    loaded_result = load_set_with_courts(checkout / SET_ROOT, court_path=selected_court_path, host=io)
    if loaded_result.findings:
        print_findings(loaded_result.findings)
        return _stage_refusal("load", Problem("eval set refused", "Correct every listed eval-set finding, then retry."))
    loaded = loaded_result.loaded
    if loaded is None:
        return _stage_refusal("load", Problem("eval set was not loaded", "Correct the eval set, then retry."))
    print_stage(StageResult("load", True, f"{loaded.version}: {len(loaded.cases_by_id)} cases, digest {loaded.digest}", ""))

    judged = None
    sha256 = None
    if args.assessed is not None:
        query_ids = active_slice_ids(loaded, "judgments") if "judgments" in loaded.slices else ()
        result = assessments.read(args.assessed, query_ids)
        if not result.ok:
            print_findings(result.findings)
            return _stage_refusal("assessed", Problem("assessments file refused", assessments.ASSESSMENTS_FIX))
        judged, sha256 = result.assessments, result.sha256
        assert judged is not None and sha256 is not None
        line_count = sum(len(grades) for grades in judged.grades.values())
        print_stage(StageResult(
            "assessed", True, f"{line_count} lines, prompt {judged.prompt}, model {judged.model}, SHA-256 {sha256}", "",
        ))

    tested_ids: list[str] = args.run
    comparand_ids: list[str] = args.against
    problem = graded.check_run_ids(tested_ids, comparand_ids)
    if problem is not None:
        if len(tested_ids) == len(comparand_ids) == 1:
            # Keep the original two-id refusal. The recorded slice is still unknown here.
            problem = pairing.same_run_problem(tested_ids[0], comparand_ids[0]) or problem
        return _stage_refusal("read", problem)
    runs: list[record.ComparandRun] = []
    for run_id in (*tested_ids, *comparand_ids):
        run, problem = record.read_run_metrics(io, rendered_dir, run_id)
        if problem is not None:
            return _stage_refusal("read", problem)
        assert run is not None
        runs.append(run)
    tested, comparand = runs[:len(tested_ids)], runs[len(tested_ids):]
    first = tested[0]
    if first.slice == "judgments" and len(tested) == len(comparand) == 1:
        detail = (
            f"tested run {first.run_id} ({len(first.results)} result rows), "
            f"comparand run {comparand[0].run_id} ({len(comparand[0].results)} result rows)"
        )
    else:
        detail = ", ".join(
            f"{label} {len(arm)} {'run' if len(arm) == 1 else 'runs'} ({sum(len(run.results) for run in arm)} result rows)"
            for label, arm in (("tested", tested), ("comparand", comparand))
        )
    print_stage(StageResult("read", True, detail, ""))

    if first.slice == "judgments":
        if len(tested) != 1 or len(comparand) != 1:
            return _stage_refusal("check", Problem(
                "the judgments reading takes one run per arm", "Pass one --run and one --against.",
            ))
        return _run_judgments(loaded, first, comparand[0], judged, sha256)
    if first.slice == graded.SLICE:
        if judged is not None:
            retry = graded.retry_command(tested_ids, comparand_ids)
            return _stage_refusal("check", Problem(
                f"the {graded.SLICE} reading does not use an assessments file", f"Run {retry}.",
            ))
        return _run_graded(loaded, tested, comparand, io, rendered_dir)
    return _stage_refusal("check", Problem(
        f"run {first.run_id} is outside the judgments slice and the {graded.SLICE} slice",
        f"Pass the id of a recorded judgments run. To compare judge grades, pass recorded {graded.SLICE} runs for both arms.",
    ))


def _run_judgments(
    loaded: LoadedSet, tested: record.ComparandRun, comparand: record.ComparandRun,
    judged: assessments.Assessments | None, sha256: str | None,
) -> int:
    reading = pairing.pair(loaded, tested, comparand, assessed=judged is not None)
    if isinstance(reading, Problem):
        return _stage_refusal("check", reading)
    print_stage(StageResult("check", True, f"definition {reading.tested.definition}, eval set {loaded.version}", ""))

    pooled_reading = None
    if judged is not None:
        assert sha256 is not None
        outcome = pooled.read(loaded, reading, judged, sha256)
        if isinstance(outcome, Problem):
            return _stage_refusal("pooled", outcome)
        pooled_reading = outcome
        tested_holes, comparand_holes = outcome.tested_figures.holes, outcome.comparand_figures.holes
        print_stage(StageResult(
            "pooled", True,
            f"tested holes {tested_holes.total}, {tested_holes.assessed} assessed; "
            f"comparand holes {comparand_holes.total}, {comparand_holes.assessed} assessed", "",
        ))

    for line in pairing.lines(reading):
        print(line)
    if pooled_reading is not None:
        for line in pooled.lines(pooled_reading):
            print(line)
    return 0


def _run_graded(
    loaded: LoadedSet, tested: list[record.ComparandRun], comparand: list[record.ComparandRun],
    io: Host, rendered_dir: PathLike,
) -> int:
    runs: list[graded.Run] = []
    for metrics in (*tested, *comparand):
        grades, problem = record.read_run_grades(io, rendered_dir, metrics.run_id)
        if problem is not None:
            return _stage_refusal("grades", problem)
        assert grades is not None
        runs.append(graded.Run(metrics, grades))
    result_rows = sum(len(run.grades.results) for run in runs)
    print_stage(StageResult("grades", True, f"grade facts for {len(runs)} runs ({result_rows} result rows)", ""))

    reading = graded.pair(loaded, runs[:len(tested)], runs[len(tested):])
    if isinstance(reading, Problem):
        return _stage_refusal("check", reading)
    print_stage(StageResult("check", True, f"definition {reading.definition}, eval set {reading.eval_set_version}", ""))

    turns_dir = stacks.resolve_stack(reading.stack, rendered_dir).turns_dir
    first_text: dict[str, dict[str, float | None]] = {}
    for run in runs:
        message_ids = (row.provenance_ref for row in run.grades.results if row.provenance_ref is not None)
        timings = answer_record.read_first_text(io, turns_dir, message_ids, run.grades.started_at)
        if isinstance(timings, Problem):
            return _stage_refusal("first-text", timings)
        first_text[run.metrics.run_id] = timings
    reading = graded.with_first_text(reading, first_text)
    turns = sum(len(timings) for timings in first_text.values())
    measured = sum(value is not None for timings in first_text.values() for value in timings.values())
    print_stage(StageResult("first-text", True, f"{measured} of {turns} turns with first text", ""))
    for line in graded.lines(reading):
        print(line)
    return 0
