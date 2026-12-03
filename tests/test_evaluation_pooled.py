"""Pooled judgments over fictitious rankings and hand-computed grades."""

import ast
import inspect
import sys
import unittest
from dataclasses import replace
from math import log2
from typing import cast

from test_evaluation_assessments import FIXTURE_MODEL, FIXTURE_PROMPT
from test_evaluation_pairing import (
    COMPARAND_ID,
    COMPARAND_ONLY,
    FIRST,
    GOLD,
    GRADE_TEXT,
    QUESTION,
    SECOND,
    SHARED,
    SHIFTED,
    TESTED_HOLE,
    TESTED_ID,
    TESTED_ONLY,
    UNGRADED,
    ResultRow,
    _loaded,
    _ranking,
    imports,
    recorded_run,
    row,
)
from test_golddrop_slice import GoldDropHost, _context

from gideon.evaluation import assessments, decision, pairing, pooled
from gideon.evaluation.evalset import LoadedSet
from gideon.evaluation.judgments import KAPPA_NO_PAIRS, Judgment
from gideon.evaluation.judgments_slice import run_judgments
from gideon.evaluation.rankmetrics import RELEVANT_GRADE, Coordinates
from gideon.host import report
from gideon.host.render.ci import CI_STACK
from gideon.host.report import Problem

FILE_DIGEST = "a" * 64
CAPTION = "FICTITIOUS CAPTION TO KEEP OUT OF THE REPORT"
PRIVATE_PATH = "/fictitious/private/assessments.jsonl"
NON_HOLE: Coordinates = (*SHARED[:2], 60, 72)


def _scored(
    case_id: str, ranking: tuple[Coordinates, ...], ndcg: float | None, hole: float | None, **fields: object,
) -> ResultRow:
    metrics = {"dropped": [], "dropped_passages": 0, "ndcg_at_10": ndcg, "hole_at_10": hole, **fields}
    return row(case_id, top_ten=_ranking(*ranking), **metrics)


def _pair(loaded: LoadedSet, tested: tuple[ResultRow, ...], comparand: tuple[ResultRow, ...]) -> pairing.Reading:
    reading = pairing.pair(loaded, recorded_run(loaded, TESTED_ID, tested), recorded_run(loaded, COMPARAND_ID, comparand))
    assert isinstance(reading, pairing.Reading), reading
    return reading


def _assessment_file(grades: dict[str, dict[Coordinates, int]]) -> assessments.Assessments:
    return assessments.Assessments(grades, FIXTURE_PROMPT, FIXTURE_MODEL)


class Figures(unittest.TestCase):
    def setUp(self) -> None:
        loaded = _loaded()
        self.loaded = replace(loaded, judgments=tuple(
            replace(judgment, grade=2) if judgment.query_id == FIRST and judgment.assessment == "primary" else judgment
            for judgment in loaded.judgments
        ))
        self.reading = _pair(self.loaded, (
            _scored(FIRST, (SHARED, TESTED_HOLE, GOLD), 0.5, 0.666667,
                    assessor_grade=GRADE_TEXT, caption=CAPTION, path=PRIVATE_PATH),
        ), (
            _scored(FIRST, (SHIFTED, GOLD), 0.630930, 0.5),
        ))

    def test_added_grades_use_both_arms_holes_and_keep_an_unassessed_rank(self) -> None:
        judged = _assessment_file({
            FIRST: {TESTED_HOLE: 3, SHIFTED: 1, NON_HOLE: 3, GOLD: 0},
            SECOND: {SHARED: 3},
        })
        reading = pooled.read(self.loaded, self.reading, judged, FILE_DIGEST)
        assert isinstance(reading, pooled.Reading), reading
        tested, comparand = reading.tested_figures, reading.comparand_figures
        # SHARED overlaps the other arm's assessed SHIFTED. It keeps rank one
        # at zero gain, so the tested arm's grades still fall at ranks two and three.
        ideal = 3 + 2 / log2(3) + 1 / log2(4)
        tested_ndcg = round((3 / log2(3) + 2 / log2(4)) / ideal, 6)
        comparand_ndcg = round((1 + 2 / log2(3)) / ideal, 6)
        self.assertGreater(tested_ndcg, 0.5)
        self.assertEqual(tested.ndcg_at_10, pairing.MetricSummary(tested_ndcg, 1))
        self.assertEqual(comparand.ndcg_at_10, pairing.MetricSummary(comparand_ndcg, 1))
        self.assertEqual(tested.hole_at_10, pairing.MetricSummary(0.333333, 1))
        self.assertEqual(comparand.hole_at_10, pairing.MetricSummary(0.0, 1))
        self.assertEqual(tested.holes, pooled.HoleCounts(2, 1, 1, (0, 0, 0, 1), int(RELEVANT_GRADE <= 3)))
        self.assertEqual(comparand.holes, pooled.HoleCounts(1, 1, 0, (0, 1, 0, 0), int(RELEVANT_GRADE <= 1)))

        metric = decision.DecisionMetric(
            "pooled_ndcg_at_10", True, lambda metrics: cast(float | None, metrics.get("pooled_ndcg_at_10")),
        )
        expected = decision.paired_decision(
            {FIRST: (tested_ndcg,)}, {FIRST: (comparand_ndcg,)}, self.reading.clusters,
            metric, against=self.reading.comparand.run_id, requested_repeats=1, completed_repeats=1, digest_equal=True,
        )
        self.assertEqual(reading.verdict, expected)

        lines = pooled.lines(reading)
        self.assertEqual(lines, (
            f"assessments SHA-256 {FILE_DIGEST}, prompt {judged.prompt}, model {judged.model}",
            f"tested pooled_ndcg_at_10 mean {tested_ndcg:.6f} count 1",
            f"comparand pooled_ndcg_at_10 mean {comparand_ndcg:.6f} count 1",
            decision.describe(expected),
            "tested pooled_hole_at_10 mean 0.333333 count 1",
            "comparand pooled_hole_at_10 mean 0.000000 count 1",
            "tested top-ten holes 2, assessed 1, unassessed 1, grade 0 0, grade 1 0, grade 2 0, grade 3 1, "
            f"relevant {int(RELEVANT_GRADE <= 3)}",
            "comparand top-ten holes 1, assessed 1, unassessed 0, grade 0 0, grade 1 1, grade 2 0, grade 3 0, "
            f"relevant {int(RELEVANT_GRADE <= 1)}",
            "assessor agreement 1 pairs, four-grade kappa 0.000000, relevant kappa 0.000000",
            "Recall@50 is not pooled because each row records only ten ranks.",
            "The pooled figures rest on a judge model's grades and state no pass or fail of check (2).",
        ))
        for text in (GRADE_TEXT, CAPTION, QUESTION, PRIVATE_PATH, GOLD[0], SHARED[0]):
            self.assertNotIn(text, "\n".join(lines))

    def test_hole_share_is_zero_when_every_hole_has_a_grade_including_zero(self) -> None:
        judged = _assessment_file({FIRST: {SHARED: 0, TESTED_HOLE: 3, SHIFTED: 2}})
        reading = pooled.read(self.loaded, self.reading, judged, FILE_DIGEST)
        assert isinstance(reading, pooled.Reading), reading
        for figures in (reading.tested_figures, reading.comparand_figures):
            self.assertEqual(figures.hole_at_10, pairing.MetricSummary(0.0, 1))
        self.assertEqual(reading.tested_figures.holes, pooled.HoleCounts(2, 2, 0, (1, 0, 0, 1), int(RELEVANT_GRADE <= 3)))
        self.assertEqual(reading.comparand_figures.holes, pooled.HoleCounts(1, 1, 0, (0, 0, 1, 0), int(RELEVANT_GRADE <= 2)))
        self.assertIn(
            f"assessor agreement 0 pairs, four-grade kappa {KAPPA_NO_PAIRS}, relevant kappa {KAPPA_NO_PAIRS}",
            pooled.lines(reading),
        )

    def test_empty_ranking_keeps_its_zero_mean_contribution_and_pair(self) -> None:
        pair = _pair(self.loaded, (
            _scored(FIRST, (GOLD, SHARED), 1.0, 0.5), _scored(SECOND, (), 0.0, None),
        ), (
            _scored(FIRST, (GOLD,), 1.0, 0.0), _scored(SECOND, (GOLD,), 1.0, 0.0),
        ))
        judged = _assessment_file({FIRST: {NON_HOLE: 3, GOLD: 1}})
        reading = pooled.read(self.loaded, pair, judged, FILE_DIGEST)
        assert isinstance(reading, pooled.Reading), reading
        self.assertEqual(reading.tested_figures.ndcg_at_10, pairing.MetricSummary(0.5, 2))
        self.assertEqual(reading.tested_figures.hole_at_10, pairing.MetricSummary(0.5, 1))
        self.assertEqual(reading.tested_figures.holes, pooled.HoleCounts(1, 0, 1, (0, 0, 0, 0), 0))
        for figures, attorney in ((reading.tested_figures, pair.tested_figures),
                                  (reading.comparand_figures, pair.comparand_figures)):
            self.assertEqual(figures.ndcg_at_10, attorney.metrics["ndcg_at_10"])
            self.assertEqual(figures.hole_at_10, attorney.hole_at_10)
        attorney_verdict = next(verdict for verdict in pair.verdicts if verdict.metric == "ndcg_at_10")
        self.assertEqual(reading.verdict.paired, 2)
        self.assertEqual(reading.verdict, replace(attorney_verdict, metric="pooled_ndcg_at_10"))

    def test_added_grade_can_define_ndcg_for_an_attorney_ideal_of_zero(self) -> None:
        loaded = replace(self.loaded, judgments=(Judgment(FIRST, *GOLD, 0, "fictitious-attorney", "primary"),))
        pair = _pair(loaded, (_scored(FIRST, (SHARED,), None, 1.0),), (_scored(FIRST, (), None, None),))
        reading = pooled.read(loaded, pair, _assessment_file({FIRST: {SHARED: 3}}), FILE_DIGEST)
        assert isinstance(reading, pooled.Reading), reading
        self.assertEqual(reading.tested_figures.ndcg_at_10, pairing.MetricSummary(1.0, 1))
        self.assertEqual(reading.comparand_figures.ndcg_at_10, pairing.MetricSummary(0.0, 1))
        self.assertEqual(reading.comparand_figures.hole_at_10, pairing.MetricSummary(None, 0))
        self.assertEqual(reading.verdict.paired, 1)

    def test_agreement_uses_exact_pairs_of_file_and_primary_grades(self) -> None:
        pairs = ((FIRST, 2, 2), (SECOND, 3, 2), (TESTED_ONLY, 1, 0), (COMPARAND_ONLY, 0, 2))
        second = Judgment(FIRST, *SHARED, 3, "fictitious-second-attorney", "second")
        loaded = replace(self.loaded, judgments=(second, *(
            Judgment(query_id, *GOLD, attorney, "fictitious-attorney", "primary")
            for query_id, attorney, _ in pairs
        )))
        grades = {query_id: {GOLD: model} for query_id, _, model in pairs}
        grades[FIRST].update({SHARED: 3, (*GOLD[:2], 1, GOLD[3]): 0})
        grades[UNGRADED] = {GOLD: 3}
        reading = pooled.read(loaded, _pair(loaded, (), ()), _assessment_file(grades), FILE_DIGEST)
        assert isinstance(reading, pooled.Reading), reading
        # Four-grade agreement has 1/4 observed and 1/4 expected. Collapsed
        # agreement has 3/4 observed and 1/2 expected.
        self.assertEqual(reading.agreement, assessments.AssessmentAgreement(4, 3, 1, 0.0, 0.5))
        self.assertIn("assessor agreement 4 pairs, four-grade kappa 0.000000, relevant kappa 0.500000",
                      pooled.lines(reading))


class Checks(unittest.TestCase):
    def test_generation_and_stack_are_checked_before_the_rows(self) -> None:
        loaded = _loaded()
        pair = _pair(loaded, (row(FIRST, top_ten=[]),), ())
        for tested, comparand in (
            (pair.tested, replace(pair.comparand, generation_id="fictitious-other-generation")),
            (pair.tested, replace(pair.comparand, stack=CI_STACK)),
            (replace(pair.tested, generation_id=None), pair.comparand),
            (pair.tested, replace(pair.comparand, generation_id=None)),
            (replace(pair.tested, generation_id=None), replace(pair.comparand, generation_id=None)),
        ):
            with self.subTest(tested=tested.generation_id, comparand=comparand.generation_id, stack=comparand.stack):
                reading = replace(pair, tested=tested, comparand=comparand)
                retry = report.command(f"eval pair --run {tested.run_id} --against {comparand.run_id}")
                self.assertEqual(pooled.read(loaded, reading, _assessment_file({}), FILE_DIGEST), Problem(
                    "the pooled reading requires both runs on the same recorded generation and stack",
                    f"Run {retry} for the attorney-only reading.",
                ))

    def test_reconstruction_refusals_count_rows_in_both_arms_in_check_order(self) -> None:
        loaded = _loaded()
        for fields, detail in (
            ({"dropped": [PRIVATE_PATH], "dropped_passages": 9, "ndcg_at_10": 0.25},
             "dropped entries that do not name primary passages"),
            ({"dropped_passages": 9, "ndcg_at_10": 0.25},
             "dropped entries that do not match recorded dropped_passages"),
            ({"ndcg_at_10": 0.25}, "a recomputed nDCG@10 mismatch with recorded ndcg_at_10"),
        ):
            with self.subTest(detail=detail):
                pair = _pair(loaded, (
                    _scored(FIRST, (GOLD,), 1.0, 0.0, **fields),
                    row(SECOND, dropped=[PRIVATE_PATH], dropped_passages=9, ndcg_at_10=0.25),
                ), (
                    _scored(FIRST, (), 0.0, None, **fields),
                ))
                self.assertEqual(pooled.read(loaded, pair, _assessment_file({}), FILE_DIGEST), Problem(
                    f"pooled reading has {detail} (row count 2)", pairing.JUDGMENTS_FILE_FIX,
                ))

    def test_a_later_arm_drop_name_failure_precedes_a_tested_ndcg_failure(self) -> None:
        loaded = _loaded()
        pair = _pair(loaded, (_scored(FIRST, (GOLD,), 0.25, 0.0),), (
            _scored(FIRST, (GOLD,), 1.0, 0.0, dropped=[PRIVATE_PATH], dropped_passages=1),
        ))
        self.assertEqual(pooled.read(loaded, pair, _assessment_file({}), FILE_DIGEST), Problem(
            "pooled reading has dropped entries that do not name primary passages (row count 1)",
            pairing.JUDGMENTS_FILE_FIX,
        ))

    def test_reconstruction_reads_the_runner_drop_string_and_excludes_its_gain(self) -> None:
        loaded = _loaded()
        dropped = Judgment(FIRST, "fictitious/dropped-source", "b" * 64, 7, 19, 3, "fictitious-attorney", "primary")
        loaded = replace(loaded, active_ids=(FIRST,), judgments=(
            Judgment(FIRST, *GOLD, 1, "fictitious-attorney", "primary"), dropped,
        ))
        host = GoldDropHost()
        host.manifest = {GOLD[0]: GOLD[1]}
        context = replace(_context(host), ranked={FIRST: (GOLD,)})
        result = run_judgments(loaded, "judgments", context)
        self.assertTrue(result.verdict, result.report)
        recorded, = result.results
        self.assertEqual(recorded.metrics["dropped"], [f"{dropped.source_id}@{dropped.sha256}:{dropped.start}-{dropped.end}"])
        pair = _pair(loaded, ((recorded.case_id, recorded.repeat, recorded.metrics),), ())
        reading = pooled.read(loaded, pair, _assessment_file({}), FILE_DIGEST)
        assert isinstance(reading, pooled.Reading), reading
        self.assertEqual(reading.tested_figures.ndcg_at_10, pairing.MetricSummary(1.0, 1))


class Imports(unittest.TestCase):
    def test_pooled_reading_imports_only_scoring_and_report_dependencies(self) -> None:
        names = imports(ast.parse(inspect.getsource(pooled)))
        allowed = {
            "gideon.evaluation.assessments",
            "gideon.evaluation.decision",
            "gideon.evaluation.pairing",
            "gideon.evaluation.evalset.LoadedSet",
            "gideon.evaluation.judgments.coordinates",
            "gideon.evaluation.rankmetrics.Coordinates",
            "gideon.evaluation.rankmetrics.GradedPassage",
            "gideon.evaluation.rankmetrics.RELEVANT_GRADE",
            "gideon.evaluation.rankmetrics.hole_at_10",
            "gideon.evaluation.rankmetrics.ndcg_at_10",
            "gideon.evaluation.rankmetrics2.mean_figure",
            "gideon.evaluation.rankmetrics2.render_figure",
            "gideon.evaluation.rankmetrics2.round_figure",
            "gideon.host.report",
            "gideon.host.report.Problem",
        }
        nonstandard = {name for name in names if name.partition(".")[0] not in sys.stdlib_module_names}
        self.assertEqual(nonstandard - allowed, set())
