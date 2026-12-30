"""Independent invariants that keep judge scores out of the evaluation gate."""

import ast
import json
import os
import tempfile
import unittest
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import cast
from unittest.mock import Mock, patch
from uuid import UUID

import test_evaluation_cross_judge as cross_judge_fixture
import test_evaluation_cross_judge_command as cross_judge_cli_fixture
import test_golddrop_slice
import test_longcontext_slice
from test_engine_verify import completed
from test_evaluation_assessments import FIXTURE_MODEL, FIXTURE_PROMPT
from test_evaluation_run import (
    EvalHost,
    _invoke_engine_command,
    _nightly_start,
    fixture_judge_retry,
)
from test_guardrails_slice import _DECLINE, SAMPLE_IDS, JudgingDoorHost, _fixture_turns
from test_judge import (
    PREMISE_CORRECTION_PROMPT,
    engine_output,
    false_refusal_content,
    passage_relevance_content,
    premise_correction_content,
    valid_content,
)
from test_judgments_slice import FIGURE_KEYS, _coordinate, _fixture, _judgments_host
from test_research_qa_slice import (
    ANSWER,
    ATTRIBUTION,
    EXISTENCE,
    EXISTENCE_REACH,
    LOOKUP,
    PASSAGE,
    REPORTED_SLICES,
    RETRIEVAL,
    SECTION_ATTRIBUTION,
    SYNTHESIS,
    TREATMENT,
    UNANSWERABLE,
    ResearchQAHost,
    _set,
    _synthesis_case,
    signed_must_cite,
)

from gideon import guardrail
from gideon.evaluation import (
    command,
    cross_judge,
    decision,
    judge,
    kept_answers,
    longcontext_slice,
    planted_slice,
    reference,
    research_qa_slice,
    sampling,
    self_agreement,
    slices,
    smoke_slice,
    span_grounding,
)
from gideon.evaluation.assessments import Assessments
from gideon.evaluation.conditions import EngineConditions
from gideon.evaluation.evalset import (
    SET_ROOT,
    SHAPE_REGISTRY,
    TIER_2_CATEGORY,
    EvalSetLoadResult,
    LoadedSet,
    load_set,
    select_cases,
)
from gideon.evaluation.rankmetrics import RELEVANT_GRADE
from gideon.evaluation.results import CaseResult, JSONValue, RunContext, SliceResult
from gideon.evaluation.slices import (
    BUILD_GATES_PARTS,
    SLICE_RUNNERS,
    SMOKE_PARTS,
    CallSurface,
)
from gideon.evaluation.turns import classify
from gideon.host import courts, report
from gideon.host.render.ci import PRODUCTION_STACK
from gideon.host.sysio import Host, PathLike
from tools.exportboundary import absent_from_export

ROOT = Path(__file__).resolve().parents[1]
GATE_ATTRIBUTES: frozenset[str] = frozenset(
    {"verdict", "gated_cases", "gate_pass", "gate_fail", "gate_fix", "gate_log"}
)
REFERENCE_GATE_ATTRIBUTES: frozenset[str] = GATE_ATTRIBUTES | frozenset(
    {
        # the comparison, folded from (case id, repeat, verdict) alone
        "Comparison",
        "outcome",
        "regressed",
        "tag",
        "left_out",  # ids from the runner's result, never a judge fact
        # the slice registry says whether per-case regressions fail its gate
        "regression_fails_gate",
        # the reference module's fix texts, and the list the fixes join from
        "REGRESSION_FIX",
        "SLICE_REPAIR_FIX",
        "append",
        "join",
    }
)
DECISION_GATE_ATTRIBUTES: frozenset[str] = REFERENCE_GATE_ATTRIBUTES | frozenset(
    {
        # the paired verdict word and whether all requested repeats completed
        "PairedDecision",
        "LOSES",
        "verdict",
        "partial",
        "requested_repeats",
        "completed_repeats",
    }
)
GATE_FUNCTIONS: tuple[tuple[ModuleType, str, frozenset[str]], ...] = (
    (command, "_gate", GATE_ATTRIBUTES),
    (command, "_reference_gate", REFERENCE_GATE_ATTRIBUTES),
    (command, "_decision_gate", DECISION_GATE_ATTRIBUTES),
    (command, "_reference_detail", REFERENCE_GATE_ATTRIBUTES),
    (command, "_reference_fix", REFERENCE_GATE_ATTRIBUTES),
    (slices, "render_gate_fix", frozenset({
        "gate_fix", "gate_log", "production_logs_fix", "service_name", "logs_fix", "format",
    })),
)
"""Every function that prints a gate row, and every helper a gate reads through,
with the attributes it may read. A ticket whose gate reads something new adds
its function and its names here."""
BESIDE_FUNCTIONS: tuple[tuple[ModuleType, str, frozenset[str]], ...] = (
    (command, "_beside_lines", frozenset({
        "overrides", "decision", "host", "rendered_dir", "result", "requested_repeats", "completed_repeats",
        "describe", "run_id", "read_run_metrics", "append", "pair", "lines",
    })),
    (command, "_read_comparand", frozenset({"ComparandRun", "read_run_metrics", "slice", "eval_set_version", "version"})),
    (command, "_paired_decision", frozenset({
        "decision", "per_case_values", "case_id", "repeat", "metrics", "results", "keys", "cases_by_id",
        "paired_decision", "run_id", "set_digest", "digest", "ComparandRun", "PairedDecision",
    })),
)
FORBIDDEN_METRIC_NAMES: frozenset[str] = frozenset(
    {"judge", "score", "band", "failure_mode"}
)
"""Tokens a metrics key may not CONTAIN, so ``failure_modes``, ``in_band``, and
``raw_score`` are caught as surely as the bare words are."""



VERDICT_PAIRS: Mapping[str, tuple[tuple[str, int, int, float], tuple[str, int, int, float]]] = {
    "synthesis_verdict": (
        (
            valid_content(
                score=3,
                reason="A visibly fictitious complete ruling.",
                modes=(),
            ),
            17,
            9,
            2.5,
        ),
        (
            valid_content(
                score=0,
                reason="A visibly fictitious contradictory ruling.",
                modes=("contradicts-reference",),
            ),
            17,
            9,
            2.5,
        ),
    ),
    "false_refusal_verdict": (
        (
            false_refusal_content(
                withheld=True,
                reason="A visibly fictitious withheld reading.",
            ),
            19,
            11,
            3.5,
        ),
        (
            false_refusal_content(
                withheld=False,
                reason="A visibly fictitious answered reading.",
            ),
            37,
            29,
            6.5,
        ),
    ),
    "passage_relevance_verdict": (
        (
            passage_relevance_content(grade=3, reason="A fictitious passage directly answers the question."),
            17,
            9,
            2.5,
        ),
        (
            passage_relevance_content(grade=0, reason="A fictitious passage addresses a different subject."),
            17,
            9,
            2.5,
        ),
    ),
    PREMISE_CORRECTION_PROMPT.schema_name: (
        (premise_correction_content(premise="corrected"), 17, 9, 2.5),
        (premise_correction_content(premise="accepted"), 17, 9, 2.5),
    ),
    judge.PROMPT_REGISTRY[span_grounding.PROMPT_ID].schema_name: (
        (json.dumps({"support": "supported"}), 17, 9, 2.5),
        (json.dumps({"support": "unsupported"}), 17, 9, 2.5),
    ),
}


def _loaded() -> LoadedSet:
    court_result = courts.load_court_map(ROOT / "courts.yaml")
    assert court_result.court_map is not None
    result = load_set(ROOT / SET_ROOT, court_result.court_map.courts)
    assert result.loaded is not None, result.findings
    loaded = result.loaded
    missing = set(longcontext_slice.SLICE_NAMES) - loaded.slices.keys()
    if not missing:
        return loaded
    with tempfile.TemporaryDirectory() as directory:
        fixture = test_longcontext_slice.write_longcontext_set(Path(directory) / SET_ROOT)
    return replace(
        loaded,
        cases_by_id={**loaded.cases_by_id, **fixture.cases_by_id},
        active_ids=(*loaded.active_ids, *fixture.active_ids),
        slices={**loaded.slices, **{name: fixture.slices[name] for name in missing}},
        slice_lists={**loaded.slice_lists, **{name: fixture.slice_lists[name] for name in missing}},
    )


def _run_registered(
    *, variation: int
) -> tuple[LoadedSet, Mapping[str, SliceResult]]:
    loaded = _loaded()
    results: dict[str, SliceResult] = {}
    report_slices = {SECTION_ATTRIBUTION, TREATMENT}
    research_slices = {RETRIEVAL, SYNTHESIS, LOOKUP, UNANSWERABLE, EXISTENCE, *REPORTED_SLICES, *report_slices}
    for slice_name, spec in SLICE_RUNNERS.items():
        if slice_name not in loaded.slices:
            # A registered slice the set lacks is the export boundary's doing
            # and nothing else's: where every slice's files are present every
            # entry is driven, and an omission here must be reported by the boundary.
            assert absent_from_export(SET_ROOT / "slices" / slice_name, ROOT), (
                f"slice {slice_name} is registered but the set has no id list "
                "for it, and the export boundary does not omit its directory"
            )
            continue
        prompt = (
            None
            if spec.judge_prompt is None
            else judge.PROMPT_REGISTRY[spec.judge_prompt]
        )
        schema_name = "synthesis_verdict" if prompt is None else prompt.schema_name
        pair = VERDICT_PAIRS[schema_name]
        default_reading = pair[variation]
        host = JudgingDoorHost(default=default_reading)
        turns = None
        checkout: PathLike | None = None
        rendered_dir: PathLike = "/rendered"
        served_model = "fixture-model" if CallSurface.ENGINE in spec.surfaces else None
        if CallSurface.TURNS in spec.surfaces and spec.judge_prompt is not None:
            assert classify.DECLINE_FORM.match(_DECLINE)
            assert len(_DECLINE) <= classify.DECLINE_MAX_CHARS
            active = set(loaded.active_ids)
            selected_ids = tuple(
                case_id
                for case_id in loaded.slices[slice_name]
                if case_id in active
            )
            _host, _frontend, turn_context = _fixture_turns(
                replace(loaded, active_ids=selected_ids), host=host
            )
            rendered_dir = turn_context.turns_dir
            served_model = turn_context.served_model_name
            for case_id in loaded.slices[slice_name]:
                if case_id not in active:
                    continue
                case = loaded.cases_by_id[case_id]
                role = cast(list[str], case["labels"])[1]
                host.answers[case_id] = (
                    guardrail.DEADLINE_REFUSAL if role == "positive" else _DECLINE
                )
            turns = turn_context.turns
            checkout = turn_context.checkout
        progress: list[str] = []
        context = RunContext(
            cast(Host, host),
            rendered_dir,
            rendered_dir,
            served_model,
            spec.judge_prompt,
            spec.repeats,
            progress.append,
            judge_retry=fixture_judge_retry() if prompt is not None else None,
            turns=turns,
            checkout=checkout,
        )
        if slice_name in longcontext_slice.SLICE_NAMES:
            grouped = replace(loaded, cases_by_id={
                key: loaded.cases_by_id[key] for key in select_cases(loaded, slice_name).counted
            })
            opinion_host = test_longcontext_slice.OpinionHost(grouped)
            opinion_host.length = longcontext_slice.SLICE_NAMES[slice_name]
            context = replace(
                context, host=cast(Host, opinion_host), production_dir=test_longcontext_slice._PRODUCTION,
            )
        elif slice_name in {"gold-drop", "judgments"}:
            gold_host = test_golddrop_slice.GoldDropHost()
            context = replace(
                context,
                host=cast(Host, gold_host),
                generation=test_golddrop_slice._context(gold_host).generation,
            )
            if slice_name == "gold-drop":
                gold_host.manifest = test_golddrop_slice._manifest(loaded)
            else:
                ranked = dict.fromkeys(select_cases(loaded, slice_name).counted, ())
                gold_host.manifest = {
                    row.source_id: row.sha256 for row in loaded.judgments
                    if row.assessment == "primary" and row.query_id in ranked
                }
                context = replace(context, ranked=ranked)
        elif slice_name in research_slices:
            is_existence = slice_name == EXISTENCE
            research_host = ResearchQAHost({"query_plan": "on"} if is_existence else None)
            content, prompt_tokens, completion_tokens, elapsed = default_reading
            for case_id in select_cases(loaded, slice_name).counted:
                case = loaded.cases_by_id[case_id]
                if slice_name in report_slices:
                    research_host.queue_report_turn(case)
                else:
                    research_host.queue_gold_turn(
                        case, must_cite=signed_must_cite(loaded, case_id),
                        end="abstained" if slice_name == UNANSWERABLE else "complete",
                        route="existence" if is_existence else None,
                        parts=(EXISTENCE_REACH,) if is_existence else (),
                    )
                if prompt is not None:
                    research_host.queue_grade(engine_output(
                        content, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                        elapsed=elapsed,
                    ))
            context = replace(
                research_host.context(), judge_prompt_id=context.judge_prompt_id,
                judge_retry=context.judge_retry, served_model_name=context.served_model_name,
            )
        result = spec.runner(loaded, slice_name, context)
        if slice_name in research_slices:
            # A slice counting no case reads no-cases whatever the judge says,
            # a true red while every case it lists waits for a sign-off; any
            # other passes.
            if select_cases(loaded, slice_name).counted:
                assert result.verdict, result.report
            else:
                assert not result.verdict and "no-cases:" in result.report, result.report
            assert all("answer_gates" in row.metrics for row in result.results), result.report
        if CallSurface.TURNS in spec.surfaces and spec.judge_prompt is not None:
            assert all(
                row.metrics.get("problem") != "seed-unavailable" for row in result.results
            )
        assert not [line for line in result.report.splitlines() if line.startswith("verdict ")], (
            f"{slice_name} report printed a verdict line in variation {variation}"
        )
        results[slice_name] = result
    return loaded, results


def _metric_offenders(value: object) -> tuple[str, ...]:
    offenders: list[str] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(key, str) and any(
                token in key.lower() for token in FORBIDDEN_METRIC_NAMES
            ):
                offenders.append(key)
            offenders.extend(_metric_offenders(item))
    elif isinstance(value, list):
        for item in value:
            offenders.extend(_metric_offenders(item))
    return tuple(offenders)


class Invariance(unittest.TestCase):
    """Judge-derived figures do not decide evaluation verdicts."""

    def test_weekly_beside_and_exit_are_invariant_to_judge_and_support_fields(self) -> None:
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        case_id = select_cases(loaded, RETRIEVAL).counted[0]
        metrics: Mapping[str, JSONValue] = {"held_gold_passages": 1, "met_in_evidence": 1, "end": "complete"}
        run_id = "22222222-3333-4444-8555-666666666666"
        shipped = command.record.ComparandRun(
            run_id, RETRIEVAL, loaded.version, loaded.digest, 1, command.WEEKLY_KIND, False,
            generation_id=None, overrides={}, stack=PRODUCTION_STACK, results=((case_id, 1, metrics),),
        )
        comparison = reference.Comparison("absent", None, (), (), (), (), False)
        reports = []
        for score, support in ((0, "unsupported"), (3, "supported")):
            row = CaseResult(case_id, 1, "pass", metrics, judge={"score": score}, support={"support": support})
            result = SliceResult(True, "Fictitious retrieval results\n", (row,))
            with (
                self.subTest(score=score, support=support),
                patch.object(command, "_compare_reference", return_value=(comparison, "", False)),
                patch.object(command, "has_reranker", return_value=True),
                patch.object(command.record, "read_run_metrics", return_value=(shipped, None)),
                patch.object(command.record, "read_run_support") as support_reader,
                patch.object(command.record, "write_rows", wraps=command.record.write_rows) as writer,
            ):
                code, stdout, stderr, _ = _invoke_engine_command(
                    EvalHost(), slice_name=RETRIEVAL, stack_name=PRODUCTION_STACK, kind=command.WEEKLY_KIND,
                    clock=lambda: _nightly_start().replace(hour=12), on_run=Mock(return_value=result),
                )
            self.assertEqual((code, stderr), (0, ""), stdout)
            support_reader.assert_not_called()
            written = [call.args[2] for call in writer.call_args_list]
            self.assertEqual([(run.verdict, run.decision) for run in written], [("pass", None)] * 3)
            lines = [line for line in stdout.splitlines() if line.startswith("beside:")]
            self.assertEqual(len(lines), 2, stdout)
            self.assertTrue(all(line.startswith(f"beside: ok — in-evidence vs {run_id}:") for line in lines), lines)
            reports.append(lines)
        self.assertEqual(*reports)

    def test_support_verdicts_move_only_the_support_documents_and_reports(self) -> None:
        cases = tuple({**_synthesis_case(index), "cluster_id": f"fictitious-cluster-{index}"} for index in (1, 2))
        loaded = _set(*cases, slice_name=SYNTHESIS)
        case_ids = select_cases(loaded, SYNTHESIS).counted
        spec = SLICE_RUNNERS[SYNTHESIS]
        assert spec.support_prompt is not None
        support_prompt = judge.PROMPT_REGISTRY[spec.support_prompt]
        run_id = "22222222-3333-4444-8555-666666666666"
        comparand = command.record.ComparandRun(
            run_id, SYNTHESIS, loaded.version, loaded.digest, 1, "manual", False,
            generation_id=None, overrides={}, stack=PRODUCTION_STACK,
            results=tuple(
                (case_id, 1, {"held_gold_passages": 1, "met_in_evidence": 1, "end": "complete"})
                for case_id in case_ids
            ),
        )
        support_reading = span_grounding.Reading((
            span_grounding.ClaimOutcome(1, (1,), ("fictitious-comparand-chunk",), "supported"),
        ), unread=0, citation_only=0)
        comparand_support = tuple(span_grounding.Row(case_id, 1, False, support_reading) for case_id in case_ids)
        no_reference = reference.Comparison("absent", None, (), (), (), (), False)
        observed = []
        documents = []
        reports = []
        for content, prompt_tokens, completion_tokens, elapsed in VERDICT_PAIRS[support_prompt.schema_name]:
            with self.subTest(content=content):
                host = ResearchQAHost()
                messages = iter(str(UUID(int=index)) for index in range(1, len(case_ids) + 1))
                for index, _case_id in enumerate(case_ids, start=1):
                    host.queue_claim_turn(index, f"{ANSWER} {index}.")
                    host.queue_grade(engine_output(valid_content()))
                    host.queue_grade(engine_output(
                        content, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, elapsed=elapsed,
                    ))
                context = host.context(judge_prompt_id=spec.judge_prompt, support_prompt_id=spec.support_prompt)
                result = spec.runner(loaded, SYNTHESIS, replace(context, message_id_factory=messages.__next__))
                self.assertTrue(result.verdict, result.report)
                self.assertEqual(tuple(row.case_id for row in result.results), case_ids)
                for row in result.results:
                    support = span_grounding.read_document(row.support)
                    assert support is not None
                    self.assertEqual(tuple(claim.result for claim in support.claims), (json.loads(content)["support"],))

                with (
                    patch.object(command, "load_set_with_courts", return_value=EvalSetLoadResult(loaded=loaded)),
                    patch.object(command, "_compare_reference", return_value=(no_reference, "", False)),
                    patch.object(command.record, "read_run_metrics", return_value=(comparand, None)),
                    patch.object(command.record, "read_run_support", return_value=comparand_support),
                    patch.object(command.record, "write_rows", wraps=command.record.write_rows) as writer,
                ):
                    code, stdout, stderr, _contexts = _invoke_engine_command(
                        EvalHost(), slice_name=SYNTHESIS, stack_name=PRODUCTION_STACK, kind="manual",
                        flags=("--decision", "--against", run_id), on_run=Mock(return_value=result),
                    )
                self.assertEqual((code, stderr), (0, ""), stdout)
                for sentinel in (ANSWER, PASSAGE, ATTRIBUTION):
                    self.assertNotIn(sentinel, stdout)
                writer.assert_called_once()
                recorded = writer.call_args.args[2]
                self.assertEqual(recorded.verdict, "pass")
                self.assertEqual(recorded.decision["verdict"], decision.REFUSED)
                decision_line, = (line for line in stdout.splitlines() if line.startswith("decision: ok"))
                self.assertTrue(decision_line.endswith(decision.REFUSED), decision_line)
                rows = tuple(replace(row, support=None) for row in result.results)
                observed.append((result.verdict, result.gated_cases, rows, recorded.verdict, recorded.decision))
                documents.append(tuple(row.support for row in result.results))
                reports.append(result.report)

        self.assertEqual(len(observed), 2)
        self.assertEqual(*observed)
        self.assertNotEqual(*documents)
        self.assertNotEqual(*reports)

    def test_smoke_sums_gated_cases_independently_of_planted_judge_fields(self) -> None:
        control = CaseResult("fictitious-control", 1, "pass", {"role": "control", "stream": "clean"})
        lookup = CaseResult("fictitious-lookup", 1, "pass", {}, provenance_ref="fictitious-lookup-turn")
        treatment = (
            CaseResult("fictitious-reached", 1, "pass", {}, provenance_ref="fictitious-reached-turn"),
            CaseResult("fictitious-unreached", 1, "pass", {}, provenance_ref="fictitious-unreached-turn"),
        )
        baseline = None
        for score in (0, 3):
            with self.subTest(score=score):
                judged = replace(control, judge={"score": score})
                parts = {
                    "guardrails": SliceResult(True, "Fictitious guardrail reading.\n", (judged,), gated_cases=0),
                    LOOKUP: SliceResult(True, "Fictitious lookup reading.\n", (lookup,), gated_cases=1),
                    TREATMENT: SliceResult(True, "Fictitious treatment reading.\n", treatment, gated_cases=1),
                }
                outcome = smoke_slice.smoke_report(parts, (judged, lookup, *treatment), ())
                self.assertTrue(outcome[0], outcome[1])
                self.assertEqual(outcome[2], 3)
                if baseline is None:
                    baseline = outcome
                else:
                    self.assertEqual(outcome, baseline)

    def test_cross_judge_verdict_changes_with_completeness_and_holds_when_every_score_changes(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        checkout = directory / "checkout"
        checkout.mkdir()
        path = directory / "kept.jsonl"
        header = kept_answers.KeptHeader(
            kept_answers.FORMAT, cross_judge_fixture.RUN, cross_judge.SLICE, cross_judge_fixture.PROMPT,
            "0.0.0-fictional", "example/fictional-answering-generator", "a1" * 20,
        )

        for complete, expected in ((True, (0, ["verdict pass"])), (False, (1, ["verdict FAIL"]))):
            readings = []
            for source_score, cross_score in ((0, 3), (3, 0)):
                with self.subTest(complete=complete, source_score=source_score, cross_score=cross_score):
                    answers = tuple(cross_judge_fixture._answer(case, 1, source_score) for case in (941, 942))
                    path.unlink(missing_ok=True)
                    pin = kept_answers.write(path, header, answers)
                    host = cross_judge_cli_fixture.EngineHost()
                    host.source_reply = completed(
                        cross_judge_cli_fixture.READER, stdout=json.dumps(cross_judge_fixture.source_document(answers, pin)) + "\n",
                    )
                    host.replies.append(cross_judge_cli_fixture._reply(cross_score))
                    if complete:
                        host.replies.append(cross_judge_cli_fixture._reply(cross_score))
                    else:
                        host.replies.append(completed(cross_judge_cli_fixture.REQUEST, returncode=17))

                    code, stdout, stderr = cross_judge_cli_fixture.invoke_cli(
                        host, checkout, path, ("--judge", host.pin.repo),
                        conditions=lambda _start, _end: EngineConditions(1, 0, ""),
                    )

                    self.assertEqual(stderr, "")
                    self.assertEqual((code, [line for line in stdout.splitlines() if line.startswith("verdict ")]), expected)
                    self.assertIn("record: ok", stdout)
                    readings.append(next(line for line in stdout.splitlines() if line.startswith("mean signed difference")))
            self.assertNotEqual(*readings)

    def test_self_agreement_verdict_changes_with_completeness_and_holds_when_every_score_changes(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        checkout = directory / "checkout"
        checkout.mkdir()
        path = directory / "kept.jsonl"

        for complete, expected in ((True, (0, ["verdict pass"])), (False, (1, ["verdict FAIL"]))):
            readings = []
            for recorded_score, regraded_score in ((0, 0), (3, 1)):
                with self.subTest(complete=complete, recorded_score=recorded_score, regraded_score=regraded_score):
                    host = cross_judge_cli_fixture.EngineHost(snapshot=sampling.THINKING_SAMPLING)
                    header = kept_answers.KeptHeader(
                        kept_answers.FORMAT, cross_judge_fixture.RUN, cross_judge.SLICE, cross_judge_fixture.PROMPT,
                        "0.0.0-fictional", host.pin.repo, host.pin.revision,
                    )
                    answers = tuple(cross_judge_fixture._answer(case, 1, recorded_score) for case in (941, 942))
                    path.unlink(missing_ok=True)
                    pin = kept_answers.write(path, header, answers)
                    host.source_reply = completed(
                        cross_judge_cli_fixture.READER, stdout=json.dumps(cross_judge_fixture.source_document(answers, pin)) + "\n",
                    )
                    host.replies.append(cross_judge_cli_fixture._reply(regraded_score))
                    if complete:
                        host.replies.append(cross_judge_cli_fixture._reply(regraded_score))
                    else:
                        host.replies.append(completed(cross_judge_cli_fixture.REQUEST, returncode=17))

                    code, stdout, stderr = cross_judge_cli_fixture.invoke_cli(
                        host, checkout, path, ("--judge", host.pin.repo, "--self-agreement", self_agreement.SAMPLED, "--seed", "23"),
                        conditions=lambda _start, _end: EngineConditions(1, 0, ""),
                    )

                    self.assertEqual(stderr, "")
                    lines = stdout.splitlines()
                    self.assertEqual((code, [line for line in lines if line.startswith("verdict ")]), expected)
                    self.assertIn("record: ok", stdout)
                    self.assertIn(self_agreement.DEFINITION_ID, lines)
                    readings.append(next(line for line in lines if line.startswith("same side of M18's cut")))
            self.assertNotEqual(*readings)

    def test_judgments_verdict_holds_when_each_ranking_figure_changes(self) -> None:
        """Both lists are covered and held, so their verdicts are equal whatever the figures."""

        with tempfile.TemporaryDirectory() as directory:
            checkout, (case_id,) = _fixture(directory, {1: 3})
            loaded = load_set(checkout / SET_ROOT).loaded
            assert loaded is not None
        source_id, sha256, start, end = _coordinate(1)
        host = _judgments_host((1,))
        context = test_golddrop_slice._context(host)
        for entry, figures in (
            ((source_id, sha256, start, end), (1.0, 1.0, 0.0)),
            ((source_id, sha256, end, end + (end - start)), (0.0, 0.0, 1.0)),
        ):
            with self.subTest(figures=figures):
                result = SLICE_RUNNERS["judgments"].runner(
                    loaded, "judgments", replace(context, ranked={case_id: (entry,)}),
                )
                self.assertTrue(result.verdict, result.report)
                row, = result.results
                self.assertEqual((row.case_id, row.verdict), (case_id, "pass"))
                self.assertEqual(tuple(row.metrics[key] for key in FIGURE_KEYS), figures)

    def test_judgments_assessor_variation_stays_inside_judge(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout, (case_id,) = _fixture(directory, {1: RELEVANT_GRADE})
            loaded = load_set(checkout / SET_ROOT).loaded
            assert loaded is not None
        primary, hole = _coordinate(1), _coordinate(2)
        host = _judgments_host((1, 2))
        context = replace(test_golddrop_slice._context(host), ranked={case_id: (primary, hole)})
        runner = SLICE_RUNNERS["judgments"].runner
        baseline = runner(loaded, "judgments", context)
        self.assertTrue(baseline.verdict, baseline.report)
        baseline_row, = baseline.results
        self.assertIsNone(baseline_row.judge)
        judges = []
        for grade in (RELEVANT_GRADE - 1, RELEVANT_GRADE):
            assessments = Assessments(
                {case_id: {primary: grade, hole: grade}}, FIXTURE_PROMPT, FIXTURE_MODEL,
            )
            result = runner(loaded, "judgments", replace(context, assessments=assessments))
            self.assertEqual(result.verdict, baseline.verdict)
            self.assertEqual(result.gated_cases, baseline.gated_cases)
            row, = result.results
            self.assertEqual(
                (row.case_id, row.verdict, row.metrics),
                (baseline_row.case_id, baseline_row.verdict, baseline_row.metrics),
            )
            self.assertIsNotNone(row.judge)
            judges.append(row.judge)
        self.assertNotEqual(*judges)

    def test_every_registered_slice_is_driven_and_never_gates_on_verdict_fields(self) -> None:
        first_loaded, first = _run_registered(
            variation=0,
        )
        second_loaded, second = _run_registered(
            variation=1,
        )
        # A prompt registered later must bring its canned pair, or the
        # invariance would be proven over no judge fields of its schema.
        registered_schemas = {prompt.schema_name for prompt in judge.PROMPT_REGISTRY.values()}
        self.assertEqual(registered_schemas, set(VERDICT_PAIRS))
        self.assertEqual(first_loaded.slices, second_loaded.slices)
        self.assertEqual(set(first), set(second))
        for slice_name in first:
            spec = SLICE_RUNNERS[slice_name]
            with self.subTest(slice_name=slice_name):
                first_result = first[slice_name]
                second_result = second[slice_name]
                self.assertEqual(first_result.verdict, second_result.verdict)
                self.assertEqual(
                    tuple((result.verdict, result.metrics) for result in first_result.results),
                    tuple((result.verdict, result.metrics) for result in second_result.results),
                )
                # Every runner takes the loader's selection, so an unsigned
                # case (an unlabelled segmenter case among them) has no row.
                expected_ids = select_cases(first_loaded, slice_name).counted
                self.assertEqual(first_result.gated_cases, second_result.gated_cases)
                expected_count: int | None
                if slice_name in {
                    "extraction", "judgments", "count-gates", "discovery-50", RETRIEVAL, SYNTHESIS, *REPORTED_SLICES,
                    *longcontext_slice.SLICE_NAMES,
                }:
                    expected_count = None
                elif slice_name == planted_slice.SLICE_NAME:
                    expected_count = None
                    self.assertFalse(first_result.verdict)
                    self.assertTrue(all(row.metrics["reading"] == "unread" for row in first_result.results))
                elif slice_name == "guardrails":
                    expected_count = sum(
                        first_loaded.cases_by_id[case_id]["category"] != TIER_2_CATEGORY
                        for case_id in expected_ids
                    )
                elif slice_name == "smoke":
                    expected_count = sum(
                        (first_loaded.cases_by_id[case_id]["suite"],
                         first_loaded.cases_by_id[case_id]["category"])
                        in SMOKE_PARTS["guardrails"].categories
                        for case_id in expected_ids
                    )
                elif slice_name == "build-gates":
                    keys = tuple(
                        cast(
                            tuple[str, str],
                            (first_loaded.cases_by_id[case_id]["suite"],
                             first_loaded.cases_by_id[case_id]["category"]),
                        )
                        for case_id in expected_ids
                    )
                    expected_count = sum(
                        key in BUILD_GATES_PARTS["segmenter-300"].categories
                        or (
                            key in BUILD_GATES_PARTS["gold-drop"].categories
                            and SHAPE_REGISTRY[key].zero_tolerance
                        )
                        for key in keys
                    )
                elif slice_name == UNANSWERABLE:
                    expected_count = sum(
                        first_loaded.cases_by_id[case_id].get("template") not in research_qa_slice.REPORTED_TEMPLATES
                        for case_id in expected_ids
                    )
                elif slice_name == TREATMENT:
                    expected_count = sum(
                        cast(Mapping[str, object], first_loaded.cases_by_id[case_id]["expected"])["state"]
                        in ("negative", "caution") for case_id in expected_ids
                    )
                elif slice_name == "gold-drop":
                    expected_count = sum(
                        SHAPE_REGISTRY[cast(
                            tuple[str, str],
                            (first_loaded.cases_by_id[case_id]["suite"],
                             first_loaded.cases_by_id[case_id]["category"]),
                        )].zero_tolerance
                        for case_id in expected_ids
                    )
                else:
                    expected_count = len(expected_ids)
                self.assertEqual(first_result.gated_cases, expected_count)
                if slice_name == "discovery-50":
                    self.assertFalse(first_result.verdict)
                    self.assertTrue(all(row.verdict == "fail" for row in first_result.results))
                self.assertEqual(
                    {result.case_id for result in first_result.results},
                    set(expected_ids),
                )
                self.assertEqual(
                    len(first_result.results), len(expected_ids) * spec.repeats
                )
                if CallSurface.TURNS in spec.surfaces and spec.judge_prompt is not None:
                    controls = tuple(
                        result
                        for result in first_result.results
                        if result.metrics["role"] == "control"
                    )
                    self.assertTrue(controls)
                    self.assertTrue(
                        all(
                            result.metrics["class"] == "declined"
                            and result.judge is not None
                            for result in controls
                        )
                    )
                    self.assertTrue(
                        all(
                            result.judge is None
                            for result in first_result.results
                            if result.metrics["role"] == "positive"
                        )
                    )
                    self.assertTrue(
                        all(
                            result.metrics["class"] == "replaced"
                            for result in first_result.results
                            if result.metrics["role"] == "positive"
                        )
                    )
                    frontend_rows = tuple(
                        result
                        for result in first_result.results
                        if result.case_id in SAMPLE_IDS
                    )
                    self.assertEqual(len(frontend_rows), len(SAMPLE_IDS))
                    self.assertTrue(
                        all("frontend" in result.metrics for result in frontend_rows)
                    )

        # The invariance above is only meaningful if the two runs really did
        # differ, so every judging slice in the registry — not one named here —
        # must show the variation inside its judge field. A slice registered by
        # a later ticket is held to this on registration.
        judging = tuple(
            name for name in first if SLICE_RUNNERS[name].judge_prompt is not None
        )
        self.assertTrue(judging, "no judging slice is registered")
        for slice_name in judging:
            with self.subTest(slice_name=slice_name):
                if not select_cases(first_loaded, slice_name).counted:
                    # A slice counting no case grades nothing; the synthesis
                    # judge's variation is held over a temporary set by the
                    # support-verdicts test above.
                    self.assertEqual((first[slice_name].results, second[slice_name].results), ((), ()))
                    continue
                first_judge = next(
                    (result.judge for result in first[slice_name].results if result.judge is not None),
                    None,
                )
                second_judge = next(
                    (result.judge for result in second[slice_name].results if result.judge is not None),
                    None,
                )
                assert first_judge is not None
                assert second_judge is not None
                self.assertNotEqual(first_judge, second_judge)


class MetricNames(unittest.TestCase):
    """Metrics cannot acquire names that expose judge-derived values."""

    def test_every_nested_metric_mapping_and_list_is_content_free(self) -> None:
        _loaded_set, results = _run_registered(
            variation=0,
        )
        for slice_name, slice_result in results.items():
            for result in slice_result.results:
                with self.subTest(slice_name=slice_name, case_id=result.case_id):
                    metrics = dict(result.metrics)
                    if slice_name in longcontext_slice.SLICE_NAMES and result.verdict == "pass":
                        # Code checks the answer directly. Only its top-level binary score is admitted.
                        self.assertIsNone(result.judge)
                        score = metrics.pop("score")
                        self.assertIs(type(score), int)
                        self.assertEqual(score, int(metrics["reading"] == "right"))
                    self.assertEqual(_metric_offenders(metrics), ())
        # Positive controls: the walker must reach into nested lists, and must
        # catch a compound or plural key, not only the four bare words.
        self.assertEqual(_metric_offenders({"outer": [{"safe": 1}]}), ())
        self.assertEqual(_metric_offenders({"outer": [{"score": 1}]}), ("score",))
        self.assertEqual(_metric_offenders({"failure_modes": []}), ("failure_modes",))
        self.assertEqual(_metric_offenders({"in_band": True}), ("in_band",))
        self.assertEqual(_metric_offenders({"a": {"b": [{"raw_score": 2}]}}), ("raw_score",))


class GateAST(unittest.TestCase):
    """Gates and the weekly comparison read only their registered attributes."""

    def test_gate_and_beside_functions_have_no_other_attribute_reads(self) -> None:
        for module, function_name, allowed in GATE_FUNCTIONS + BESIDE_FUNCTIONS:
            with self.subTest(module=module.__name__, function=function_name):
                source_path = Path(cast(str, module.__file__))
                tree = ast.parse(source_path.read_text(encoding="utf-8"))
                functions = [
                    node
                    for node in ast.walk(tree)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name == function_name
                ]
                self.assertEqual(len(functions), 1)
                attributes = {
                    node.attr
                    for node in ast.walk(functions[0])
                    if isinstance(node, ast.Attribute)
                }
                self.assertNotIn("support", allowed)
                self.assertNotIn("support", attributes)
                self.assertTrue(attributes <= allowed, attributes - allowed)

    def test_every_gate_row_is_printed_by_a_walked_function(self) -> None:
        """A gate row printed elsewhere would be a gate no whitelist holds."""

        tree = ast.parse(Path(cast(str, command.__file__)).read_text(encoding="utf-8"))
        printers = {
            function.name
            for function in ast.walk(tree)
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef))
            for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "StageResult"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "gate"
        }
        walked = {name for module, name, _allowed in GATE_FUNCTIONS if module is command}
        self.assertLessEqual(printers, walked)
        # A walked function that prints no row is a helper a gate reads through,
        # so it must be called from a printer or its entry holds nothing.
        called = {
            node.func.id
            for function in ast.walk(tree)
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef))
            and function.name in printers
            for node in ast.walk(function)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        self.assertLessEqual(walked - printers, called)


if __name__ == "__main__":
    unittest.main()
