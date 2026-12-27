"""Named retrieval baselines and the checkout's whitelist contract."""

import ast
import shlex
import subprocess
import sys
import unittest
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

from test_host_import_boundary import absolute_targets, iter_imports, resolve_internal

from gideon.evaluation import baselines, treeconfig
from gideon.evaluation.results import JSONValue
from gideon.host.report import Problem
from gideon.host.sysio import BoundedOutputHost
from gideon.turn.config import RETRIEVAL_CONFIG, OverrideRefusal, effective_config
from gideon.turn.research import (
    INSTRUCTION,
    RESEARCH_CONFIG,
    SAMPLING,
    SAMPLING_IDS,
    THINKING_BUDGET,
    turn_hash,
    valid_instruction,
    valid_sampling,
)

_LABEL_OVERRIDES: Mapping[str, JSONValue] = {"stage2_depth": 2, "collapse": "off"}
LABEL_CASES: tuple[tuple[str | None, Mapping[str, JSONValue], str], ...] = (
    (None, {}, "baseline shipped"),
    ("plan-off", {}, "baseline plan-off"),
    ("plan-off", _LABEL_OVERRIDES, "baseline plan-off, overrides collapse, stage2_depth"),
    (None, _LABEL_OVERRIDES, "overrides collapse, stage2_depth"),
)

_PRIVATE_OVERRIDE = "fictitious-private-override-value"
_UNKNOWN_KEY = "fictitious-override-key"
OVERRIDE_REFUSALS: tuple[tuple[str | None, tuple[tuple[str, str], ...], Problem], ...] = (
    (
        "plan-off",
        (("query_plan", _PRIVATE_OVERRIDE), (_UNKNOWN_KEY, _PRIVATE_OVERRIDE), (_UNKNOWN_KEY, _PRIVATE_OVERRIDE)),
        Problem("an override key is named more than once", "Name each key once as --override <KEY=VALUE>."),
    ),
    (
        "plan-off",
        ((_UNKNOWN_KEY, _PRIVATE_OVERRIDE), ("query_plan", _PRIVATE_OVERRIDE)),
        Problem(
            "an override key is set by both --baseline and --override",
            "Drop the --override for a key the --baseline word sets, or drop the word.",
        ),
    ),
    (
        None,
        ((_UNKNOWN_KEY, _PRIVATE_OVERRIDE),),
        Problem(
            "the checkout's retrieval configuration refused the overrides (override_not_allowed)",
            "Use overrides allowed by this checkout's retrieval whitelist, then retry.",
        ),
    ),
)


def assert_import_boundary(test: unittest.TestCase, module: ModuleType, allowed: set[str]) -> None:
    assert module.__file__ is not None
    path = Path(module.__file__)
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in iter_imports(tree, module_level_only=False):
        for name in absolute_targets(node, path):
            root = name.partition(".")[0]
            if root == "gideon" and resolve_internal(name) is None:
                continue
            with test.subTest(module=module.__name__, name=name, line=node.lineno):
                test.assertTrue(root in sys.stdlib_module_names or name in allowed, name)


class Baselines(unittest.TestCase):
    """The named retrieval arms and their labels, each a retrieval configuration a recorded run can name."""

    def test_every_named_baseline_is_accepted_and_hashed_by_the_turn(self) -> None:
        self.assertEqual(tuple(baselines.BASELINES), ("off", "plan-off", "plan-on", "rerank-off", "floor-0", "rescore-off"))
        self.assertEqual(baselines.BASELINES["off"], {
            "query_plan": "off", "rerank.stage1": "off", "rerank.stage2": "off", "abstention.floor": 0,
            "abstention.out_of_corpus_scope": "off",
        })
        self.assertEqual(baselines.BASELINES["plan-off"], {"query_plan": "off"})
        self.assertEqual(baselines.BASELINES["plan-on"], {"query_plan": "on"})
        self.assertEqual(baselines.BASELINES["rerank-off"], {
            "rerank.stage1": "off", "rerank.stage2": "off", "abstention.floor": 0,
        })
        self.assertEqual(baselines.BASELINES["floor-0"], {"abstention.floor": 0})
        self.assertEqual(baselines.BASELINES["rescore-off"], {"dense.rescore": "off"})
        for name, overrides in baselines.BASELINES.items():
            for reranker in (True, False):
                with self.subTest(name=name, reranker=reranker):
                    self.assertLessEqual(overrides.keys(), RETRIEVAL_CONFIG.keys())
                    shipped = effective_config(reranker=reranker)
                    effective = effective_config(overrides, reranker=reranker)
                    assert not isinstance(effective, OverrideRefusal)
                    assert not isinstance(shipped, OverrideRefusal)
                    expected = {**shipped, **overrides}
                    if "abstention.floor" in overrides:
                        expected["abstention.floor"] = 0.0
                    if name == "rescore-off":
                        expected["dense.oversampling"] = 1.0
                    self.assertEqual(effective, expected)
                    expected_hash = baselines.expected_config_hash(overrides, reranker=reranker)
                    self.assertEqual(expected_hash, turn_hash(expected))
                    self.assertEqual(expected_hash != turn_hash(shipped), effective != shipped)

    def test_rerank_off_floor_matches_the_turns_forced_floor(self) -> None:
        rerank_off = baselines.BASELINES["rerank-off"]
        stages_only = {key: value for key, value in rerank_off.items() if key != "abstention.floor"}
        effective = effective_config(stages_only, reranker=True)
        assert not isinstance(effective, OverrideRefusal)
        self.assertEqual(effective["abstention.floor"], rerank_off["abstention.floor"])
        self.assertEqual(baselines.expected_config_hash(rerank_off, reranker=True), turn_hash(effective))

    def test_plan_on_hash_differs_from_shipped(self) -> None:
        for reranker in (True, False):
            with self.subTest(reranker=reranker):
                planned = baselines.expected_config_hash(baselines.BASELINES["plan-on"], reranker=reranker)
                shipped = baselines.expected_config_hash(None, reranker=reranker)
                self.assertIsInstance(planned, str)
                self.assertIsInstance(shipped, str)
                self.assertNotEqual(planned, shipped)

    def test_label_names_the_word_and_sorted_override_keys(self) -> None:
        for baseline, overrides, label in LABEL_CASES:
            with self.subTest(baseline=baseline, overrides=overrides):
                self.assertEqual(baselines.baseline_label(baseline, tuple(overrides)), label)

    def test_plan_clause_names_the_effective_word_when_supplied(self) -> None:
        self.assertEqual(baselines.plan_clause(None), "")
        self.assertEqual(baselines.plan_clause("on"), ", plan on")
        self.assertEqual(baselines.plan_clause("off"), ", plan off")

    def test_research_ids_fill_only_unnamed_settings_when_the_run_holds_the_served_tree(self) -> None:
        shipped_set = RESEARCH_CONFIG[SAMPLING]
        shipped_version = RESEARCH_CONFIG[INSTRUCTION]
        named_set = "fictitious-sampling@1"
        named_version = "legal-instruction-fictitious@1"
        for held in (False, True):
            default_set = shipped_set if held else None
            default_version = shipped_version if held else None
            for overrides, expected in (
                (None, (default_set, default_version)),
                ({"query_plan": "on"}, (default_set, default_version)),
                ({SAMPLING: named_set}, (named_set, default_version)),
                ({INSTRUCTION: named_version}, (default_set, named_version)),
                ({INSTRUCTION: named_version, SAMPLING: named_set}, (named_set, named_version)),
            ):
                with self.subTest(held=held, overrides=overrides):
                    self.assertEqual(baselines.research_ids(overrides, holds_served_tree=held), expected)

    def test_research_clause_prints_shipped_for_each_unnamed_id(self) -> None:
        sampling = "fictitious-sampling@1"
        instruction = "legal-instruction-fictitious@1"
        for ids, expected in (
            ((None, None), ", sampling shipped, instruction shipped"),
            ((sampling, None), f", sampling {sampling}, instruction shipped"),
            ((None, instruction), f", sampling shipped, instruction {instruction}"),
            ((sampling, instruction), f", sampling {sampling}, instruction {instruction}"),
        ):
            with self.subTest(ids=ids):
                self.assertEqual(baselines.research_clause(ids), expected)

    def test_research_flags_rebuild_only_the_runs_explicit_settings_in_order(self) -> None:
        sampling = SAMPLING_IDS[-1]
        instruction = RESEARCH_CONFIG[INSTRUCTION]
        assert valid_instruction(instruction)
        for overrides, expected in (
            (None, ""),
            ({THINKING_BUDGET: 2}, ""),
            ({SAMPLING: sampling}, f" --sampling {sampling}"),
            ({INSTRUCTION: instruction}, f" --instruction {instruction}"),
            ({INSTRUCTION: instruction, SAMPLING: sampling}, f" --sampling {sampling} --instruction {instruction}"),
        ):
            with self.subTest(overrides=overrides):
                self.assertEqual(baselines.research_flags(overrides), expected)

    def test_override_value_reads_json_or_keeps_the_original_text(self) -> None:
        repeated_member = '{"fictitious": {"member": 1, "member": 2}}'
        cases = (
            ("2", 2), ("0.125", 0.125), ("off", "off"), ('"off"', "off"),
            ('{"fictitious": 0.125}', {"fictitious": 0.125}),
            ("NaN", "NaN"), ("Infinity", "Infinity"), ("-Infinity", "-Infinity"),
            ("1e999", "1e999"), (repeated_member, repeated_member),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                value = baselines.read_override_value(raw)
                self.assertIs(type(value), type(expected))
                self.assertEqual(value, expected)

    def test_merge_overrides_with_and_without_a_baseline(self) -> None:
        pairs = tuple(_LABEL_OVERRIDES.items())
        word = "plan-off"
        baseline = baselines.BASELINES[word]
        self.assertIsNone(baselines.merge_overrides(None, ()))
        self.assertIs(baselines.merge_overrides(word, ()), baseline)
        self.assertEqual(baselines.merge_overrides(None, pairs), _LABEL_OVERRIDES)
        self.assertEqual(baselines.merge_overrides(word, pairs), {**baseline, **_LABEL_OVERRIDES})

    def test_plan_on_with_message_legs_rebuilds_its_flags_and_changes_the_hash(self) -> None:
        word = "plan-on"
        arm = baselines.merge_overrides(word, (("query_plan.message_legs", "on"),))
        assert arm is not None and not isinstance(arm, Problem)
        self.assertEqual(arm, {**baselines.BASELINES[word], "query_plan.message_legs": "on"})
        self.assertEqual(baselines.arm_flags(word, arm), " --baseline plan-on --override query_plan.message_legs=on")
        for reranker in (True, False):
            with self.subTest(reranker=reranker):
                planned = baselines.expected_config_hash(baselines.BASELINES[word], reranker=reranker)
                combined = baselines.expected_config_hash(arm, reranker=reranker)
                self.assertIsInstance(planned, str)
                self.assertIsInstance(combined, str)
                self.assertNotEqual(combined, planned)

    def test_message_legs_without_a_plan_are_refused_by_the_whitelist(self) -> None:
        self.assertEqual(baselines.merge_overrides(None, (("query_plan.message_legs", "on"),)), Problem(
            "the checkout's retrieval configuration refused the overrides (override_invalid)",
            "Use overrides allowed by this checkout's retrieval whitelist, then retry.",
        ))

    def test_empty_requirements_return_the_original_arm(self) -> None:
        for arm in (None, _LABEL_OVERRIDES):
            with self.subTest(arm=arm):
                self.assertIs(baselines.merge_required_overrides("fictitious-slice", arm, {}), arm)

    def test_required_settings_merge_with_a_silent_or_agreeing_arm(self) -> None:
        required = baselines.BASELINES["plan-on"]
        for arm, expected in (
            (None, required),
            (_LABEL_OVERRIDES, {**_LABEL_OVERRIDES, **required}),
            ({**_LABEL_OVERRIDES, **required}, {**_LABEL_OVERRIDES, **required}),
        ):
            with self.subTest(arm=arm):
                self.assertEqual(baselines.merge_required_overrides("fictitious-slice", arm, required), expected)

    def test_required_settings_refuse_a_conflicting_arm(self) -> None:
        name = "fictitious-slice"
        arm = baselines.BASELINES["plan-off"]
        required = baselines.BASELINES["plan-on"]
        problem = baselines.merge_required_overrides(name, arm, required)
        assert isinstance(problem, Problem)
        key, = required
        for detail in (name, key, repr(required[key]), repr(arm[key])):
            self.assertIn(detail, problem.problem)
        self.assertEqual(problem.fix, f"Remove the flag that sets {key!r}, then retry.")

    def test_required_settings_check_the_combined_arm_against_the_whitelist(self) -> None:
        arm = {"rerank.stage2": "off"}
        required = {"abstention.floor": 0.25}
        expected = baselines.merge_overrides(None, tuple({**arm, **required}.items()))
        self.assertIsInstance(expected, Problem)
        self.assertEqual(baselines.merge_required_overrides("fictitious-slice", arm, required), expected)

    def test_merge_refusals_follow_rule_order_without_echoing_the_pairs(self) -> None:
        for baseline, pairs, expected in OVERRIDE_REFUSALS:
            with self.subTest(rule=expected.problem):
                problem = baselines.merge_overrides(baseline, pairs)
                assert isinstance(problem, Problem)
                self.assertEqual(problem.problem, expected.problem)
                self.assertEqual(problem.fix, expected.fix)
                for key, value in pairs:
                    self.assertNotIn(key, problem.problem + problem.fix)
                    self.assertNotIn(value, problem.problem + problem.fix)
        _, pairs, expected = OVERRIDE_REFUSALS[-1]
        self.assertEqual(baselines.expected_config_hash(dict(pairs), reranker=True), expected)

    def test_override_flag_reads_back_to_its_value_on_one_line(self) -> None:
        for value in ("off", 2, 0.125, "2", "", {"fictitious": {"member": 0.5}}, "two words"):
            with self.subTest(value=value):
                flag = baselines.override_flag("collapse", value)
                self.assertNotIn("\n", flag)
                option, token = shlex.split(flag)
                key, _, text = token.partition("=")
                self.assertEqual((option, key), ("--override", "collapse"))
                self.assertEqual(baselines.read_override_value(text), value)
        self.assertEqual(baselines.override_flag("collapse", "off"), " --override collapse=off")
        self.assertEqual(baselines.override_flag("stage2_depth", 20), " --override stage2_depth=20")

    def test_arm_flags_rebuild_a_merged_set_or_refuse(self) -> None:
        plan_off = dict(baselines.BASELINES["plan-off"])
        for baseline, overrides, flags in (
            ("plan-off", plan_off, " --baseline plan-off"),
            ("rescore-off", dict(baselines.BASELINES["rescore-off"]), " --baseline rescore-off"),
            ("plan-off", {**plan_off, **_LABEL_OVERRIDES},
             " --baseline plan-off --override stage2_depth=2 --override collapse=off"),
            (None, {"query_plan": "on"}, " --override query_plan=on"),
            ("plan-off", {"query_plan": "on"}, None),
            ("plan-off", {"stage2_depth": 2}, None),
            ("fictitious-word", {"stage2_depth": 2}, None),
            (None, {_UNKNOWN_KEY: "off"}, None),
        ):
            with self.subTest(baseline=baseline, overrides=overrides):
                self.assertEqual(baselines.arm_flags(baseline, overrides), flags)

    def test_plan_on_and_a_query_plan_override_have_the_same_hash(self) -> None:
        merged = baselines.merge_overrides(None, (("query_plan", "on"),))
        self.assertEqual(merged, {"query_plan": "on"})
        assert isinstance(merged, Mapping)
        for reranker in (True, False):
            with self.subTest(reranker=reranker):
                planned = baselines.expected_config_hash(baselines.BASELINES["plan-on"], reranker=reranker)
                self.assertIsInstance(planned, str)
                self.assertEqual(baselines.expected_config_hash(merged, reranker=reranker), planned)

    def test_no_overrides_uses_the_configuration_shipped_for_the_stack(self) -> None:
        self.assertEqual(baselines.expected_config_hash(None, reranker=True), turn_hash(RETRIEVAL_CONFIG))
        off = {**RETRIEVAL_CONFIG, "rerank.stage2": "off", "abstention.floor": 0.0}
        self.assertEqual(baselines.expected_config_hash(None, reranker=False), turn_hash(off))
        self.assertIsInstance(baselines.expected_config_hash({"rerank.stage2": "on"}, reranker=False), Problem)

    def test_query_plan_for_shipped_and_named_baselines(self) -> None:
        self.assertEqual(baselines.effective_query_plan(None), RETRIEVAL_CONFIG["query_plan"])
        self.assertEqual(baselines.query_plan_on(None), RETRIEVAL_CONFIG["query_plan"] == "on")
        for name, overrides in baselines.BASELINES.items():
            with self.subTest(baseline=name):
                expected = overrides.get("query_plan", RETRIEVAL_CONFIG["query_plan"])
                self.assertEqual(baselines.effective_query_plan(overrides), expected)
                self.assertEqual(baselines.query_plan_on(overrides), expected == "on")

    def test_query_plan_accepts_reranker_overrides_and_reads_refused_sets_as_off(self) -> None:
        plan_on = {"query_plan": "on"}
        self.assertEqual(baselines.effective_query_plan(plan_on), "on")
        self.assertEqual(baselines.effective_query_plan({**plan_on, "rerank.stage2": "on"}), "on")
        self.assertIsNone(baselines.effective_query_plan({**plan_on, "fictitious-override": True}))
        self.assertIsNone(baselines.effective_query_plan({"query_plan": _PRIVATE_OVERRIDE}))
        self.assertTrue(baselines.query_plan_on(plan_on))
        self.assertTrue(baselines.query_plan_on({**plan_on, "rerank.stage2": "on"}))
        self.assertFalse(baselines.query_plan_on({**plan_on, "fictitious-override": True}))

    def test_query_plan_reads_the_siblings_word(self) -> None:
        host = Mock(spec=BoundedOutputHost)
        for word in ("on", "off"):
            with self.subTest(word=word):
                digest = turn_hash({"fictitious-tree-key": word})
                host.run_bounded.return_value = subprocess.CompletedProcess([], 0, f"{digest} {word}\n".encode(), b"")
                reader = treeconfig.SiblingReader(host, Path("/example/sibling"))
                self.assertEqual(baselines.effective_query_plan(None, reader=reader), word)
                self.assertEqual(baselines.query_plan_on(None, reader=reader), word == "on")

    def test_pinning_the_effective_plan_preserves_every_baselines_hash(self) -> None:
        for shipped in ("on", "off"):
            with patch("gideon.turn.config.RETRIEVAL_CONFIG", {**RETRIEVAL_CONFIG, "query_plan": shipped}):
                for name, overrides in ((None, None), *baselines.BASELINES.items()):
                    for reranker in (True, False):
                        with self.subTest(shipped=shipped, baseline=name, reranker=reranker):
                            plan = baselines.effective_query_plan(overrides)
                            self.assertIn(plan, ("on", "off"))
                            pinned = {**(overrides or {}), "query_plan": plan}
                            expected = baselines.expected_config_hash(overrides, reranker=reranker)
                            self.assertIsInstance(expected, str)
                            self.assertEqual(baselines.expected_config_hash(pinned, reranker=reranker), expected)

    def test_controlling_reservation_override_is_hashed_with_the_shipped_configuration(self) -> None:
        overrides = {"reservations.controlling": 1}
        self.assertEqual(baselines.expected_config_hash(overrides, reranker=True), turn_hash({**RETRIEVAL_CONFIG, **overrides}))

    def test_thinking_override_joins_the_research_config_in_the_hash(self) -> None:
        overrides = baselines.BASELINES["off"]
        retrieval = effective_config(overrides, reranker=True)
        assert not isinstance(retrieval, OverrideRefusal)
        for arm in (29, "off"):
            with self.subTest(arm=arm):
                self.assertEqual(
                    baselines.expected_config_hash(overrides, reranker=True, thinking_budget=arm),
                    turn_hash(retrieval, {**RESEARCH_CONFIG, THINKING_BUDGET: arm}),
                )

    def test_sampling_override_joins_the_research_config_in_the_hash(self) -> None:
        overrides = baselines.BASELINES["off"]
        retrieval = effective_config(overrides, reranker=True)
        assert not isinstance(retrieval, OverrideRefusal)
        for set_id in SAMPLING_IDS:
            with self.subTest(set_id=set_id):
                self.assertEqual(
                    baselines.expected_config_hash(overrides, reranker=True, sampling=set_id),
                    turn_hash(retrieval, {**RESEARCH_CONFIG, SAMPLING: set_id}),
                )

    def test_explicit_release_sampling_hashes_as_shipped(self) -> None:
        release_id = RESEARCH_CONFIG[SAMPLING]
        assert valid_sampling(release_id)
        for reranker in (False, True):
            with self.subTest(reranker=reranker):
                self.assertEqual(
                    baselines.expected_config_hash(None, reranker=reranker, sampling=release_id),
                    baselines.expected_config_hash(None, reranker=reranker),
                )

    def test_instruction_override_joins_the_other_research_settings_in_the_hash(self) -> None:
        overrides = baselines.BASELINES["off"]
        retrieval = effective_config(overrides, reranker=True)
        assert not isinstance(retrieval, OverrideRefusal)
        candidate = "legal-instruction-fictitious@1"
        sampling = SAMPLING_IDS[-1]
        actual = baselines.expected_config_hash(
            overrides, reranker=True, thinking_budget=2, sampling=sampling, instruction=candidate,
        )
        research = {**RESEARCH_CONFIG, THINKING_BUDGET: 2, SAMPLING: sampling, INSTRUCTION: candidate}
        self.assertEqual(actual, turn_hash(retrieval, research))
        self.assertNotEqual(actual, baselines.expected_config_hash(overrides, reranker=True, thinking_budget=2, sampling=sampling))

    def test_explicit_release_instruction_hashes_as_shipped(self) -> None:
        version_id = RESEARCH_CONFIG[INSTRUCTION]
        assert valid_instruction(version_id)
        for reranker in (False, True):
            with self.subTest(reranker=reranker):
                self.assertEqual(
                    baselines.expected_config_hash(None, reranker=reranker, instruction=version_id),
                    baselines.expected_config_hash(None, reranker=reranker),
                )

    def test_refused_override_does_not_leak_its_key_or_value(self) -> None:
        sentinel = "Fictitious private override text"
        for overrides in (
            {sentinel: True}, {"query_plan": sentinel},
            {"reservations.exact_object": sentinel}, {"reservations.controlling": sentinel},
        ):
            with self.subTest(overrides=overrides):
                refusal = effective_config(overrides, reranker=True)
                assert isinstance(refusal, OverrideRefusal)
                problem = baselines.expected_config_hash(overrides, reranker=True)
                assert isinstance(problem, Problem)
                self.assertIn(refusal.state, problem.problem)
                self.assertIn("whitelist", problem.fix)
                self.assertNotIn(sentinel, repr(problem))

    def test_imports_stay_within_the_turn_configs_and_shared_problem_type(self) -> None:
        assert_import_boundary(self, baselines, {"gideon.evaluation.treeconfig", "gideon.turn.research", "gideon.host.report"})

    def test_the_reader_owns_the_whitelist_plan_and_hash(self) -> None:
        reader = Mock(spec=treeconfig.Reader)
        digest = turn_hash({"fictitious-tree-key": "on"})
        reader.read.return_value = treeconfig.Answer(digest, "on")
        overrides = {_UNKNOWN_KEY: "on"}
        required = {"another-fictitious-key": "off"}
        self.assertEqual(baselines.merge_overrides(None, tuple(overrides.items()), reader=reader), overrides)
        reader.read.assert_called_with(treeconfig.Request(overrides, True))
        self.assertEqual(baselines.merge_required_overrides("fictitious-slice", overrides, required, reader=reader),
                         {**overrides, **required})
        reader.read.assert_called_with(treeconfig.Request({**overrides, **required}, True))
        self.assertTrue(baselines.query_plan_on(overrides, reader=reader))
        self.assertEqual(baselines.effective_query_plan(overrides, reader=reader), "on")
        reader.read.assert_called_with(treeconfig.Request(overrides, True))
        self.assertEqual(baselines.expected_config_hash(overrides, reranker=False, thinking_budget=2,
                                                        sampling=SAMPLING_IDS[0], reader=reader), digest)
        reader.read.assert_called_with(treeconfig.Request(overrides, False, 2, SAMPLING_IDS[0]))
        reader.read.reset_mock()
        self.assertIsInstance(baselines.merge_overrides(None, (*overrides.items(), *overrides.items()), reader=reader), Problem)
        self.assertIsInstance(baselines.merge_overrides("plan-off", (("query_plan", "on"),), reader=reader), Problem)
        self.assertIsInstance(baselines.merge_required_overrides("fictitious-slice", overrides,
                                                                {_UNKNOWN_KEY: "off"}, reader=reader), Problem)
        reader.read.assert_not_called()

    def test_reader_failures_and_refusals_retain_their_meaning(self) -> None:
        reader = Mock(spec=treeconfig.Reader)
        overrides = {_UNKNOWN_KEY: "on"}
        problem = Problem("fictitious read failure", "Converge the sibling.")
        reader.read.return_value = problem
        self.assertEqual(baselines.merge_overrides("plan-off", (), reader=reader), problem)
        self.assertEqual(baselines.merge_overrides(None, tuple(overrides.items()), reader=reader), problem)
        self.assertEqual(baselines.merge_required_overrides("fictitious-slice", None, overrides, reader=reader), problem)
        self.assertEqual(baselines.query_plan_on(overrides, reader=reader), problem)
        self.assertEqual(baselines.effective_query_plan(overrides, reader=reader), problem)
        self.assertEqual(baselines.expected_config_hash(overrides, reranker=True, reader=reader), problem)
        reader.read.return_value = "override_not_allowed"
        self.assertEqual(baselines.merge_overrides(None, tuple(overrides.items()), reader=reader), OVERRIDE_REFUSALS[-1][2])
        self.assertEqual(baselines.expected_config_hash(overrides, reranker=True, reader=reader), OVERRIDE_REFUSALS[-1][2])
        self.assertFalse(baselines.query_plan_on(overrides, reader=reader))
        self.assertIsNone(baselines.effective_query_plan(overrides, reader=reader))
