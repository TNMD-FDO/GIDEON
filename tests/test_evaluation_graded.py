"""Paired synthesis grades over fictitious runs, clustered by their cases."""

import ast
import inspect
import shlex
import sys
import unittest
from collections.abc import Mapping
from dataclasses import replace
from math import sqrt
from unittest.mock import patch

from test_evaluation_pairing import imports
from test_evaluation_record import NOW

from gideon.evaluation import (
    baselines,
    command,
    decision,
    graded,
    research_qa_slice,
    slices,
)
from gideon.evaluation.evalset import LoadedSet
from gideon.evaluation.record import ComparandRun, GradedRun, GradeRow
from gideon.host import report
from gideon.host.render.ci import CI_STACK, PRODUCTION_STACK
from gideon.turn import research

SLICE = "research-qa-synthesis"
SPEC = slices.SLICE_RUNNERS[SLICE]
assert SPEC.judge_prompt is not None and SPEC.door_facts_key is not None
PROMPT: str = SPEC.judge_prompt
DOOR_KEY: str = SPEC.door_facts_key
SELECTION_KEY = research_qa_slice.RUN_KEY
BUDGET_KEY = research_qa_slice.THINKING_BUDGET
GENERATION = "fictitious-generation"
TREE = "a" * 40
PRIVATE_TEXT = "Fictitious question, answer, or diagnostic text"


def _loaded(*clusters: str) -> LoadedSet:
    cases: dict[str, dict[str, object]] = {
        f"fictitious-case-{index}": {"cluster_id": cluster, "question": PRIVATE_TEXT}
        for index, cluster in enumerate(clusters)
    }
    return LoadedSet(
        version="eval-v-fictitious", cases_by_file={}, cases_by_id=cases, active_ids=tuple(cases),
        slices={SLICE: tuple(cases)}, slice_lists={}, digest="b" * 64,
    )


def _run(loaded: LoadedSet, number: int, *scores: int | None) -> graded.Run:
    run_id = f"{number:08x}-0000-4000-8000-000000000000"
    grades = tuple(
        GradeRow(case_id, 1, score is not None, PROMPT if score is not None else None, score, None, None)
        for case_id, score in zip(loaded.active_ids, scores, strict=True)
    )
    return graded.Run(
        ComparandRun(
            run_id=run_id, slice=SLICE, eval_set_version=loaded.version, set_digest=loaded.digest,
            repeats=1, kind="manual", partial=False, generation_id=GENERATION, stack=PRODUCTION_STACK,
            overrides={
                DOOR_KEY: {"config_hash": "c" * 64},
                SELECTION_KEY: {"definition": research_qa_slice.DEFINITION_ID},
            },
            results=tuple((case_id, 1, {"end": "complete"}) for case_id in loaded.active_ids),
        ),
        GradedRun(run_id, NOW, TREE, False, None, 0, grades),
    )


def _facts(run: graded.Run, key: str, **fields: object) -> graded.Run:
    current = run.metrics.overrides.get(key)
    assert isinstance(current, Mapping)
    overrides = {**run.metrics.overrides, key: {**current, **fields}}
    return replace(run, metrics=replace(run.metrics, overrides=overrides))


class ReadGrades(unittest.TestCase):
    def test_means_and_clustered_error_over_multiple_runs(self) -> None:
        loaded = _loaded("fictitious-a", "fictitious-a", "fictitious-b")
        tested = [_run(loaded, 0xA1, 3, 1, 1), _run(loaded, 0xA2, 3, 3, 1)]
        comparand = [_run(loaded, 0xB1, 1, 2, 2), _run(loaded, 0xB2, 1, 2, 2)]
        first = tested[0]
        tested[0] = replace(first, grades=replace(first.grades, results=first.grades.results[::-1]))

        with patch.object(decision, "paired_decision", wraps=decision.paired_decision) as paired:
            reading = graded.pair(loaded, tested, comparand)
        paired.assert_called_once()
        metric = paired.call_args.args[3]
        self.assertEqual(metric.name, "synthesis-grade")
        self.assertTrue(metric.higher_is_better)
        self.assertIsNone(metric.value({"score": 3}))
        assert isinstance(reading, graded.Reading), reading
        self.assertEqual(reading.tested.mean_case_value, 2)
        self.assertAlmostEqual(reading.comparand.mean_case_value or 0, 5 / 3)
        self.assertEqual(reading.tested.valued_in_every_run, 3)
        self.assertEqual(reading.tested.config_hash, reading.comparand.config_hash)
        self.assertEqual(reading.tested.label, "baseline shipped, thinking shipped, sampling shipped, instruction shipped")
        self.assertEqual(reading.tested.runs[0].engine_preemptions, 0)
        self.assertIsNone(reading.tested.runs[0].engine_in_flight_max)

        # Case differences are 2, 0, and -1. Their residuals from 1/3 are
        # 5/3, -1/3, and -4/3. The first two sum within the shared cluster.
        verdict = reading.verdict
        self.assertEqual((verdict.paired, verdict.clusters), (3, 2))
        self.assertAlmostEqual(verdict.mean_difference or 0, 1 / 3)
        self.assertAlmostEqual(verdict.se_unclustered or 0, sqrt(42) / 9)
        self.assertAlmostEqual(verdict.se_clustered or 0, sqrt(32) / 9)
        self.assertEqual(verdict.verdict, decision.REFUSED)
        self.assertEqual(verdict.against, ",".join(run.metrics.run_id[:8] for run in comparand))
        self.assertEqual((verdict.requested_repeats, verdict.completed_repeats), (2, 2))
        self.assertTrue(verdict.digest_equal)

    def test_all_verdict_words_render(self) -> None:
        for size, tested_score, against_score, verdict in (
            (decision.CLUSTER_FLOOR, 3, 1, decision.WINS),
            (decision.CLUSTER_FLOOR, 1, 3, decision.LOSES),
            (decision.CLUSTER_FLOOR, 2, 2, decision.UNDECIDED),
            (decision.CLUSTER_FLOOR - 1, 3, 1, decision.REFUSED),
        ):
            with self.subTest(verdict=verdict):
                loaded = _loaded(*(f"fictitious-cluster-{i}" for i in range(size)))
                tested = _run(loaded, 0xA1, *([tested_score] * size))
                against = _run(loaded, 0xB1, *([against_score] * size))
                reading = graded.pair(loaded, [tested], [against])
                assert isinstance(reading, graded.Reading), reading
                self.assertEqual(reading.verdict.verdict, verdict)
                self.assertTrue(graded.lines(reading)[-2].endswith(f": {verdict}"))

    def test_row_precedence_tallies_unpaired_cases_and_content_free_lines(self) -> None:
        ends = research_qa_slice.UNGRADED_ENDS
        loaded = _loaded(*(f"fictitious-cluster-{i}" for i in range(5 + len(ends))))
        first = _run(loaded, 0xA1, 3, 3, None, None, None, *([None] * len(ends)))
        grade_rows = list(first.grades.results)
        grade_rows[0] = grade_rows[0]._replace(provenance_ref="fictitious-message-id")
        grade_rows[2] = grade_rows[2]._replace(has_judge=True, prompt=PROMPT, failed=PRIVATE_TEXT)
        grade_rows[3] = grade_rows[3]._replace(has_judge=True, prompt=PROMPT, failed=PRIVATE_TEXT)
        measurements: tuple[Mapping[str, object], ...] = (
            {"end": "complete"}, {"problem": PRIVATE_TEXT, "unsigned": True},
            {"unsigned": True}, {"end": "complete"}, {"end": "complete"},
            *({"end": end} for end in ends),
        )
        first = replace(
            first,
            metrics=replace(first.metrics, results=tuple(
                (case_id, 1, metrics) for case_id, metrics in zip(loaded.active_ids, measurements, strict=True)
            )),
            grades=replace(first.grades, git_dirty=True, results=tuple(grade_rows)),
        )
        second = _run(loaded, 0xA2, 1, 2, *([None] * (len(loaded.active_ids) - 2)))
        against = _run(loaded, 0xB1, None, *([1] * (len(loaded.active_ids) - 1)))
        reading = graded.pair(loaded, [first, second], [against])
        assert isinstance(reading, graded.Reading), reading
        self.assertEqual({score: count for score, count in reading.tested.graded if count}, {1: 1, 2: 1, 3: 1})
        self.assertEqual(dict(reading.tested.zero), dict.fromkeys(ends, 1))
        self.assertEqual(dict(reading.tested.unscored), {
            "problem": 1, "unsigned": 1, "judge-failed": 1, "no-reference": len(loaded.active_ids) - 1,
        })
        self.assertEqual(reading.tested.valued_in_every_run, 1)
        self.assertAlmostEqual(reading.tested.mean_case_value or 0, 4 / (2 + len(ends)))
        self.assertEqual((reading.verdict.candidate_only, reading.verdict.comparand_only), (1, 3))
        self.assertEqual(reading.dirty_runs, 1)
        lines = graded.lines(reading)
        self.assertIn(f"selection counted cases, tree {TREE}, runs with uncommitted changes 1", lines[0])
        self.assertIn(f"judge prompt {PROMPT}", lines[0])
        self.assertIn("cases valued in every run 1", "\n".join(lines))
        self.assertEqual(lines[-1], "The verdict rests on a judge model's grades and gates no run.")
        for line in lines:
            self.assertNotRegex(line, r"(?i)\b(?:pass|fail)\b")
            self.assertNotIn(PRIVATE_TEXT, line)
            self.assertNotIn("fictitious-message-id", line)
            self.assertNotIn("fictitious-case-", line)

    def test_engine_figures_and_nearest_rank_first_text_by_arm(self) -> None:
        loaded = _loaded("fictitious-cluster")
        first = _run(loaded, 0xA1, 2)
        second = _run(loaded, 0xA2, 2)
        second = replace(second, grades=replace(second.grades, engine_in_flight_max=7, engine_preemptions=None))
        against = _run(loaded, 0xB1, 1)
        reading = graded.pair(loaded, [first, second], [against])
        assert isinstance(reading, graded.Reading), reading
        # Twenty measured turns give ranks 10 and 19. Missing turns are excluded from both ranks.
        by_run: dict[str, dict[str, float | None]] = {
            first.metrics.run_id: {f"fictitious-turn-{i}": float(i * 1000) for i in range(20, 10, -1)},
            second.metrics.run_id: {
                **{f"fictitious-turn-{i}": float(i * 1000) for i in range(1, 11)}, "missing-tested-1": None,
            },
            against.metrics.run_id: {"missing-against-1": None, "missing-against-2": None},
        }
        with_timings = graded.with_first_text(reading, by_run)
        self.assertEqual(with_timings.tested.first_text, graded.FirstTextSummary(10.0, 19.0, 21, 1))
        self.assertEqual(with_timings.comparand.first_text, graded.FirstTextSummary(None, None, 2, 2))
        self.assertEqual(with_timings.verdict, reading.verdict)
        lines = graded.lines(with_timings)
        self.assertIn("tested first text p50 10.0 s, p95 19.0 s, turns 21, without first text 1", lines)
        self.assertIn("comparand first text p50 unknown, p95 unknown, turns 2, without first text 2", lines)
        self.assertIn(f"run {first.metrics.run_id} engine in-flight maximum unknown, preemptions 0", lines)
        self.assertIn(f"run {second.metrics.run_id} engine in-flight maximum 7, preemptions unknown", lines)
        self.assertNotIn("fictitious-turn", "\n".join(lines))


class Checks(unittest.TestCase):
    def setUp(self) -> None:
        self.loaded = _loaded("fictitious-cluster")
        self.tested = _run(self.loaded, 0xA1, 2)
        self.against = _run(self.loaded, 0xB1, 1)

    def _refusal(self, tested: list[graded.Run], against: list[graded.Run], expected: str, fix: str) -> report.Problem:
        problem = graded.pair(self.loaded, tested, against)
        assert isinstance(problem, report.Problem), problem
        self.assertIn(expected, problem.problem)
        self.assertIn(fix, problem.fix)
        return problem

    def test_repeated_ids_are_refused_before_the_run_facts(self) -> None:
        bad = replace(self.tested, metrics=replace(self.tested.metrics, slice="judgments"))
        spelled_differently = replace(bad, metrics=replace(bad.metrics, run_id=bad.metrics.run_id.upper()))
        for tested, against in (
            ([bad, spelled_differently], [self.against]),
            ([self.against], [bad, spelled_differently]),
            ([bad], [spelled_differently]),
        ):
            with self.subTest(tested=tested, against=against):
                self._refusal(tested, against, "run id is repeated", "Pass each recorded run once, in one arm.")

    def test_each_runs_checks_are_ordered_and_the_tested_arm_goes_first(self) -> None:
        partial = replace(self.tested, metrics=replace(self.tested.metrics, partial=True))
        bad_tree = replace(partial, grades=replace(partial.grades, git_sha=None))
        missing_hash = _facts(bad_tree, DOOR_KEY, config_hash=None)
        wrong_slice = replace(missing_hash, metrics=replace(missing_hash.metrics, slice="judgments"))
        bad_against = replace(self.against, metrics=replace(self.against.metrics, slice="judgments"))
        for broken, expected, fix in (
            (wrong_slice, "outside the", f"Pass a recorded {SLICE} run."),
            (missing_hash, "partial", f"eval run --slice {SLICE}"),
            (replace(missing_hash, metrics=replace(missing_hash.metrics, partial=False)),
             "no recorded config hash", f"eval run --slice {SLICE}"),
            (replace(bad_tree, metrics=replace(bad_tree.metrics, partial=False)),
             "no recorded git tree", f"eval run --slice {SLICE}"),
        ):
            with self.subTest(expected=expected):
                problem = self._refusal([broken], [bad_against], expected, fix)
                self.assertIn(self.tested.metrics.run_id, problem.problem)
        odd = _facts(_run(self.loaded, 0xA2, 1), DOOR_KEY, config_hash="d" * 64)
        problem = self._refusal([self.tested, odd], [bad_against], "outside the", f"Pass a recorded {SLICE} run.")
        self.assertIn(self.against.metrics.run_id, problem.problem)

    def test_partial_run_rebuilds_registered_research_flags_and_labels_only_recorded_ids(self) -> None:
        for key, ids in ((research.SAMPLING, research.SAMPLING_IDS), (research.INSTRUCTION, research.INSTRUCTION_IDS)):
            for version in ids:
                with self.subTest(key=key, version=version):
                    run = _facts(self.tested, DOOR_KEY, turn_overrides={key: version})
                    partial = replace(run, metrics=replace(run.metrics, partial=True))
                    path = f"eval run --slice {SLICE} --generation {GENERATION} --stack {PRODUCTION_STACK} --{key} {version}"
                    problem = self._refusal([partial], [self.against], "partial", report.command(path))
                    self.assertEqual(problem.fix, f"Run {report.command(path)} and pair the fresh run.")
                    reading = graded.pair(self.loaded, [run], [self.against])
                    assert isinstance(reading, graded.Reading), reading
                    sampling = version if key == research.SAMPLING else "shipped"
                    instruction = version if key == research.INSTRUCTION else "shipped"
                    self.assertEqual(reading.tested.label, (
                        f"baseline shipped, thinking shipped, sampling {sampling}, instruction {instruction}"
                    ))

    def test_unregistered_research_ids_are_named_without_offering_an_unusable_command(self) -> None:
        for key, version in (
            (research.SAMPLING, "fictitious-sampling@1"), (research.INSTRUCTION, "legal-instruction-fictitious@1"),
        ):
            with self.subTest(key=key):
                run = _facts(self.tested, DOOR_KEY, turn_overrides={key: version})
                partial = replace(run, metrics=replace(run.metrics, partial=True))
                fix = f"Pass a complete {SLICE} run with a recorded generation and reproducible arm."
                problem = self._refusal([partial], [self.against], "partial", fix)
                self.assertEqual(problem.fix, fix)
                reading = graded.pair(self.loaded, [run], [self.against])
                assert isinstance(reading, graded.Reading), reading
                self.assertIn(f", {key} {version}", reading.tested.label)

    def test_partial_thinking_retry_reconstructs_the_arm_flags_once(self) -> None:
        baseline = "plan-off"
        retrieval = {**baselines.BASELINES[baseline], "abstention.floor": 0}
        for budget, selection in (("off", "tuning"), (123, "unsigned")):
            with self.subTest(budget=budget, selection=selection):
                tested = _facts(self.tested, DOOR_KEY, baseline=baseline, turn_overrides={**retrieval, BUDGET_KEY: budget})
                tested = _facts(tested, SELECTION_KEY, **{BUDGET_KEY: budget, selection: True})
                tested = replace(tested, metrics=replace(tested.metrics, stack=CI_STACK, partial=True))
                problem = self._refusal([tested], [self.against], "partial", f"eval run --slice {SLICE}")
                expected_path = (
                    f"eval run --slice {SLICE} --generation {GENERATION} --stack {CI_STACK} "
                    f"--{selection} --thinking-budget {budget} --baseline {baseline} --override abstention.floor=0"
                )
                self.assertEqual(problem.fix, f"Run {report.command(expected_path)} and pair the fresh run.")
                self.assertEqual(shlex.split(problem.fix).count("--thinking-budget"), 1)
                self.assertNotIn(f"{BUDGET_KEY}=", problem.fix)

                tested = replace(tested, metrics=replace(tested.metrics, partial=False))
                against = _facts(self.against, SELECTION_KEY, **{selection: True})
                against = replace(against, metrics=replace(against.metrics, stack=CI_STACK))
                reading = graded.pair(self.loaded, [tested], [against])
                assert isinstance(reading, graded.Reading), reading
                self.assertEqual(reading.tested.label, "baseline plan-off, overrides abstention.floor"
                                 + research_qa_slice.thinking_budget_detail(budget) + ", sampling shipped, instruction shipped")

    def test_within_arm_checks_precede_common_ground_checks(self) -> None:
        different_ground = replace(self.against, metrics=replace(self.against.metrics, generation_id="other-fictitious"))
        second = _run(self.loaded, 0xA2, 0)
        selection_changed = _facts(second, SELECTION_KEY, tuning=True)
        thinking_changed = _facts(selection_changed, SELECTION_KEY, **{BUDGET_KEY: "off"})
        config_changed = _facts(thinking_changed, DOOR_KEY, config_hash="f" * 64)
        for tested, against, expected in (
            ([self.tested, config_changed], [different_ground], "tested arm has different config hashes"),
            ([self.tested], [different_ground, config_changed], "comparand arm has different config hashes"),
            ([self.tested, thinking_changed], [different_ground], "tested arm has different thinking arms"),
            ([self.tested, selection_changed], [different_ground], "tested arm has different selection marks"),
            ([self.tested], [different_ground, selection_changed], "comparand arm has different selection marks"),
        ):
            with self.subTest(expected=expected):
                self._refusal(tested, against, expected, "run the odd one again with the arm's flags")

    def test_common_ground_checks_in_order(self) -> None:
        selection_changed = _facts(self.against, SELECTION_KEY, unsigned=True)
        definition_changed = _facts(selection_changed, SELECTION_KEY, definition="fictitious-definition")
        different_set = replace(definition_changed, metrics=replace(
            definition_changed.metrics, eval_set_version="another-fictitious-version", set_digest="e" * 64,
        ))
        different_digest = replace(different_set, metrics=replace(different_set.metrics, eval_set_version=self.loaded.version))
        different_tree = replace(different_set, grades=replace(different_set.grades, git_sha="d" * 40))
        different_stack = replace(different_tree, metrics=replace(different_tree.metrics, stack=CI_STACK))
        different_generation = replace(different_stack, metrics=replace(different_stack.metrics, generation_id="fictitious-other"))
        for broken, expected in (
            (different_generation, "generations"), (different_stack, "stacks"), (different_tree, "git trees"),
            (different_set, "eval-set versions or digests"), (different_digest, "eval-set versions or digests"),
            (definition_changed, "research definitions"), (selection_changed, "selection marks"),
        ):
            with self.subTest(expected=expected):
                self._refusal([self.tested], [broken], f"different {expected}", "Run the older arm again on the other's ground.")

    def test_checkout_check_precedes_row_checks_and_retries_with_every_id(self) -> None:
        other_tested = _run(self.loaded, 0xA2, 1)
        other_against = _run(self.loaded, 0xB2, 2)
        incomplete_rows = replace(self.tested, grades=replace(self.tested.grades, results=()))
        left, right = [incomplete_rows, other_tested], [self.against, other_against]
        retry = report.command(
            f"eval pair --run {left[0].metrics.run_id} --run {left[1].metrics.run_id} "
            f"--against {right[0].metrics.run_id} --against {right[1].metrics.run_id}",
        )
        fix = f"Run {retry} from a checkout at the runs' eval-set version and research definition with the same digest."
        for loaded, tested, against in (
            (replace(self.loaded, version="eval-v-fictitious-other"), left, right),
            (replace(self.loaded, digest="d" * 64), left, right),
            (self.loaded,
             [_facts(run, SELECTION_KEY, definition="fictitious-old") for run in left],
             [_facts(run, SELECTION_KEY, definition="fictitious-old") for run in right]),
        ):
            with self.subTest(loaded_version=loaded.version, loaded_digest=loaded.digest):
                result = graded.pair(loaded, tested, against)
                self.assertEqual(result, report.Problem(
                    "the checkout's eval-set version, digest, or research definition differs from the runs'", fix,
                ))

    def test_row_checks_count_case_ids_in_order_before_measurement(self) -> None:
        case_id, _, metrics = self.tested.metrics.results[0]
        grade, = self.tested.grades.results
        checked = replace(self.tested, metrics=replace(
            self.tested.metrics, repeats=2, results=((case_id, 1, metrics), (case_id, 2, metrics)),
        ))
        missing_cluster = replace(self.loaded, cases_by_id={case_id: {"question": PRIVATE_TEXT}})
        invalid_score = grade._replace(score=-1)
        wrong_prompt = invalid_score._replace(prompt=PRIVATE_TEXT)
        for rows, grades, detail in (
            (((case_id, 1, metrics),), (wrong_prompt,), "rows that differ from its selection or repeats"),
            (checked.metrics.results, (wrong_prompt,), "unmatched rows"),
            (checked.metrics.results, (wrong_prompt, wrong_prompt._replace(repeat=3)), "unmatched rows"),
            (checked.metrics.results, (wrong_prompt, wrong_prompt._replace(repeat=2)), "graded rows under another judge prompt"),
            (checked.metrics.results, (invalid_score, invalid_score._replace(repeat=2)), "scores outside the judge schema"),
            (checked.metrics.results, (grade, grade._replace(repeat=2)), "valued cases have no cluster"),
        ):
            with self.subTest(detail=detail), patch.object(graded, "_measure_arm") as measure:
                tested = replace(checked, metrics=replace(checked.metrics, results=rows),
                                 grades=replace(checked.grades, results=grades))
                result = graded.pair(missing_cluster, [tested], [self.against])
                assert isinstance(result, report.Problem), result
                self.assertIn(f"{detail} (case id count 1)", result.problem)
                self.assertIn("Check the recorded rows and the eval set used by the runs", result.fix)
                self.assertNotIn(case_id, result.problem)
                self.assertNotIn(PRIVATE_TEXT, result.problem)
                measure.assert_not_called()

    def test_row_selection_follows_tuning_and_unsigned_marks(self) -> None:
        loaded = _loaded("fictitious-a", "fictitious-b", "fictitious-c")
        counted, held_out, unsigned = loaded.active_ids
        loaded = replace(loaded, held_out_ids=frozenset({held_out}), unsigned_ids=frozenset({unsigned}))
        full = _run(loaded, 0xA1, 1, 2, None)
        for tuning, include_unsigned, ids in (
            (False, False, {counted, held_out}), (True, False, {counted}), (False, True, {counted, held_out, unsigned}),
        ):
            with self.subTest(tuning=tuning, unsigned=include_unsigned):
                selected = _facts(full, SELECTION_KEY, tuning=tuning, unsigned=include_unsigned)
                selected = replace(
                    selected,
                    metrics=replace(selected.metrics, results=tuple(row for row in selected.metrics.results if row[0] in ids)),
                    grades=replace(selected.grades, results=tuple(row for row in selected.grades.results if row.case_id in ids)),
                )
                against = _run(loaded, 0xB1, 1, 2, None)
                against = replace(
                    selected, metrics=replace(selected.metrics, run_id=against.metrics.run_id),
                    grades=replace(selected.grades, run_id=against.grades.run_id),
                )
                self.assertIsInstance(graded.pair(loaded, [selected], [against]), graded.Reading)
                mismatched = replace(selected, metrics=replace(selected.metrics, results=selected.metrics.results[1:]))
                result = graded.pair(loaded, [mismatched], [against])
                assert isinstance(result, report.Problem), result
                self.assertIn("rows that differ from its selection or repeats (case id count 1)", result.problem)


class Boundaries(unittest.TestCase):
    def test_reading_imports_only_scoring_and_report_dependencies(self) -> None:
        names = imports(ast.parse(inspect.getsource(graded)))
        allowed = {
            "gideon.turn.research",
            "gideon.evaluation.baselines", "gideon.evaluation.decision", "gideon.evaluation.judge",
            "gideon.evaluation.research_qa_slice", "gideon.evaluation.evalset.LoadedSet", "gideon.evaluation.evalset.select_cases",
            "gideon.evaluation.rankmetrics2.mean_figure", "gideon.evaluation.rankmetrics2.render_figure",
            "gideon.evaluation.record.ComparandRun", "gideon.evaluation.record.GradedRun",
            "gideon.evaluation.record.GradeRow", "gideon.evaluation.slices.SLICE_RUNNERS", "gideon.host.report",
        }
        self.assertEqual({name for name in names if name.split(".")[0] not in sys.stdlib_module_names} - allowed, set())

    def test_gate_command_and_slice_metrics_stay_independent(self) -> None:
        command_tree = ast.parse(inspect.getsource(command))
        slices_tree = ast.parse(inspect.getsource(slices))
        names = imports(command_tree) | imports(slices_tree)
        module = graded.__name__
        self.assertFalse(any(name == module or name.startswith(f"{module}.") for name in names))
        metrics = [
            ast.unparse(node.value) for node in ast.walk(slices_tree)
            if isinstance(node, ast.keyword) and node.arg == "decision"
            and not (isinstance(node.value, ast.Constant) and node.value.value is None)
        ]
        self.assertCountEqual(metrics, [
            "guardrails_slice.FALSE_REFUSAL", "research_qa_slice.IN_EVIDENCE", "research_qa_slice.COMPLETE_IN_EVIDENCE",
            "longcontext_slice.CORRECT",
        ])
        self.assertIs(SPEC.decision, research_qa_slice.COMPLETE_IN_EVIDENCE)
