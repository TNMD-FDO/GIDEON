"""The release retrieval config, override boundaries, and canonical hash."""

import hashlib
import json
import unittest
from types import MappingProxyType
from typing import Final, get_args

from gideon.turn.config import (
    _BUDGET_CEILING,
    _HARD_CAP,
    _OVERSAMPLING_CEILING,
    _OVERSAMPLING_FLOOR,
    RETRIEVAL_CONFIG,
    OverrideRefusal,
    config_hash,
    effective_config,
)
from gideon.turn.states import RequestWord
from gideon.turn.tier import AUTHORITY_TIERS


class Config(unittest.TestCase):
    def test_release_config_has_exactly_the_retrieval_keys(self) -> None:
        self.assertEqual(set(RETRIEVAL_CONFIG), {
            "leg_limit", "pool_cap", "reservations.exact_object", "reservations.controlling", "reservations.matter",
            "exact_object_cap",
            "rrf.k", "collapse", "dense.rescore", "dense.oversampling",
            "boilerplate_weight", "query_plan", "query_plan.message_legs", "amendment_search", "case_name_search", "rerank.stage1", "rerank.stage2", "stage2_depth",
            "rerank.semaphore", "rerank.timeout_s", "final_k",
            "hierarchy.mode", "hierarchy.weights", "citation_prior",
            "final_reserved_controlling", "final_reserved_matter", "final_reserved_exact_object",
            "per_document_cap", "per_hit_chunks",
            "context_budget_tokens", "carry.last_answer", "carry.cited_cases",
            "abstention.floor", "abstention.out_of_corpus_scope", "abstention.thin_below",
        })
        self.assertEqual(RETRIEVAL_CONFIG["dense.rescore"], "on")
        self.assertEqual(RETRIEVAL_CONFIG["dense.oversampling"], 3.0)
        self.assertIs(type(RETRIEVAL_CONFIG["dense.oversampling"]), float)
        self.assertEqual(RETRIEVAL_CONFIG["abstention.floor"], 0.5)
        self.assertIs(type(RETRIEVAL_CONFIG["abstention.floor"]), float)
        self.assertEqual(RETRIEVAL_CONFIG["abstention.thin_below"], 3)
        self.assertIs(type(RETRIEVAL_CONFIG["abstention.thin_below"]), int)
        self.assertEqual(effective_config(reranker=True), RETRIEVAL_CONFIG)
        self.assertLessEqual(set(RETRIEVAL_CONFIG), set(get_args(RequestWord)))

    def test_citation_prior_changes_the_hash_and_requires_stage2(self) -> None:
        self.assertEqual(RETRIEVAL_CONFIG["citation_prior"], "off")
        enabled = effective_config({"citation_prior": "on"}, reranker=True)
        assert not isinstance(enabled, OverrideRefusal)
        self.assertNotEqual(config_hash(enabled), config_hash(RETRIEVAL_CONFIG))
        before_prior = {key: value for key, value in RETRIEVAL_CONFIG.items() if key != "citation_prior"}
        self.assertNotEqual(config_hash(before_prior), config_hash(RETRIEVAL_CONFIG))
        for reranker, overrides in ((True, {"rerank.stage2": "off"}), (False, {})):
            with self.subTest(reranker=reranker):
                implicit = effective_config(overrides, reranker=reranker)
                assert not isinstance(implicit, OverrideRefusal)
                self.assertEqual(implicit["citation_prior"], "off")
                self.assertEqual(effective_config({**overrides, "citation_prior": "off"}, reranker=reranker), implicit)
                self.assertEqual(effective_config({**overrides, "citation_prior": "on"}, reranker=reranker),
                                 OverrideRefusal("citation_prior", "override_invalid"))

    def test_stage2_on_is_refused_without_a_reranker(self) -> None:
        self.assertEqual(
            effective_config({"rerank.stage2": "on"}, reranker=False),
            OverrideRefusal("rerank.stage2", "override_invalid"),
        )

    def test_cited_cases_depends_on_the_last_answer_switch(self) -> None:
        key: Final = "carry.cited_cases"
        self.assertEqual(RETRIEVAL_CONFIG[key], "on")
        for reranker in (True, False):
            release = effective_config(reranker=reranker)
            assert not isinstance(release, OverrideRefusal)
            for value in ("on", "off"):
                with self.subTest(reranker=reranker, value=value):
                    config = effective_config({key: value}, reranker=reranker)
                    assert not isinstance(config, OverrideRefusal)
                    self.assertEqual(config, {**release, key: value})
                    self.assertEqual(config_hash(config) == config_hash(release), value == release[key])
            invalid_values: tuple[object, ...] = (None, True, False, 0, 1, "ON", "", [], "fictitious-arm")
            for invalid in invalid_values:
                self.assertEqual(effective_config({key: invalid}, reranker=reranker),
                                 OverrideRefusal(key, "override_invalid"))
            for overrides in ({"carry.last_answer": "off"}, {"carry.last_answer": "off", key: "off"}):
                self.assertEqual(effective_config(overrides, reranker=reranker),
                                 {**release, "carry.last_answer": "off", key: "off"})
            self.assertEqual(effective_config({key: "on", "carry.last_answer": "off"}, reranker=reranker),
                             OverrideRefusal(key, "override_invalid"))

    def test_amendment_search_switch_is_independent_of_reranking(self) -> None:
        self.assertEqual(RETRIEVAL_CONFIG["amendment_search"], "off")
        invalid_values: tuple[object, ...] = (None, True, False, 1, 0, "ON", "", "fixture-invalid", [])
        for reranker in (True, False):
            release = effective_config(reranker=reranker)
            assert not isinstance(release, OverrideRefusal)
            for value in ("on", "off"):
                with self.subTest(reranker=reranker, value=value):
                    config = effective_config({"amendment_search": value}, reranker=reranker)
                    assert not isinstance(config, OverrideRefusal)
                    self.assertEqual(config, {**release, "amendment_search": value})
                    self.assertEqual(config_hash(config) == config_hash(release), value == "off")
            for invalid in invalid_values:
                with self.subTest(reranker=reranker, value=invalid):
                    self.assertEqual(effective_config({"amendment_search": invalid}, reranker=reranker),
                                     OverrideRefusal("amendment_search", "override_invalid"))

    def test_case_name_search_is_on_in_the_release_and_independent_of_reranking(self) -> None:
        self.assertEqual(RETRIEVAL_CONFIG["case_name_search"], "on")
        invalid_values: tuple[object, ...] = (None, True, False, 1, 0, "ON", "", "fixture-invalid", [])
        for reranker in (True, False):
            release = effective_config(reranker=reranker)
            assert not isinstance(release, OverrideRefusal)
            for value in ("on", "off"):
                with self.subTest(reranker=reranker, value=value):
                    config = effective_config({"case_name_search": value}, reranker=reranker)
                    assert not isinstance(config, OverrideRefusal)
                    self.assertEqual(config, {**release, "case_name_search": value})
                    self.assertEqual(config_hash(config) == config_hash(release), value == "on")
            for invalid in invalid_values:
                with self.subTest(reranker=reranker, value=invalid):
                    self.assertEqual(effective_config({"case_name_search": invalid}, reranker=reranker),
                                     OverrideRefusal("case_name_search", "override_invalid"))

    def test_query_plan_is_off_in_the_release_and_the_on_override_changes_the_hash(self) -> None:
        self.assertEqual(RETRIEVAL_CONFIG["query_plan"], "off")
        enabled = effective_config({"query_plan": "on"}, reranker=True)
        assert not isinstance(enabled, OverrideRefusal)
        self.assertEqual(enabled, {**RETRIEVAL_CONFIG, "query_plan": "on"})
        self.assertNotEqual(config_hash(enabled), config_hash(RETRIEVAL_CONFIG))

    def test_message_legs_with_a_plan(self) -> None:
        key: Final = "query_plan.message_legs"
        self.assertEqual(RETRIEVAL_CONFIG[key], "off")
        planned = effective_config({"query_plan": "on"}, reranker=True)
        assert not isinstance(planned, OverrideRefusal)
        for value in ("on", "off"):
            for overrides in ({"query_plan": "on", key: value}, {key: value, "query_plan": "on"}):
                with self.subTest(overrides=overrides):
                    config = effective_config(overrides, reranker=True)
                    assert not isinstance(config, OverrideRefusal)
                    self.assertEqual(config, {**planned, key: value})
                    self.assertEqual(config_hash(config) == config_hash(planned), value == "off")
        invalid_values: tuple[object, ...] = (None, True, False, 1, 0, "ON", "", "fixture-invalid", [])
        for invalid in invalid_values:
            with self.subTest(invalid=invalid):
                self.assertEqual(effective_config({"query_plan": "on", key: invalid}, reranker=True),
                                 OverrideRefusal(key, "override_invalid"))

    def test_plan_off_accepts_only_message_legs_off(self) -> None:
        key: Final = "query_plan.message_legs"
        for value in ("off", "on"):
            for overrides in ({key: value}, {"query_plan": "off", key: value}, {key: value, "query_plan": "off"}):
                with self.subTest(overrides=overrides):
                    config = effective_config(overrides, reranker=True)
                    if value == "on":
                        self.assertEqual(config, OverrideRefusal(key, "override_invalid"))
                    else:
                        assert not isinstance(config, OverrideRefusal)
                        self.assertEqual(config[key], "off")
                        self.assertEqual(config_hash(config), config_hash(RETRIEVAL_CONFIG))

    def test_carry_default_and_overrides(self) -> None:
        key: Final = "carry.last_answer"
        self.assertEqual(RETRIEVAL_CONFIG[key], "on")
        for reranker in (True, False):
            baseline = effective_config(reranker=reranker)
            assert not isinstance(baseline, OverrideRefusal)
            for value in ("on", "off"):
                config = effective_config({key: value}, reranker=reranker)
                # With no carried passages there is no thread, so the cited-case search goes off with them.
                dependent = {"carry.cited_cases": "off"} if value == "off" else {}
                self.assertEqual(config, {**baseline, key: value, **dependent})
                assert not isinstance(config, OverrideRefusal)
                self.assertEqual(config_hash(config) == config_hash(baseline), value == baseline[key])
            for invalid in (True, None, 1, "fictitious-arm"):
                self.assertEqual(effective_config({key: invalid}, reranker=reranker), OverrideRefusal(key, "override_invalid"))

    def test_out_of_corpus_scope_is_on_in_the_release_and_stage2_off_leaves_it(self) -> None:
        key: Final = "abstention.out_of_corpus_scope"
        self.assertEqual(RETRIEVAL_CONFIG[key], "on")
        for reranker in (True, False):
            for value in ("on", "off"):
                with self.subTest(reranker=reranker, value=value):
                    config = effective_config({"rerank.stage2": "off", key: value}, reranker=reranker)
                    assert not isinstance(config, OverrideRefusal)
                    self.assertEqual((config[key], config["abstention.floor"]), (value, 0.0))

    def test_stage2_off_accepts_only_a_zero_floor(self) -> None:
        key: Final = "abstention.floor"
        expected = {**RETRIEVAL_CONFIG, "rerank.stage2": "off", key: 0.0}
        for reranker, stage_override in (
            (True, {"rerank.stage2": "off"}),
            (False, {"rerank.stage2": "off"}),
            (False, {}),
        ):
            with self.subTest(reranker=reranker, stage_override=stage_override):
                implicit = effective_config(stage_override, reranker=reranker)
                assert not isinstance(implicit, OverrideRefusal)
                self.assertEqual(implicit, expected)
                self.assertEqual(config_hash(implicit), config_hash(expected))
                for zero in (0, 0.0, -0.0):
                    explicit = effective_config({key: zero, **stage_override}, reranker=reranker)
                    assert not isinstance(explicit, OverrideRefusal)
                    self.assertEqual(config_hash(explicit), config_hash(implicit))
                self.assertEqual(
                    effective_config({key: RETRIEVAL_CONFIG[key], **stage_override}, reranker=reranker),
                    OverrideRefusal(key, "override_invalid"),
                )

    def test_dense_rescore_off_accepts_only_the_neutral_factor(self) -> None:
        switch = {"dense.rescore": "off"}
        key = "dense.oversampling"
        expected = {**RETRIEVAL_CONFIG, **switch, key: _OVERSAMPLING_FLOOR}
        digest = config_hash(expected)
        self.assertNotEqual(digest, config_hash(RETRIEVAL_CONFIG))
        for overrides in (switch, {**switch, key: _OVERSAMPLING_FLOOR}, {key: int(_OVERSAMPLING_FLOOR), **switch}):
            with self.subTest(overrides=overrides):
                effective = effective_config(overrides, reranker=True)
                assert not isinstance(effective, OverrideRefusal)
                self.assertEqual(effective, expected)
                self.assertEqual(config_hash(effective), digest)
        factor = RETRIEVAL_CONFIG[key]
        for overrides in ({**switch, key: factor}, {key: factor, **switch}):
            with self.subTest(overrides=overrides):
                self.assertEqual(effective_config(overrides, reranker=True), OverrideRefusal(key, "override_invalid"))

    def test_hash_is_stable_across_calls_and_key_order_and_changes_with_an_override(self) -> None:
        first, second = effective_config(reranker=True), effective_config({}, reranker=True)
        assert not isinstance(first, OverrideRefusal) and not isinstance(second, OverrideRefusal)
        digest = config_hash(first)
        canonical = json.dumps(dict(RETRIEVAL_CONFIG), default=dict, sort_keys=True, separators=(",", ":"))
        self.assertEqual(digest, hashlib.sha256(canonical.encode("utf-8")).hexdigest())
        self.assertEqual(digest, config_hash(second))
        self.assertEqual(digest, config_hash(dict(reversed(list(first.items())))))
        before_matter = {key: value for key, value in first.items() if key != "reservations.matter"}
        self.assertNotEqual(digest, config_hash(before_matter))

        collapse = "off" if first["collapse"] == "on" else "on"
        exact_object = 1 if first["reservations.exact_object"] != 1 else _HARD_CAP
        controlling = 1 if first["reservations.controlling"] != 1 else _HARD_CAP
        matter = 1 if first["reservations.matter"] != 1 else _HARD_CAP
        final_k = _HARD_CAP if first["final_k"] < _HARD_CAP else first["final_reserved_controlling"]
        for key, value in (
            ("collapse", collapse), ("reservations.exact_object", exact_object), ("reservations.controlling", controlling),
            ("reservations.matter", matter),
            ("query_plan.message_legs", "on"),
            ("dense.oversampling", _OVERSAMPLING_FLOOR),
            ("exact_object_cap", 1 if first["exact_object_cap"] != 1 else _HARD_CAP),
            ("final_k", final_k), ("hierarchy.mode", "off" if first["hierarchy.mode"] != "off" else "weighted"),
            ("final_reserved_controlling", 0 if first["final_reserved_controlling"] else 1),
            ("final_reserved_matter", 0 if first["final_reserved_matter"] else 1),
            ("final_reserved_exact_object", 0 if first["final_reserved_exact_object"] else 1),
            ("per_document_cap", 0 if first["per_document_cap"] else 1),
            ("context_budget_tokens", 1 if first["context_budget_tokens"] != 1 else _BUDGET_CEILING),
            ("abstention.floor", 0.0 if first["abstention.floor"] else 1.0),
            ("abstention.out_of_corpus_scope", "off" if first["abstention.out_of_corpus_scope"] == "on" else "on"),
            ("abstention.thin_below", 1 if first["abstention.thin_below"] != 1 else _HARD_CAP),
        ):
            with self.subTest(key=key):
                overrides = {key: value}
                if key == "query_plan.message_legs":
                    overrides["query_plan"] = "on"
                changed = effective_config(overrides, reranker=True)
                assert not isinstance(changed, OverrideRefusal)
                self.assertEqual(changed, {**first, **overrides})
                self.assertNotEqual(digest, config_hash(changed))
        fixed_key: Final = "per_hit_chunks"
        self.assertNotEqual(digest, config_hash({key: value for key, value in first.items() if key != fixed_key}))
        same = effective_config({fixed_key: first[fixed_key]}, reranker=True)
        assert not isinstance(same, OverrideRefusal)
        self.assertEqual(digest, config_hash(same))
        self.assertEqual(config_hash(RETRIEVAL_CONFIG), digest)

    def test_an_equal_float_override_in_each_spelling_hashes_alike(self) -> None:
        for key in ("boilerplate_weight", "abstention.floor"):
            for canonical, spellings in ((1.0, (1, 1.0)), (0.0, (0, 0.0, -0.0))):
                digest = config_hash({**RETRIEVAL_CONFIG, key: canonical})
                for value in spellings:
                    with self.subTest(key=key, value=value):
                        config = effective_config({key: value}, reranker=True)
                        assert not isinstance(config, OverrideRefusal)
                        self.assertEqual(config_hash(config), digest)

    def test_dense_oversampling_int_and_float_hash_like_the_release(self) -> None:
        factor = RETRIEVAL_CONFIG["dense.oversampling"]
        assert type(factor) is float
        for value in (int(factor), factor):
            with self.subTest(value=value):
                config = effective_config({"dense.oversampling": value}, reranker=True)
                assert not isinstance(config, OverrideRefusal)
                self.assertEqual(config_hash(config), config_hash(RETRIEVAL_CONFIG))

    def test_override_boundaries_accept_only_the_supported_values(self) -> None:
        reservation_cases = ((1, _HARD_CAP), (0, -1, _HARD_CAP + 1, True, 1.0, "1"))
        cap_cases = ((0, _HARD_CAP), (-1, _HARD_CAP + 1, True, 1.0, "1"))
        unit_interval_cases = ((0, 0.25, 1.0), (-0.01, 1.01, False, "0", float("nan"), float("inf")))
        seats = RETRIEVAL_CONFIG["rerank.semaphore"]
        assert type(seats) is int
        per_hit = RETRIEVAL_CONFIG["per_hit_chunks"]
        assert type(per_hit) is int
        cases: tuple[tuple[str, tuple[object, ...], tuple[object, ...]], ...] = (
            ("leg_limit", (1, 500), (0, 501, True, 1.0)),
            ("pool_cap", (1, 500), (0, 501, False, "1")),
            ("reservations.exact_object", *reservation_cases),
            ("reservations.controlling", *reservation_cases),
            ("reservations.matter", *reservation_cases),
            ("exact_object_cap", *reservation_cases),
            ("rrf.k", (1, 1001), (0, -1, True, 1.0)),
            ("collapse", ("on", "off"), (True, "ON", "fixture-mode")),
            ("citation_prior", ("on", "off"), (True, 1, "ON", "fixture-mode")),
            ("dense.rescore", ("on",), (True, "ON", "fixture-mode", None)),
            (
                "dense.oversampling",
                (_OVERSAMPLING_FLOOR, _OVERSAMPLING_CEILING, 2.5),
                (_OVERSAMPLING_FLOOR - 0.01, _OVERSAMPLING_CEILING + 0.01, True, False,
                 "2.5", None, float("nan"), float("inf"), float("-inf")),
            ),
            ("abstention.out_of_corpus_scope", ("on", "off"), (True, "ON", "fixture-mode", None)),
            ("boilerplate_weight", *unit_interval_cases),
            ("query_plan", ("on", "off"), ("fallback", "ON", False, None)),
            ("rerank.stage1", ("off",), ("on", False, None)),
            ("rerank.stage2", ("on",), (True, "ON", "fixture-mode")),
            ("stage2_depth", (1, _HARD_CAP), (0, -1, _HARD_CAP + 1, True, 1.0, "1")),
            ("final_k", *reservation_cases),
            ("rerank.semaphore", (seats,), (0, seats + 1, True, float(seats), str(seats))),
            ("rerank.timeout_s", (1, 60), (0, -1, 61, False, 1.0, "1")),
            ("hierarchy.mode", ("weighted", "lexicographic", "off"), (None, 1, "WEIGHTED", "fixture-mode")),
            ("final_reserved_controlling", *cap_cases),
            ("final_reserved_matter", *cap_cases),
            ("final_reserved_exact_object", *cap_cases),
            ("per_document_cap", *cap_cases),
            ("per_hit_chunks", (per_hit,), (0, per_hit + 1, True, float(per_hit), str(per_hit))),
            ("context_budget_tokens", (1, _BUDGET_CEILING), (0, -1, _BUDGET_CEILING + 1, True, 1.0, "1")),
            ("abstention.floor", *unit_interval_cases),
            ("abstention.thin_below", *reservation_cases),
        )
        for key, accepted, refused in cases:
            supporting: dict[str, object] = {}
            if key == "final_k":
                supporting["final_reserved_controlling"] = 0
            elif key == "final_reserved_controlling":
                supporting["final_k"] = _HARD_CAP
            for value in accepted:
                with self.subTest(key=key, accepted=value):
                    self.assertEqual(
                        effective_config({**supporting, key: value}, reranker=True), {**RETRIEVAL_CONFIG, **supporting, key: value},
                    )
            for value in refused:
                with self.subTest(key=key, refused=value):
                    self.assertEqual(effective_config({key: value}, reranker=True), OverrideRefusal(key, "override_invalid"))
        self.assertEqual(
            effective_config({"fixture_unknown": 1}, reranker=True), OverrideRefusal("fixture_unknown", "override_not_allowed"),
        )

    def test_matter_reservation_settles_even_when_it_exceeds_the_pool_cap(self) -> None:
        """Reservations past the pool cap are resolved at the cut."""
        key = "reservations.matter"
        release = RETRIEVAL_CONFIG[key]
        self.assertIs(type(release), int)
        for seats in (release, _HARD_CAP):
            with self.subTest(seats=seats):
                overrides = {"pool_cap": 1, key: seats}
                self.assertEqual(effective_config(overrides, reranker=True), {**RETRIEVAL_CONFIG, **overrides})

    def test_small_final_k_settles_with_the_release_reserves(self) -> None:
        overrides = {"final_k": RETRIEVAL_CONFIG["final_reserved_controlling"]}
        release = RETRIEVAL_CONFIG["final_reserved_matter"]
        self.assertIs(type(release), int)
        self.assertEqual(effective_config(overrides, reranker=True), {**RETRIEVAL_CONFIG, **overrides})
        overrides["final_reserved_matter"] = _HARD_CAP
        self.assertEqual(effective_config(overrides, reranker=True), {**RETRIEVAL_CONFIG, **overrides})

    def test_controlling_seats_are_checked_against_final_k_after_all_overrides(self) -> None:
        key = "final_reserved_controlling"
        overrides = {key: 2, "final_k": 1}
        for ordered in (overrides, dict(reversed(list(overrides.items())))):
            with self.subTest(keys=tuple(ordered)):
                self.assertEqual(effective_config(ordered, reranker=True), OverrideRefusal(key, "override_invalid"))

        overrides = {key: 2, "final_k": 2}
        for ordered in (overrides, dict(reversed(list(overrides.items())))):
            with self.subTest(keys=tuple(ordered)):
                self.assertEqual(effective_config(ordered, reranker=True), {**RETRIEVAL_CONFIG, **overrides})

    def test_weights_are_immutable_copies_in_authority_tier_order(self) -> None:
        key: Final = "hierarchy.weights"
        release = RETRIEVAL_CONFIG[key]
        first = effective_config(reranker=True)
        second = effective_config(reranker=True)
        assert not isinstance(first, OverrideRefusal) and not isinstance(second, OverrideRefusal)
        self.assertIsNot(first[key], release)
        self.assertIsNot(second[key], first[key])
        supplied = dict.fromkeys(reversed(AUTHORITY_TIERS), 1)
        override = effective_config({key: supplied}, reranker=True)
        assert not isinstance(override, OverrideRefusal)
        supplied[AUTHORITY_TIERS[0]] = 0
        self.assertEqual(override[key], dict.fromkeys(AUTHORITY_TIERS, 1.0))
        for weights in (release, first[key], second[key], override[key]):
            assert isinstance(weights, MappingProxyType)
            self.assertEqual(tuple(weights), AUTHORITY_TIERS)
            with self.assertRaises(TypeError):
                weights[AUTHORITY_TIERS[0]] = 0.0  # type: ignore[index]

    def test_weight_override_requires_all_tiers_and_only_unit_interval_numbers(self) -> None:
        key: Final = "hierarchy.weights"
        weights = dict.fromkeys(AUTHORITY_TIERS, 0.5)
        first_tier, *remaining_tiers = AUTHORITY_TIERS
        for invalid in (
            None, list(weights.items()), {}, {tier: weights[tier] for tier in remaining_tiers},
            {**weights, "fixture-tier": 0.5},
            *({**weights, first_tier: value} for value in (True, "0.5", -0.1, 1.1, float("nan"), float("inf"))),
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(effective_config({key: invalid}, reranker=True), OverrideRefusal(key, "override_invalid"))

        digests = set()
        for high, low in ((1, 0), (1.0, 0.0), (1.0, -0.0)):
            config = effective_config({key: {**weights, first_tier: high, remaining_tiers[0]: low}}, reranker=True)
            assert not isinstance(config, OverrideRefusal)
            self.assertTrue(all(type(weight) is float for weight in config[key].values()))
            digests.add(config_hash(config))
        self.assertEqual(len(digests), 1)

    def test_hash_changes_for_any_weight_and_is_independent_of_nested_key_order(self) -> None:
        key: Final = "hierarchy.weights"
        config = effective_config(reranker=True)
        assert not isinstance(config, OverrideRefusal)
        digest = config_hash(config)
        weights = config[key]
        self.assertEqual(digest, config_hash({**config, key: dict(reversed(list(weights.items())))}))
        for tier, weight in weights.items():
            with self.subTest(tier=tier):
                changed = effective_config({key: {**weights, tier: 0 if weight else 1}}, reranker=True)
                assert not isinstance(changed, OverrideRefusal)
                self.assertNotEqual(digest, config_hash(changed))
