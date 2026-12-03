"""Pool model grades into two recorded judgments arms.

Both arms must record the same generation and stack. A grade for a passage
an arm could never retrieve would still raise its ideal gain, and the recorded
drops only describe attorney passages.

For every clean ranking, including an empty one, reconstruct the held attorney
passages by removing the named drops from the query's primary judgments. Check
that each drop names a primary passage, the count matches the recorded count,
and the recomputed attorney nDCG@10 rounds to the recorded value, including
when both are undefined. The first failing kind is reported across both arms.

For each query, add model grades at exact coordinates in the union of both
arms' holes. Score each arm against its held attorney passages plus those
added grades. Give each unassessed hole zero extent so it keeps its rank and
meets no passage. Pooled nDCG@10 reads every clean ranking with held attorney
passages, including empty rankings. Its value is undefined while the ideal gain
is zero. Pooled Hole@10 reads the rows that recorded Hole@10. Recall@50 is not
pooled because the record holds only the top ten, so whether one arm holds the
other's relevant hole below rank ten is unknown. The model grades top-ten holes
alone, so pooled nDCG@10 registers every passage a pooled recall could add.
"""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from shlex import quote
from typing import Final, cast

from gideon.evaluation import assessments, decision, pairing
from gideon.evaluation.evalset import LoadedSet
from gideon.evaluation.judgments import coordinates
from gideon.evaluation.rankmetrics import (
    RELEVANT_GRADE,
    Coordinates,
    GradedPassage,
    hole_at_10,
    ndcg_at_10,
)
from gideon.evaluation.rankmetrics2 import mean_figure, render_figure, round_figure
from gideon.host import report
from gideon.host.report import Problem

_NDCG_NAME: Final = "pooled_ndcg_at_10"
_NDCG: Final = decision.DecisionMetric(
    _NDCG_NAME, higher_is_better=True, value=lambda metrics: cast(float | None, metrics.get(_NDCG_NAME)),
)
_GRADES: Final = range(4)


@dataclass(frozen=True, slots=True)
class HoleCounts:
    """One arm's top-ten hole counts, with assessed counts by ascending grade."""

    total: int
    assessed: int
    unassessed: int
    by_grade: tuple[int, ...]
    relevant: int


@dataclass(frozen=True, slots=True)
class ArmFigures:
    """One arm's pooled metric summaries and hole counts."""

    ndcg_at_10: pairing.MetricSummary
    hole_at_10: pairing.MetricSummary
    holes: HoleCounts


@dataclass(frozen=True, slots=True)
class Reading:
    """The assessment file's identity, pooled arm figures, verdict, and agreement."""

    sha256: str
    prompt: str
    model: str
    tested_figures: ArmFigures
    comparand_figures: ArmFigures
    verdict: decision.PairedDecision
    agreement: assessments.AssessmentAgreement


def _primary_by_drop(loaded: LoadedSet) -> dict[str, dict[str, GradedPassage]]:
    primary: dict[str, dict[str, GradedPassage]] = {}
    for judgment in loaded.judgments:
        if judgment.assessment == "primary":
            coordinate = coordinates(judgment)
            source_id, sha256, start, end = coordinate
            drop = f"{source_id}@{sha256}:{start}-{end}"
            primary.setdefault(judgment.query_id, {})[drop] = (coordinate, judgment.grade)
    return primary


def _reconstruct_held(
    arms: tuple[pairing.Arm, pairing.Arm], primary: Mapping[str, Mapping[str, GradedPassage]],
) -> dict[str, dict[str, tuple[GradedPassage, ...]]] | Problem:
    bad_drops = bad_counts = bad_ndcg = 0
    held_by_run: dict[str, dict[str, tuple[GradedPassage, ...]]] = {}
    for arm in arms:
        held_by_query: dict[str, tuple[GradedPassage, ...]] = {}
        held_by_run[arm.run_id] = held_by_query
        for query_id, row in arm.rows.items():
            if row.top_ten is None:
                continue
            passages = primary.get(query_id, {})
            dropped = row.metrics.get("dropped")
            if not isinstance(dropped, list) or any(
                not isinstance(name, str) or name not in passages for name in dropped
            ):
                bad_drops += 1
                continue
            dropped_names = set(cast(list[str], dropped))
            count = row.metrics.get("dropped_passages")
            if type(count) is not int or count != len(dropped) or count != len(dropped_names):
                bad_counts += 1
                continue
            held = tuple(passage for name, passage in passages.items() if name not in dropped_names)
            recorded = row.metrics.get("ndcg_at_10")
            if (
                "ndcg_at_10" not in row.metrics
                or type(recorded) not in (int, float, type(None))
                or round_figure(ndcg_at_10(row.top_ten, held)) != recorded
            ):
                bad_ndcg += 1
                continue
            held_by_query[query_id] = held
    for count, detail in (
        (bad_drops, "dropped entries that do not name primary passages"),
        (bad_counts, "dropped entries that do not match recorded dropped_passages"),
        (bad_ndcg, "a recomputed nDCG@10 mismatch with recorded ndcg_at_10"),
    ):
        if count:
            return Problem(f"pooled reading has {detail} (row count {count})", pairing.JUDGMENTS_FILE_FIX)
    return held_by_run


def _score_arm(
    arm: pairing.Arm,
    held_by_query: Mapping[str, tuple[GradedPassage, ...]],
    holes: Mapping[str, tuple[Coordinates, ...]],
    added: Mapping[str, Mapping[Coordinates, int]],
) -> tuple[ArmFigures, dict[str, tuple[float, ...]]]:
    ndcg_by_query: dict[str, tuple[float, ...]] = {}
    hole_shares: list[float] = []
    for query_id, held in held_by_query.items():
        row = arm.rows[query_id]
        assert row.top_ten is not None
        extra = added.get(query_id, {})
        yardstick = (*held, *extra.items())
        unassessed = set(holes.get(query_id, ())) - extra.keys()
        ranking = tuple((*chunk[:3], chunk[2]) if chunk in unassessed else chunk for chunk in row.top_ten)
        if held and (ndcg := round_figure(ndcg_at_10(ranking, yardstick))) is not None:
            ndcg_by_query[query_id] = (ndcg,)
        if row.metrics.get("hole_at_10") is not None:
            share = round_figure(hole_at_10(ranking, yardstick))
            if share is not None:
                hole_shares.append(share)

    ndcg_values = tuple(value for (value,) in ndcg_by_query.values())
    total = sum(len(chunks) for chunks in holes.values())
    counts = Counter(
        grade for query_id, chunks in holes.items() for chunk in chunks
        if (grade := added.get(query_id, {}).get(chunk)) is not None
    )
    assessed = counts.total()
    return ArmFigures(
        ndcg_at_10=pairing.MetricSummary(mean_figure(ndcg_values), len(ndcg_values)),
        hole_at_10=pairing.MetricSummary(mean_figure(tuple(hole_shares)), len(hole_shares)),
        holes=HoleCounts(
            total, assessed, total - assessed, tuple(counts[grade] for grade in _GRADES),
            sum(count for grade, count in counts.items() if grade >= RELEVANT_GRADE),
        ),
    ), ndcg_by_query


def read(loaded: LoadedSet, reading: pairing.Reading, judged: assessments.Assessments, sha256: str) -> Reading | Problem:
    """Validate the recorded populations and compute the pooled comparison."""

    tested, comparand = reading.tested, reading.comparand
    if (
        not tested.generation_id or tested.generation_id != comparand.generation_id
        or tested.stack != comparand.stack
    ):
        retry = report.command(f"eval pair --run {quote(tested.run_id)} --against {quote(comparand.run_id)}")
        return Problem(
            "the pooled reading requires both runs on the same recorded generation and stack",
            f"Run {retry} for the attorney-only reading.",
        )
    primary = _primary_by_drop(loaded)
    held = _reconstruct_held((tested, comparand), primary)
    if isinstance(held, Problem):
        return held

    tested_holes = reading.holes_by_query[tested.run_id]
    comparand_holes = reading.holes_by_query[comparand.run_id]
    added: dict[str, dict[Coordinates, int]] = {}
    for query_id in tested_holes.keys() | comparand_holes.keys():
        union = set(tested_holes.get(query_id, ())) | set(comparand_holes.get(query_id, ()))
        grades = judged.grades.get(query_id, {})
        added[query_id] = {hole: grades[hole] for hole in union if hole in grades}

    tested_figures, tested_values = _score_arm(tested, held[tested.run_id], tested_holes, added)
    comparand_figures, comparand_values = _score_arm(comparand, held[comparand.run_id], comparand_holes, added)
    verdict = decision.paired_decision(
        tested_values, comparand_values, reading.clusters, _NDCG, against=comparand.run_id,
        requested_repeats=1, completed_repeats=1, digest_equal=True,
    )
    agreement = assessments.agreement(
        (grade, model_grade)
        for query_id, passages in primary.items() for coordinate, grade in passages.values()
        if (model_grade := judged.grades.get(query_id, {}).get(coordinate)) is not None
    )
    return Reading(sha256, judged.prompt, judged.model, tested_figures, comparand_figures, verdict, agreement)


def lines(reading: Reading) -> tuple[str, ...]:
    """Render the pooled block from the file identity, counts, and figures."""

    output = [f"assessments SHA-256 {reading.sha256}, prompt {reading.prompt}, model {reading.model}"]
    arms = (("tested", reading.tested_figures), ("comparand", reading.comparand_figures))
    for label, figures in arms:
        summary = figures.ndcg_at_10
        output.append(f"{label} {_NDCG_NAME} mean {render_figure(summary.mean)} count {summary.count}")
    output.append(decision.describe(reading.verdict))
    for label, figures in arms:
        summary = figures.hole_at_10
        output.append(f"{label} pooled_hole_at_10 mean {render_figure(summary.mean)} count {summary.count}")
    for label, figures in arms:
        holes = figures.holes
        grade_counts = ", ".join(f"grade {grade} {count}" for grade, count in enumerate(holes.by_grade))
        output.append(
            f"{label} top-ten holes {holes.total}, assessed {holes.assessed}, unassessed {holes.unassessed}, "
            f"{grade_counts}, relevant {holes.relevant}"
        )
    agreement = reading.agreement
    four_grade, relevant = (
        render_figure(value) if isinstance(value, float) else value
        for value in (agreement.four_grade_kappa, agreement.relevant_kappa)
    )
    output.extend((
        f"assessor agreement {agreement.pair_count} pairs, four-grade kappa {four_grade}, relevant kappa {relevant}",
        "Recall@50 is not pooled because each row records only ten ranks.",
        "The pooled figures rest on a judge model's grades and state no pass or fail of check (2).",
    ))
    return tuple(output)
