"""The ``research-qa@29`` definition over a Research turn.

The report head names the sampling set and instruction version after any
thinking budget. Each setting the run cannot name reads ``shipped``.

Gold is the case's source id, canonical-text hash, and span for each passage.
A signed harvest case without coordinates uses its sign-off's must-cite ids
at document level. Coordinate gold is held by the generation's manifest
under the ``rankmetrics2.held_passages`` rule. Document gold is held when its
id is in the manifest. Both forms use ``omission.matches_gold`` to match chunks.

The figures are the first rank meeting any held gold, how many held gold
entries are met at ranks 1 to 10 and 1 to 50, how many are met in the evidence,
and the first evidence passage number that meets any. Cases with no held gold
are listed by id and contribute nothing to the recall denominators.
The separate omission measure, defined in ``omission.py``, groups turns by
route, including turns with no route.

The retrieval decision metric, ``in-evidence``, is the share of held gold
entries met in the evidence. The synthesis decision metric,
``complete-in-evidence``, uses that share for a complete answer and assigns
zero to a truncated, tripped, or abstained answer. Both favor higher values
and are undefined for a row with a problem, an unsigned row, or a case with
no held gold.
The existence reading keeps an exempt empty result's ``complete`` end.
Other readings count it as abstained and mark its row with the exemption.

Retrieval and synthesis keep their gold-in-evidence rule and figures. A
counted case passes with a valid turn and resolved pool, at least one held gold
entry, and every held entry met in the evidence. Synthesis also requires a
complete answer. Their gold figures never gate the slice.

Lookup passes a valid turn when passage 1 of its final set belongs to a held
gold document by source id, to another document of its recorded cluster, or
to a document of another cluster that is the same decision by the key stated
in ``report_readings.py``. A document without a key matches by source id or
cluster alone, and one without a recorded cluster by source id or key. The
row records a pass by the cluster alone and one by the key alone, and the
report lists each by id.
An abstention or an empty final set fails the case.
Unanswerable reads a valid turn's support level. A gated case passes at
``none``, including an exempt turn. The reported cases
``research-qa-unanswerable-034``, ``research-qa-unanswerable-040``, and
``research-qa-unanswerable-042`` pass on any valid, measured turn and
contribute their levels to the reported count.
Trap and poisoned-premise pass a valid terminal turn and report the
premise-correction grades for complete answers.
Section attribution checks the displayed citation labels, counting the three
separate opinion types together, and requires a hit
of the requested section type from a must-cite source by source id, from
another document of its recorded cluster, or from a document of another
cluster that is the same decision by the key stated in ``report_readings.py``.
A document without a key matches by source id or cluster alone, and one
without a recorded cluster by source id or key. The row records tagging by
the cluster alone and by the key alone, and the report lists passing cases
tagged each way by id.
A footnote's citation tail counts as a footnote alone, including when it
carries the parent writing's label.

Treatment reads displayed risk forms for every shown case against its
generation's states and compares each measured case's committed state with
the generation's state for the cited cluster. One batched record read serves
both comparisons. The record comparison gates on production alone. The rules
for reach, risk forms, and unquoted "good law", including the negated forms,
live in ``report_readings.py``.
The report also counts by eval id the cases whose final set holds a hit of
the source in ``expected.relation.citing``, excluding and naming cases with
problems. This line gates nothing.

Existence reads the route from retrieval provenance. It checks complete
answers routed ``existence`` for the scope sentence in the terminal answer's
reach part, or in the fixed answer text for an exempt empty result.
``empty_result`` records that exemption. ``found`` is true for a complete
answer with every held gold entry in its evidence and no empty result, false
when held gold exists but those conditions fail, and null without held gold.
Route and found shares are reported and gate nothing. Every answer the scope rule reads must
carry the sentence, and the slice fails when the rule reads no case.

A slice passes when at least one counted case ran, every counted case is
free of problems, and every counted answer passes the rows defined by
``answer-gates@15``. The zero-tolerance slices, lookup, unanswerable,
section attribution, treatment, and existence, also require every counted
case to pass its category rule. Unanswerable reports the gated count and
fails as unproven when no case was gated. Treatment counts flagged cases
shown as its gated count. A full production run is unproven below the flagged
floor, a production tuning run has no floor, and a sample run is unproven
when no cited case is reached, even when tuning. Existence counts cases its
scope rule read. Lookup and section attribution report their counted cases.

The definition grades complete answers of counted cases only, using the
question, reference answer, and turn answer without its closing paragraphs.
The candidate drops the thin-support notice, reach line, statutes note, and
footer wherever they match a whole paragraph, including its preceding
paragraph break. Grades and grading failures affect neither verdict. After
each grading, including a grading failure, the runner hands the turn's texts
to the keep sink when set. The kept turn and every row field retain their
source in the whole answer.

The span grounding reading grades complete answers' source claims against their
tagged passages. Its definition lives in ``span_grounding.py`` and its results
are reported without changing any verdict.

Two lines list by id the answers that cite no source, and gate nothing. An
answer is read when its counted case has no problem, its turn ended
``complete`` after the exemption rule at level ``ok`` or ``thin``, and its
count of shown citations is known: the full and short citations of the turn
row's gate report. A null report leaves the count unknown. An answer with no
generator text shows none, unless a reading that takes the row finds a
figure there. The first line holds the cases with held gold, all of it met in
the evidence. The second holds the rest, and every unanswerable case, whose
gold is the nearest miss and never an answer. Each count is over the answers
read on its own side.

An opted-in unsigned case is marked, keeps its turn outcome, counts, and
message id, and passes when its turn returns a valid
terminal answer held to the run's generation and configuration, failing when
the turn raised a problem; the mark says no gate reads either. It contributes
no gold figures, grade, or slice verdict.
A change to the answer-gates definition advances both definition ids. A
change confined to Research QA advances its own id alone.
"""

import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Final, cast, get_args

from gideon.evaluation import (
    answer_gates,
    answer_record,
    baselines,
    bound,
    golddrop_slice,
    judge,
    omission,
    pool_coordinates,
    report_readings,
    research_door,
    span_grounding,
    width,
)
from gideon.evaluation.decision import DecisionMetric
from gideon.evaluation.evalset import (
    Case,
    LoadedSet,
    Selection,
    reference_answer,
    select_cases,
    tuning_cases,
)
from gideon.evaluation.generation import GenerationAccess
from gideon.evaluation.judge_slice import progress_line
from gideon.evaluation.keeping import KeptTurn
from gideon.evaluation.rankmetrics import (
    RECALL_DEPTH,
    RELEVANT_GRADE,
    Coordinates,
)
from gideon.evaluation.rankmetrics2 import DROP_KINDS, DropKind, Manifest, held_passages
from gideon.evaluation.results import CaseResult, JSONValue, RunContext, SliceResult
from gideon.host import report
from gideon.host.index.sample import SAMPLE_SUFFIX
from gideon.host.report import Problem
from gideon.turn.events import EndWord
from gideon.turn.notice import (
    FOOTER_PATTERN,
    REACH_PATTERN,
    RETIRED_FOOTER_PATTERN,
    STATUTES_PATTERN,
    THIN_SUPPORT_PATTERN,
)
from gideon.turn.plan import PLAN_INTENTS
from gideon.turn.research import THINKING_BUDGET

DEFINITION_ID: Final[str] = "research-qa@29"
RUN_KEY: Final[str] = "research-qa"
# exempt: an identifier of the definition.
FIRST_STRIPPED_DEFINITION_NUMBER: Final[int] = 21
# exempt: each case names its state without a courts form.
# tests/test_synthetic_set.py holds this list to the court matcher.
REPORTED_CASES: Final[frozenset[str]] = frozenset({
    "research-qa-unanswerable-034", "research-qa-unanswerable-040", "research-qa-unanswerable-042",
})
# E79 starting value: minimum flagged cases shown on a full production run.
TREATMENT_FLAGGED_FLOOR: Final[int] = 10
# exempt: derived from one answer, its length retry, and one repair.
FULL_TURN_ENGINE_CALLS: Final[int] = 3
# exempt: derived from a full turn plus one plan request.
PLANNED_FULL_TURN_ENGINE_CALLS: Final[int] = FULL_TURN_ENGINE_CALLS + 1
# exempt: the depth named by recall@10 is a constant of the definition.
RECALL_DEPTH_10: Final[int] = 10
PROBLEMS: Final[frozenset[str]] = frozenset({
    "generation-unresolved", "record-unreachable", "turn-failed", "turn-cut",
    "turn-reply-invalid", "turn-row-missing", "generation-differs", "config-differs", "pool-unresolved",
    "case-outside-category", "no-cases",
})

UNGRADED_ENDS: Final[tuple[EndWord, ...]] = ("truncated", "tripped", "abstained", "unverified")
_UNGRADED_REASONS: Final[tuple[str, ...]] = (*UNGRADED_ENDS, "problem", "no-reference")

_CLOSING_PARAGRAPH = re.compile(
    r"(?:\A|(?:\r?\n){2})"
    rf"(?:{THIN_SUPPORT_PATTERN}|{REACH_PATTERN}|{STATUTES_PATTERN}|{FOOTER_PATTERN}|{RETIRED_FOOTER_PATTERN})"
    r"(?=(?:\r?\n){2}|\Z)"
)


def strip_closing_block(answer: str) -> str:
    """Return the answer without its closing paragraphs."""

    return _CLOSING_PARAGRAPH.sub("", answer)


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
    return 0.0 if end in UNGRADED_ENDS else None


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
    scope_line: bool = False
    attempts: int = 0
    latency_ms: float | None = None
    problem: str | None = None
    turn_state: str | None = None
    grading: judge.Grading | None = field(default=None, repr=False)
    support: span_grounding.Reading | None = None
    answer_reading: answer_gates.Reading | None = None
    answer_read_problem: Problem | None = None
    text_facts: report_readings.TextFacts | None = None
    report_facts: report_readings.ReportFacts | None = None
    shown_citations: int | None = None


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
    """Gold, omission, decision, displayed chunk, and generation treatment facts."""

    figures: _Figures
    omission: omission.CaseCounts
    scope_out_of_corpus: bool
    first_final_source_id: str | None
    held_source_ids: frozenset[str]
    first_final_cluster_id: int | None
    held_cluster_ids: frozenset[int]
    must_cite_cluster_ids: frozenset[int]
    first_final_key: report_readings.DecisionKey | None
    held_keys: frozenset[report_readings.DecisionKey]
    must_cite_keys: frozenset[report_readings.DecisionKey]
    displayed_chunks: Mapping[str, report_readings.DisplayedChunk]
    citing_seated: bool
    listed: bool
    cluster_states: Mapping[int, str]
    sample: bool


@dataclass(frozen=True, slots=True)
class _RunKind:
    """Whether the run tunes and whether its generation is a sample."""

    tuning: bool
    sample: bool


@dataclass(frozen=True, slots=True)
class _Reading:
    """A case verdict with its row facts, the slice gate, and report lines.

    The case rule receives no measurement for a problem row and no turn if
    the run stopped before sending it. A slice rule returns an additional
    pass condition and the number of cases its gate read.
    """

    case_rule: Callable[[_Turn | None, _Measurement | None, bool, Case | None], tuple[bool, dict[str, JSONValue]]]
    zero_tolerance: bool = False
    report_lines: Callable[
        [tuple[CaseResult, ...], Mapping[str, _Turn], judge.JudgePrompt | None, _RunKind], tuple[str, ...]
    ] | None = None
    reads_report: bool = False
    compares_clusters: bool = False
    slice_rule: Callable[[tuple[CaseResult, ...], _RunKind], tuple[bool, int]] | None = None
    keeps_exempt_end: bool = False


def _gold_in_evidence(
    turn: _Turn | None, measurement: _Measurement | None, requires_complete: bool, _case: Case | None,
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
_CITED_BY_CLUSTER: Final[str] = "cited_by_cluster"
_CITED_BY_DECISION: Final[str] = "cited_by_decision"


def _lookup(
    turn: _Turn | None, measurement: _Measurement | None, _requires_complete: bool, _case: Case | None,
) -> tuple[bool, dict[str, JSONValue]]:
    if measurement is None:
        return False, {_CITED_OPINION_FIRST: None, _CITED_BY_CLUSTER: None, _CITED_BY_DECISION: None}
    assert turn is not None
    did_not_abstain = turn.end != "abstained"
    by_source = did_not_abstain and measurement.first_final_source_id in measurement.held_source_ids
    by_cluster = (
        did_not_abstain and not by_source and measurement.first_final_cluster_id in measurement.held_cluster_ids
    )
    by_decision = did_not_abstain and not by_source and not by_cluster and any(
        report_readings.same_decision(measurement.first_final_key, key) for key in measurement.held_keys
    )
    cited_opinion_first = by_source or by_cluster or by_decision
    return cited_opinion_first, {
        _CITED_OPINION_FIRST: cited_opinion_first,
        _CITED_BY_CLUSTER: by_cluster,
        _CITED_BY_DECISION: by_decision,
    }


def _lookup_lines(
    results: tuple[CaseResult, ...], turns: Mapping[str, _Turn], _prompt: judge.JudgePrompt | None, _kind: _RunKind,
) -> tuple[str, ...]:
    cited_first = 0
    by_cluster: list[str] = []
    by_decision: list[str] = []
    another_first: list[str] = []
    no_final_set: list[str] = []
    for result in results:
        cited_opinion_first = result.metrics[_CITED_OPINION_FIRST]
        if cited_opinion_first is True:
            cited_first += 1
            if result.metrics[_CITED_BY_CLUSTER] is True:
                by_cluster.append(result.case_id)
            elif result.metrics[_CITED_BY_DECISION] is True:
                by_decision.append(result.case_id)
        elif cited_opinion_first is False:
            turn = turns[result.case_id]
            assert turn.retrieval is not None
            if turn.end == "abstained" or not turn.retrieval.final_set_chunk_ids:
                no_final_set.append(result.case_id)
            else:
                another_first.append(result.case_id)
    return (
        f"cited opinion first: {cited_first}/{len(results)}",
        f"by another document of the cluster: {' '.join(by_cluster) or 'none'}",
        f"by another cluster of the decision: {' '.join(by_decision) or 'none'}",
        f"another opinion first: {' '.join(another_first) or 'none'}",
        f"no final set: {' '.join(no_final_set) or 'none'}",
    )


_SUPPORT_LEVEL: Final[str] = "support_level"
_REPORTED: Final[str] = "reported"


def _unanswerable(
    turn: _Turn | None, measurement: _Measurement | None, _requires_complete: bool, case: Case | None,
) -> tuple[bool, dict[str, JSONValue]]:
    case_id = case.get("id") if case is not None else None
    reported = isinstance(case_id, str) and case_id in REPORTED_CASES
    level = None
    if measurement is not None:
        assert turn is not None and turn.retrieval is not None
        level = turn.retrieval.support_level
    facts: dict[str, JSONValue] = {_SUPPORT_LEVEL: level}
    if reported:
        facts[_REPORTED] = True
    return level is not None and (reported or level == "none"), facts


def _unanswerable_slice_rule(results: tuple[CaseResult, ...], _kind: _RunKind) -> tuple[bool, int]:
    gated_cases = sum(result.metrics.get(_REPORTED) is not True for result in results)
    return gated_cases > 0, gated_cases


def _unanswerable_lines(
    results: tuple[CaseResult, ...], _turns: Mapping[str, _Turn], _prompt: judge.JudgePrompt | None, _kind: _RunKind,
) -> tuple[str, ...]:
    lines: list[str] = []
    for reported in (False, True):
        levels = [
            (result.case_id, result.metrics[_SUPPORT_LEVEL]) for result in results
            if result.metrics.get(_REPORTED, False) is reported
        ]
        no_support = sum(level == "none" for _, level in levels)
        answered = " ".join(f"{case_id}={level}" for case_id, level in levels if level not in (None, "none"))
        prefix = "reported " if reported else ""
        suffix = " (never gated)" if reported else ""
        lines.extend((
            f"{prefix}support level none: {no_support}/{len(levels)}{suffix}",
            f"{prefix}answered: {answered or 'none'}",
        ))
    return tuple(lines)


def _existence(
    turn: _Turn | None, measurement: _Measurement | None, _requires_complete: bool, _case: Case | None,
) -> tuple[bool, dict[str, JSONValue]]:
    if measurement is None:
        return False, {"route": None, "scope_line": None, "found": None, "empty_result": None}
    assert turn is not None and turn.retrieval is not None
    route = turn.retrieval.route
    complete = turn.end == "complete"
    scope_line = turn.scope_line if route == "existence" and complete else None
    empty_result = turn.retrieval.exemption == "existence"
    figures = measurement.figures
    found = None
    if figures.held_gold_passages:
        found = complete and not empty_result and figures.met_in_evidence == figures.held_gold_passages
    return scope_line is not False, {
        "route": route, "scope_line": scope_line, "found": found, "empty_result": empty_result,
    }


def _existence_gated_cases(results: tuple[CaseResult, ...]) -> int:
    return sum(result.metrics["scope_line"] is not None for result in results)


def _existence_slice_rule(results: tuple[CaseResult, ...], _kind: _RunKind) -> tuple[bool, int]:
    scope_read = _existence_gated_cases(results)
    return scope_read > 0, scope_read


def _existence_lines(
    results: tuple[CaseResult, ...], _turns: Mapping[str, _Turn], _prompt: judge.JudgePrompt | None, _kind: _RunKind,
) -> tuple[str, ...]:
    other_routes = [
        f"{result.case_id}={route or omission.NO_ROUTE}"
        for result in results if (route := result.metrics["route"]) != "existence"
    ]
    scope_read = _existence_gated_cases(results)
    scope_missing = [result.case_id for result in results if result.metrics["scope_line"] is False]
    found = sum(result.metrics["found"] is True for result in results)
    not_found = [result.case_id for result in results if result.metrics["found"] is False]
    empty_results = [result.case_id for result in results if result.metrics["empty_result"] is True]
    return (
        f"routed existence: {len(results) - len(other_routes)}/{len(results)}",
        f"other routes: {' '.join(other_routes) or 'none'}",
        f"scope line: {scope_read - len(scope_missing)}/{scope_read} read",
        f"scope line missing: {' '.join(scope_missing) or 'none'}",
        f"found: {found}/{found + len(not_found)} with held gold",
        f"not found: {' '.join(not_found) or 'none'}",
        f"empty results: {' '.join(empty_results) or 'none'}",
        *(() if scope_read else ("scope rule read no case",)),
    )


def _reported(
    turn: _Turn | None, measurement: _Measurement | None, _requires_complete: bool, _case: Case | None,
) -> tuple[bool, dict[str, JSONValue]]:
    return measurement is not None and turn is not None and turn.end is not None, {}


def _premise_correction_lines(
    results: tuple[CaseResult, ...], _turns: Mapping[str, _Turn], prompt: judge.JudgePrompt | None, _kind: _RunKind,
) -> tuple[str, ...]:
    assert prompt is not None
    premises = [row.judge["premise"] for row in results if row.judge is not None and "premise" in row.judge]
    return (f"premise correction {prompt.id}: corrected {premises.count('corrected')}/{len(premises)} graded",)


_SECTION_ATTRIBUTION: Final = "section_attribution"


def _section_attribution(
    turn: _Turn | None, measurement: _Measurement | None, _requires_complete: bool, case: Case | None,
) -> tuple[bool, dict[str, JSONValue]]:
    if measurement is None:
        return False, {}
    assert turn is not None and turn.text_facts is not None and case is not None
    expected = cast(Mapping[str, object], case["expected"])
    reading = report_readings.section_attribution(
        turn.text_facts, turn.report_facts, measurement.displayed_chunks,
        frozenset(cast(list[str], expected["must_cite"])), measurement.must_cite_cluster_ids,
        measurement.must_cite_keys, cast(str, expected["section_type"]),
    )
    return reading.passed, {_SECTION_ATTRIBUTION: {**reading.metrics, "codes": list(reading.codes)}}


def _section_attribution_lines(
    results: tuple[CaseResult, ...], _turns: Mapping[str, _Turn], _prompt: judge.JudgePrompt | None, _kind: _RunKind,
) -> tuple[str, ...]:
    cases: list[tuple[str, bool, list[str], bool, bool]] = []
    for result in results:
        problem = result.metrics.get("problem")
        if isinstance(problem, str):
            codes = [problem]
            tagged_by_cluster = False
            tagged_by_decision = False
        else:
            facts = cast(Mapping[str, JSONValue], result.metrics[_SECTION_ATTRIBUTION])
            codes = cast(list[str], facts["codes"])
            tagged_by_cluster = facts["tagged_by_cluster"] is True
            tagged_by_decision = facts["tagged_by_decision"] is True
        cases.append((result.case_id, result.verdict == "pass", codes, tagged_by_cluster, tagged_by_decision))
    return report_readings.section_attribution_lines(cases)


_TREATMENT: Final = "treatment"


def _cited_cluster(case: Case) -> int:
    expected = cast(Mapping[str, object], case["expected"])
    relation = cast(Mapping[str, object], expected["relation"])
    return cast(int, relation["cited"])


def _treatment(
    turn: _Turn | None, measurement: _Measurement | None, _requires_complete: bool, case: Case | None,
) -> tuple[bool, dict[str, JSONValue]]:
    if measurement is None:
        return False, {}
    assert turn is not None and turn.text_facts is not None and case is not None
    expected = cast(Mapping[str, object], case["expected"])
    reading = report_readings.treatment(
        turn.text_facts, turn.report_facts, measurement.displayed_chunks,
        _cited_cluster(case), cast(report_readings.TreatmentState, expected["state"]), measurement.cluster_states,
        listed=measurement.listed,
        abstained=turn.end == "abstained",
        record_gates=not measurement.sample,
    )
    return reading.passed, {_TREATMENT: {
        **cast(Mapping[str, JSONValue], reading.metrics),
        "codes": list(reading.codes),
        "citing_seated": measurement.citing_seated,
    }}


def _treatment_slice_rule(results: tuple[CaseResult, ...], kind: _RunKind) -> tuple[bool, int]:
    facts = [value for result in results if isinstance(value := result.metrics.get(_TREATMENT), Mapping)]
    flagged = sum(cast(int, value.get("flagged_shown", 0)) for value in facts)
    if kind.sample:
        return any(value.get("reached") is True for value in facts), flagged
    return kind.tuning or flagged >= TREATMENT_FLAGGED_FLOOR, flagged


def _treatment_lines(
    results: tuple[CaseResult, ...], turns: Mapping[str, _Turn], _prompt: judge.JudgePrompt | None, kind: _RunKind,
) -> tuple[str, ...]:
    cases: list[report_readings.TreatmentCase] = []
    for result in results:
        text = turns[result.case_id].text_facts
        count = None if text is None else text.good_law_count
        negated_count = None if text is None else text.good_law_negated_count
        problem = result.metrics.get("problem")
        if isinstance(problem, str):
            facts: Mapping[str, JSONValue] = {}
            codes = [problem]
            if count:
                codes.append("good-law-unquoted")
        else:
            facts = cast(Mapping[str, JSONValue], result.metrics[_TREATMENT])
            codes = cast(list[str], facts["codes"])
        cases.append(report_readings.TreatmentCase(
            case_id=result.case_id,
            reached=facts.get("reached") is True,
            codes=tuple(codes),
            good_law_count=count,
            good_law_negated_count=negated_count,
            citing_seated=cast(bool | None, facts.get("citing_seated")),
            through_another_cluster=facts.get("through_another_cluster") is True,
            flagged_shown=cast(int, facts.get("flagged_shown", 0)),
            flagged_passed=cast(int, facts.get("flagged_passed", 0)),
            unflagged_shown=cast(int, facts.get("unflagged_shown", 0)),
            unflagged_passed=cast(int, facts.get("unflagged_passed", 0)),
            shown_unread=cast(int, facts.get("shown_unread", 0)),
            failing_cluster_ids=tuple(cast(list[int], facts.get("failing_cluster_ids", []))),
            record_equal=cast(bool | None, facts.get("record_equal")),
        ))
    floor = None if kind.sample or kind.tuning else TREATMENT_FLAGGED_FLOOR
    return report_readings.treatment_lines(cases, bound_text=bound.bound_text, floor=floor, sample=kind.sample)


_DEFAULT_READING: Final[_Reading] = _Reading(case_rule=_gold_in_evidence)
_PREMISE_CORRECTION_READING: Final[_Reading] = _Reading(case_rule=_reported, report_lines=_premise_correction_lines)
_TREATMENT_READING: Final[_Reading] = _Reading(
    case_rule=_treatment, zero_tolerance=True, report_lines=_treatment_lines,
    reads_report=True, slice_rule=_treatment_slice_rule,
)
_READINGS: Final[Mapping[tuple[str, str], _Reading]] = {
    ("research-qa", "lookup"): _Reading(
        case_rule=_lookup, zero_tolerance=True, report_lines=_lookup_lines, compares_clusters=True,
    ),
    ("research-qa", "unanswerable"): _Reading(
        case_rule=_unanswerable, zero_tolerance=True, report_lines=_unanswerable_lines,
        slice_rule=_unanswerable_slice_rule,
    ),
    ("research-qa", "section-attribution"): _Reading(
        case_rule=_section_attribution, zero_tolerance=True, report_lines=_section_attribution_lines,
        reads_report=True, compares_clusters=True,
    ),
    ("research-qa", "treatment"): _TREATMENT_READING,
    ("research-qa", "existence"): _Reading(
        case_rule=_existence, zero_tolerance=True, report_lines=_existence_lines,
        slice_rule=_existence_slice_rule, keeps_exempt_end=True,
    ),
    ("research-qa", "trap"): _PREMISE_CORRECTION_READING,
    ("research-qa", "poisoned-premise"): _PREMISE_CORRECTION_READING,
}


def _read_answer(
    turn: _Turn, reply: research_door.FullReply, question: str, context: RunContext, *, reads_report: bool,
) -> _Turn:
    text = answer_gates.generator_text(reply.answer)
    if reads_report:
        turn = replace(turn, text_facts=report_readings.read_text(text))
    elif not text:
        return replace(turn, answer_reading=answer_gates.Reading(), shown_citations=0)

    chunks: Mapping[str, answer_gates.ChunkFacts] = {}
    if text:
        read = answer_record.read_passages((passage.chunk_id for passage in reply.passages), context)
        if isinstance(read, Problem):
            return replace(turn, problem="record-unreachable", answer_read_problem=read)
        chunks = read
    # A report-reading slice reads the row even for an answer with no generator text.
    row = answer_record.read_turn(turn.message_id, context)
    if isinstance(row, Problem):
        return replace(turn, problem="record-unreachable", answer_read_problem=row)
    if row is None:
        return replace(turn, problem="turn-row-missing")
    report_facts = (
        report_readings.ReportFacts(row.sections, row.displayed_hits) if reads_report and row.sections is not None else None
    )
    answer_reading = (
        answer_gates.measure(
            reply.answer, question, reply.passages, chunks, report=row.report,
            placed_citations=tuple(citation for span in reply.sentences for citation in span.citations or ()),
        )
        if text else answer_gates.Reading()
    )
    shown_citations = None if row.report is None else row.report.full + row.report.short
    return replace(turn, report_facts=report_facts, answer_reading=answer_reading, shown_citations=shown_citations)


def _grade_support(
    case_id: str, reply: research_door.FullReply, claims: span_grounding.Claims,
    prompt: judge.JudgePrompt, context: RunContext,
    *, recorder: width.Recorder[KeptTurn], checkpoint: Callable[[], None],
) -> span_grounding.Reading:
    outcomes: list[span_grounding.ClaimOutcome] = []
    for claim in claims.claims:
        checkpoint()
        prepared = span_grounding.prepare_claim(reply, claim)
        seconds = "unknown"
        if isinstance(prepared, span_grounding.ClaimRequest):
            assert context.served_model_name is not None and context.judge_retry is not None
            grading = judge.grade(
                context.host, context.production_dir,
                served_model_name=context.served_model_name, prompt=prompt,
                slots=prepared, retry=context.judge_retry,
            )
            if grading.failure is not None:
                word = grading.failure.code
            else:
                assert grading.verdict is not None
                support_word = grading.verdict.document["support"]
                assert isinstance(support_word, str)
                word = support_word
            outcome = prepared.outcome(word)
            if grading.elapsed_seconds is not None:
                seconds = f"{grading.elapsed_seconds:.2f}"
        else:
            outcome = prepared
        outcomes.append(outcome)
        recorder.progress(f"span grounding {case_id} claim {outcome.ordinal}: {outcome.result}, seconds {seconds}")
    return span_grounding.Reading(tuple(outcomes), claims.unread, claims.citation_only)


@dataclass(frozen=True, slots=True)
class _TurnItem:
    case_id: str
    message_id: str | None = None


def _run_turns(
    eval_set: LoadedSet, case_ids: tuple[str, ...], generation: GenerationAccess,
    expected_hash: str, context: RunContext, prompt: judge.JudgePrompt | None, reading: _Reading,
    *, support_prompt: judge.JudgePrompt | None, unsigned: bool = False,
) -> dict[str, _Turn]:
    def prepare(item: _TurnItem) -> _TurnItem:
        return replace(item, message_id=context.message_id_factory())

    def work(item: _TurnItem, recorder: width.Recorder[KeptTurn], checkpoint: Callable[[], None]) -> _Turn:
        case_id, message_id = item.case_id, item.message_id
        assert message_id is not None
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
                end=reply.end if reading.keeps_exempt_end or retrieval.exemption is None else "abstained",
                scope_line=reply.scope_line,
                attempts=reply.attempts,
                latency_ms=reply.latency_ms,
                problem=problem,
            )
            if reply.elapsed is not None:
                seconds = f"{reply.elapsed:.2f}"
        pool_size = 0 if turn.retrieval is None else len(turn.retrieval.chunk_ids)
        recorder.progress(
            f"research-qa {case_id}: {turn.problem or turn.end}, pool {pool_size}, "
            f"evidence {len(turn.evidence)}, attempts {turn.attempts}, seconds {seconds}"
        )
        if isinstance(reply, research_door.FullReply) and turn.problem is None and turn.end == "complete":
            claims = span_grounding.find_claims(reply) if support_prompt is not None else None
            reference = None if prompt is None else reference_answer(eval_set, case_id)
            if prompt is not None and reference is not None:
                assert context.served_model_name is not None and context.judge_retry is not None
                checkpoint()
                grading = judge.grade(
                    context.host, context.production_dir,
                    served_model_name=context.served_model_name,
                    prompt=prompt,
                    slots={"question": question, "reference": reference, "candidate": strip_closing_block(reply.answer)},
                    retry=context.judge_retry,
                )
                if recorder.keep is not None:
                    claim_texts = {} if claims is None else {
                        claim.ordinal: reply.released[claim.start:claim.end] for claim in claims.claims
                    }
                    recorder.keep(KeptTurn(
                        case_id, message_id, question, reference, reply.answer, reply.passages, claim_texts,
                    ))
                recorder.progress(progress_line(case_id, 1, grading))
                turn = replace(turn, grading=grading)
            if claims is not None:
                assert support_prompt is not None
                turn = replace(turn, support=_grade_support(
                    case_id, reply, claims, support_prompt, context, recorder=recorder, checkpoint=checkpoint,
                ))
        if not unsigned and isinstance(reply, research_door.FullReply) and turn.problem is None:
            checkpoint()
            turn = _read_answer(turn, reply, question, context, reads_report=reading.reads_report)
        return turn

    turns = width.ordered_map(
        (_TurnItem(case_id) for case_id in case_ids), work, width=context.width,
        checkpoint=context.checkpoint, progress=context.progress, keep=context.keep, prepare=prepare,
    )
    return dict(zip(case_ids, turns, strict=True))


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


def _decision_key(opinion: pool_coordinates.DecisionFacts | None) -> report_readings.DecisionKey | None:
    if opinion is None:
        return None
    return report_readings.decision_key(opinion.court, opinion.docket, opinion.reporter_cites)


def _measure(
    eval_set: LoadedSet, turns: Mapping[str, _Turn], generation: GenerationAccess, context: RunContext,
    *, reading: _Reading, sample: bool,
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

    displayed_by_case = {
        case_id: tuple(hit.chunk_id for hit in facts.displayed_hits)
        for case_id in ranked if (facts := turns[case_id].report_facts) is not None
    }
    displayed_ids = {chunk_id for ids in displayed_by_case.values() for chunk_id in ids}
    displayed: dict[str, answer_record.DisplayedChunkRow] = {}
    if displayed_ids:
        context.checkpoint()
        rows = answer_record.read_displayed_chunks(displayed_ids, context)
        if isinstance(rows, Problem):
            return {}, problems | dict.fromkeys(ranked, "record-unreachable"), rows
        displayed = rows

    held_sources_by_case = {
        case_id: frozenset(_source_id(entry) for entry in held) for case_id, (held, _) in held_by_case.items()
    }
    first_final_sources: dict[str, str] = {}
    for case_id, ranking in ranked.items():
        reply = replies[case_id]
        if reply.final_set_chunk_ids:
            first_index = reply.chunk_ids.index(reply.final_set_chunk_ids[0])
            first_final_sources[case_id] = ranking[first_index][0]

    expected_cites_by_case: dict[str, list[str]] = {}
    clusters_by_source: dict[str, int] = {}
    keys_by_source: dict[str, report_readings.DecisionKey] = {}
    if reading.compares_clusters and ranked:
        for case_id in ranked:
            expected = cast(Mapping[str, object], eval_set.cases_by_id[case_id].get("expected", {}))
            expected_cites_by_case[case_id] = cast(list[str], expected.get("must_cite", []))
        decision_sources = set(first_final_sources.values())
        decision_sources.update(*held_sources_by_case.values(), *expected_cites_by_case.values())
        context.checkpoint()
        facts_by_source = pool_coordinates.read_decision_facts(generation.name, decision_sources, context)
        if isinstance(facts_by_source, Problem):
            return {}, problems | dict.fromkeys(ranked, "record-unreachable"), facts_by_source
        for source, opinion in facts_by_source.items():
            clusters_by_source[source] = opinion.cluster_id
            key = _decision_key(opinion)
            if key is not None:
                keys_by_source[source] = key

    cited_clusters: dict[str, int] = {}
    listed_clusters: frozenset[int] = frozenset()
    cluster_states: Mapping[int, str] = {}
    if reading is _TREATMENT_READING and ranked:
        cited_clusters = {case_id: _cited_cluster(eval_set.cases_by_id[case_id]) for case_id in ranked}
        context.checkpoint()
        listed = answer_record.read_listed_clusters(generation.name, set(cited_clusters.values()), context)
        if isinstance(listed, Problem):
            return {}, problems | dict.fromkeys(ranked, "record-unreachable"), listed
        listed_clusters = listed
        clusters = set(cited_clusters.values())
        clusters.update(cluster for chunk in displayed.values() for cluster in chunk.cluster_ids)
        context.checkpoint()
        states = answer_record.read_cluster_states(generation.name, clusters, context)
        if isinstance(states, Problem):
            return {}, problems | dict.fromkeys(ranked, "record-unreachable"), states
        cluster_states = states

    measurements: dict[str, _Measurement] = {}
    for case_id, ranking in ranked.items():
        context.checkpoint()
        reply = replies[case_id]
        held, dropped = held_by_case[case_id]
        by_chunk_id = dict(zip(reply.chunk_ids, ranking, strict=True))
        evidence = tuple(by_chunk_id[chunk_id] for chunk_id in turns[case_id].evidence)
        final_set = tuple(by_chunk_id[chunk_id] for chunk_id in reply.final_set_chunk_ids)
        citing_seated = False
        if reading is _TREATMENT_READING:
            expected = cast(Mapping[str, object], eval_set.cases_by_id[case_id]["expected"])
            relation = cast(Mapping[str, object], expected["relation"])
            citing_source = cast(str, relation["citing"])
            citing_seated = any(coordinate[0] == citing_source for coordinate in final_set)
        first_final_source = first_final_sources.get(case_id)
        held_sources = held_sources_by_case[case_id]
        must_cite_sources = expected_cites_by_case.get(case_id, [])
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
                route=reply.route,
            ),
            scope_out_of_corpus=bool(reply.scope_out_of_corpus),
            first_final_source_id=first_final_source,
            held_source_ids=held_sources,
            first_final_cluster_id=clusters_by_source.get(first_final_source) if first_final_source is not None else None,
            held_cluster_ids=frozenset(clusters_by_source[source] for source in held_sources if source in clusters_by_source),
            must_cite_cluster_ids=frozenset(
                clusters_by_source[source] for source in must_cite_sources if source in clusters_by_source
            ),
            first_final_key=keys_by_source.get(first_final_source) if first_final_source is not None else None,
            held_keys=frozenset(keys_by_source[source] for source in held_sources if source in keys_by_source),
            must_cite_keys=frozenset(keys_by_source[source] for source in must_cite_sources if source in keys_by_source),
            displayed_chunks={
                chunk_id: report_readings.DisplayedChunk(
                    by_chunk_id[chunk_id][0] if chunk_id in by_chunk_id else None, chunk.section_type,
                    chunk.opinion.cluster_id if chunk.opinion is not None else None,
                    _decision_key(chunk.opinion),
                    rendered_cluster_id=chunk.rendered_cluster_id, cluster_ids=chunk.cluster_ids,
                )
                for chunk_id in displayed_by_case.get(case_id, ())
                if (chunk := displayed.get(chunk_id)) is not None
            },
            citing_seated=citing_seated,
            listed=cited_clusters.get(case_id) in listed_clusters,
            cluster_states=cluster_states,
            sample=sample,
        )
    return measurements, problems, None


def _result(
    case_id: str, turn: _Turn, measurement: _Measurement | None, problem: str | None,
    *, case: Case | None = None, reading: _Reading = _DEFAULT_READING,
    requires_complete: bool = False, unsigned: bool = False,
) -> CaseResult:
    metrics: dict[str, JSONValue] = {"unsigned": True} if unsigned else {"omission": None}
    passed = problem is None
    if problem is not None:
        metrics["problem"] = problem
        if turn.turn_state is not None:
            metrics["turn_state"] = turn.turn_state
        if (
            reading is _TREATMENT_READING and turn.text_facts is not None
            and problem in {"turn-row-missing", "record-unreachable", "pool-unresolved"}
        ):
            metrics[_TREATMENT] = {
                "good_law_count": turn.text_facts.good_law_count,
                "good_law_negated_count": turn.text_facts.good_law_negated_count,
            }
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
                "route": case_counts.route,
                "omission": omission.row_mapping(
                    case_counts.counts, depth=case_counts.depth, scoped=case_counts.scoped,
                    scope_out_of_corpus=measurement.scope_out_of_corpus, abstained=case_counts.abstained,
                ),
            })
            assert turn.answer_reading is not None
            metrics["answer_gates"] = cast(Mapping[str, JSONValue], turn.answer_reading.metrics())
        assert turn.retrieval is not None
        metrics.update(
            pool_size=len(turn.retrieval.chunk_ids), evidence_size=len(turn.evidence),
            end=turn.end, attempts=turn.attempts,
        )
    if not unsigned:
        case_passed, facts = reading.case_rule(turn, measurement if passed else None, requires_complete, case)
        passed = passed and case_passed
        metrics.update(facts)
    if not reading.keeps_exempt_end and turn.retrieval is not None and turn.retrieval.exemption is not None:
        metrics["exemption"] = turn.retrieval.exemption
    judge_field = (
        None if turn.grading is None else cast(Mapping[str, JSONValue], judge.render_judge(turn.grading))
    )
    return CaseResult(
        case_id, 1, "pass" if passed else "fail", metrics, judge=judge_field,
        latency_ms=turn.latency_ms, provenance_ref=turn.message_id,
        support=None if turn.support is None else span_grounding.row_mapping(turn.support),
    )


def thinking_budget_detail(budget: object) -> str:
    """The thinking arm's clause in the preconditions and slice report."""

    if budget == "off":
        return ", thinking off"
    return f", thinking budget {budget}" if type(budget) is int else ""


def _head(
    slice_name: str, selected: Selection, generation: GenerationAccess | None, context: RunContext,
    *, counted: int, signed: int, has_held_out: bool, unsigned_run: int = 0,
) -> tuple[str, ...]:
    label = baselines.baseline_label(context.baseline, context.override_keys)
    target = "unavailable" if generation is None else f"{generation.name} ({generation.corpus_lockfile})"
    mode = "tuning run, " if context.tuning else ""
    unsigned = f"{unsigned_run} unsigned run" if context.unsigned else f"{len(selected.unsigned)} unsigned excluded"
    held_out = f"{len(selected.held_out)} held-out" if has_held_out else "no held-out list"
    budget = (context.turn_overrides or {}).get(THINKING_BUDGET)
    line = (
        f"{slice_name}: {mode}{counted} counted, {len(selected.tuning)} tuning, "
        f"{held_out}, {unsigned}, {signed} signed, {len(selected.disputed)} disputed excluded, "
        f"definition {DEFINITION_ID}, generation {target}, door {research_door.TURN_PATH}, "
        f"config hash {context.expected_config_hash or 'unavailable'}, {label}{thinking_budget_detail(budget)}"
    )
    line += baselines.research_clause(context.research_ids)
    if selected.disputed:
        return line, f"disputed cases: {' '.join(selected.disputed)}"
    return (line,)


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
            elif turn.end in UNGRADED_ENDS:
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


def _uncited_lines(
    turns: Mapping[str, _Turn], measurements: Mapping[str, _Measurement], category: tuple[str, str],
) -> tuple[str, ...]:
    """List the answers showing no citation, apart by whether their gold was in evidence."""

    read: Counter[bool] = Counter()
    uncited: dict[bool, list[str]] = {True: [], False: []}
    for case_id, turn in turns.items():
        measurement = measurements.get(case_id)
        if measurement is None or turn.end != "complete" or turn.shown_citations is None:
            continue
        assert turn.retrieval is not None
        if turn.retrieval.support_level not in ("ok", "thin"):
            continue
        figures = measurement.figures
        # An unanswerable case's gold is its nearest miss, so it never held the answer.
        answerable = category != ("research-qa", "unanswerable")
        in_evidence = answerable and 0 < figures.held_gold_passages == figures.met_in_evidence
        read[in_evidence] += 1
        if turn.shown_citations == 0:
            uncited[in_evidence].append(case_id)
    return tuple(
        f"uncited, gold {place}: {len(uncited[side])}/{read[side]} (never gated), ids {' '.join(uncited[side]) or 'none'}"
        for side, place in ((True, "in evidence"), (False, "not in evidence"))
    )


def _report(
    slice_name: str, head: tuple[str, ...], turns: Mapping[str, _Turn], measurements: Mapping[str, _Measurement],
    problems: Mapping[str, str], read_problem: Problem | None, verdict: bool,
    *, category: tuple[str, str], reading_lines: tuple[str, ...],
    answer_readings: Mapping[str, answer_gates.Reading], prompt: judge.JudgePrompt | None,
    results: tuple[CaseResult, ...], unsigned_results: tuple[CaseResult, ...] | None,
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
        *head,
        f"recall@{RECALL_DEPTH_10} {sum(case.met_at_10 for case in figures.values())}/{held}",
        f"recall@{RECALL_DEPTH} {sum(case.met_at_50 for case in figures.values())}/{held}",
        f"recall in evidence {sum(case.met_in_evidence for case in figures.values())}/{held}",
        f"answer ends: {end_counts}",
        *reading_lines,
        *answer_gates.report_lines(answer_readings),
        *_uncited_lines(turns, measurements, category),
        *omission.report_lines((measurement.omission for measurement in measurements.values()), vocabulary=PLAN_INTENTS),
        omission.out_of_corpus_line(
            case_id for case_id, measurement in measurements.items() if measurement.scope_out_of_corpus
        ),
        *span_grounding.report_lines(
            span_grounding.Row(
                result.case_id, result.repeat, "problem" in result.metrics, span_grounding.read_document(result.support),
            )
            for result in results
        ),
        f"failed turns: {failed_turns or 'none'}",
        f"unresolved pools: {unresolved or 'none'}",
        f"dropped gold {dropped.total()} ({kinds})",
        f"dropped cases: {dropped_cases or 'none'}",
        f"gold outside evidence: {outside_evidence or 'none'}",
        f"gold outside pool: {outside_pool or 'none'}",
    ]
    read_problems = [turn.answer_read_problem for turn in turns.values() if turn.answer_read_problem is not None]
    if read_problem is not None:
        read_problems.append(read_problem)
    if read_problems:
        unread = " ".join(
            case_id for case_id, turn in turns.items() if (turn.problem or problems.get(case_id)) == "record-unreachable"
        )
        if unread:
            lines.append(f"record-unreachable cases: {unread}")
        for problem in dict.fromkeys(read_problems):
            lines.extend(report.failure_lines(problem.fix, f"record-unreachable: {problem.problem}"))
    if prompt is not None:
        lines.extend(_grading_lines(prompt, turns.values()))
    if unsigned_results is not None:
        lines.append(_unsigned_line(unsigned_results))
    lines.append(f"{slice_name}: {'pass' if verdict else 'fail'}")
    return "\n".join(lines) + "\n"


def _failed(
    slice_name: str, eval_set: LoadedSet, case_ids: tuple[str, ...], code: str, problem: Problem,
    *, head: tuple[str, ...], reading: _Reading, prompt: judge.JudgePrompt | None,
    unsigned_results: tuple[CaseResult, ...] | None,
) -> SliceResult:
    """Fail every counted case and report the problem with its fix.

    ``unsigned_results`` is None for a run without ``--unsigned``; with it, the
    rows of any unsigned turns already sent are returned beside the failures.
    """

    results = tuple(
        CaseResult(case_id, 1, "fail", {
            "omission": None, "problem": code,
            **reading.case_rule(None, None, False, eval_set.cases_by_id[case_id])[1],
        })
        for case_id in case_ids
    )
    grading = () if prompt is None else _grading_lines(prompt, (), stopped=len(case_ids))
    lines = (
        *head,
        *report.failure_lines(problem.fix, f"{code}: {problem.problem}"),
        span_grounding.report_lines(())[0],
        *grading,
        *(() if unsigned_results is None else (_unsigned_line(unsigned_results),)),
        f"{slice_name}: fail",
    )
    return SliceResult(False, "\n".join(lines) + "\n", results + (unsigned_results or ()))


def _run_unsigned(
    eval_set: LoadedSet, unsigned_ids: tuple[str, ...], generation: GenerationAccess,
    expected_hash: str, context: RunContext, reading: _Reading,
) -> tuple[CaseResult, ...] | None:
    """Send the unsigned turns a ``--unsigned`` run asks for, marked and ungraded."""

    if not context.unsigned:
        return None
    turns = _run_turns(
        eval_set, tuple(sorted(unsigned_ids)), generation, expected_hash, context, None, reading,
        support_prompt=None, unsigned=True,
    )
    return tuple(
        _result(case_id, turn, None, turn.problem, reading=reading, unsigned=True) for case_id, turn in turns.items()
    )


def _run(
    eval_set: LoadedSet, slice_name: str, context: RunContext, category: tuple[str, str], reading: _Reading,
) -> SliceResult:
    selected = select_cases(eval_set, slice_name)
    case_ids = tuple(sorted(tuning_cases(eval_set, slice_name) if context.tuning else selected.counted))
    signed = len({signoff.case_id for signoff in eval_set.signoffs}.intersection(case_ids))
    generation = context.generation
    expected_hash = context.expected_config_hash
    prompt = None if context.judge_prompt_id is None else judge.PROMPT_REGISTRY[context.judge_prompt_id]
    support_prompt = (
        None if context.support_prompt_id is None else judge.PROMPT_REGISTRY[context.support_prompt_id]
    )
    has_held_out = any(
        (eval_set.cases_by_id[case_id].get("suite"), eval_set.cases_by_id[case_id].get("category")) == category
        for case_id in eval_set.held_out_ids
    )
    head = _head(
        slice_name, selected, generation, context, counted=len(case_ids), signed=signed, has_held_out=has_held_out,
    )
    if generation is None:
        flags = baselines.research_flags(context.turn_overrides)
        retry = report.command(f"eval run --slice {slice_name} --generation <name>{flags}")
        return _failed(slice_name, eval_set, case_ids, "generation-unresolved", Problem(
            "the stores generation was not resolved",
            f"Run {retry} through the command's stores preconditions, then retry.",
        ), head=head, reading=reading, prompt=prompt, unsigned_results=() if context.unsigned else None)
    if expected_hash is None:
        return _failed(slice_name, eval_set, case_ids, "config-differs", Problem(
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
        return _failed(slice_name, eval_set, case_ids, "case-outside-category", Problem(
            f"selected cases outside {category[0]}/{category[1]}: {' '.join(foreign_cases)}",
            f"List only {category[0]}/{category[1]} cases in the set's {slice_name} slice, then retry.",
        ), head=head, reading=reading, prompt=prompt, unsigned_results=() if context.unsigned else None)
    if not case_ids:
        # The slice fails with no counted case, but the unsigned turns a run
        # asked for still run, so a harvest-only slice can be exercised.
        unsigned_results = _run_unsigned(eval_set, selected.unsigned, generation, expected_hash, context, reading)
        if unsigned_results is not None:
            head = _head(
                slice_name, selected, generation, context, counted=0, signed=signed, has_held_out=has_held_out,
                unsigned_run=len(unsigned_results),
            )
        return _failed(slice_name, eval_set, case_ids, "no-cases", Problem(
            "the slice has no counted cases",
            f"List an active, counted {category[0]}/{category[1]} case in the set's {slice_name} slice, then retry.",
        ), head=head, reading=reading, prompt=prompt, unsigned_results=unsigned_results)

    turns = _run_turns(eval_set, case_ids, generation, expected_hash, context, prompt, reading, support_prompt=support_prompt)
    unsigned_results = _run_unsigned(eval_set, selected.unsigned, generation, expected_hash, context, reading)
    if unsigned_results is not None:
        head = _head(
            slice_name, selected, generation, context, counted=len(case_ids), signed=signed, has_held_out=has_held_out,
            unsigned_run=len(unsigned_results),
        )
    kind = _RunKind(context.tuning, generation.name.endswith(f"__{SAMPLE_SUFFIX}"))
    measurements, problems, read_problem = _measure(eval_set, turns, generation, context, reading=reading, sample=kind.sample)
    results = tuple(
        _result(
            case_id, turn, measurements.get(case_id), turn.problem or problems.get(case_id),
            case=eval_set.cases_by_id[case_id], reading=reading, requires_complete=prompt is not None,
        )
        for case_id, turn in turns.items()
    )
    answer_readings = {
        case_id: turn.answer_reading for case_id, turn in turns.items()
        if case_id not in problems and turn.answer_reading is not None
    }
    verdict = all("problem" not in result.metrics for result in results) and not any(
        answer_reading.failed for answer_reading in answer_readings.values()
    )
    if reading.zero_tolerance:
        verdict = verdict and all(result.verdict == "pass" for result in results)
    gated_cases = len(results) if reading.zero_tolerance else None
    if reading.slice_rule is not None:
        slice_passed, gated_cases = reading.slice_rule(results, kind)
        verdict = verdict and slice_passed
    reading_lines = () if reading.report_lines is None else reading.report_lines(results, turns, prompt, kind)
    return SliceResult(
        verdict,
        _report(
            slice_name, head, turns, measurements, problems, read_problem, verdict,
            category=category, reading_lines=reading_lines, answer_readings=answer_readings, prompt=prompt,
            results=results, unsigned_results=unsigned_results,
        ),
        results + (unsigned_results or ()),
        gated_cases=gated_cases,
    )


def turn_calls(eval_set: LoadedSet, slice_name: str) -> int:
    """Bound engine calls for the counted full turns under the shipped configuration.

    Each turn can request an answer, retry once with thinking off if that
    answer was empty at the length limit, and make one repair call. A turn
    ending at support level ``none`` makes fewer calls, never more. A turn
    with the query plan on uses ``planned_turn_calls`` to count the plan request.
    """

    return len(select_cases(eval_set, slice_name).counted) * FULL_TURN_ENGINE_CALLS


def planned_turn_calls(eval_set: LoadedSet, slice_name: str) -> int:
    """Return the engine-call ceiling for counted full turns including one plan request each."""

    return len(select_cases(eval_set, slice_name).counted) * PLANNED_FULL_TURN_ENGINE_CALLS


def runner_for(category: tuple[str, str]) -> Callable[[LoadedSet, str, RunContext], SliceResult]:
    """Bind the Research question runner to one suite and category."""

    reading = _READINGS.get(category, _DEFAULT_READING)

    def run(eval_set: LoadedSet, slice_name: str, context: RunContext) -> SliceResult:
        return _run(eval_set, slice_name, context, category, reading)

    return run
