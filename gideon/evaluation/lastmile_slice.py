"""Run the same tagged Legal question through Research and the frontend.

Only a validated Research reply from the prepared generation and configuration
reaches the managed turn. The stored message and its confirmed cleanup must
both be readable before the comparison runs. Every counted case gates, and
the run must exercise both whole and parts mode.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Final, cast

from gideon.evaluation import lastmile, research_door
from gideon.evaluation.evalset import LoadedSet, select_cases
from gideon.evaluation.generation import GenerationAccess
from gideon.evaluation.results import CaseResult, JSONValue, RunContext, SliceResult
from gideon.evaluation.turns import cases, managed, run
from gideon.host import owui
from gideon.host.render.owui import LEGAL_PIPE_ID
from gideon.host.report import failure_lines

SLICE_NAME: Final = "pipe-last-mile"
PROBLEMS: Final = frozenset({
    "turns-unavailable", "frontend-signin", "turn-error", "texts-differ",
    "turn-failed", "turn-cut", "turn-reply-invalid", "generation-differs", "config-differs",
}) | managed.PROBLEMS
read_stored: Callable[[object, object], lastmile.StoredReading] = lastmile.read_stored


def _failure(
    case_id: str, problem: str, *, detail: str | None = None,
    message_id: str | None = None, latency_ms: float | None = None,
) -> CaseResult:
    assert problem in PROBLEMS, problem
    metrics: dict[str, JSONValue] = {"problem": problem}
    if detail is not None:
        metrics["detail"] = detail
    return CaseResult(case_id, 1, "fail", metrics, latency_ms=latency_ms, provenance_ref=message_id)


def _compare_case(
    case: cases.Case, session: managed.ManagedTurns, generation: GenerationAccess, expected_hash: str,
    context: RunContext,
) -> tuple[CaseResult, lastmile.Row | None]:
    context.checkpoint()
    prompt = session.prompt_text(case)
    message_id = context.message_id_factory()
    reply = research_door.send_full(
        context.host, context.turns_dir, prompt, message_id=message_id, generation=context.turn_generation,
    )
    if isinstance(reply, research_door.Failure):
        return _failure(case.id, reply.code, message_id=message_id), None

    retrieval = reply.retrieval
    if retrieval.generation_id != generation.name or generation.corpus_lockfile not in retrieval.lockfiles:
        return _failure(
            case.id, "generation-differs", message_id=message_id, latency_ms=reply.latency_ms,
        ), None
    if retrieval.config_hash != expected_hash:
        return _failure(
            case.id, "config-differs", message_id=message_id, latency_ms=reply.latency_ms,
        ), None

    context.checkpoint()
    turn = session.turn(case, row_name=case.id, prompt=prompt)
    reading = managed.read(turn)
    if reading.problem is not None or reading.detail is not None or turn.stored is None:
        return _failure(
            case.id, reading.problem or "turn-error", detail=reading.detail, message_id=message_id,
            latency_ms=reply.latency_ms,
        ), None

    stored = read_stored(turn.stored.content, turn.stored.sources)
    comparison = lastmile.compare(lastmile.read_door(reply, prompt), stored)
    # The definition keeps ordered tuples in memory. The case record uses JSON arrays.
    metrics = cast(dict[str, JSONValue], {
        **comparison.metrics(), "shape": list(comparison.shape), "compared": list(comparison.compared),
    })
    if comparison.difference is not None:
        metrics["problem"] = "texts-differ"
    return CaseResult(
        case.id, 1, "pass" if comparison.difference is None else "fail", metrics,
        provenance_ref=message_id, latency_ms=reply.latency_ms,
    ), comparison


def _problem_line(result: CaseResult) -> str:
    detail = result.metrics.get("detail")
    problem = result.metrics["problem"]
    return f"{result.case_id}: {problem}" + (f" — {detail}" if detail else "")


def _slice_result(
    results: tuple[CaseResult, ...], comparisons: dict[str, lastmile.Row], *, details: tuple[str, ...] = (),
) -> SliceResult:
    modes = {row.mode for row in comparisons.values()}
    missing = tuple(mode for mode in ("whole", "parts") if mode not in modes)
    passed = not missing and all(result.verdict == "pass" for result in results)
    lines = [
        f"{SLICE_NAME}: {'pass' if passed else 'fail'}, {len(results)} counted cases, zero failures allowed",
        *lastmile.report_lines(comparisons),
        *(_problem_line(result) for result in results if result.case_id not in comparisons),
        *(f"unproven: no {mode} comparison" for mode in missing),
        *details,
    ]
    cleanup_fix = managed.cleanup_fix(
        cast(str | None, result.metrics.get("problem")) for result in results
    )
    if cleanup_fix is not None:
        lines.extend(failure_lines(cleanup_fix))
    return SliceResult(passed, "\n".join(lines) + "\n", results, gated_cases=len(results))


def run_lastmile(eval_set: LoadedSet, slice_name: str, context: RunContext) -> SliceResult:
    """Run the counted cases in id order, comparing each pair at most once."""

    case_ids = tuple(sorted(select_cases(eval_set, slice_name).counted))

    def failed_all(problem: str, detail: str, *, fix: str | None = None) -> SliceResult:
        results = tuple(_failure(case_id, problem, detail=detail) for case_id in case_ids)
        for result in results:
            context.progress(f"{SLICE_NAME} {_problem_line(result)}")
        lines = (detail,) if fix is None else failure_lines(fix, detail)
        return _slice_result(results, {}, details=lines)

    if context.turns is None:
        return failed_all("turns-unavailable", "Turn access is unavailable. Run through eval preconditions.")
    if context.generation is None:
        return failed_all("generation-differs", "The live generation was not prepared.")
    if context.expected_config_hash is None:
        return failed_all("config-differs", "The Research configuration hash was not prepared.")
    if not case_ids:
        return _slice_result((), {})

    session = managed.ManagedTurns(
        context.turns, cases=Path(SLICE_NAME), repeat=1, stream=False,
        model=LEGAL_PIPE_ID, rendered_dir=context.turns_dir,
    )
    try:
        signin_detail = session.signin()
    except owui.OwuiError as exc:
        return failed_all("frontend-signin", exc.problem, fix=exc.fix)

    results: list[CaseResult] = []
    comparisons: dict[str, lastmile.Row] = {}
    for case_id in case_ids:
        case = cases.Case(case_id, cast(str, eval_set.cases_by_id[case_id]["question"]), "recorded")
        result, comparison = _compare_case(case, session, context.generation, context.expected_config_hash, context)
        results.append(result)
        if comparison is None:
            progress = _problem_line(result)
        else:
            comparisons[case_id] = comparison
            difference = comparison.difference
            outcome = "pass" if difference is None else f"texts-differ, {difference.kind} at position {difference.position}"
            progress = f"{case_id}: {comparison.mode}, {outcome}"
        context.progress(f"{SLICE_NAME} {progress}")
    return _slice_result(tuple(results), comparisons, details=(f"frontend signin: {signin_detail}",))


def turn_calls(eval_set: LoadedSet, slice_name: str) -> int:
    """Bound engine requests for the pair of Legal turns per counted case."""

    return len(select_cases(eval_set, slice_name).counted) * 2 * run.LEGAL_ENGINE_CALLS_PER_TURN
