"""The research configuration, its reader coverage, and the combined turn hash."""

import unittest
from types import MappingProxyType

from gideon.turn.config import RETRIEVAL_CONFIG, config_hash
from gideon.turn.research import (
    ADMITTED_VALUES,
    REPAIR_THINKING,
    RESEARCH_CONFIG,
    THINKING_BUDGET,
    check_research_config,
    effective_research_config,
    thinking_arm,
    turn_hash,
    valid_thinking_budget,
)

PENDING_READERS: dict[str, int] = {}


class TurnResearch(unittest.TestCase):
    def test_artifact_has_the_exact_research_keys_and_admitted_values(self) -> None:
        self.assertEqual(set(RESEARCH_CONFIG), {
            "tag_grammar", "release_unit", "repair_bound", "max_tokens", "evidence_order",
            "history_form", "analysis_marker", "chip_document", "nested_citations", "thinking_budget", "repair_thinking",
        })
        self.assertIsInstance(RESEARCH_CONFIG, MappingProxyType)
        self.assertEqual(ADMITTED_VALUES.keys(), RESEARCH_CONFIG.keys())
        self.assertIsNone(check_research_config(RESEARCH_CONFIG))
        for key, admitted in ADMITTED_VALUES.items():
            with self.subTest(key=key):
                value = RESEARCH_CONFIG[key]
                if callable(admitted):
                    self.assertIn(key, {"max_tokens", THINKING_BUDGET, REPAIR_THINKING})
                    self.assertTrue(admitted(value))
                else:
                    self.assertEqual(admitted, (value,))
        self.assertTrue(RESEARCH_CONFIG.keys().isdisjoint(RETRIEVAL_CONFIG))

    def test_check_names_missing_unknown_and_unsupported_keys(self) -> None:
        missing = dict(RESEARCH_CONFIG)
        del missing["release_unit"]
        self.assertEqual(check_research_config(missing), "release_unit")
        self.assertEqual(
            check_research_config({**RESEARCH_CONFIG, "fixture_key": "fixture value"}), "fixture_key",
        )
        for key in RESEARCH_CONFIG:
            with self.subTest(key=key):
                self.assertEqual(check_research_config({**RESEARCH_CONFIG, key: "fixture value"}), key)

    def test_token_bound_accepts_only_positive_integers(self) -> None:
        released = RESEARCH_CONFIG["max_tokens"]
        assert type(released) is int
        self.assertIsNone(check_research_config({**RESEARCH_CONFIG, "max_tokens": released + 1}))
        for value in (0, -released, True, float(released)):
            with self.subTest(value=value):
                self.assertEqual(check_research_config({**RESEARCH_CONFIG, "max_tokens": value}), "max_tokens")
        self.assertEqual(check_research_config({**RESEARCH_CONFIG, "repair_bound": True}), "repair_bound")

    def test_thinking_budget_accepts_off_and_integers_through_max_tokens(self) -> None:
        """Hold the eval-only thinking arm to the generator token bound."""
        max_tokens = RESEARCH_CONFIG["max_tokens"]
        assert type(max_tokens) is int
        for value in (1, max_tokens, "off"):
            with self.subTest(value=value):
                self.assertTrue(valid_thinking_budget(value))
        for invalid in (None, True, False, 0, -1, max_tokens + 1, 1.0, "1", "unset", "OFF", "fixture-arm"):
            with self.subTest(value=invalid):
                self.assertFalse(valid_thinking_budget(invalid))

    def test_release_thinking_budget_admits_the_unset_word_and_override_values(self) -> None:
        for value in ("unset", "off", 1):
            with self.subTest(value=value):
                self.assertIsNone(check_research_config({**RESEARCH_CONFIG, "thinking_budget": value}))
        self.assertEqual(check_research_config({**RESEARCH_CONFIG, "thinking_budget": 0}), "thinking_budget")

    def test_repair_thinking_ships_off_and_admits_only_thinking_budgets(self) -> None:
        self.assertEqual(RESEARCH_CONFIG[REPAIR_THINKING], "off")
        max_tokens = RESEARCH_CONFIG["max_tokens"]
        assert type(max_tokens) is int
        for value in ("off", 1, max_tokens):
            with self.subTest(value=value):
                self.assertIsNone(check_research_config({**RESEARCH_CONFIG, REPAIR_THINKING: value}))
        for invalid in ("unset", True, None, 0, max_tokens + 1):
            with self.subTest(value=invalid):
                self.assertEqual(check_research_config({**RESEARCH_CONFIG, REPAIR_THINKING: invalid}), REPAIR_THINKING)

    def test_thinking_arm_reads_the_override_or_falls_back_to_the_release_budget(self) -> None:
        released = RESEARCH_CONFIG["thinking_budget"]
        self.assertIs(type(released), int)
        self.assertEqual(thinking_arm(None), released)
        self.assertEqual(thinking_arm(1), 1)
        self.assertEqual(thinking_arm("off"), "off")

    def test_effective_research_config_applies_only_the_admitted_override(self) -> None:
        self.assertIs(effective_research_config(None), RESEARCH_CONFIG)
        for arm in (1, "off"):
            with self.subTest(arm=arm):
                self.assertEqual(effective_research_config(arm), {**RESEARCH_CONFIG, THINKING_BUDGET: arm})
        self.assertEqual(
            effective_research_config(None, repair_thinking=1), {**RESEARCH_CONFIG, REPAIR_THINKING: 1},
        )
        self.assertEqual(
            effective_research_config("off", repair_thinking=1),
            {**RESEARCH_CONFIG, THINKING_BUDGET: "off", REPAIR_THINKING: 1},
        )

    def test_turn_hash_covers_both_artifacts_and_each_research_key(self) -> None:
        digest = turn_hash(RETRIEVAL_CONFIG)
        self.assertEqual(digest, config_hash({
            "retrieval": dict(RETRIEVAL_CONFIG), "research": dict(RESEARCH_CONFIG),
        }))
        self.assertEqual(digest, turn_hash(RETRIEVAL_CONFIG, RESEARCH_CONFIG))
        self.assertNotEqual(digest, config_hash(RETRIEVAL_CONFIG))
        for key in RESEARCH_CONFIG:
            with self.subTest(key=key):
                self.assertNotEqual(digest, turn_hash(RETRIEVAL_CONFIG, {**RESEARCH_CONFIG, key: "fixture value"}))

    def test_turn_hash_encodes_nested_mapping_views(self) -> None:
        options = {"fixture_stages": [MappingProxyType({"mode": "fictitious stage"})]}
        retrieval = MappingProxyType({**RETRIEVAL_CONFIG, "fixture_options": MappingProxyType(options)})
        self.assertEqual(turn_hash(retrieval), config_hash({
            "retrieval": {**RETRIEVAL_CONFIG, "fixture_options": {"fixture_stages": [{"mode": "fictitious stage"}]}},
            "research": dict(RESEARCH_CONFIG),
        }))
        self.assertNotEqual(turn_hash(retrieval), turn_hash(RETRIEVAL_CONFIG))

    def test_pending_readers_cover_the_keys_without_reader_tests(self) -> None:
        self.assertEqual(
            PENDING_READERS.keys(),
            RESEARCH_CONFIG.keys()
            - {
                "tag_grammar", "release_unit", "repair_bound", "max_tokens",
                "history_form", "evidence_order", "chip_document", "analysis_marker", THINKING_BUDGET,
                REPAIR_THINKING, "nested_citations",
            },
        )
