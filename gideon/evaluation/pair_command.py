"""Read and report the paired comparison of two recorded judgments runs."""

import argparse
from pathlib import Path

from gideon.evaluation import assessments, pairing, pooled, record
from gideon.evaluation.command import active_slice_ids, load_set_with_courts
from gideon.evaluation.evalset import SET_ROOT, print_findings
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
    """Load the set and optional grades, then check and report both runs."""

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
        result = assessments.read(args.assessed, active_slice_ids(loaded, "judgments"))
        if not result.ok:
            print_findings(result.findings)
            return _stage_refusal("assessed", Problem("assessments file refused", assessments.ASSESSMENTS_FIX))
        judged, sha256 = result.assessments, result.sha256
        assert judged is not None and sha256 is not None
        line_count = sum(len(grades) for grades in judged.grades.values())
        print_stage(StageResult(
            "assessed", True, f"{line_count} lines, prompt {judged.prompt}, model {judged.model}, SHA-256 {sha256}", "",
        ))

    equal = pairing.same_run_problem(args.run, args.against)
    if equal is not None:
        return _stage_refusal("read", equal)
    runs: list[record.ComparandRun] = []
    for run_id in (args.run, args.against):
        run, problem = record.read_run_metrics(io, rendered_dir, run_id)
        if problem is not None:
            return _stage_refusal("read", problem)
        assert run is not None
        runs.append(run)
    tested, comparand = runs
    print_stage(StageResult(
        "read", True,
        f"tested run {tested.run_id} ({len(tested.results)} result rows), "
        f"comparand run {comparand.run_id} ({len(comparand.results)} result rows)", "",
    ))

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
