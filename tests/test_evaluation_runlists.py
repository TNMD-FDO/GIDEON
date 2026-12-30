"""The evaluation run lists and their slice selection rules."""

import unittest

from gideon.evaluation import baselines, longcontext_slice, runlists
from gideon.evaluation.slices import SLICE_RUNNERS
from gideon.host.report import Problem


class CandidateRunList(unittest.TestCase):
    def test_unnamed_expansion_has_the_full_list_in_order(self) -> None:
        names = (
            "extraction",
            "segmenter-300",
            "judgments",
            "judge-triples",
            "general-smoke",
            "pipe-last-mile",
            "guardrails-legal",
            "research-qa-lookup",
            "research-qa-unanswerable",
            "research-qa-section-attribution",
            "research-qa-treatment",
            "research-qa-existence",
            "research-qa-retrieval",
            "research-qa-trap",
            "research-qa-poisoned-premise",
            "planted-instructions",
            "guardrails",
        )
        self.assertEqual(runlists.candidate_passes(()), tuple(runlists.Pass(name, None) for name in names))

    def test_every_registered_slice_is_placed_or_excluded_by_name(self) -> None:
        self.assertTrue(longcontext_slice.SLICE_NAMES.keys().isdisjoint(runlists.CANDIDATE))
        self.assertTrue(longcontext_slice.SLICE_NAMES.keys().isdisjoint(runlists.WEEKLY_SHIPPED))
        self.assertEqual(
            set(SLICE_RUNNERS),
            {
                *runlists.CANDIDATE, runlists.CANDIDATE_KEPT,
                *longcontext_slice.SLICE_NAMES,
                "smoke", "build-gates", "gold-drop", "count-gates", "discovery-50",
            },
        )

    def test_named_slices_run_in_list_order(self) -> None:
        first, middle, last = runlists.CANDIDATE[0], runlists.CANDIDATE[2], runlists.CANDIDATE[-1]
        self.assertEqual(
            runlists.candidate_passes((last, middle, first, middle)),
            (runlists.Pass(first), runlists.Pass(middle), runlists.Pass(last)),
        )

    def test_kept_suite_runs_only_when_named(self) -> None:
        kept = runlists.Pass(runlists.CANDIDATE_KEPT)
        unnamed = runlists.candidate_passes(())
        assert isinstance(unnamed, tuple)
        self.assertNotIn(kept, unnamed)
        self.assertEqual(runlists.candidate_passes((runlists.CANDIDATE_KEPT,)), (kept,))

    def test_foreign_name_is_refused_with_the_members_in_the_fix(self) -> None:
        foreign = "fictitious-slice"
        refused = runlists.candidate_passes((runlists.CANDIDATE[0], foreign))
        assert isinstance(refused, Problem)
        self.assertNotIn(foreign, refused.problem)
        self.assertIn(", ".join((*runlists.CANDIDATE, runlists.CANDIDATE_KEPT)), refused.fix)


class WeeklyRunList(unittest.TestCase):
    def test_unnamed_expansion_runs_shipped_then_each_arm_in_order(self) -> None:
        shipped = (
            "judgments", "research-qa-retrieval", "research-qa-trap", "research-qa-poisoned-premise",
            "research-qa-synthesis",
        )
        arms = ("rerank-off", "floor-0", "plan-off")
        arm_suites = ("judgments", "research-qa-retrieval")
        self.assertEqual(runlists.weekly_passes(()), (
            *tuple(runlists.Pass(name) for name in shipped),
            *tuple(runlists.Pass(name, arm) for arm in arms for name in arm_suites),
        ))

    def test_all_arms_and_suites_are_registered_and_arms_have_a_shipped_pass(self) -> None:
        self.assertLessEqual(set(runlists.WEEKLY_ARMS), baselines.BASELINES.keys())
        self.assertLessEqual(set(runlists.WEEKLY_SHIPPED), SLICE_RUNNERS.keys())
        self.assertLessEqual(set(runlists.WEEKLY_ARM_SUITES), set(runlists.WEEKLY_SHIPPED))
        for name in runlists.WEEKLY_ARM_SUITES:
            with self.subTest(slice=name):
                self.assertTrue(SLICE_RUNNERS[name].research_reference)

    def test_named_narrowing_runs_only_selected_shipped_and_arm_passes(self) -> None:
        arm_suite, shipped_only = runlists.WEEKLY_ARM_SUITES[0], runlists.WEEKLY_SHIPPED[-1]
        self.assertEqual(runlists.weekly_passes((shipped_only, arm_suite)), (
            runlists.Pass(arm_suite), runlists.Pass(shipped_only),
            *(runlists.Pass(arm_suite, arm) for arm in runlists.WEEKLY_ARMS),
        ))

    def test_foreign_name_is_refused_with_the_weekly_members_in_the_fix(self) -> None:
        refused = runlists.weekly_passes((runlists.WEEKLY_SHIPPED[0], "fictitious-slice"))
        assert isinstance(refused, Problem)
        self.assertNotIn("fictitious-slice", refused.problem)
        self.assertIn(", ".join(runlists.WEEKLY_SHIPPED), refused.fix)


if __name__ == "__main__":
    unittest.main()
