"""Read recorded synthesis runs as two arms of a paired comparison.

Checks stop at the first refusal: repeated run ids by UUID value; each run's
slice, completeness, config hash, and recorded tree, tested arm first; each
arm's config hash, thinking budget, and selection; then common generation,
stack, tree, eval-set version and digest, definition, and selection. The
checkout must match the recorded set and definition. Rows must match the
selection and repeat counts, join across both reads, use the registered prompt
and score enum, and have a cluster for each valued case. A dirty tree is
counted on the shared commit and does not refuse the reading.

Metrics and grades join by case id and repeat. A recorded problem wins over
every other state, including a recorded score. An unsigned row comes next,
then a judge failure. These rows are unscored. A grade under the registered
prompt and within its schema contributes its score. With no judge, an ungraded
end contributes zero and a complete end without a reference is unscored.

Each case is averaged over its valued rows in an arm. Each arm's mean uses all
its valued cases. The comparison pairs those means by case id and uses the
loaded set's clusters for uncertainty. First-text summaries, when read, use
nearest-rank p50 and p95 over the turns with a measurement and count missing
measurements separately. The verdict gates no run.
"""

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from math import ceil
from shlex import quote
from typing import Final, Literal, cast
from uuid import UUID

from gideon.evaluation import baselines, decision, judge, research_qa_slice
from gideon.evaluation.evalset import LoadedSet, select_cases
from gideon.evaluation.rankmetrics2 import mean_figure, render_figure
from gideon.evaluation.record import ComparandRun, GradedRun, GradeRow
from gideon.evaluation.slices import SLICE_RUNNERS
from gideon.host import report
from gideon.turn import research

SLICE: Final = "research-qa-synthesis"
_METRIC: Final = decision.DecisionMetric("synthesis-grade", higher_is_better=True, value=lambda _: None)
_ROWS_FIX: Final = "Check the recorded rows and the eval set used by the runs, then retry."
# exempt: reporting quantiles of the first-text figures, never a setting.
FIRST_TEXT_QUANTILES: Final[tuple[float, float]] = (0.50, 0.95)


@dataclass(frozen=True, slots=True)
class Run:
    """The metrics and grades reads for one recorded run."""

    metrics: ComparandRun
    grades: GradedRun


@dataclass(frozen=True, slots=True)
class RowState:
    """One row's grade, zero by end word, or fixed unscored reason."""

    kind: Literal["graded", "zero", "unscored"]
    value: int | None
    reason: str = ""


type _Rows = tuple[tuple[str, RowState], ...]


@dataclass(frozen=True, slots=True)
class RunEngineFigures:
    """A run's recorded engine conditions, with absent figures unknown."""

    run_id: str
    engine_in_flight_max: int | None
    engine_preemptions: int | None


@dataclass(frozen=True, slots=True)
class FirstTextSummary:
    """Nearest-rank first-text times in seconds and the turns they cover."""

    p50_seconds: float | None
    p95_seconds: float | None
    turns: int
    without_first_text: int


@dataclass(frozen=True, slots=True)
class ArmFigures:
    """An arm's identity, counts by row state, and mean across valued cases."""

    runs: tuple[RunEngineFigures, ...]
    config_hash: str
    label: str
    graded: tuple[tuple[int, int], ...]
    zero: tuple[tuple[str, int], ...]
    unscored: tuple[tuple[str, int], ...]
    valued_in_every_run: int
    mean_case_value: float | None
    first_text: FirstTextSummary | None = None


@dataclass(frozen=True, slots=True)
class Reading:
    """The shared recorded ground, both arms' figures, and the paired verdict."""

    eval_set_version: str
    set_digest: str
    definition: str
    generation_id: str | None
    stack: str
    selection: str
    git_sha: str
    dirty_runs: int
    judge_prompt: str
    tested: ArmFigures
    comparand: ArmFigures
    verdict: decision.PairedDecision


@dataclass(frozen=True, slots=True)
class _RunFacts:
    run: Run
    config_hash: str
    definition: str | None
    thinking_budget: object
    tuning: bool
    unsigned: bool

    @property
    def selection(self) -> tuple[bool, bool]:
        return self.tuning, self.unsigned


def check_run_ids(tested: Sequence[str], comparand: Sequence[str]) -> report.Problem | None:
    """Require both arms and refuse any repeated id by UUID value before reads."""

    if not tested or not comparand:
        return report.Problem("both synthesis arms need runs", "Pass at least one --run and one --against id.")
    seen: set[str | UUID] = set()
    for run_id in (*tested, *comparand):
        key: str | UUID
        try:
            key = UUID(run_id)
        except ValueError:
            key = run_id  # The reader owns malformed-id refusals.
        if key in seen:
            return report.Problem("a run id is repeated", "Pass each recorded run once, in one arm.")
        seen.add(key)
    return None


def retry_command(tested: Sequence[str], comparand: Sequence[str]) -> str:
    """Render a graded pair retry with every run id in its original arm order."""

    flags = " ".join(
        f"{flag} {quote(run_id)}"
        for flag, ids in (("--run", tested), ("--against", comparand))
        for run_id in ids
    )
    return report.command(f"eval pair {flags}")


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _retrieval_arm(door: Mapping[str, object]) -> tuple[str | None, dict[str, object]]:
    baseline = door.get("baseline")
    overrides = _mapping(door.get("turn_overrides"))
    return baseline if isinstance(baseline, str) else None, {
        key: value for key, value in overrides.items()
        if key not in (research.THINKING_BUDGET, research.SAMPLING, research.INSTRUCTION)
    }


def _fresh_run_fix(run: ComparandRun, door: Mapping[str, object], selection: Mapping[str, object]) -> str:
    baseline, overrides = _retrieval_arm(door)
    flags = baselines.arm_flags(baseline, overrides) if baseline is not None or overrides else ""
    recorded = _mapping(door.get("turn_overrides"))
    if (
        flags is None or run.generation_id is None
        or (research.SAMPLING in recorded and not research.valid_sampling(recorded[research.SAMPLING]))
        or (research.INSTRUCTION in recorded and not research.valid_instruction(recorded[research.INSTRUCTION]))
    ):
        return f"Pass a complete {SLICE} run with a recorded generation and reproducible arm."
    path = f"eval run --slice {SLICE} --generation {quote(run.generation_id)} --stack {quote(run.stack)}"
    for mark in ("tuning", "unsigned"):
        if selection.get(mark) is True:
            path += f" --{mark}"
    budget = selection.get(research_qa_slice.THINKING_BUDGET)
    if research_qa_slice.thinking_budget_detail(budget):
        path += f" --thinking-budget {budget}"
    path += baselines.research_flags(recorded)
    return f"Run {report.command(path + flags)} and pair the fresh run."


def _check_run(run: Run) -> _RunFacts | report.Problem:
    metrics = run.metrics
    if metrics.slice != SLICE:
        return report.Problem(f"run {metrics.run_id} is outside the {SLICE} slice", f"Pass a recorded {SLICE} run.")
    key = SLICE_RUNNERS[SLICE].door_facts_key
    assert key is not None
    door = _mapping(metrics.overrides.get(key))
    selection = _mapping(metrics.overrides.get(research_qa_slice.RUN_KEY))
    if metrics.partial:
        return report.Problem(f"run {metrics.run_id} is partial", _fresh_run_fix(metrics, door, selection))
    config_hash = door.get("config_hash")
    if not isinstance(config_hash, str) or not config_hash:
        return report.Problem(f"run {metrics.run_id} has no recorded config hash", _fresh_run_fix(metrics, door, selection))
    if run.grades.git_sha is None:
        return report.Problem(f"run {metrics.run_id} has no recorded git tree", _fresh_run_fix(metrics, door, selection))
    definition = selection.get("definition")
    return _RunFacts(
        run, config_hash, definition if isinstance(definition, str) else None,
        selection.get(research_qa_slice.THINKING_BUDGET),
        selection.get("tuning") is True, selection.get("unsigned") is True,
    )


def _check_arm(arm: Sequence[_RunFacts], label: str) -> report.Problem | None:
    first = arm[0]
    for name, expected, values in (
        ("config hashes", first.config_hash, (run.config_hash for run in arm[1:])),
        ("thinking arms", first.thinking_budget, (run.thinking_budget for run in arm[1:])),
        ("selection marks", first.selection, (run.selection for run in arm[1:])),
    ):
        if any(value != expected for value in values):
            return report.Problem(
                f"the {label} arm has different {name}",
                "Pass one arm's runs together, or run the odd one again with the arm's flags.",
            )
    return None


def _check_ground(runs: Sequence[_RunFacts]) -> report.Problem | None:
    for name, values in (
        ("generations", {facts.run.metrics.generation_id for facts in runs}),
        ("stacks", {facts.run.metrics.stack for facts in runs}),
        ("git trees", {facts.run.grades.git_sha for facts in runs}),
        ("eval-set versions or digests", {
            (facts.run.metrics.eval_set_version, facts.run.metrics.set_digest) for facts in runs
        }),
        ("research definitions", {facts.definition for facts in runs}),
        ("selection marks", {facts.selection for facts in runs}),
    ):
        if len(values) > 1:
            return report.Problem(f"the runs have different {name}", "Run the older arm again on the other's ground.")
    return None


def _row_state(metrics: Mapping[str, object], grade: GradeRow) -> RowState | None:
    if "problem" in metrics:
        return RowState("unscored", None, "problem")
    if metrics.get("unsigned") is True:
        return RowState("unscored", None, "unsigned")
    if grade.failed is not None:
        return RowState("unscored", None, "judge-failed")
    if grade.has_judge:
        return RowState("graded", grade.score)
    end = metrics.get("end")
    if isinstance(end, str) and end in research_qa_slice.UNGRADED_ENDS:
        return RowState("zero", 0, end)
    if end == "complete":
        return RowState("unscored", None, "no-reference")
    return None


def _check_rows(
    loaded: LoadedSet, facts: Sequence[_RunFacts], prompt: str, scores: tuple[int, ...],
) -> tuple[list[_Rows], dict[str, str]] | report.Problem:
    first = facts[0]
    expected: set[str] = set()
    if SLICE in loaded.slices:
        selection = select_cases(loaded, SLICE)
        expected.update(selection.tuning if first.tuning else selection.counted)
        if first.unsigned:
            expected.update(selection.unsigned)

    metrics_by_run = []
    for item in facts:
        run = item.run.metrics
        metrics = {(case_id, repeat): row for case_id, repeat, row in run.results}
        counts = Counter(case_id for case_id, _ in metrics)
        raw_counts = Counter(case_id for case_id, _, _ in run.results)
        invalid = (expected ^ counts.keys()) | {
            case_id for case_id, count in counts.items() if count != run.repeats or count != raw_counts[case_id]
        }
        if invalid:
            return report.Problem(
                f"run {run.run_id} has rows that differ from its selection or repeats (case id count {len(invalid)})",
                _ROWS_FIX,
            )
        metrics_by_run.append(metrics)

    joined = []
    for item, metrics in zip(facts, metrics_by_run, strict=True):
        grades = {(grade.case_id, grade.repeat): grade for grade in item.run.grades.results}
        unmatched = {case_id for case_id, _ in grades.keys() ^ metrics.keys()}
        if len(grades) != len(item.run.grades.results):
            counts_by_key = Counter((grade.case_id, grade.repeat) for grade in item.run.grades.results)
            unmatched.update(case_id for (case_id, _), count in counts_by_key.items() if count > 1)
        if unmatched:
            return report.Problem(
                f"run {item.run.metrics.run_id} has unmatched rows (case id count {len(unmatched)})", _ROWS_FIX,
            )
        joined.append(tuple((grades[key], _row_state(row, grades[key])) for key, row in metrics.items()))

    grade_checks: tuple[tuple[str, Callable[[GradeRow, RowState | None], bool]], ...] = (
        ("graded rows under another judge prompt", lambda grade, state:
            state is not None and state.kind == "graded" and grade.prompt != prompt),
        ("scores outside the judge schema", lambda grade, state:
            state is not None and state.kind == "graded" and (type(grade.score) is not int or grade.score not in scores)),
        ("invalid grade facts", lambda _, state: state is None),
    )
    for detail, invalid_grade in grade_checks:
        for item, rows in zip(facts, joined, strict=True):
            bad_cases = {grade.case_id for grade, state in rows if invalid_grade(grade, state)}
            if bad_cases:
                return report.Problem(
                    f"run {item.run.metrics.run_id} has {detail} (case id count {len(bad_cases)})", _ROWS_FIX,
                )

    checked: list[_Rows] = []
    valued: set[str] = set()
    for rows in joined:
        checked.append(tuple((grade.case_id, state) for grade, state in rows if state is not None))
        valued.update(case_id for case_id, state in checked[-1] if state.value is not None)
    clusters = {
        case_id: cluster for case_id in valued
        if isinstance(cluster := loaded.cases_by_id.get(case_id, {}).get("cluster_id"), str) and cluster
    }
    if len(clusters) != len(valued):
        return report.Problem(f"valued cases have no cluster (case id count {len(valued) - len(clusters)})", _ROWS_FIX)
    return checked, clusters


def _measure_arm(
    arm: Sequence[_RunFacts], rows: Sequence[_Rows], scores: tuple[int, ...],
) -> tuple[ArmFigures, dict[str, tuple[float, ...]]]:
    graded: Counter[int] = Counter()
    zero: Counter[str] = Counter()
    unscored: Counter[str] = Counter()
    valued_runs: Counter[str] = Counter()
    values: dict[str, list[float]] = {}
    for run_rows in rows:
        valued: set[str] = set()
        for case_id, state in run_rows:
            if state.value is not None:
                values.setdefault(case_id, []).append(float(state.value))
                valued.add(case_id)
            if state.kind == "graded":
                assert state.value is not None
                graded[state.value] += 1
            elif state.kind == "zero":
                zero[state.reason] += 1
            else:
                unscored[state.reason] += 1
        valued_runs.update(valued)

    key = SLICE_RUNNERS[SLICE].door_facts_key
    assert key is not None
    first = arm[0]
    door = _mapping(first.run.metrics.overrides.get(key))
    baseline, overrides = _retrieval_arm(door)
    baseline_overrides = baselines.BASELINES.get(baseline or "", {})
    label = baselines.baseline_label(baseline, tuple(overrides.keys() - baseline_overrides.keys()))
    label += research_qa_slice.thinking_budget_detail(first.thinking_budget) or ", thinking shipped"
    label += baselines.research_clause(baselines.research_ids(
        _mapping(door.get("turn_overrides")), holds_served_tree=False,
    ))
    figures = ArmFigures(
        runs=tuple(RunEngineFigures(
            facts.run.metrics.run_id, facts.run.grades.engine_in_flight_max, facts.run.grades.engine_preemptions,
        ) for facts in arm),
        config_hash=first.config_hash,
        label=label,
        graded=tuple((score, graded[score]) for score in scores),
        zero=tuple(sorted(zero.items())),
        unscored=tuple(sorted(unscored.items())),
        valued_in_every_run=sum(count == len(arm) for count in valued_runs.values()),
        mean_case_value=mean_figure(tuple(sum(case) / len(case) for case in values.values())),
    )
    return figures, {case_id: tuple(case) for case_id, case in values.items()}


def pair(loaded: LoadedSet, tested: Sequence[Run], comparand: Sequence[Run]) -> Reading | report.Problem:
    """Check both arms in refusal order and pair only cases valued in both arms."""

    tested_ids = [run.metrics.run_id for run in tested]
    comparand_ids = [run.metrics.run_id for run in comparand]
    problem = check_run_ids(tested_ids, comparand_ids)
    if problem is not None:
        return problem
    facts: list[_RunFacts] = []
    for run in (*tested, *comparand):
        checked = _check_run(run)
        if isinstance(checked, report.Problem):
            return checked
        facts.append(checked)
    tested_arm, comparand_arm = facts[:len(tested)], facts[len(tested):]
    problem = _check_arm(tested_arm, "tested") or _check_arm(comparand_arm, "comparand") or _check_ground(facts)
    if problem is not None:
        return problem

    first = tested_arm[0].run
    definition = research_qa_slice.DEFINITION_ID
    if (loaded.version, loaded.digest, definition) != (
        first.metrics.eval_set_version, first.metrics.set_digest, tested_arm[0].definition,
    ):
        retry = retry_command(tested_ids, comparand_ids)
        return report.Problem(
            "the checkout's eval-set version, digest, or research definition differs from the runs'",
            f"Run {retry} from a checkout at the runs' eval-set version and research definition with the same digest.",
        )

    prompt = SLICE_RUNNERS[SLICE].judge_prompt
    assert prompt is not None
    properties = cast(Mapping[str, Mapping[str, object]], judge.PROMPT_REGISTRY[prompt].schema["properties"])
    scores = tuple(cast(list[int], properties["score"]["enum"]))
    checked_rows = _check_rows(loaded, facts, prompt, scores)
    if isinstance(checked_rows, report.Problem):
        return checked_rows
    rows, clusters = checked_rows
    tested_figures, tested_values = _measure_arm(tested_arm, rows[:len(tested)], scores)
    comparand_figures, comparand_values = _measure_arm(comparand_arm, rows[len(tested):], scores)

    verdict = decision.paired_decision(
        tested_values, comparand_values, clusters, _METRIC,
        against=",".join(UUID(run.run_id).hex[:8] for run in comparand_figures.runs),
        requested_repeats=len(tested), completed_repeats=len(tested), digest_equal=True,
    )
    assert first.grades.git_sha is not None
    return Reading(
        first.metrics.eval_set_version, first.metrics.set_digest, definition,
        first.metrics.generation_id, first.metrics.stack, _selection_words(tested_arm[0]), first.grades.git_sha,
        sum(item.run.grades.git_dirty is True for item in facts), prompt, tested_figures, comparand_figures, verdict,
    )


def _selection_words(facts: _RunFacts) -> str:
    words = "tuning cases" if facts.tuning else "counted cases"
    return words + (" with unsigned cases" if facts.unsigned else "")


def with_first_text(reading: Reading, by_run: Mapping[str, Mapping[str, float | None]]) -> Reading:
    """Attach each arm's nearest-rank first-text times over its requested turns."""

    def summarize(arm: ArmFigures) -> FirstTextSummary:
        samples = [value for run in arm.runs for value in by_run[run.run_id].values()]
        measured = sorted(value for value in samples if value is not None)
        count = len(measured)
        p50, p95 = (
            measured[ceil(count * quantile) - 1] / 1000 if count else None for quantile in FIRST_TEXT_QUANTILES
        )
        return FirstTextSummary(
            p50, p95,
            len(samples), len(samples) - count,
        )

    return replace(
        reading, tested=replace(reading.tested, first_text=summarize(reading.tested)),
        comparand=replace(reading.comparand, first_text=summarize(reading.comparand)),
    )


def lines(reading: Reading) -> tuple[str, ...]:
    """Render identities, counts, and figures without any case or judge text."""

    output = [
        f"{SLICE} pair, eval-set version {reading.eval_set_version}, digest {reading.set_digest}, "
        f"definition {reading.definition}, generation {reading.generation_id or 'none'}, "
        f"stack {reading.stack}, selection {reading.selection}, tree {reading.git_sha}, runs with uncommitted changes {reading.dirty_runs}, "
        f"judge prompt {reading.judge_prompt}",
    ]
    for label, arm in (("tested", reading.tested), ("comparand", reading.comparand)):
        runs = ", ".join(run.run_id for run in arm.runs)
        grades = ", ".join(f"grade {score} {count}" for score, count in arm.graded)
        zero = ", ".join(f"{end} {count}" for end, count in arm.zero) or "none"
        unscored = ", ".join(f"{reason} {count}" for reason, count in arm.unscored) or "none"
        output.extend((
            f"{label} runs {runs}, {arm.label}, config hash {arm.config_hash}",
            f"{label} rows graded {sum(count for _, count in arm.graded)}, zero {zero}, unscored {unscored}; "
            f"cases valued in every run {arm.valued_in_every_run}",
            f"{label} grades {grades}, mean case value {render_figure(arm.mean_case_value)}",
        ))
        if arm.first_text is not None:
            first_text = arm.first_text
            p50 = "unknown" if first_text.p50_seconds is None else f"{first_text.p50_seconds:.1f} s"
            p95 = "unknown" if first_text.p95_seconds is None else f"{first_text.p95_seconds:.1f} s"
            output.append(f"{label} first text p50 {p50}, p95 {p95}, turns {first_text.turns}, "
                          f"without first text {first_text.without_first_text}")
        for run in arm.runs:
            in_flight = "unknown" if run.engine_in_flight_max is None else str(run.engine_in_flight_max)
            preemptions = "unknown" if run.engine_preemptions is None else str(run.engine_preemptions)
            output.append(f"run {run.run_id} engine in-flight maximum {in_flight}, preemptions {preemptions}")
    output.append(decision.describe(reading.verdict))
    output.append("The verdict rests on a judge model's grades and gates no run.")
    return tuple(output)
