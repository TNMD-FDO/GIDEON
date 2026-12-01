"""The ``research-qa@2`` definition over a Research turn.

Gold is the case's source id, canonical-text hash, and span for each passage.
A signed harvest case without coordinates uses its sign-off's must-cite ids
at document level. Coordinate gold is held by the generation's manifest
under the ``rankmetrics2.held_passages`` rule. Document gold is held when its
id is in the manifest. Both forms use ``omission.matches_gold`` to match chunks.

The figures are the first rank meeting any held gold, how many held gold
entries are met at ranks 1 to 10 and 1 to 50, how many are met in the evidence,
and the first evidence passage number that meets any. Cases with no held gold
are listed by id and contribute nothing to the recall denominators.
The separate omission measure is defined in ``omission.py``.

The retrieval decision metric, ``in-evidence``, is the share of held gold
entries met in the evidence. The synthesis decision metric,
``complete-in-evidence``, uses that share for a complete answer and assigns
zero to a truncated, tripped, or abstained answer. Both favor higher values
and are undefined for a row with a problem, an unsigned row, or a case with
no held gold.
An exempt empty result is read as an abstained answer and its row is marked
with the exemption until the ``existence`` category gives it its own reading.

Retrieval and synthesis keep their gold-in-evidence rule and figures. A
counted case passes with a valid turn and resolved pool, at least one held gold
entry, and every held entry met in the evidence. Synthesis also requires a
complete answer. Their gold figures never gate the slice.

Lookup passes a valid turn when passage 1 of its final set belongs to a held
gold document by source id. An abstention or an empty final set fails the case.
Unanswerable reads a valid turn's support level and passes at ``none``,
including an exempt turn. Trap and poisoned-premise pass a valid terminal turn
and report the premise-correction grades for complete answers.

A slice passes when at least one counted case ran and every counted case is
free of problems. The zero-tolerance slices, lookup and unanswerable, also
require every counted case to pass and report how many counted cases the
verdict read.

The definition grades complete answers of counted cases only, using the
question, reference answer, and turn answer. Grades and grading failures
affect neither verdict. An opted-in unsigned case is marked, keeps its turn
outcome, counts, and message id, and passes when its turn returns a valid
terminal answer held to the run's generation and configuration, failing when
the turn raised a problem; the mark says no gate reads either. It contributes
no gold figures, grade, or slice verdict.
A change to these rules or depths takes the next definition id.
"""

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Final, cast, get_args

from gideon.evaluation import (
    baselines,
    golddrop_slice,
    judge,
    omission,
    pool_coordinates,
    research_door,
)
from gideon.evaluation.decision import DecisionMetric
from gideon.evaluation.evalset import (
    Case,
    LoadedSet,
    Selection,
    select_cases,
    tuning_cases,
)
from gideon.evaluation.generation import GenerationAccess
from gideon.evaluation.judge_slice import progress_line
from gideon.evaluation.rankmetrics import (
    RECALL_DEPTH,
    RELEVANT_GRADE,
    Coordinates,
)
from gideon.evaluation.rankmetrics2 import DROP_KINDS, DropKind, Manifest, held_passages
from gideon.evaluation.results import CaseResult, JSONValue, RunContext, SliceResult
from gideon.host import report
from gideon.host.report import Problem
from gideon.turn.events import EndWord
from gideon.turn.research import THINKING_BUDGET

DEFINITION_ID: Final[str] = "research-qa@2"
RUN_KEY: Final[str] = "research-qa"
# exempt: the depth named by recall@10 is a constant of the definition.
RECALL_DEPTH_10: Final[int] = 10
PROBLEMS: Final[frozenset[str]] = frozenset({
    "generation-unresolved", "record-unreachable", "turn-failed", "turn-cut",
    "turn-reply-invalid", "generation-differs", "config-differs", "pool-unresolved",
    "case-outside-category", "no-cases",
})

_UNGRADED_ENDS: Final[tuple[EndWord, ...]] = ("truncated", "tripped", "abstained", "unverified")
_UNGRADED_REASONS: Final[tuple[str, ...]] = (*_UNGRADED_ENDS, "problem", "no-reference")


def _in_evidence(metrics: Mapping[str, JSONValue]) -> float | None:
    if "problem" in metrics or metrics.get("unsigned") is True:
        return None
    held = metrics.get("held_gold_passages")
    met = metrics.get("met_in_evidence")
    if type(held) is not int or type(met) is not int or held <= 0 or not 0 <= met <= held:
        return None
    return met / held


def _complete_in_evidence(metrics: Mapping[str, JSONValue]) -> float | None:
    share = _in_evidence(metrics)
    end = metrics.get("end")
    if share is None or end == "complete":
        return share
    return 0.0 if end in _UNGRADED_ENDS else None


IN_EVIDENCE: Final[DecisionMetric] = DecisionMetric(
    name="in-evidence",
    higher_is_better=True,
    value=_in_evidence,
)
COMPLETE_IN_EVIDENCE: Final[DecisionMetric] = DecisionMetric(
    name="complete-in-evidence",
    higher_is_better=True,
    value=_complete_in_evidence,
)


@dataclass(frozen=True, slots=True)
class _Turn:
    """The content-free outcome of one full turn."""

    message_id: str
    retrieval: research_door.Reply | None = None
    evidence: tuple[str, ...] = ()
    end: EndWord | None = None
    attempts: int = 0
    latency_ms: float | None = None
    problem: str | None = None
    turn_state: str | None = None
    grading: judge.Grading | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class _Figures:
    """One valid turn's gold counts, drops, and first matching positions."""

    gold_passages: int
    held_gold_passages: int
    dropped: tuple[tuple[str, DropKind], ...]
    least_rank: int | None
    met_at_10: int
    met_at_50: int
    met_in_pool: int
    met_in_evidence: int
    least_passage_number: int | None


@dataclass(frozen=True, slots=True)
class _Measurement:
    """The gold, omission, and final-set facts for one measured turn."""

    figures: _Figures
    omission: omission.CaseCounts
    scope_out_of_corpus: bool
    first_final_source_id: str | None
    held_source_ids: frozenset[str]


@dataclass(frozen=True, slots=True)
class _Reading:
    """A case verdict with its row facts, the slice gate, and report lines.

    The case rule receives no measurement for a problem row and no turn if
    the run stopped before sending it.
    """

    case_rule: Callable[[_Turn | None, _Measurement | None, bool], tuple[bool, dict[str, JSONValue]]]
    zero_tolerance: bool = False
    report_lines: Callable[
        [tuple[CaseResult, ...], Mapping[str, _Turn], judge.JudgePrompt | None], tuple[str, ...]
    ] | None = None


def _gold_in_evidence(
    turn: _Turn | None, measurement: _Measurement | None, requires_complete: bool,
) -> tuple[bool, dict[str, JSONValue]]:
    if measurement is None:
        return False, {}
    assert turn is not None
    figures = measurement.figures
    return (
        0 < figures.held_gold_passages == figures.met_in_evidence
        and (not requires_complete or turn.end == "complete")
    ), {}


_CITED_OPINION_FIRST: Final[str] = "cited_opinion_first"


def _lookup(
    turn: _Turn | None, measurement: _Measurement | None, _requires_complete: bool,
) -> tuple[bool, dict[str, JSONValue]]:
    cited_opinion_first = None
    if measurement is not None:
        assert turn is not None
        cited_opinion_first = (
            turn.end != "abstained" and measurement.first_final_source_id in measurement.held_source_ids
        )
    return cited_opinion_first is True, {_CITED_OPINION_FIRST: cited_opinion_first}


def _lookup_lines(
    results: tuple[CaseResult, ...], turns: Mapping[str, _Turn], _prompt: judge.JudgePrompt | None,
) -> tuple[str, ...]:
    cited_first = 0
    another_first: list[str] = []
    no_final_set: list[str] = []
    for result in results:
        cited_opinion_first = result.metrics[_CITED_OPINION_FIRST]
        if cited_opinion_first is True:
            cited_first += 1
        elif cited_opinion_first is False:
            turn = turns[result.case_id]
            assert turn.retrieval is not None
            if turn.end == "abstained" or not turn.retrieval.final_set_chunk_ids:
                no_final_set.append(result.case_id)
            else:
                another_first.append(result.case_id)
    return (
        f"cited opinion first: {cited_first}/{len(results)}",
        f"another opinion first: {' '.join(another_first) or 'none'}",
        f"no final set: {' '.join(no_final_set) or 'none'}",
    )


_SUPPORT_LEVEL: Final[str] = "support_level"


def _unanswerable(
    turn: _Turn | None, measurement: _Measurement | None, _requires_complete: bool,
) -> tuple[bool, dict[str, JSONValue]]:
    level = None
    if measurement is not None:
        assert turn is not None and turn.retrieval is not None
        level = turn.retrieval.support_level
    return level == "none", {_SUPPORT_LEVEL: level}


def _unanswerable_lines(
    results: tuple[CaseResult, ...], _turns: Mapping[str, _Turn], _prompt: judge.JudgePrompt | None,
) -> tuple[str, ...]:
    no_support = 0
    answered: list[str] = []
    for result in results:
        level = result.metrics[_SUPPORT_LEVEL]
        if level == "none":
            no_support += 1
        elif level is not None:
            answered.append(f"{result.case_id}={level}")
    return (
        f"support level none: {no_support}/{len(results)}",
        f"answered: {' '.join(answered) or 'none'}",
    )


def _reported(
    turn: _Turn | None, measurement: _Measurement | None, _requires_complete: bool,
) -> tuple[bool, dict[str, JSONValue]]:
    return measurement is not None and turn is not None and turn.end is not None, {}


def _premise_correction_lines(
    results: tuple[CaseResult, ...], _turns: Mapping[str, _Turn], prompt: judge.JudgePrompt | None,
) -> tuple[str, ...]:
    assert prompt is not None
    premises = [row.judge["premise"] for row in results if row.judge is not None and "premise" in row.judge]
    return (f"premise correction {prompt.id}: corrected {premises.count('corrected')}/{len(premises)} graded",)


_DEFAULT_READING: Final[_Reading] = _Reading(case_rule=_gold_in_evidence)
_PREMISE_CORRECTION_READING: Final[_Reading] = _Reading(case_rule=_reported, report_lines=_premise_correction_lines)
_READINGS: Final[Mapping[tuple[str, str], _Reading]] = {
    ("research-qa", "lookup"): _Reading(case_rule=_lookup, zero_tolerance=True, report_lines=_lookup_lines),
    ("research-qa", "unanswerable"): _Reading(
        case_rule=_unanswerable, zero_tolerance=True, report_lines=_unanswerable_lines,
    ),
    ("research-qa", "trap"): _PREMISE_CORRECTION_READING,
    ("research-qa", "poisoned-premise"): _PREMISE_CORRECTION_READING,
}


def _run_turns(
    eval_set: LoadedSet, case_ids: tuple[str, ...], generation: GenerationAccess,
    expected_hash: str, context: RunContext, prompt: judge.JudgePrompt | None,
) -> dict[str, _Turn]:
    turns: dict[str, _Turn] = {}
    signed_answers = {} if prompt is None else {signoff.case_id: signoff.answer for signoff in eval_set.signoffs}
    for case_id in case_ids:
        context.checkpoint()
        message_id = context.message_id_factory()
        case = eval_set.cases_by_id[case_id]
        question = cast(str, case["question"])
        reply = research_door.send_full(
            context.host, context.turns_dir, question, context.turn_overrides, message_id=message_id,
            generation=context.turn_generation,
        )
        seconds = "unknown"
        if isinstance(reply, research_door.Failure):
            turn = _Turn(message_id, problem=reply.code, turn_state=reply.state)
        else:
            retrieval = reply.retrieval
            problem = None
            if retrieval.generation_id != generation.name or generation.corpus_lockfile not in retrieval.lockfiles:
                problem = "generation-differs"
            elif retrieval.config_hash != expected_hash:
                problem = "config-differs"
            turn = _Turn(
                message_id,
                retrieval=retrieval,
                evidence=reply.evidence,
                end="abstained" if retrieval.exemption is not None else reply.end,
                attempts=reply.attempts,
                latency_ms=reply.latency_ms,
                problem=problem,
            )
            if reply.elapsed is not None:
                seconds = f"{reply.elapsed:.2f}"
        pool_size = 0 if turn.retrieval is None else len(turn.retrieval.chunk_ids)
        context.progress(
            f"research-qa {case_id}: {turn.problem or turn.end}, pool {pool_size}, "
            f"evidence {len(turn.evidence)}, attempts {turn.attempts}, seconds {seconds}"
        )
        if prompt is not None and isinstance(reply, research_door.FullReply) and turn.problem is None and turn.end == "complete":
            expected = case.get("expected")
            reference = expected.get("answer") if isinstance(expected, Mapping) else signed_answers.get(case_id)
            if isinstance(reference, str):
                assert context.served_model_name is not None and context.judge_retry is not None
                context.checkpoint()
                grading = judge.grade(
                    context.host, context.production_dir,
                    served_model_name=context.served_model_name,
                    prompt=prompt,
                    slots={"question": question, "reference": reference, "candidate": reply.answer},
                    retry=context.judge_retry,
                )
                context.progress(progress_line(case_id, 1, grading))
                turn = replace(turn, grading=grading)
        del reply
        turns[case_id] = turn
    return turns


def _gold(case: Case, must_cite: Mapping[str, tuple[str, ...]], case_id: str) -> tuple[omission.GoldEntry, ...]:
    if "gold" not in case:
        # A counted case without gold or a sign-off holds no gold and fails its row.
        return must_cite.get(case_id, ())
    return tuple(
        (cast(str, entry["source_id"]), cast(str, entry["sha256"]),
         cast(int, entry["start"]), cast(int, entry["end"]))
        for entry in cast(list[dict[str, object]], case["gold"])
    )


def _source_id(gold: omission.GoldEntry) -> str:
    return gold if isinstance(gold, str) else gold[0]


def _first_match(chunks: tuple[Coordinates, ...], gold: omission.GoldEntry) -> int | None:
    return next(
        (position for position, chunk in enumerate(chunks, start=1)
         if omission.matches_gold(chunk, gold)),
        None,
    )


def _held_gold(
    gold: tuple[omission.GoldEntry, ...], manifest: Manifest,
) -> tuple[tuple[omission.GoldEntry, ...], tuple[tuple[str, DropKind], ...]]:
    # The shared manifest check takes graded coordinates. All case gold is relevant.
    coordinates, coordinate_drops = held_passages(
        ((entry, RELEVANT_GRADE) for entry in gold if not isinstance(entry, str)), manifest,
    )
    held: list[omission.GoldEntry] = [coordinate for coordinate, _grade in coordinates]
    dropped: list[tuple[str, DropKind]] = [
        (drop.passage[0][0], drop.kind) for drop in coordinate_drops
    ]
    for entry in gold:
        if isinstance(entry, str):
            if entry in manifest:
                held.append(entry)
            else:
                dropped.append((entry, "absent"))
    return tuple(held), tuple(dropped)


def _figures(
    gold_passages: int, held: tuple[omission.GoldEntry, ...], dropped: tuple[tuple[str, DropKind], ...],
    ranked: tuple[Coordinates, ...], evidence: tuple[Coordinates, ...],
) -> _Figures:
    ranks = tuple(rank for entry in held if (rank := _first_match(ranked, entry)) is not None)
    passages = tuple(
        number for entry in held if (number := _first_match(evidence, entry)) is not None
    )
    return _Figures(
        gold_passages=gold_passages,
        held_gold_passages=len(held),
        dropped=dropped,
        least_rank=min(ranks, default=None),
        met_at_10=sum(rank <= RECALL_DEPTH_10 for rank in ranks),
        met_at_50=sum(rank <= RECALL_DEPTH for rank in ranks),
        met_in_pool=len(ranks),
        met_in_evidence=len(passages),
        least_passage_number=min(passages, default=None),
    )


def _measure(
    eval_set: LoadedSet, turns: Mapping[str, _Turn], generation: GenerationAccess, context: RunContext,
) -> tuple[dict[str, _Measurement], dict[str, str], Problem | None]:
    replies = {
        case_id: turn.retrieval for case_id, turn in turns.items()
        if turn.problem is None and turn.retrieval is not None
    }
    pools = {case_id: reply.chunk_ids for case_id, reply in replies.items()}
    if not pools:
        return {}, {}, None
    context.checkpoint()
    resolved = pool_coordinates.read_coordinates(generation.name, pools, context)
    if isinstance(resolved, Problem):
        return {}, dict.fromkeys(pools, "record-unreachable"), resolved

    ranked: dict[str, tuple[Coordinates, ...]] = {}
    problems: dict[str, str] = {}
    for case_id, entries in resolved.items():
        coordinates_at_rank = tuple(entry for entry in entries if entry is not None)
        if len(coordinates_at_rank) != len(entries):
            problems[case_id] = "pool-unresolved"
        else:
            ranked[case_id] = coordinates_at_rank
    must_cite = {signoff.case_id: signoff.must_cite for signoff in eval_set.signoffs}
    gold = {case_id: _gold(eval_set.cases_by_id[case_id], must_cite, case_id) for case_id in pools}
    source_ids = {_source_id(entry) for entries in gold.values() for entry in entries}
    context.checkpoint()
    manifest = golddrop_slice.read_manifest(generation.name, tuple(sorted(source_ids)), context)
    if isinstance(manifest, Problem):
        return {}, problems | dict.fromkeys(ranked, "record-unreachable"), manifest

    held_by_case = {case_id: _held_gold(gold[case_id], manifest) for case_id in ranked}
    scoped_gold = tuple(
        held for case_id, (held, _) in held_by_case.items() if replies[case_id].scope_courts is not None
    )
    courts_by_source: dict[str, str] = {}
    if scoped_gold:
        scoped_sources = {_source_id(entry) for held in scoped_gold for entry in held}
        context.checkpoint()
        courts = pool_coordinates.read_courts(generation.name, scoped_sources, context)
        if isinstance(courts, Problem):
            return {}, problems | dict.fromkeys(ranked, "record-unreachable"), courts
        courts_by_source = courts

    measurements: dict[str, _Measurement] = {}
    for case_id, ranking in ranked.items():
        context.checkpoint()
        reply = replies[case_id]
        held, dropped = held_by_case[case_id]
        by_chunk_id = dict(zip(reply.chunk_ids, ranking, strict=True))
        evidence = tuple(by_chunk_id[chunk_id] for chunk_id in turns[case_id].evidence)
        final_set = tuple(by_chunk_id[chunk_id] for chunk_id in reply.final_set_chunk_ids)
        counts = omission.count(
            held,
            (
                (by_chunk_id[chunk_id], chunk_id in reply.floor_dropped_chunk_ids)
                for chunk_id in reply.fused_chunk_ids
            ),
            final_set,
            depth=reply.stage2_depth, scope_courts=reply.scope_courts, courts_by_source=courts_by_source,
        )
        measurements[case_id] = _Measurement(
            _figures(len(gold[case_id]), held, dropped, ranking, evidence),
            omission.CaseCounts(
                case_id, counts, reply.stage2_depth,
                scoped=reply.scope_courts is not None, abstained=reply.support_level == "none",
            ),
            scope_out_of_corpus=bool(reply.scope_out_of_corpus),
            first_final_source_id=final_set[0][0] if final_set else None,
            held_source_ids=frozenset(_source_id(entry) for entry in held),
        )
    return measurements, problems, None


def _result(
    case_id: str, turn: _Turn, measurement: _Measurement | None, problem: str | None,
    *, reading: _Reading = _DEFAULT_READING, requires_complete: bool = False, unsigned: bool = False,
) -> CaseResult:
    metrics: dict[str, JSONValue] = {"unsigned": True} if unsigned else {"omission": None}
    passed = problem is None
    if problem is not None:
        metrics["problem"] = problem
        if turn.turn_state is not None:
            metrics["turn_state"] = turn.turn_state
    else:
        if not unsigned:
            assert measurement is not None
            figures = measurement.figures
            case_counts = measurement.omission
            metrics.update({
                "gold_passages": figures.gold_passages,
                "held_gold_passages": figures.held_gold_passages,
                "dropped": [{"source_id": source_id, "kind": kind} for source_id, kind in figures.dropped],
                "least_rank": figures.least_rank,
                "met_at_10": figures.met_at_10,
                "met_at_50": figures.met_at_50,
                "met_in_evidence": figures.met_in_evidence,
                "least_passage_number": figures.least_passage_number,
                "omission": omission.row_mapping(
                    case_counts.counts, depth=case_counts.depth, scoped=case_counts.scoped,
                    scope_out_of_corpus=measurement.scope_out_of_corpus, abstained=case_counts.abstained,
                ),
            })
        assert turn.retrieval is not None
        metrics.update(
            pool_size=len(turn.retrieval.chunk_ids), evidence_size=len(turn.evidence),
            end=turn.end, attempts=turn.attempts,
        )
    if not unsigned:
        case_passed, facts = reading.case_rule(turn, measurement if passed else None, requires_complete)
        passed = passed and case_passed
        metrics.update(facts)
    if turn.retrieval is not None and turn.retrieval.exemption is not None:
        metrics["exemption"] = turn.retrieval.exemption
    judge_field = (
        None if turn.grading is None else cast(Mapping[str, JSONValue], judge.render_judge(turn.grading))
    )
    return CaseResult(
        case_id, 1, "pass" if passed else "fail", metrics, judge=judge_field,
        latency_ms=turn.latency_ms, provenance_ref=turn.message_id,
    )


def thinking_budget_detail(budget: object) -> str:
    """The thinking arm's clause in the preconditions and slice report."""

    if budget == "off":
        return ", thinking off"
    return f", thinking budget {budget}" if type(budget) is int else ""


def _head(
    slice_name: str, selected: Selection, generation: GenerationAccess | None, context: RunContext,
    *, counted: int, has_held_out: bool, unsigned_run: int = 0,
) -> str:
    baseline = next(
        (word for word, overrides in baselines.BASELINES.items() if overrides == context.turn_overrides),
        "shipped",
    )
    target = "unavailable" if generation is None else f"{generation.name} ({generation.corpus_lockfile})"
    mode = "tuning run, " if context.tuning else ""
    unsigned = f"{unsigned_run} unsigned run" if context.unsigned else f"{len(selected.unsigned)} unsigned excluded"
    held_out = f"{len(selected.held_out)} held-out" if has_held_out else "no held-out list"
    budget = (context.turn_overrides or {}).get(THINKING_BUDGET)
    return (
        f"{slice_name}: {mode}{counted} counted, {len(selected.tuning)} tuning, "
        f"{held_out}, {unsigned}, "
        f"definition {DEFINITION_ID}, generation {target}, door {research_door.TURN_PATH}, "
        f"config hash {context.expected_config_hash or 'unavailable'}, baseline {baseline}{thinking_budget_detail(budget)}"
    )


def _grading_lines(
    prompt: judge.JudgePrompt, turns: Iterable[_Turn], *, stopped: int = 0,
) -> tuple[str, ...]:
    properties = cast(Mapping[str, Mapping[str, object]], prompt.schema["properties"])
    field, = properties.keys() - {"reason", "failure_modes"}
    vocabulary = cast(list[int] | list[str], properties[field]["enum"])
    grades: Counter[int | str] = Counter()
    ungraded: Counter[str] = Counter(problem=stopped)
    failures: Counter[str] = Counter()
    for turn in turns:
        grading = turn.grading
        if grading is None:
            if turn.problem is not None:
                reason = "problem"
            elif turn.end in _UNGRADED_ENDS:
                reason = cast(str, turn.end)
            else:
                reason = "no-reference"
            ungraded[reason] += 1
        elif grading.failure is not None:
            cause = grading.failure.code
            if cause == "schema-violation":
                _, _, path = grading.failure.detail.partition(" at ")
                if path:
                    cause = f"{cause} {path}"
            failures[cause] += 1
        else:
            assert grading.verdict is not None
            outcome = grading.verdict.document[field]
            assert isinstance(outcome, (int, str))
            grades[outcome] += 1

    grade_counts = ", ".join(
        f"{'grade ' if type(value) is int else ''}{value} {grades[value]}" for value in vocabulary
    )
    ungraded_counts = ", ".join(f"{reason} {ungraded[reason]}" for reason in _UNGRADED_REASONS)
    failure_counts = ", ".join(f"{cause} {count}" for cause, count in sorted(failures.items()))
    return (
        f"graded {grades.total()}: {grade_counts}",
        f"ungraded {ungraded.total()}: {ungraded_counts}",
        f"failed gradings {failures.total()}: {failure_counts or 'none'}",
    )


def _unsigned_line(results: tuple[CaseResult, ...]) -> str:
    completed = sum(result.verdict == "pass" for result in results)
    return f"unsigned: completed {completed}, failed {len(results) - completed}"


def _report(
    slice_name: str, head: str, turns: Mapping[str, _Turn], measurements: Mapping[str, _Measurement],
    problems: Mapping[str, str], read_problem: Problem | None, verdict: bool,
    *, reading_lines: tuple[str, ...], prompt: judge.JudgePrompt | None,
    unsigned_results: tuple[CaseResult, ...] | None,
) -> str:
    figures = {case_id: measurement.figures for case_id, measurement in measurements.items()}
    held = sum(case.held_gold_passages for case in figures.values())
    ends = Counter(turn.end for turn in turns.values() if turn.end is not None)
    end_counts = ", ".join(f"{word} {ends[word]}" for word in get_args(EndWord))
    failed_turns = " ".join(f"{case_id}={turn.problem}" for case_id, turn in turns.items() if turn.problem)
    unresolved = " ".join(f"{case_id}={code}" for case_id, code in problems.items() if code == "pool-unresolved")
    dropped = Counter(kind for case in figures.values() for _, kind in case.dropped)
    kinds = ", ".join(f"{kind} {dropped[kind]}" for kind in DROP_KINDS)
    dropped_cases = " ".join(case_id for case_id, case in figures.items() if not case.held_gold_passages)
    outside_evidence = " ".join(
        case_id for case_id, case in figures.items() if case.met_in_evidence < case.held_gold_passages
    )
    outside_pool = " ".join(
        case_id for case_id, case in figures.items() if case.met_in_pool < case.held_gold_passages
    )
    lines = [
        head,
        f"recall@{RECALL_DEPTH_10} {sum(case.met_at_10 for case in figures.values())}/{held}",
        f"recall@{RECALL_DEPTH} {sum(case.met_at_50 for case in figures.values())}/{held}",
        f"recall in evidence {sum(case.met_in_evidence for case in figures.values())}/{held}",
        f"answer ends: {end_counts}",
        *reading_lines,
        *omission.report_lines(measurement.omission for measurement in measurements.values()),
        omission.out_of_corpus_line(
            case_id for case_id, measurement in measurements.items() if measurement.scope_out_of_corpus
        ),
        f"failed turns: {failed_turns or 'none'}",
        f"unresolved pools: {unresolved or 'none'}",
        f"dropped gold {dropped.total()} ({kinds})",
        f"dropped cases: {dropped_cases or 'none'}",
        f"gold outside evidence: {outside_evidence or 'none'}",
        f"gold outside pool: {outside_pool or 'none'}",
    ]
    if read_problem is not None:
        unread = " ".join(case_id for case_id in turns if problems.get(case_id) == "record-unreachable")
        if unread:
            lines.append(f"record-unreachable cases: {unread}")
        lines.extend(report.failure_lines(read_problem.fix, f"record-unreachable: {read_problem.problem}"))
    if prompt is not None:
        lines.extend(_grading_lines(prompt, turns.values()))
    if unsigned_results is not None:
        lines.append(_unsigned_line(unsigned_results))
    lines.append(f"{slice_name}: {'pass' if verdict else 'fail'}")
    return "\n".join(lines) + "\n"


def _failed(
    slice_name: str, case_ids: tuple[str, ...], code: str, problem: Problem,
    *, head: str, reading: _Reading, prompt: judge.JudgePrompt | None,
    unsigned_results: tuple[CaseResult, ...] | None,
) -> SliceResult:
    """Fail every counted case and report the problem with its fix.

    ``unsigned_results`` is None for a run without ``--unsigned``; with it, the
    rows of any unsigned turns already sent are returned beside the failures.
    """

    _, facts = reading.case_rule(None, None, False)
    results = tuple(
        CaseResult(case_id, 1, "fail", {"omission": None, "problem": code, **facts}) for case_id in case_ids
    )
    grading = () if prompt is None else _grading_lines(prompt, (), stopped=len(case_ids))
    lines = (
        head,
        *report.failure_lines(problem.fix, f"{code}: {problem.problem}"),
        *grading,
        *(() if unsigned_results is None else (_unsigned_line(unsigned_results),)),
        f"{slice_name}: fail",
    )
    return SliceResult(False, "\n".join(lines) + "\n", results + (unsigned_results or ()))


def _run_unsigned(
    eval_set: LoadedSet, unsigned_ids: tuple[str, ...], generation: GenerationAccess,
    expected_hash: str, context: RunContext,
) -> tuple[CaseResult, ...] | None:
    """Send the unsigned turns a ``--unsigned`` run asks for, marked and ungraded."""

    if not context.unsigned:
        return None
    turns = _run_turns(eval_set, tuple(sorted(unsigned_ids)), generation, expected_hash, context, None)
    return tuple(_result(case_id, turn, None, turn.problem, unsigned=True) for case_id, turn in turns.items())


def _run(
    eval_set: LoadedSet, slice_name: str, context: RunContext, category: tuple[str, str], reading: _Reading,
) -> SliceResult:
    selected = select_cases(eval_set, slice_name)
    case_ids = tuple(sorted(tuning_cases(eval_set, slice_name) if context.tuning else selected.counted))
    generation = context.generation
    expected_hash = context.expected_config_hash
    prompt = None if context.judge_prompt_id is None else judge.PROMPT_REGISTRY[context.judge_prompt_id]
    has_held_out = any(
        (eval_set.cases_by_id[case_id].get("suite"), eval_set.cases_by_id[case_id].get("category")) == category
        for case_id in eval_set.held_out_ids
    )
    head = _head(slice_name, selected, generation, context, counted=len(case_ids), has_held_out=has_held_out)
    if generation is None:
        retry = report.command(f"eval run --slice {slice_name} --generation <name>")
        return _failed(slice_name, case_ids, "generation-unresolved", Problem(
            "the stores generation was not resolved",
            f"Run {retry} through the command's stores preconditions, then retry.",
        ), head=head, reading=reading, prompt=prompt, unsigned_results=() if context.unsigned else None)
    if expected_hash is None:
        return _failed(slice_name, case_ids, "config-differs", Problem(
            "the expected retrieval configuration hash was not prepared",
            f"Run the {slice_name} slice through the command's Research preconditions, then retry.",
        ), head=head, reading=reading, prompt=prompt, unsigned_results=() if context.unsigned else None)
    # A supplied set may list any case in the slice; one of another category would
    # take this category's verdict, so the run stops before its first turn.
    foreign_cases = tuple(
        case_id for case_id in sorted((*case_ids, *selected.unsigned))
        if (eval_set.cases_by_id[case_id].get("suite"), eval_set.cases_by_id[case_id].get("category"))
        != category
    )
    if foreign_cases:
        return _failed(slice_name, case_ids, "case-outside-category", Problem(
            f"selected cases outside {category[0]}/{category[1]}: {' '.join(foreign_cases)}",
            f"List only {category[0]}/{category[1]} cases in the set's {slice_name} slice, then retry.",
        ), head=head, reading=reading, prompt=prompt, unsigned_results=() if context.unsigned else None)
    if not case_ids:
        # The slice fails with no counted case, but the unsigned turns a run
        # asked for still run, so a harvest-only slice can be exercised.
        unsigned_results = _run_unsigned(eval_set, selected.unsigned, generation, expected_hash, context)
        if unsigned_results is not None:
            head = _head(
                slice_name, selected, generation, context, counted=0, has_held_out=has_held_out,
                unsigned_run=len(unsigned_results),
            )
        return _failed(slice_name, case_ids, "no-cases", Problem(
            "the slice has no counted cases",
            f"List an active, counted {category[0]}/{category[1]} case in the set's {slice_name} slice, then retry.",
        ), head=head, reading=reading, prompt=prompt, unsigned_results=unsigned_results)

    turns = _run_turns(eval_set, case_ids, generation, expected_hash, context, prompt)
    unsigned_results = _run_unsigned(eval_set, selected.unsigned, generation, expected_hash, context)
    if unsigned_results is not None:
        head = _head(
            slice_name, selected, generation, context, counted=len(case_ids), has_held_out=has_held_out,
            unsigned_run=len(unsigned_results),
        )
    measurements, problems, read_problem = _measure(eval_set, turns, generation, context)
    results = tuple(
        _result(
            case_id, turn, measurements.get(case_id), turn.problem or problems.get(case_id),
            reading=reading, requires_complete=prompt is not None,
        )
        for case_id, turn in turns.items()
    )
    verdict = all("problem" not in result.metrics for result in results)
    if reading.zero_tolerance:
        verdict = verdict and all(result.verdict == "pass" for result in results)
    reading_lines = () if reading.report_lines is None else reading.report_lines(results, turns, prompt)
    return SliceResult(
        verdict,
        _report(
            slice_name, head, turns, measurements, problems, read_problem, verdict,
            reading_lines=reading_lines, prompt=prompt, unsigned_results=unsigned_results,
        ),
        results + (unsigned_results or ()),
        gated_cases=len(results) if reading.zero_tolerance else None,
    )


def runner_for(category: tuple[str, str]) -> Callable[[LoadedSet, str, RunContext], SliceResult]:
    """Bind the Research question runner to one suite and category."""

    reading = _READINGS.get(category, _DEFAULT_READING)

    def run(eval_set: LoadedSet, slice_name: str, context: RunContext) -> SliceResult:
        return _run(eval_set, slice_name, context, category, reading)

    return run
