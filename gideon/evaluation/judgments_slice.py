"""Score Research pools or ranked files against a generation's manifest."""

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Final, Literal, cast

from gideon.evaluation import baselines, omission, pool_coordinates, research_door
from gideon.evaluation.assessments import Assessments, agreement
from gideon.evaluation.evalset import LoadedSet, case_origin, select_cases
from gideon.evaluation.generation import GenerationAccess
from gideon.evaluation.golddrop_slice import read_manifest
from gideon.evaluation.judgments import KappaValue, coordinates
from gideon.evaluation.rankmetrics import (
    HOLE_DEPTH,
    RANKING_FLOOR,
    RELEVANT_GRADE,
    Coordinates,
    GradedPassage,
    crediting,
)
from gideon.evaluation.rankmetrics2 import (
    DEFINITION_ID,
    DROP_KINDS,
    DropKind,
    foreign_entries,
    held_passages,
    hole_at_10,
    mean_figure,
    ndcg_at_10,
    recall_at_50,
    render_figure,
    round_figure,
)
from gideon.evaluation.results import CaseResult, JSONValue, RunContext, SliceResult
from gideon.host import report
from gideon.host.report import Problem
from gideon.turn.plan import PLAN_INTENTS

PROBLEMS: Final[frozenset[str]] = frozenset({
    "generation-unresolved", "record-unreachable", "turn-failed", "turn-cut",
    "turn-reply-invalid", "generation-differs", "config-differs", "pool-unresolved", "case-not-judgments",
})
_JUDGMENTS_CATEGORY: Final[tuple[str, str]] = ("judgments", "judgments")
_FIGURE_KEYS: Final[tuple[str, ...]] = ("ndcg_at_10", "recall_at_50", "hole_at_10")
_GRADES: Final = range(4)
_RANKED_FILE_OMISSION: Final = "omission: not read from a ranked file"


@dataclass(frozen=True, slots=True)
class _RankedTurns:
    """The resolved rankings and checked replies used to score each query, with each query's message id."""

    ranked: dict[str, tuple[Coordinates, ...]] | Problem
    replies: dict[str, research_door.Reply]
    failures: dict[str, dict[str, JSONValue]]
    latencies: dict[str, float]
    message_ids: dict[str, str]


def _rank_turns(
    eval_set: LoadedSet, case_ids: tuple[str, ...], generation: GenerationAccess,
    expected_hash: str, context: RunContext,
) -> _RankedTurns:
    replies: dict[str, research_door.Reply] = {}
    failures: dict[str, dict[str, JSONValue]] = {}
    latencies: dict[str, float] = {}
    message_ids: dict[str, str] = {}
    for case_id in case_ids:
        context.checkpoint()
        message_id = context.message_id_factory()
        message_ids[case_id] = message_id
        reply = research_door.send(
            context.host, context.turns_dir, cast(str, eval_set.cases_by_id[case_id]["question"]),
            context.turn_overrides, message_id=message_id, generation=context.turn_generation,
        )
        if isinstance(reply, research_door.Failure):
            failure: dict[str, JSONValue] = {"problem": reply.code}
            if reply.state is not None:
                failure["turn_state"] = reply.state
            failures[case_id] = failure
            continue
        latencies[case_id] = reply.latency_ms
        if reply.generation_id != generation.name or generation.corpus_lockfile not in reply.lockfiles:
            failures[case_id] = {"problem": "generation-differs"}
        elif reply.config_hash != expected_hash:
            failures[case_id] = {"problem": "config-differs"}
        else:
            replies[case_id] = reply

    pools = {case_id: reply.chunk_ids for case_id, reply in replies.items()}
    context.checkpoint()
    resolved = pool_coordinates.read_coordinates(generation.name, pools, context)
    if isinstance(resolved, Problem):
        return _RankedTurns(resolved, replies, failures, latencies, message_ids)
    ranked: dict[str, tuple[Coordinates, ...]] = {}
    for case_id, entries in resolved.items():
        coordinates_at_rank = tuple(entry for entry in entries if entry is not None)
        if len(coordinates_at_rank) != len(entries):
            failures[case_id] = {"problem": "pool-unresolved"}
        else:
            ranked[case_id] = coordinates_at_rank
    return _RankedTurns(ranked, replies, failures, latencies, message_ids)


def _count_omission(
    reply: research_door.Reply, ranked: tuple[Coordinates, ...], gold: tuple[Coordinates, ...],
    courts_by_source: Mapping[str, str],
) -> omission.Counts:
    """Reuse the ranked pool's coordinates to measure gold in fused order."""

    by_chunk_id = dict(zip(reply.chunk_ids, ranked, strict=True))
    return omission.count(
        gold,
        (
            (by_chunk_id[chunk_id], chunk_id in reply.floor_dropped_chunk_ids)
            for chunk_id in reply.fused_chunk_ids
        ),
        (by_chunk_id[chunk_id] for chunk_id in reply.final_set_chunk_ids),
        depth=reply.stage2_depth, scope_courts=reply.scope_courts, courts_by_source=courts_by_source,
    )


@dataclass(frozen=True, slots=True)
class _QueryAssessment:
    """Assessor counts and matched human grades for one active query."""

    hole_count: int | None
    hole_grades: Counter[int]
    pairs: tuple[tuple[int, int], ...]

    def judge(self, assessments: Assessments) -> Mapping[str, JSONValue]:
        comparison = agreement(self.pairs)
        return {
            "prompt": assessments.prompt,
            "model": assessments.model,
            "hole_count": self.hole_count,
            "assessed_hole_count": None if self.hole_count is None else self.hole_grades.total(),
            **{
                f"grade_{grade}": None if self.hole_count is None else self.hole_grades[grade]
                for grade in _GRADES
            },
            "pair_count": comparison.pair_count,
            "four_grade_differing": comparison.four_grade_differing,
            "relevant_differing": comparison.relevant_differing,
        }


def _assess_query(
    assessments: Assessments,
    case_id: str,
    passages: Iterable[GradedPassage],
    *,
    ranked: tuple[Coordinates, ...] | None,
    held: tuple[GradedPassage, ...],
) -> _QueryAssessment:
    """Pair every primary grade and count the top ten's holes against held passages.

    ``ranked`` is None for a query whose figures are not computed: it keeps its
    pairs, since the agreement is about the grader and not the generation, and
    has no holes to count.
    """

    grades = assessments.grades.get(case_id, {})
    pairs = tuple(
        (grade, grades[coordinate]) for coordinate, grade in passages if coordinate in grades
    )
    if ranked is None:
        return _QueryAssessment(None, Counter(), pairs)

    top = ranked[:HOLE_DEPTH]
    holes = tuple(
        coordinate
        for coordinate, credit in zip(top, crediting(top, held), strict=True)
        if not credit.judged
    )
    return _QueryAssessment(
        len(holes),
        Counter(grades[coordinate] for coordinate in holes if coordinate in grades),
        pairs,
    )


def _render_kappa(value: KappaValue) -> str:
    return render_figure(value) if isinstance(value, float) else value


def _assessment_lines(
    assessments: Assessments, queries: Iterable[_QueryAssessment],
) -> tuple[str, str]:
    hole_count = hole_queries = pair_queries = 0
    grades: Counter[int] = Counter()
    pairs: list[tuple[int, int]] = []
    for query in queries:
        hole_count += query.hole_count or 0
        hole_queries += bool(query.hole_count)
        pair_queries += bool(query.pairs)
        grades.update(query.hole_grades)
        pairs.extend(query.pairs)

    assessed_holes = grades.total()
    grade_counts = ", ".join(f"grade {grade} {grades[grade]}" for grade in _GRADES)
    relevant_holes = sum(count for grade, count in grades.items() if grade >= RELEVANT_GRADE)
    comparison = agreement(pairs)
    pair_count = comparison.pair_count
    four_grade_rate = comparison.four_grade_differing / pair_count if pair_count else None
    relevant_rate = comparison.relevant_differing / pair_count if pair_count else None
    return (
        f"assessor {assessments.prompt}, model {assessments.model}, "
        f"holes at ranks 1-{HOLE_DEPTH} {hole_count} across {hole_queries} queries, "
        f"assessed {assessed_holes}, unassessed {hole_count - assessed_holes}, "
        f"{grade_counts}, relevant {relevant_holes}",
        f"assessor disagreement {pair_count} pairs across {pair_queries} queries, "
        f"four-grade differing {comparison.four_grade_differing} "
        f"rate {render_figure(four_grade_rate)} kappa {_render_kappa(comparison.four_grade_kappa)}, "
        f"relevant differing {comparison.relevant_differing} "
        f"rate {render_figure(relevant_rate)} kappa {_render_kappa(comparison.relevant_kappa)}",
    )


def _report(
    results: tuple[CaseResult, ...],
    held: Mapping[str, tuple[GradedPassage, ...]],
    ranked: Mapping[str, tuple[Coordinates, ...]],
    generation: GenerationAccess,
    drop_counts: Counter[DropKind],
    assessment_lines: tuple[str, ...],
    *,
    omission_lines: tuple[str, ...],
    door_detail: str,
    uses_turn: bool,
) -> str:
    """Render the summary from ids and computed values, never case content."""

    judged_ids = tuple(result.case_id for result in results if result.metrics["graded_passages"])
    no_relevant = tuple(
        result.case_id
        for result in results
        if result.case_id in held and not result.metrics["relevant_passages"]
    )
    no_positive = tuple(
        case_id
        for case_id, passages in held.items()
        if not any(grade > 0 for _coordinate, grade in passages)
    )
    # An ungraded query is left out of Hole@10 for want of grades, not for want
    # of a list, and the no-grades-yet count already reports it.
    empty_ranked = tuple(
        case_id
        for case_id in judged_ids
        if case_id in ranked and not ranked[case_id]
    )
    not_ranked = tuple(case_id for case_id in judged_ids if case_id not in ranked)

    lines = [
        f"judged queries {len(judged_ids)} of {len(results)}, definition {DEFINITION_ID}, "
        f"generation {generation.name} ({generation.corpus_lockfile}), {door_detail}"
    ]
    for key in _FIGURE_KEYS:
        values = tuple(
            cast(float, result.metrics[key])
            for result in results
            if isinstance(result.metrics[key], float)
        )
        lines.append(f"{key} mean {render_figure(mean_figure(values))} count {len(values)}")
    lines.extend(omission_lines)
    lines.extend(assessment_lines)
    touched = tuple(result for result in results if result.metrics["dropped_passages"])
    kinds = ", ".join(f"{kind} {drop_counts[kind]}" for kind in DROP_KINDS)
    lines.append(f"dropped passages {drop_counts.total()} ({kinds}) across {len(touched)} queries")
    for result in touched:
        dropped = " ".join(cast(list[str], result.metrics["dropped"]))
        lines.append(f"{result.case_id}: {dropped}")
    dropped_queries = " ".join(case_id for case_id in judged_ids if case_id not in held)
    lines.append(f"dropped queries: {dropped_queries or 'none'}")
    foreign = tuple(result for result in results if result.metrics["foreign_ranked"])
    if foreign:
        count = sum(cast(int, result.metrics["foreign_ranked"]) for result in foreign)
        lines.append(f"foreign ranked entries {count}: " + " ".join(result.case_id for result in foreign))
    if uses_turn:
        failed_turns = []
        unresolved_pools = []
        for result in results:
            problem = result.metrics.get("problem")
            if problem == "pool-unresolved":
                unresolved_pools.append(result.case_id)
            elif problem is not None:
                failed_turns.append(result.case_id)
        lines.append(f"failed turns: {' '.join(failed_turns) or 'none'}")
        lines.append(f"unresolved pools: {' '.join(unresolved_pools) or 'none'}")
    if no_relevant:
        lines.append(f"no relevant passage: {' '.join(no_relevant)}")
    if no_positive:
        lines.append(f"no grade above 0: {' '.join(no_positive)}")
    if empty_ranked:
        lines.append(f"empty ranked list: {' '.join(empty_ranked)}")
    if not_ranked:
        lines.append(f"judged and not ranked: {' '.join(not_ranked)}")
    lines.append(f"no grades yet: {len(results) - len(judged_ids)}")
    if len(held) < RANKING_FLOOR:
        lines.append(
            f"small set: {len(held)} judged queries with held passages below {RANKING_FLOOR}; "
            "the set detects regressions and ranks nothing"
        )
    return "\n".join(lines) + "\n"


def _failed(
    case_ids: tuple[str, ...], unsigned: int, code: str, problem: Problem,
    *, door_detail: str, uses_turn: bool = True, latencies: Mapping[str, float] | None = None,
    message_ids: Mapping[str, str] | None = None,
) -> SliceResult:
    """Fail every counted query and report the problem with its fix."""

    reply_latencies = {} if latencies is None else latencies
    message_ids = {} if message_ids is None else message_ids
    results = tuple(
        CaseResult(
            case_id, 1, "fail", {"omission": None, "problem": code, "top_ten": None},
            latency_ms=reply_latencies.get(case_id),
            provenance_ref=message_ids.get(case_id),
        )
        for case_id in case_ids
    )
    lines = (
        f"{len(case_ids)} counted, {unsigned} unsigned excluded, {door_detail}",
        *report.failure_lines(problem.fix, f"{code}: {problem.problem}"),
        *(() if uses_turn else (_RANKED_FILE_OMISSION,)),
        "judgments: fail",
    )
    return SliceResult(False, "\n".join(lines) + "\n", results)


def run_judgments(eval_set: LoadedSet, slice_name: str, context: RunContext) -> SliceResult:
    """Score active queries in id order over the primary grades the generation holds."""

    selected = select_cases(eval_set, slice_name)
    case_ids = tuple(sorted(selected.counted))
    assessments = context.assessments
    generation = context.generation
    ranked_lists = context.ranked
    uses_turn = ranked_lists is None
    expected_hash = context.expected_config_hash
    door_detail = "door ranked-file"
    if uses_turn:
        label = baselines.baseline_label(context.baseline, context.override_keys)
        hash_text = expected_hash if expected_hash is not None else "unavailable"
        plan = (context.turn_overrides or {}).get("query_plan")
        clause = baselines.plan_clause(cast(Literal["on", "off"], plan) if plan in ("on", "off") else None)
        door_detail = f"door {research_door.TURN_PATH}, config hash {hash_text}, {label}{clause}"
    if generation is None:
        ranked_flag = "" if uses_turn else " --ranked <file>"
        assessed_flag = " --assessed <file>" if assessments is not None else ""
        retry = report.command(
            f"eval run --slice {slice_name}{ranked_flag}{assessed_flag} --generation <name>"
        )
        return _failed(case_ids, len(selected.unsigned), "generation-unresolved", Problem(
            "the stores generation was not resolved",
            f"Run {retry} through the command's stores preconditions, then retry.",
        ), door_detail=door_detail, uses_turn=uses_turn)

    failures: dict[str, dict[str, JSONValue]] = {}
    latencies: dict[str, float] = {}
    replies: dict[str, research_door.Reply] = {}
    message_ids: dict[str, str] = {}
    if ranked_lists is None:
        if expected_hash is None:
            return _failed(case_ids, len(selected.unsigned), "config-differs", Problem(
                "the expected retrieval configuration hash was not prepared",
                "Run the judgments slice through the command's Research preconditions, then retry.",
            ), door_detail=door_detail)
        # A supplied set may count another suite's case in this slice's list; it
        # carries no question, so the run stops before its first turn.
        foreign_cases = tuple(
            case_id for case_id in case_ids
            if (eval_set.cases_by_id[case_id].get("suite"), eval_set.cases_by_id[case_id].get("category"))
            != _JUDGMENTS_CATEGORY
        )
        if foreign_cases:
            return _failed(case_ids, len(selected.unsigned), "case-not-judgments", Problem(
                f"counted cases outside the judgments queries: {' '.join(foreign_cases)}",
                f"List only judgments queries in the set's {slice_name} slice, then retry.",
            ), door_detail=door_detail)
        turn_inputs = _rank_turns(eval_set, case_ids, generation, expected_hash, context)
        latencies = turn_inputs.latencies
        message_ids = turn_inputs.message_ids
        if isinstance(turn_inputs.ranked, Problem):
            return _failed(
                case_ids, len(selected.unsigned), "record-unreachable", turn_inputs.ranked,
                door_detail=door_detail, latencies=latencies, message_ids=message_ids,
            )
        ranked_lists = turn_inputs.ranked
        replies = turn_inputs.replies
        failures = turn_inputs.failures

    source_ids = {entry[0] for ranked in ranked_lists.values() for entry in ranked}
    active = set(case_ids)
    grouped: dict[str, list[GradedPassage]] = {}
    for judgment in eval_set.judgments:
        if judgment.assessment == "primary" and judgment.query_id in active:
            grouped.setdefault(judgment.query_id, []).append(
                (coordinates(judgment), judgment.grade)
            )
            source_ids.add(judgment.source_id)
    context.checkpoint()
    manifest = read_manifest(generation.name, tuple(sorted(source_ids)), context)
    if isinstance(manifest, Problem):
        return _failed(
            case_ids, len(selected.unsigned), "record-unreachable", manifest,
            door_detail=door_detail, uses_turn=uses_turn, latencies=latencies, message_ids=message_ids,
        )

    gold_by_query = {case_id: held_passages(grouped.get(case_id, ()), manifest) for case_id in case_ids}
    relevant_by_query = {
        case_id: tuple(coordinate for coordinate, grade in held if grade >= RELEVANT_GRADE)
        for case_id, (held, _) in gold_by_query.items()
    }
    foreign_by_query = {
        case_id: foreign_entries(ranked, manifest)
        for case_id, ranked in ranked_lists.items() if case_id in active
    }
    measured_replies = {
        case_id: replies[case_id]
        for case_id, foreign in foreign_by_query.items()
        if not foreign and case_id in replies and case_id not in failures
    }
    scoped_ids = tuple(case_id for case_id, reply in measured_replies.items() if reply.scope_courts is not None)
    courts_by_source: dict[str, str] = {}
    if scoped_ids:
        scoped_sources = {coordinate[0] for case_id in scoped_ids for coordinate in relevant_by_query[case_id]}
        context.checkpoint()
        courts = pool_coordinates.read_courts(generation.name, scoped_sources, context)
        if isinstance(courts, Problem):
            return _failed(
                case_ids, len(selected.unsigned), "record-unreachable", courts,
                door_detail=door_detail, latencies=latencies, message_ids=message_ids,
            )
        courts_by_source = courts

    case_results: list[CaseResult] = []
    query_assessments: list[_QueryAssessment] = []
    omission_cases: list[omission.CaseCounts] = []
    held_by_query = {case_id: held for case_id, (held, _) in gold_by_query.items() if held}
    drop_counts: Counter[DropKind] = Counter()
    for case_id in case_ids:
        context.checkpoint()
        passages = grouped.get(case_id, [])
        held, dropped = gold_by_query[case_id]
        relevant = relevant_by_query[case_id]
        dropped_coordinates: list[str] = []
        for drop in dropped:
            source_id, sha256, start, end = drop.passage[0]
            dropped_coordinates.append(f"{source_id}@{sha256}:{start}-{end}")
            drop_counts[drop.kind] += 1
        ranked = ranked_lists.get(case_id, ())
        covered = case_id in ranked_lists
        foreign = foreign_by_query.get(case_id, ())
        failure = failures.get(case_id, {})
        clean_ranking = covered and not foreign and not failure
        can_score = bool(held) and clean_ranking
        if can_score:
            figures: tuple[float | None, float | None, float | None] = (
                round_figure(ndcg_at_10(ranked, held)),
                round_figure(recall_at_50(ranked, held)),
                round_figure(hole_at_10(ranked, held)),
            )
        else:
            figures = (None, None, None)
        omission_metrics: JSONValue = None
        reply = measured_replies.get(case_id)
        if reply is not None:
            counts = _count_omission(reply, ranked, relevant, courts_by_source)
            scoped = reply.scope_courts is not None
            abstained = reply.support_level == "none"
            omission_cases.append(omission.CaseCounts(case_id, counts, reply.stage2_depth, scoped, abstained, reply.route))
            omission_metrics = omission.row_mapping(
                counts, depth=reply.stage2_depth, scoped=scoped,
                scope_out_of_corpus=bool(reply.scope_out_of_corpus), abstained=abstained,
            )
        metrics: Mapping[str, JSONValue] = {
            "ndcg_at_10": figures[0],
            "recall_at_50": figures[1],
            "hole_at_10": figures[2],
            "graded_passages": len(passages),
            "relevant_passages": len(relevant),
            "ranked_passages": len(ranked),
            "dropped_passages": len(dropped),
            "dropped": list[JSONValue](sorted(dropped_coordinates)),
            # A list preserves each coordinate field without parsing delimiters in source ids.
            "top_ten": [list(entry) for entry in ranked[:HOLE_DEPTH]] if clean_ranking else None,
            "foreign_ranked": len(foreign),
            "omission": omission_metrics,
            "route": reply.route if reply is not None else None,
            **failure,
        }
        judge = None
        if assessments is not None:
            query_assessment = _assess_query(
                assessments, case_id, passages, ranked=ranked if can_score else None, held=held,
            )
            query_assessments.append(query_assessment)
            judge = query_assessment.judge(assessments)
        case_results.append(
            CaseResult(
                case_id,
                1,
                "fail" if failure or foreign or (passages and not covered) else "pass",
                metrics,
                judge=judge,
                latency_ms=latencies.get(case_id),
                provenance_ref=message_ids.get(case_id),
            )
        )

    results = tuple(case_results)
    assessment_lines = (
        () if assessments is None else _assessment_lines(assessments, query_assessments)
    )
    if uses_turn:
        harvest_ids = tuple(
            case_id for case_id in case_ids if case_origin(eval_set.cases_by_id[case_id]) == "harvest"
        )
        harvest_line = omission.pooled_line(
            "harvest", (case.counts for case in omission_cases if not case.abstained and case.case_id in harvest_ids),
        )
        out_of_corpus = (
            case_id for case_id in case_ids
            if case_id in measured_replies and measured_replies[case_id].scope_out_of_corpus
        )
        harvest_without_gold = " ".join(case_id for case_id in harvest_ids if not relevant_by_query[case_id])
        omission_lines = (
            *omission.report_lines(omission_cases, vocabulary=PLAN_INTENTS, extra_pooled_lines=(harvest_line,)),
            omission.out_of_corpus_line(out_of_corpus),
            f"omission harvest with no relevant gold: {harvest_without_gold or 'none'}",
        )
    else:
        omission_lines = (_RANKED_FILE_OMISSION,)
    # The verdict is coverage and input validity, never a metric: a row fails
    # exactly when its turn failed, its pool did not resolve, a judged query had
    # no ranked list, or its list holds an entry the generation does not hold.
    return SliceResult(
        all(result.verdict == "pass" for result in results),
        _report(
            results, held_by_query, ranked_lists, generation, drop_counts, assessment_lines,
            omission_lines=omission_lines,
            door_detail=door_detail, uses_turn=uses_turn,
        ),
        results,
    )
