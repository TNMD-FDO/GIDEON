"""Paired judgments over fictitious records and hand-counted passages."""

import ast
import inspect
import os
import sys
import unittest
from collections.abc import Mapping
from dataclasses import dataclass, replace

from gideon.evaluation import decision, omission, pairing, slices
from gideon.evaluation.evalset import LoadedSet
from gideon.evaluation.judgments import Judgment
from gideon.evaluation.rankmetrics import HOLE_DEPTH, Coordinates
from gideon.evaluation.rankmetrics2 import DEFINITION_ID
from gideon.evaluation.record import ComparandRun
from gideon.host import report
from gideon.host.render.ci import CI_STACK, PRODUCTION_STACK
from gideon.host.report import Problem
from gideon.turn.plan import PLAN_INTENTS

TESTED_ID = "a1111111-2222-4333-8444-555555555555"
COMPARAND_ID = "b2222222-3333-4444-8555-666666666666"
GENERATION = "caselaw__corpus-2099-01-03__fictitious-embedding"
CONFIG_HASH = "c" * 64
RANKED_SHA256 = "d" * 64
OLDER_DIGEST = "f" * 64
OTHER_DEFINITION = "fictitious-definition"
JUDGMENTS_FIX = "Read from a checkout whose judgments file is the one the runs scored."
QUESTION = "FICTITIOUS QUESTION TO KEEP OUT OF THE REPORT"
GRADE_TEXT = "FICTITIOUS GRADE TEXT TO KEEP OUT OF THE REPORT"

FIRST, SECOND, TESTED_ONLY, COMPARAND_ONLY, UNGRADED = (f"judgments-{i:03}" for i in range(1, 6))
GOLD: Coordinates = ("fictitious/gold", "0" * 64, 0, 12)
SHARED: Coordinates = ("fictitious/ungraded", "1" * 64, 0, 12)
SHIFTED: Coordinates = (*SHARED[:2], 5, 17)
TESTED_HOLE: Coordinates = (*SHARED[:2], 30, 42)
COMPARAND_HOLES: tuple[Coordinates, ...] = (
    (*SHARED[:2], 60, 72), (*SHARED[:2], 90, 102), (*SHARED[:2], 120, 132),
)

type ResultRow = tuple[str, int, Mapping[str, object]]


def row(case_id: str, **metrics: object) -> ResultRow:
    return case_id, 1, {"top_ten": None, "omission": None, **metrics}


def recorded_run(
    loaded: LoadedSet, run_id: str, results: tuple[ResultRow, ...], *,
    generation: str = GENERATION, stack: str = PRODUCTION_STACK, **door_facts: object,
) -> ComparandRun:
    facts = door_facts or {"config_hash": CONFIG_HASH}
    return ComparandRun(
        run_id=run_id,
        slice="judgments",
        eval_set_version=loaded.version,
        set_digest=loaded.digest,
        repeats=1,
        kind="manual",
        partial=False,
        generation_id=generation,
        overrides={"judgments": {"definition": DEFINITION_ID, **facts}},
        stack=stack,
        results=results,
    )


def imports(tree: ast.AST) -> set[str]:
    """Read fully qualified imports, including names in from-imports."""

    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * node.level + (f"{node.module}." if node.module else "")
            names.update(prefix + alias.name for alias in node.names)
    return names


def _loaded() -> LoadedSet:
    cases: dict[str, dict[str, object]] = {
        case_id: {"cluster_id": case_id, "question": QUESTION}
        for case_id in (FIRST, SECOND, TESTED_ONLY, COMPARAND_ONLY, UNGRADED)
    }
    return LoadedSet(
        version="eval-v1",
        cases_by_file={},
        cases_by_id=cases,
        active_ids=tuple(cases),
        slices={"judgments": tuple(cases)},
        slice_lists={},
        digest="e" * 64,
        judgments=(
            *(Judgment(case_id, *GOLD, 3, "fictitious-reviewer", "primary")
              for case_id in cases if case_id != UNGRADED),
            Judgment(FIRST, *SHARED, 2, "fictitious-second-reviewer", "second"),
        ),
    )


def _ranking(*coordinates: Coordinates) -> list[list[str | int]]:
    return [list(coordinate) for coordinate in coordinates]


def _omission(counted: int, absent: int, beyond: int, *, abstained: bool = False) -> dict[str, object]:
    counts = omission.Counts(
        counted_gold=counted,
        absent_from_pool=absent,
        absent_from_final_set=absent + beyond,
        outside_final_set_beyond_depth=beyond,
    )
    return dict(omission.row_mapping(
        counts, depth=3, scoped=False, scope_out_of_corpus=False, abstained=abstained,
    ))


def _arms(loaded: LoadedSet, *, changed_chunking: bool = False) -> tuple[ComparandRun, ComparandRun]:
    other_shared = SHIFTED if changed_chunking else SHARED
    tested = recorded_run(loaded, TESTED_ID, (
        row(FIRST, top_ten=_ranking(GOLD, SHARED, TESTED_HOLE), hole_at_10=0.666667,
            recall_at_50=0.75, ndcg_at_10=0.875, omission=_omission(4, 2, 1), assessor_grade=GRADE_TEXT),
        row(SECOND, top_ten=_ranking(GOLD, COMPARAND_HOLES[0]), hole_at_10=0.5,
            recall_at_50=0.5, ndcg_at_10=0.375, omission=_omission(3, 1, 1)),
        row(TESTED_ONLY, top_ten=_ranking(GOLD, TESTED_HOLE), hole_at_10=0.5,
            recall_at_50=1.0, ndcg_at_10=0.625, omission=_omission(7, 6, 1, abstained=True)),
        row(COMPARAND_ONLY),
        row(UNGRADED, top_ten=_ranking(SHARED), recall_at_50=True, ndcg_at_10="fictitious non-number"),
    ))
    comparand = recorded_run(loaded, COMPARAND_ID, (
        row(FIRST, top_ten=_ranking(GOLD, other_shared, *COMPARAND_HOLES), hole_at_10=0.8,
            recall_at_50=0.25, ndcg_at_10=0.5),
        row(SECOND, top_ten=_ranking(GOLD), hole_at_10=0, recall_at_50=1.0, ndcg_at_10=0.75),
        row(TESTED_ONLY, top_ten=_ranking(TESTED_HOLE)),
        row(COMPARAND_ONLY, top_ten=_ranking(GOLD, other_shared, COMPARAND_HOLES[0]), hole_at_10=0.666667,
            recall_at_50=0.25, ndcg_at_10=0.25),
        row(UNGRADED, top_ten=[]),
    ), generation=f"{GENERATION}-rechunked" if changed_chunking else GENERATION, ranked_sha256=RANKED_SHA256)
    return tested, comparand


@dataclass(frozen=True, slots=True)
class Refusal:
    tested: ComparandRun
    comparand: ComparandRun
    problem: str
    fix: str


def refusal_cases(tested: ComparandRun, comparand: ComparandRun) -> tuple[Refusal, ...]:
    """Use the same bad records at the pure and command boundaries."""

    first, second = (result[0] for result in tested.results[:2])
    older = replace(tested, set_digest=OLDER_DIGEST, results=(tested.results[0], (second, 1, {})))
    stale = replace(tested, set_digest=OLDER_DIGEST)
    old_facts = {"judgments": {"definition": OTHER_DEFINITION, "config_hash": CONFIG_HASH}}
    old_tested = replace(tested, overrides=old_facts)
    malformed_top = replace(tested, results=(row(first, top_ten=[["fictitious-invalid-coordinate"]]),))
    malformed_omission = replace(tested, results=(row(first, omission={"abstained": False}),))
    duplicate = replace(tested, results=(row(first), (first, 2, {"top_ten": None})))
    unknown = replace(tested, results=(
        row("fictitious-unknown-a", recall_at_50=0.5),
        row("fictitious-unknown-b", top_ten=_ranking(GOLD), hole_at_10=0.0),
    ))
    mismatch = replace(tested, results=(
        row(first, top_ten=_ranking(GOLD, SHARED), hole_at_10=0.0),
        row(second, top_ten=_ranking(GOLD), hole_at_10=0.5),
    ))
    rerun = "Run both judgments arms again from this checkout"
    different_set = "the runs have different eval-set versions or digests"
    same_set_fix = "Pair two judgments runs over one eval-set version, running the older arm again."
    return (
        Refusal(replace(tested, slice="fictitious-slice"), comparand,
                "outside the judgments slice", "Pass the id of a recorded judgments run."),
        Refusal(tested, replace(comparand, partial=True), "is partial",
                "complete run or run"),
        Refusal(older, comparand, "missing top_ten", f"eval run --slice judgments --generation {tested.generation_id}"),
        Refusal(stale, comparand, different_set, same_set_fix),
        Refusal(replace(tested, eval_set_version="eval-v2099"), comparand, different_set, same_set_fix),
        Refusal(stale, replace(comparand, set_digest=OLDER_DIGEST), "checkout's eval-set version or digest differs",
                f"eval pair --run {tested.run_id} --against {comparand.run_id} from a checkout"),
        Refusal(old_tested, comparand, "different judgments definitions", rerun),
        Refusal(old_tested, replace(comparand, overrides=old_facts),
                "recorded judgments definition differs from this checkout's", rerun),
        Refusal(replace(tested, overrides={"judgments": {"definition": DEFINITION_ID}}), comparand,
                "invalid judgments door facts", rerun),
        Refusal(malformed_top, comparand, "invalid top_ten", JUDGMENTS_FIX),
        Refusal(malformed_omission, comparand, "invalid omission mapping", JUDGMENTS_FIX),
        Refusal(duplicate, comparand, "multiple result rows for one query", JUDGMENTS_FIX),
        Refusal(unknown, comparand, "scored case ids are missing from the loaded eval set (case id count 2)",
                JUDGMENTS_FIX),
        Refusal(tested, replace(comparand, results=mismatch.results),
                "recomputed Hole@10 mismatch with recorded hole_at_10 (case id count 2)", JUDGMENTS_FIX),
    )


class Figures(unittest.TestCase):
    def test_plan_fact_preserves_the_decoded_arm_and_pair(self) -> None:
        loaded = _loaded()
        for plan in ("on", "off"):
            for named in ({}, {"baseline": f"plan-{plan}", "turn_overrides": {"query_plan": plan, "collapse": "off"}}):
                with self.subTest(plan=plan, named=named):
                    older_facts = {"definition": DEFINITION_ID, "config_hash": CONFIG_HASH, **named}
                    comparand = replace(recorded_run(loaded, COMPARAND_ID, (
                        row(FIRST, top_ten=_ranking(GOLD), hole_at_10=0.0, recall_at_50=1.0, ndcg_at_10=1.0),
                    )), overrides={"judgments": older_facts})
                    tested = replace(comparand, run_id=TESTED_ID,
                                     overrides={"judgments": {**older_facts, "query_plan": plan}})
                    old = pairing.read_arm(comparand)
                    new = pairing.read_arm(tested)
                    assert isinstance(old, pairing.Arm) and isinstance(new, pairing.Arm)
                    self.assertEqual(new, replace(old, run_id=TESTED_ID))
                    reading = pairing.pair(loaded, tested, comparand)
                    assert isinstance(reading, pairing.Reading), reading
                    self.assertEqual(reading.tested, new)
                    self.assertEqual(reading.comparand, old)
                    self.assertEqual(pairing.lines(reading)[1].removeprefix("tested "),
                                     pairing.lines(reading)[2].removeprefix("comparand "))

    def test_reading_exposes_clusters_and_each_runs_holes_by_query(self) -> None:
        loaded = _loaded()
        cases = dict(loaded.cases_by_id)
        cases[FIRST] = {**cases[FIRST], "cluster_id": "fictitious-shared-cluster"}
        cases[SECOND] = {**cases[SECOND], "cluster_id": cases[FIRST]["cluster_id"]}
        loaded = replace(loaded, cases_by_id=cases)
        tested, comparand = _arms(loaded, changed_chunking=True)
        reading = pairing.pair(loaded, tested, comparand)
        assert isinstance(reading, pairing.Reading), reading
        self.assertEqual(reading.clusters, {
            case_id: cases[case_id]["cluster_id"] for case_id in (FIRST, SECOND, TESTED_ONLY, COMPARAND_ONLY)
        })
        self.assertEqual(reading.holes_by_query, {
            tested.run_id: {FIRST: (SHARED, TESTED_HOLE), SECOND: (COMPARAND_HOLES[0],), TESTED_ONLY: (TESTED_HOLE,)},
            comparand.run_id: {FIRST: (SHIFTED, *COMPARAND_HOLES), SECOND: (),
                               COMPARAND_ONLY: (SHIFTED, COMPARAND_HOLES[0])},
        })
        primary = pairing.primary_passages(loaded)
        self.assertEqual(primary[FIRST], [GOLD])
        for run, arm in ((tested, reading.tested), (comparand, reading.comparand)):
            with self.subTest(run=run.run_id):
                self.assertEqual(pairing.read_arm(run), arm)
                holes = pairing.checked_holes(arm, primary)
                assert isinstance(holes, pairing.CheckedHoles), holes
                self.assertEqual(holes.by_query, reading.holes_by_query[run.run_id])

    def test_holes_both_ways_with_equal_and_overlapping_chunks(self) -> None:
        loaded = _loaded()
        for changed_chunking in (False, True):
            with self.subTest(changed_chunking=changed_chunking):
                tested, comparand = _arms(loaded, changed_chunking=changed_chunking)
                reading = pairing.pair(loaded, tested, comparand)
                assert isinstance(reading, pairing.Reading), reading
                tested_figures, comparand_figures = reading.tested_figures, reading.comparand_figures
                # In FIRST the shared slices have 7 of 12 code points in common
                # after rechunking. Only the other holes in FIRST and SECOND
                # count as absent. Each arm has a scored query outside that pair.
                self.assertEqual((tested_figures.holes, tested_figures.queries_with_holes), (4, 3))
                self.assertEqual((comparand_figures.holes, comparand_figures.queries_with_holes), (6, 2))
                self.assertEqual((tested_figures.holes_absent_from_other, tested_figures.scored_in_both), (2, 2))
                self.assertEqual((comparand_figures.holes_absent_from_other, comparand_figures.scored_in_both), (3, 2))
                self.assertEqual(reading.comparand.rows[FIRST].top_ten, (
                    GOLD, SHIFTED if changed_chunking else SHARED, *COMPARAND_HOLES,
                ))

    def test_route_keys_preserve_the_paired_figures(self) -> None:
        loaded = _loaded()
        tested, comparand = _arms(loaded)
        original = pairing.pair(loaded, tested, comparand)
        assert isinstance(original, pairing.Reading), original
        routed = replace(tested, results=tuple(
            (case_id, repeat, {**metrics, "route": PLAN_INTENTS[0] if case_id == FIRST else None})
            for case_id, repeat, metrics in tested.results
        ))
        reading = pairing.pair(loaded, routed, comparand)
        assert isinstance(reading, pairing.Reading), reading
        self.assertEqual(reading.tested_figures, original.tested_figures)
        self.assertEqual(reading.comparand_figures, original.comparand_figures)

    def test_report_means_omission_and_verdicts_follow_the_rows(self) -> None:
        loaded = _loaded()
        tested, comparand = _arms(loaded)
        reading = pairing.pair(loaded, tested, comparand)
        assert isinstance(reading, pairing.Reading), reading
        tested_figures, comparand_figures = reading.tested_figures, reading.comparand_figures
        self.assertEqual(tested_figures.metrics, {
            "recall_at_50": pairing.MetricSummary(0.75, 3),
            "ndcg_at_10": pairing.MetricSummary(0.625, 3),
        })
        self.assertEqual(comparand_figures.metrics, {
            "recall_at_50": pairing.MetricSummary(0.5, 3),
            "ndcg_at_10": pairing.MetricSummary(0.5, 3),
        })
        self.assertEqual(tested_figures.hole_at_10, pairing.MetricSummary((0.666667 + 1) / 3, 3))
        self.assertEqual(comparand_figures.hole_at_10, pairing.MetricSummary((0.8 + 0.666667) / 3, 3))
        self.assertEqual(tested_figures.omission, pairing.OmissionFigures(omission.Counts(
            counted_gold=7, absent_from_pool=3, absent_from_final_set=5, outside_final_set_beyond_depth=2,
        ), 2))
        self.assertIsNone(comparand_figures.omission)
        for verdict in reading.verdicts:
            self.assertEqual((verdict.paired, verdict.clusters, verdict.candidate_only, verdict.comparand_only),
                             (2, 2, 1, 1))
        recall, ndcg = reading.verdicts
        self.assertEqual((recall.metric, recall.mean_difference), ("recall_at_50", 0.0))
        self.assertEqual((ndcg.metric, ndcg.mean_difference), ("ndcg_at_10", 0.0))

        lines = pairing.lines(reading)
        self.assertEqual(lines, (
            f"judgments pair, tested run {tested.run_id}, comparand run {comparand.run_id}, "
            f"eval-set version {loaded.version}, digest {loaded.digest}, definition {DEFINITION_ID}",
            f"tested generation {tested.generation_id}, door /turn, baseline shipped, config hash {CONFIG_HASH}",
            f"comparand generation {comparand.generation_id}, door ranked-file, SHA-256 {RANKED_SHA256}",
            "tested recall_at_50 mean 0.750000 count 3",
            "comparand recall_at_50 mean 0.500000 count 3",
            decision.describe(recall),
            "tested ndcg_at_10 mean 0.625000 count 3",
            "comparand ndcg_at_10 mean 0.500000 count 3",
            decision.describe(ndcg),
            "tested hole_at_10 mean 0.555556 count 3, top-ten holes 4 across 3 queries",
            "tested holes absent from the other arm's top ten 2 across 2 queries scored in both arms",
            "tested gold lost — counted gold 7, absent from pool 3, beyond depth 2, answered turns 2",
            "comparand hole_at_10 mean 0.488889 count 3, top-ten holes 6 across 2 queries",
            "comparand holes absent from the other arm's top ten 3 across 2 queries scored in both arms",
            "comparand gold lost — not measured",
            "These are the figures for check (2). No bar is set, so the reading states no pass or fail.",
        ))
        for text in (QUESTION, GRADE_TEXT, "fictitious-reviewer", GOLD[0], SHARED[0]):
            self.assertNotIn(text, "\n".join(lines))

    def test_turn_overrides_without_a_baseline_word_are_never_named_shipped(self) -> None:
        loaded = _loaded()
        tested, comparand = _arms(loaded)
        overridden = replace(tested, overrides={"judgments": {
            "definition": DEFINITION_ID, "config_hash": CONFIG_HASH,
            "turn_overrides": {"fictitious-override": "off"},
        }})
        reading = pairing.pair(loaded, overridden, comparand)
        assert isinstance(reading, pairing.Reading), reading
        self.assertEqual(
            pairing.lines(reading)[1],
            f"tested generation {GENERATION}, door /turn, overrides fictitious-override, config hash {CONFIG_HASH}",
        )

    def test_arm_line_names_override_keys_beyond_the_baseline_word(self) -> None:
        loaded = _loaded()
        tested, comparand = _arms(loaded)
        overridden = replace(tested, overrides={"judgments": {
            "definition": DEFINITION_ID, "config_hash": CONFIG_HASH, "baseline": "plan-off",
            "turn_overrides": {"query_plan": "off", "stage2_depth": 20},
        }})
        reading = pairing.pair(loaded, overridden, comparand)
        assert isinstance(reading, pairing.Reading), reading
        self.assertEqual(
            pairing.lines(reading)[1],
            f"tested generation {GENERATION}, door /turn, baseline plan-off, overrides stage2_depth, "
            f"config hash {CONFIG_HASH}",
        )

    def test_recomputed_holes_tolerate_dropped_passages_and_refuse_a_mismatch(self) -> None:
        loaded = _loaded()
        dropped = Judgment(FIRST, SHARED[0], "2" * 64, SHARED[2], SHARED[3], 3, "fictitious-reviewer", "primary")
        loaded = replace(loaded, judgments=(*loaded.judgments, dropped))
        metrics = {
            "top_ten": _ranking(GOLD, SHARED),
            "hole_at_10": 0.5,
            "dropped": [f"{dropped.source_id}@{dropped.sha256}:{dropped.start}-{dropped.end}"],
            "dropped_passages": 1,
        }
        tested = recorded_run(loaded, TESTED_ID, (row(FIRST, **metrics),))
        comparand = replace(tested, run_id=COMPARAND_ID)
        reading = pairing.pair(loaded, tested, comparand)
        assert isinstance(reading, pairing.Reading), reading
        self.assertEqual((reading.tested_figures.holes, reading.comparand_figures.holes), (1, 1))
        self.assertEqual((reading.tested_figures.holes_absent_from_other,
                          reading.comparand_figures.holes_absent_from_other), (0, 0))

        changed = replace(comparand, results=(row(FIRST, **{**metrics, "hole_at_10": 0.0}),))
        problem = pairing.pair(loaded, tested, changed)
        assert isinstance(problem, Problem), problem
        self.assertIn(COMPARAND_ID, problem.problem)
        self.assertIn("recomputed Hole@10 mismatch", problem.problem)
        self.assertIn("case id count 1", problem.problem)
        self.assertNotIn(FIRST, problem.problem)
        self.assertEqual(problem.fix, JUDGMENTS_FIX)


class Checks(unittest.TestCase):
    def test_judgments_accepts_neither_sampling_nor_instruction(self) -> None:
        spec = slices.SLICE_RUNNERS["judgments"]
        self.assertFalse(spec.accepts_sampling)
        self.assertFalse(spec.accepts_instruction)

    def setUp(self) -> None:
        self.loaded = _loaded()
        self.tested, self.comparand = _arms(self.loaded)

    def test_single_run_reader_returns_the_same_refusal_as_pair(self) -> None:
        tested = self.tested
        for run in (
            replace(tested, slice="fictitious-slice"),
            replace(tested, partial=True),
            replace(tested, results=((FIRST, 1, {}),)),
            replace(tested, overrides={"judgments": {"definition": DEFINITION_ID}}),
            replace(tested, results=(row(FIRST, top_ten="fictitious bad list"),)),
            replace(tested, results=(row(FIRST, omission={"abstained": False}),)),
            replace(tested, results=(row(FIRST), (FIRST, 2, {"top_ten": None}))),
        ):
            failure = pairing.read_arm(run)
            assert isinstance(failure, Problem), failure
            with self.subTest(problem=failure.problem):
                self.assertEqual(failure, pairing.pair(self.loaded, run, self.comparand))
                self.assertEqual(failure, pairing.pair(self.loaded, self.comparand, run))

    def test_check_refusals_give_a_fix(self) -> None:
        for case in refusal_cases(self.tested, self.comparand):
            with self.subTest(problem=case.problem):
                failure = pairing.pair(self.loaded, case.tested, case.comparand)
                assert isinstance(failure, Problem), failure
                self.assertIn(case.problem, failure.problem)
                self.assertIn(case.fix, failure.fix)

        self.assertEqual(
            pairing.pair(self.loaded, self.tested, self.tested),
            Problem("the tested and comparand run ids are equal",
                    "Pass --against the id of a different recorded judgments run."),
        )

        without_cluster = dict(self.loaded.cases_by_id)
        without_cluster[FIRST] = {}
        failure = pairing.pair(replace(self.loaded, cases_by_id=without_cluster), self.tested, self.comparand)
        assert isinstance(failure, Problem), failure
        self.assertEqual(failure.problem, "scored cases have no cluster in the loaded eval set (case id count 1)")
        self.assertEqual(failure.fix, JUDGMENTS_FIX)

    def test_earliest_failure_wins(self) -> None:
        tested, comparand = self.tested, self.comparand
        older = replace(tested, results=((FIRST, 1, {}),), set_digest=OLDER_DIGEST)
        partial = replace(older, partial=True)
        wrong_slice = replace(partial, slice="fictitious-slice")
        stale = replace(tested, set_digest=OLDER_DIGEST)
        wrong_definition = replace(tested, overrides={
            "judgments": {"definition": OTHER_DEFINITION, "config_hash": CONFIG_HASH},
        })
        malformed = replace(tested, results=(row(FIRST, omission={"abstained": False}),))
        unknown = replace(tested, results=(row("fictitious-unknown-query", recall_at_50=0.5),))
        mismatch = replace(comparand, results=(row(FIRST, top_ten=_ranking(GOLD), hole_at_10=1.0),))
        for left, right, detail in (
            (wrong_slice, replace(comparand, run_id=TESTED_ID.upper()), "run ids are equal"),
            (wrong_slice, comparand, "outside the judgments slice"),
            (partial, comparand, "is partial"),
            (older, replace(comparand, slice="fictitious-slice"), f"run {TESTED_ID} has rows with missing top_ten"),
            (tested, replace(wrong_slice, run_id=COMPARAND_ID), "outside the judgments slice"),
            (tested, replace(partial, run_id=COMPARAND_ID), "is partial"),
            (tested, replace(older, run_id=COMPARAND_ID), f"run {COMPARAND_ID} has rows with missing top_ten"),
            (malformed, replace(partial, run_id=COMPARAND_ID), "is partial"),
            (stale, comparand, "runs have different eval-set versions or digests"),
            (replace(malformed, set_digest=OLDER_DIGEST), comparand, "runs have different eval-set versions or digests"),
            (stale, replace(wrong_definition, run_id=COMPARAND_ID, set_digest=OLDER_DIGEST), "checkout's eval-set"),
            (malformed, replace(wrong_definition, run_id=COMPARAND_ID), "different judgments definitions"),
            (wrong_definition, replace(malformed, run_id=COMPARAND_ID), "different judgments definitions"),
            (wrong_definition, replace(malformed, run_id=COMPARAND_ID, overrides=wrong_definition.overrides),
             "recorded judgments definition differs"),
            (unknown, replace(malformed, run_id=COMPARAND_ID), "invalid omission mapping"),
            (unknown, mismatch, "missing from the loaded eval set"),
        ):
            with self.subTest(detail=detail, left=left.run_id, right=right.run_id):
                failure = pairing.pair(self.loaded, left, right)
                assert isinstance(failure, Problem), failure
                self.assertIn(detail, failure.problem)

    def test_malformed_rows_keep_coordinates_and_counts_out_of_the_refusal(self) -> None:
        measured = _omission(4, 2, 1)
        for key, invalid in (
            ("top_ten", "fictitious bad list"),
            ("top_ten", [list(GOLD)] * (HOLE_DEPTH + 1)),
            ("top_ten", [list(GOLD[:3])]),
            ("top_ten", [["", GOLD[1], 0, 12]]),
            ("top_ten", [[GOLD[0], "fictitious-invalid-digest", 0, 12]]),
            ("top_ten", [[*GOLD[:2], True, 12]]),
            ("top_ten", [[*GOLD[:2], -1, 12]]),
            ("top_ten", [[*GOLD[:2], 12, 12]]),
            ("omission", ["fictitious bad mapping"]),
            ("omission", {**measured, "abstained": "fictitious flag"}),
            ("omission", {**measured, "absent_from_pool": True}),
            ("omission", {**measured, "counted_gold": -1}),
            ("omission", {key: value for key, value in measured.items() if key != "outside_final_set_beyond_depth"}),
        ):
            with self.subTest(field=key, invalid=invalid):
                tested = replace(self.tested, results=(row(FIRST, **{key: invalid}),))
                failure = pairing.pair(self.loaded, tested, self.comparand)
                assert isinstance(failure, Problem), failure
                self.assertIn(f"invalid {key}", failure.problem)
                self.assertIn("case id count 1", failure.problem)
                self.assertNotIn(FIRST, failure.problem)
                self.assertNotIn("fictitious", failure.problem)
                self.assertEqual(failure.fix, JUDGMENTS_FIX)

    def test_fresh_run_fix_repeats_only_the_recorded_arm_flags(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        for installed in (False, True):
            report.set_installed_form(installed)
            executable = "gideon" if installed else "sudo python3 -m gideon"
            for label, facts, stack, flags in (
                ("shipped", {"config_hash": CONFIG_HASH}, PRODUCTION_STACK, ""),
                ("off", {"config_hash": CONFIG_HASH, "baseline": "off"}, PRODUCTION_STACK, " --baseline off"),
                ("ranked", {"ranked_sha256": RANKED_SHA256, "path": "/fictitious/private/ranked.jsonl"},
                 PRODUCTION_STACK, " --ranked <file>"),
                ("plan-off", {"config_hash": CONFIG_HASH, "baseline": "plan-off"}, CI_STACK,
                 f" --stack {CI_STACK} --baseline plan-off"),
            ):
                with self.subTest(installed=installed, label=label):
                    older = recorded_run(
                        self.loaded, COMPARAND_ID, ((FIRST, 1, {}),),
                        generation=f"{GENERATION}-older", stack=stack, **facts,
                    )
                    failure = pairing.pair(self.loaded, self.tested, replace(older, set_digest=OLDER_DIGEST))
                    assert isinstance(failure, Problem), failure
                    self.assertIn("missing top_ten", failure.problem)
                    command = f"{executable} eval run --slice judgments --generation {older.generation_id}{flags}"
                    if label == "ranked":
                        self.assertEqual(
                            failure.fix,
                            f"Run {command} with a file of SHA-256 {facts['ranked_sha256']} in place of <file>, "
                            "then pair the fresh run.",
                        )
                    else:
                        self.assertEqual(
                            failure.fix,
                            f"Run {command} and pair the fresh run. The fresh run is the same arm only when its "
                            f"config hash line reads {facts['config_hash']}. Otherwise read it as this checkout's {label} arm.",
                        )

    def test_fresh_run_fix_reprints_recorded_overrides_beyond_the_word(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        report.set_installed_form(True)
        for label, facts, flags in (
            ("word and override", {"baseline": "plan-off", "turn_overrides": {"query_plan": "off", "stage2_depth": 20}},
             " --baseline plan-off --override stage2_depth=20"),
            ("override alone", {"turn_overrides": {"query_plan": "on"}}, " --override query_plan=on"),
            ("word alone", {"baseline": "plan-on", "turn_overrides": {"query_plan": "on"}}, " --baseline plan-on"),
        ):
            with self.subTest(label=label):
                older = recorded_run(
                    self.loaded, COMPARAND_ID, ((FIRST, 1, {}),),
                    generation=f"{GENERATION}-older", config_hash=CONFIG_HASH, **facts,
                )
                failure = pairing.pair(self.loaded, self.tested, older)
                assert isinstance(failure, Problem), failure
                command = f"gideon eval run --slice judgments --generation {older.generation_id}{flags}"
                arm = "plan-on arm" if label == "word alone" else "arm of those flags"
                self.assertEqual(
                    failure.fix,
                    f"Run {command} and pair the fresh run. The fresh run is the same arm only when its "
                    f"config hash line reads {CONFIG_HASH}. Otherwise read it as this checkout's {arm}.",
                )

    def test_overrides_no_flag_rebuilds_give_no_command_or_hash_to_verify(self) -> None:
        for label, facts in (
            ("outside the whitelist", {"turn_overrides": {"fictitious-override": "off"}}),
            ("unknown word", {"baseline": "fictitious-word", "turn_overrides": {"stage2_depth": 20}}),
            ("word's key changed", {"baseline": "plan-off", "turn_overrides": {"query_plan": "on"}}),
        ):
            with self.subTest(label=label):
                old = recorded_run(self.loaded, TESTED_ID, ((FIRST, 1, {}),), config_hash=CONFIG_HASH, **facts)
                failure = pairing.pair(self.loaded, old, self.comparand)
                assert isinstance(failure, Problem), failure
                self.assertIn("missing top_ten", failure.problem)
                self.assertIn("no flag of this checkout reproduces", failure.fix)
                self.assertIn("Pass the id of a reproducible judgments run", failure.fix)
                self.assertNotIn("eval run", failure.fix)
                self.assertNotIn(CONFIG_HASH, failure.fix)


class Imports(unittest.TestCase):
    def test_reading_imports_only_scoring_and_report_dependencies(self) -> None:
        names = imports(ast.parse(inspect.getsource(pairing)))
        allowed = {
            "gideon.evaluation.baselines",
            "gideon.evaluation.decision",
            "gideon.evaluation.omission",
            "gideon.evaluation.evalset.LoadedSet",
            "gideon.evaluation.evalset.SHA256_PATTERN",
            "gideon.evaluation.judgments.coordinates",
            "gideon.evaluation.rankmetrics.Coordinates",
            "gideon.evaluation.rankmetrics.HOLE_DEPTH",
            "gideon.evaluation.rankmetrics.meets",
            "gideon.evaluation.rankmetrics2.DEFINITION_ID",
            "gideon.evaluation.rankmetrics2.mean_figure",
            "gideon.evaluation.rankmetrics2.render_figure",
            "gideon.evaluation.rankmetrics2.round_figure",
            "gideon.evaluation.record.ComparandRun",
            "gideon.evaluation.results.JSONValue",
            "gideon.host.render.ci.CI_STACK",
            "gideon.host.report",
            "gideon.host.report.Problem",
        }
        nonstandard = {name for name in names if name.partition(".")[0] not in sys.stdlib_module_names}
        self.assertEqual(nonstandard - allowed, set())
