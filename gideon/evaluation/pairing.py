"""Read two recorded judgments runs as a paired comparison.

Each verdict pairs the rows with a defined value for its metric and uses the
set's cluster ids. Each arm's mean uses all its own defined values. Reading
code-computed metrics keeps assessor grades out of the comparison.
``gideon/evaluation/pooled.py`` provides the reading that pools assessor grades.
The verdicts and the figures for check (2) never gate a run.

A row is scored for the hole counts when it defines Hole@10. A hole is a
recorded top-ten coordinate that meets no primary judged passage for that
query. A dropped passage's source or digest is absent from the generation, so
it cannot meet a clean top-ten coordinate. This lets the reading recompute
the count from the set alone. The rounded share over the recorded top ten
must agree with the row's Hole@10.

A hole is absent from the other arm when it meets none of that arm's top ten.
The match works across chunkings, and the count covers queries scored in both
arms. Gold lost is summed over answered turns using their recorded omission
counts. Ranked-file arms have no omission measurement.

The checks run in a fixed order and the first refusal wins: one run given
twice; then each run's own facts, the tested run first — its slice, a partial
run, a row without its top ten; then the pair's facts — the two runs' set,
the checkout's set, the definitions; last the rows' content. A missing top
ten is checked before the set because a run that predates the field usually
predates the set too, and the one fix answering both is a fresh run of that
arm, rebuilt from the run's recorded generation, stack, and door facts.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
from math import isfinite
from shlex import quote
from typing import TYPE_CHECKING, Final, cast
from uuid import UUID

from gideon.evaluation import baselines, decision, omission
from gideon.evaluation.evalset import SHA256_PATTERN, LoadedSet
from gideon.evaluation.judgments import coordinates
from gideon.evaluation.rankmetrics import HOLE_DEPTH, Coordinates, meets
from gideon.evaluation.rankmetrics2 import (
    DEFINITION_ID,
    mean_figure,
    render_figure,
    round_figure,
)
from gideon.evaluation.results import JSONValue
from gideon.host import report
from gideon.host.render.ci import CI_STACK
from gideon.host.report import Problem

if TYPE_CHECKING:
    from gideon.evaluation.record import ComparandRun

_RERUN_FIX: Final = "Run both judgments arms again from this checkout, then retry."
JUDGMENTS_FILE_FIX: Final = "Read from a checkout whose judgments file is the one the runs scored."


@dataclass(frozen=True, slots=True)
class ArmRow:
    """A query's recorded measurements and any answered-turn omission counts."""

    repeat: int
    metrics: Mapping[str, JSONValue]
    top_ten: tuple[Coordinates, ...] | None
    answered_omission: omission.Counts | None


@dataclass(frozen=True, slots=True)
class Arm:
    """The recorded run identity, its door facts, and its rows by query id."""

    run_id: str
    generation_id: str | None
    stack: str
    definition: str
    ranked_sha256: str | None
    config_hash: str | None
    baseline: str | None
    # Override keys beyond the word's set; any key keeps the arm from reading as shipped.
    override_keys: tuple[str, ...]
    rows: Mapping[str, ArmRow]


@dataclass(frozen=True, slots=True)
class MetricSummary:
    """The mean and number of defined values for one metric."""

    mean: float | None
    count: int


@dataclass(frozen=True, slots=True)
class OmissionFigures:
    """The pooled omission counts and their answered-turn population."""

    counts: omission.Counts
    answered_turns: int


@dataclass(frozen=True, slots=True)
class ArmFigures:
    """One arm's metric means, hole totals, and turn-door omission figures."""

    metrics: Mapping[str, MetricSummary]
    hole_at_10: MetricSummary
    holes: int
    queries_with_holes: int
    holes_absent_from_other: int
    scored_in_both: int
    omission: OmissionFigures | None


@dataclass(frozen=True, slots=True)
class Reading:
    """The paired figures and decisions, clusters by case, and holes by run and query."""

    eval_set_version: str
    set_digest: str
    tested: Arm
    comparand: Arm
    verdicts: tuple[decision.PairedDecision, ...]
    tested_figures: ArmFigures
    comparand_figures: ArmFigures
    clusters: Mapping[str, str]
    holes_by_query: Mapping[str, Mapping[str, tuple[Coordinates, ...]]]


@dataclass(frozen=True, slots=True)
class CheckedHoles:
    """An arm's verified Hole@10 summary and holes for every scored query."""

    metric: MetricSummary
    by_query: Mapping[str, tuple[Coordinates, ...]]


def _number(raw: object) -> float | None:
    if type(raw) not in (int, float):
        return None
    try:
        number = float(cast(int | float, raw))
    except OverflowError:
        return None
    return number if isfinite(number) else None


def _metric(name: str) -> decision.DecisionMetric:
    def value(metrics: Mapping[str, JSONValue]) -> float | None:
        return _number(metrics.get(name))

    return decision.DecisionMetric(name, higher_is_better=True, value=value)


_METRICS: Final = (_metric("recall_at_50"), _metric("ndcg_at_10"))


def same_run_problem(tested_id: str, comparand_id: str) -> Problem | None:
    """Refuse one run given twice, including equivalent UUID spellings."""

    if tested_id != comparand_id:
        try:
            if UUID(tested_id) != UUID(comparand_id):
                return None
        except ValueError:
            return None  # The record reader owns malformed-id refusals.
    return Problem(
        "the tested and comparand run ids are equal",
        "Pass --against the id of a different recorded judgments run.",
    )


def _check_run(run: ComparandRun) -> Problem | None:
    if run.slice != "judgments":
        return Problem(
            f"run {run.run_id} is outside the judgments slice",
            "Pass the id of a recorded judgments run.",
        )
    if run.partial:
        retry = report.command("eval run --slice judgments")
        return Problem(f"run {run.run_id} is partial", f"Pass a complete run or run {retry} again.")
    # Check presence before comparing set digests so a pre-change run gets the
    # fresh-run fix even if the set has also changed since it was recorded.
    if any("top_ten" not in metrics for _, _, metrics in run.results):
        return Problem(
            f"run {run.run_id} has rows with missing top_ten",
            _fresh_run_fix(run),
        )
    return None


def _door_facts(run: ComparandRun) -> Mapping[str, object]:
    facts = run.overrides.get("judgments")
    return facts if isinstance(facts, Mapping) else {}


def _fresh_run_fix(run: ComparandRun) -> str:
    """Rebuild the flags the record supports and say how to verify the fresh arm."""

    facts = _door_facts(run)
    ranked_sha256 = facts.get("ranked_sha256")
    config_hash = facts.get("config_hash")
    baseline = facts.get("baseline")
    if not isinstance(baseline, str) or not baseline:
        baseline = None
    verification = (
        f" The fresh run is the same arm only when its config hash line reads {config_hash}."
        if isinstance(config_hash, str) and config_hash else ""
    )
    turn_overrides = facts.get("turn_overrides")
    arm_flags = "" if baseline is None else f" --baseline {quote(baseline)}"
    if ranked_sha256 is None and turn_overrides:
        rebuilt = baselines.arm_flags(baseline, turn_overrides) if isinstance(turn_overrides, Mapping) else None
        if rebuilt is None:
            return (
                "This arm recorded turn overrides that no flag of this checkout reproduces. "
                "Pass the id of a reproducible judgments run."
            )
        arm_flags = rebuilt
    if not run.generation_id:
        return "Pass the id of a judgments run with a recorded generation."

    path = f"eval run --slice judgments --generation {quote(run.generation_id)}"
    if run.stack == CI_STACK:
        path += f" --stack {CI_STACK}"
    if isinstance(ranked_sha256, str) and ranked_sha256:
        retry = report.command(f"{path} --ranked <file>")
        return f"Run {retry} with a file of SHA-256 {ranked_sha256} in place of <file>, then pair the fresh run."
    if not verification:
        return "Pass the id of a judgments run with a recorded config hash or ranked-file digest."
    retry = report.command(path + arm_flags)
    arm = "arm of those flags" if _override_keys(baseline, turn_overrides) else f"{baseline or 'shipped'} arm"
    return f"Run {retry} and pair the fresh run.{verification} Otherwise read it as this checkout's {arm}."


def _override_keys(baseline: str | None, turn_overrides: object) -> tuple[str, ...]:
    if not isinstance(turn_overrides, Mapping):
        return ()
    baseline_overrides = baselines.BASELINES.get(baseline or "", {})
    return tuple(str(key) for key in turn_overrides if key not in baseline_overrides)


def _decode_top_ten(value: object) -> tuple[Coordinates, ...] | None:
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > HOLE_DEPTH:
        raise ValueError("top_ten must be a ranked coordinate list or null")
    coordinates: list[Coordinates] = []
    for entry in value:
        if not isinstance(entry, list) or len(entry) != 4:
            raise ValueError("a top_ten coordinate must have four fields")
        source_id, sha256, start, end = entry
        if (
            not isinstance(source_id, str) or not source_id
            or not isinstance(sha256, str) or SHA256_PATTERN.fullmatch(sha256) is None
            or type(start) is not int or type(end) is not int or not 0 <= start < end
        ):
            raise ValueError("a top_ten coordinate must have a source id, digest, and non-empty range")
        coordinates.append((source_id, sha256, start, end))
    return tuple(coordinates)


def _decode_answered_omission(value: object) -> omission.Counts | None:
    if value is None:
        return None
    if not isinstance(value, Mapping) or not isinstance(abstained := value.get("abstained"), bool):
        raise ValueError("a measured row must have an abstained flag")
    counts: dict[str, int] = {}
    for field in fields(omission.Counts):
        count = value.get(field.name)
        if type(count) is not int or count < 0:
            raise ValueError(f"{field.name} must be a nonnegative integer")
        counts[field.name] = count
    return None if abstained else omission.Counts(**counts)


def _decode_arm(run: ComparandRun, facts: Mapping[str, object]) -> Arm | Problem:
    ranked_sha256 = facts.get("ranked_sha256")
    config_hash = facts.get("config_hash")
    baseline = facts.get("baseline")
    if (
        (ranked_sha256 is not None and (not isinstance(ranked_sha256, str) or not ranked_sha256))
        or (config_hash is not None and (not isinstance(config_hash, str) or not config_hash))
        or (baseline is not None and (not isinstance(baseline, str) or not baseline or config_hash is None))
        or (ranked_sha256 is None) == (config_hash is None)
    ):
        return Problem(f"run {run.run_id} has invalid judgments door facts", _RERUN_FIX)

    rows: dict[str, ArmRow] = {}
    malformed: dict[str, str] = {}
    for case_id, repeat, metrics in run.results:
        try:
            top_ten = _decode_top_ten(metrics["top_ten"])
        except ValueError as invalid:
            malformed.setdefault(case_id, f"invalid top_ten ({invalid})")
            continue
        try:
            answered_omission = _decode_answered_omission(metrics.get("omission"))
        except ValueError as invalid:
            malformed.setdefault(case_id, f"invalid omission mapping ({invalid})")
            continue
        if case_id in rows:
            malformed.setdefault(case_id, "multiple result rows for one query")
            continue
        rows[case_id] = ArmRow(repeat, cast(Mapping[str, JSONValue], metrics), top_ten, answered_omission)
    if malformed:
        first = next(iter(malformed.values()))
        return Problem(
            f"run {run.run_id} has malformed result rows (case id count {len(malformed)}). First finding is {first}.",
            JUDGMENTS_FILE_FIX,
        )
    return Arm(
        run.run_id, run.generation_id, run.stack, str(facts.get("definition")),
        ranked_sha256, config_hash, baseline, _override_keys(baseline, facts.get("turn_overrides")), rows,
    )


def read_arm(run: ComparandRun) -> Arm | Problem:
    """Check one recorded judgments run and decode its door facts and rows."""

    problem = _check_run(run)
    if problem is not None:
        return problem
    return _decode_arm(run, _door_facts(run))


def _case_values(arm: Arm, metric: decision.DecisionMetric) -> dict[str, tuple[float, ...]]:
    return decision.per_case_values(
        ((case_id, row.repeat, row.metrics) for case_id, row in arm.rows.items()), metric,
    )


def _summarize(values: tuple[float, ...]) -> MetricSummary:
    return MetricSummary(mean_figure(values), len(values))


def primary_passages(loaded: LoadedSet) -> dict[str, list[Coordinates]]:
    """Collect the primary judged passage coordinates by query id."""

    primary: dict[str, list[Coordinates]] = {}
    for judgment in loaded.judgments:
        if judgment.assessment == "primary":
            primary.setdefault(judgment.query_id, []).append(coordinates(judgment))
    return primary


def checked_holes(arm: Arm, primary: Mapping[str, list[Coordinates]]) -> CheckedHoles | Problem:
    """Recompute holes by query and hold each Hole@10 share to the record."""

    holes: dict[str, tuple[Coordinates, ...]] = {}
    shares: list[float] = []
    mismatches = 0
    for case_id, row in arm.rows.items():
        raw = row.metrics.get("hole_at_10")
        if raw is None:
            continue
        recorded = _number(raw)
        top_ten = row.top_ten
        judged = primary.get(case_id)
        if recorded is None or not top_ten or not judged:
            mismatches += 1
            continue
        unjudged = tuple(chunk for chunk in top_ten if not any(meets(chunk, passage) for passage in judged))
        if round_figure(len(unjudged) / len(top_ten)) != recorded:
            mismatches += 1
            continue
        holes[case_id] = unjudged
        shares.append(recorded)
    if mismatches:
        return Problem(
            f"run {arm.run_id} has a recomputed Hole@10 mismatch with recorded hole_at_10 "
            f"(case id count {mismatches})",
            JUDGMENTS_FILE_FIX,
        )
    return CheckedHoles(_summarize(tuple(shares)), holes)


def _arm_figures(
    arm: Arm,
    other: Arm,
    values_by_metric: Mapping[str, Mapping[str, tuple[float, ...]]],
    holes: CheckedHoles,
    other_holes: CheckedHoles,
) -> ArmFigures:
    shared = holes.by_query.keys() & other_holes.by_query.keys()
    absent = 0
    for case_id in shared:
        other_top_ten = other.rows[case_id].top_ten
        assert other_top_ten  # A query reaches the shared population after its top ten was verified.
        absent += sum(
            not any(meets(hole, chunk) for chunk in other_top_ten)
            for hole in holes.by_query[case_id]
        )

    pooled = None
    if arm.ranked_sha256 is None:
        answered = tuple(row.answered_omission for row in arm.rows.values() if row.answered_omission is not None)
        pooled = OmissionFigures(omission.sum_counts(answered), len(answered))

    return ArmFigures(
        metrics={
            name: _summarize(tuple(value for repeats in values.values() for value in repeats))
            for name, values in values_by_metric.items()
        },
        hole_at_10=holes.metric,
        holes=sum(len(chunks) for chunks in holes.by_query.values()),
        queries_with_holes=sum(bool(chunks) for chunks in holes.by_query.values()),
        holes_absent_from_other=absent,
        scored_in_both=len(shared),
        omission=pooled,
    )


def pair(loaded: LoadedSet, tested: ComparandRun, comparand: ComparandRun, *, assessed: bool = False) -> Reading | Problem:
    """Check the records in refusal order and compute both arms' figures and verdicts.

    ``assessed`` carries the flag's placeholder into the checkout retry command.
    """

    equal = same_run_problem(tested.run_id, comparand.run_id)
    if equal is not None:
        return equal
    # Check both runs before comparing their set and definition. The arm reader
    # also checks these facts for callers reading a run on its own.
    for run in (tested, comparand):
        problem = _check_run(run)
        if problem is not None:
            return problem

    tested_set = (tested.eval_set_version, tested.set_digest)
    if tested_set != (comparand.eval_set_version, comparand.set_digest):
        return Problem(
            "the runs have different eval-set versions or digests",
            "Pair two judgments runs over one eval-set version, running the older arm again.",
        )
    if tested_set != (loaded.version, loaded.digest):
        path = f"eval pair --run {quote(tested.run_id)} --against {quote(comparand.run_id)}"
        if assessed:
            path += " --assessed <file>"
        retry = report.command(path)
        return Problem(
            "the checkout's eval-set version or digest differs from the runs'",
            f"Run {retry} from a checkout at the runs' eval-set version with the same digest.",
        )
    tested_facts, comparand_facts = _door_facts(tested), _door_facts(comparand)
    tested_definition = tested_facts.get("definition")
    if tested_definition != comparand_facts.get("definition"):
        return Problem("the runs have different judgments definitions", _RERUN_FIX)
    if tested_definition != DEFINITION_ID:
        return Problem("the recorded judgments definition differs from this checkout's", _RERUN_FIX)

    tested_arm = read_arm(tested)
    if isinstance(tested_arm, Problem):
        return tested_arm
    comparand_arm = read_arm(comparand)
    if isinstance(comparand_arm, Problem):
        return comparand_arm

    tested_values = {metric.name: _case_values(tested_arm, metric) for metric in _METRICS}
    comparand_values = {metric.name: _case_values(comparand_arm, metric) for metric in _METRICS}
    scored_ids = {
        case_id for arm in (tested_arm, comparand_arm) for case_id, row in arm.rows.items()
        if row.metrics.get("hole_at_10") is not None
    }
    for values in (*tested_values.values(), *comparand_values.values()):
        scored_ids.update(values)
    unknown = scored_ids - loaded.cases_by_id.keys()
    if unknown:
        return Problem(
            f"scored case ids are missing from the loaded eval set (case id count {len(unknown)})",
            JUDGMENTS_FILE_FIX,
        )
    clusters: dict[str, str] = {}
    for case_id in scored_ids:
        cluster_id = loaded.cases_by_id[case_id].get("cluster_id")
        if isinstance(cluster_id, str):
            clusters[case_id] = cluster_id
    if len(clusters) != len(scored_ids):
        return Problem(
            f"scored cases have no cluster in the loaded eval set (case id count {len(scored_ids) - len(clusters)})",
            JUDGMENTS_FILE_FIX,
        )

    primary = primary_passages(loaded)
    tested_holes = checked_holes(tested_arm, primary)
    if isinstance(tested_holes, Problem):
        return tested_holes
    comparand_holes = checked_holes(comparand_arm, primary)
    if isinstance(comparand_holes, Problem):
        return comparand_holes

    verdicts = tuple(
        decision.paired_decision(
            tested_values[metric.name], comparand_values[metric.name], clusters,
            metric, against=comparand_arm.run_id,
            requested_repeats=1, completed_repeats=1, digest_equal=True,
        )
        for metric in _METRICS
    )
    return Reading(
        eval_set_version=loaded.version,
        set_digest=loaded.digest,
        tested=tested_arm,
        comparand=comparand_arm,
        verdicts=verdicts,
        tested_figures=_arm_figures(tested_arm, comparand_arm, tested_values, tested_holes, comparand_holes),
        comparand_figures=_arm_figures(comparand_arm, tested_arm, comparand_values, comparand_holes, tested_holes),
        clusters=clusters,
        holes_by_query={tested_arm.run_id: tested_holes.by_query, comparand_arm.run_id: comparand_holes.by_query},
    )


def _arm_line(label: str, arm: Arm) -> str:
    door = (
        f"door ranked-file, SHA-256 {arm.ranked_sha256}"
        if arm.ranked_sha256 is not None else
        f"door /turn, {baselines.baseline_label(arm.baseline, arm.override_keys)}, config hash {arm.config_hash}"
    )
    return f"{label} generation {arm.generation_id or 'none'}, {door}"


def _figure_lines(label: str, figures: ArmFigures) -> tuple[str, ...]:
    gold = figures.omission
    gold_text = "not measured" if gold is None else (
        f"counted gold {gold.counts.counted_gold}, absent from pool {gold.counts.absent_from_pool}, "
        f"beyond depth {gold.counts.outside_final_set_beyond_depth}, answered turns {gold.answered_turns}"
    )
    return (
        f"{label} hole_at_10 mean {render_figure(figures.hole_at_10.mean)} count {figures.hole_at_10.count}, "
        f"top-ten holes {figures.holes} across {figures.queries_with_holes} queries",
        f"{label} holes absent from the other arm's top ten {figures.holes_absent_from_other} "
        f"across {figures.scored_in_both} queries scored in both arms",
        f"{label} gold lost — {gold_text}",
    )


def lines(reading: Reading) -> tuple[str, ...]:
    """Render the reading from identities, counts, and computed figures."""

    output = [
        f"judgments pair, tested run {reading.tested.run_id}, comparand run {reading.comparand.run_id}, "
        f"eval-set version {reading.eval_set_version}, digest {reading.set_digest}, "
        f"definition {reading.tested.definition}",
        _arm_line("tested", reading.tested),
        _arm_line("comparand", reading.comparand),
    ]
    if reading.tested.generation_id != reading.comparand.generation_id:
        output.append("The generations differ.")
    arms = (("tested", reading.tested_figures), ("comparand", reading.comparand_figures))
    for verdict in reading.verdicts:
        for label, figures in arms:
            summary = figures.metrics[verdict.metric]
            output.append(f"{label} {verdict.metric} mean {render_figure(summary.mean)} count {summary.count}")
        output.append(decision.describe(verdict))
    for label, figures in arms:
        output.extend(_figure_lines(label, figures))
    output.append(
        "These are the figures for check (2). No bar is set, so the reading states no pass or fail."
    )
    return tuple(output)
