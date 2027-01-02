"""The research configuration, its reader coverage, and the combined turn hash."""

import unittest
from types import MappingProxyType
from unittest.mock import patch

from gideon.turn import research
from gideon.turn.config import RETRIEVAL_CONFIG, config_hash
from gideon.turn.prompt import (
    LEGAL_INSTRUCTION_3,
    LEGAL_INSTRUCTION_ANSWER_FIRST_1,
    LEGAL_INSTRUCTION_CANNOT_TELL_2,
)
from gideon.turn.research import (
    ADMITTED_VALUES,
    ANALYSIS_REPAIR,
    INSTRUCTION,
    INSTRUCTION_IDS,
    INSTRUCTION_PATTERN,
    PARAPHRASE_PINCITE,
    PARAPHRASE_PINCITE_ARMS,
    RELEASE_UNIT,
    RELEASE_UNITS,
    REPAIR_THINKING,
    RESEARCH_CONFIG,
    SAMPLING,
    SAMPLING_IDS,
    THINKING_BUDGET,
    check_research_config,
    effective_research_config,
    thinking_arm,
    turn_hash,
    valid_analysis_repair,
    valid_instruction,
    valid_paraphrase_pincite,
    valid_release_unit,
    valid_sampling,
    valid_thinking_budget,
)

PENDING_READERS: dict[str, int] = {}


class TurnResearch(unittest.TestCase):
    def test_artifact_has_the_exact_research_keys_and_admitted_values(self) -> None:
        self.assertEqual(set(RESEARCH_CONFIG), {
            "tag_grammar", "release_unit", "repair_bound", "max_tokens", "evidence_order",
            "history_form", "analysis_marker", "chip_document", "nested_citations", "thinking_budget", "repair_thinking",
            ANALYSIS_REPAIR, "paraphrase_pincite", "sampling", "instruction",
        })
        self.assertIsInstance(RESEARCH_CONFIG, MappingProxyType)
        self.assertEqual(ADMITTED_VALUES.keys(), RESEARCH_CONFIG.keys())
        self.assertIsNone(check_research_config(RESEARCH_CONFIG))
        for key, admitted in ADMITTED_VALUES.items():
            with self.subTest(key=key):
                value = RESEARCH_CONFIG[key]
                if callable(admitted):
                    self.assertIn(key, {
                        "max_tokens", THINKING_BUDGET, REPAIR_THINKING, ANALYSIS_REPAIR, PARAPHRASE_PINCITE,
                        SAMPLING, INSTRUCTION, RELEASE_UNIT,
                    })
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

    def test_answer_thinking_ships_off(self) -> None:
        self.assertEqual(RESEARCH_CONFIG[THINKING_BUDGET], "off")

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

    def test_thinking_arm_reads_the_override_or_falls_back_to_the_release_setting(self) -> None:
        self.assertEqual(thinking_arm(None), "off")
        budget = 1
        self.assertEqual(thinking_arm(budget), budget)
        self.assertEqual(thinking_arm("off"), "off")

    def test_analysis_repair_ships_off_and_admits_only_off_and_on(self) -> None:
        """Hold the research config and override to E57's two arms."""
        self.assertEqual(RESEARCH_CONFIG[ANALYSIS_REPAIR], "off")
        for arm in ("off", "on"):
            with self.subTest(arm=arm):
                self.assertTrue(valid_analysis_repair(arm))
                self.assertIsNone(check_research_config({**RESEARCH_CONFIG, ANALYSIS_REPAIR: arm}))
        for value in (True, False, None, "fixture-arm"):
            with self.subTest(value=value):
                self.assertFalse(valid_analysis_repair(value))
                self.assertEqual(check_research_config({**RESEARCH_CONFIG, ANALYSIS_REPAIR: value}), ANALYSIS_REPAIR)

    def test_paraphrase_pincite_ships_off_and_admits_only_off_and_on(self) -> None:
        self.assertEqual(RESEARCH_CONFIG[PARAPHRASE_PINCITE], "off")
        self.assertEqual(PARAPHRASE_PINCITE_ARMS, ("off", "on"))
        for arm in PARAPHRASE_PINCITE_ARMS:
            with self.subTest(arm=arm):
                self.assertTrue(valid_paraphrase_pincite(arm))
                effective = effective_research_config(None, paraphrase_pincite=arm)
                self.assertEqual(effective, {**RESEARCH_CONFIG, PARAPHRASE_PINCITE: arm})
                self.assertIsNone(check_research_config(effective))
        for value in (True, False, None, "fixture-arm"):
            with self.subTest(value=value):
                self.assertFalse(valid_paraphrase_pincite(value))
                self.assertEqual(check_research_config({**RESEARCH_CONFIG, PARAPHRASE_PINCITE: value}), PARAPHRASE_PINCITE)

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

    def test_sampling_defaults_to_card_thinking_and_accepts_only_registered_ids(self) -> None:
        self.assertEqual(RESEARCH_CONFIG[SAMPLING], "card-thinking@1")
        for set_id in SAMPLING_IDS:
            with self.subTest(set_id=set_id):
                self.assertTrue(valid_sampling(set_id))
                self.assertIsNone(check_research_config({**RESEARCH_CONFIG, SAMPLING: set_id}))
        invalid: tuple[object, ...] = (None, True, 1, [], "", "fictitious-sampling@1")
        for value in invalid:
            with self.subTest(value=value):
                self.assertFalse(valid_sampling(value))
                self.assertEqual(check_research_config({**RESEARCH_CONFIG, SAMPLING: value}), SAMPLING)

    def test_sampling_is_applied_to_the_release_config_and_changes_the_turn_hash(self) -> None:
        release_hash = turn_hash(RETRIEVAL_CONFIG)
        previous = dict(RESEARCH_CONFIG)
        del previous[SAMPLING]
        self.assertNotEqual(release_hash, turn_hash(RETRIEVAL_CONFIG, previous))
        for set_id in SAMPLING_IDS:
            with self.subTest(set_id=set_id):
                effective = effective_research_config(None, sampling=set_id)
                self.assertEqual(effective, {**RESEARCH_CONFIG, SAMPLING: set_id})
                self.assertEqual(turn_hash(RETRIEVAL_CONFIG, effective) == release_hash, set_id == RESEARCH_CONFIG[SAMPLING])

    def test_instruction_defaults_to_the_release_and_admits_only_registered_ids(self) -> None:
        """Hold Legal's instruction key to the registered versions."""
        self.assertEqual(RESEARCH_CONFIG[INSTRUCTION], LEGAL_INSTRUCTION_CANNOT_TELL_2.id)
        for version_id in INSTRUCTION_IDS:
            with self.subTest(version_id=version_id):
                self.assertIsNotNone(INSTRUCTION_PATTERN.fullmatch(version_id))
                self.assertTrue(valid_instruction(version_id))
                self.assertIsNone(check_research_config({**RESEARCH_CONFIG, INSTRUCTION: version_id}))
        invalid: tuple[object, ...] = (None, True, 1, [], "", "legal-instruction-fictitious@1")
        for value in invalid:
            with self.subTest(value=value):
                self.assertFalse(valid_instruction(value))
                self.assertEqual(check_research_config({**RESEARCH_CONFIG, INSTRUCTION: value}), INSTRUCTION)

    def test_cannot_tell_is_the_release_and_the_previous_version_changes_the_turn_hash(self) -> None:
        candidate = LEGAL_INSTRUCTION_CANNOT_TELL_2.id
        self.assertTrue(valid_instruction(candidate))
        effective = effective_research_config(None, instruction=candidate)
        self.assertIsNone(check_research_config(effective))
        self.assertEqual(effective[INSTRUCTION], candidate)
        self.assertEqual(turn_hash(RETRIEVAL_CONFIG, effective), turn_hash(RETRIEVAL_CONFIG))
        incumbent = effective_research_config(None, instruction=LEGAL_INSTRUCTION_3.id)
        self.assertEqual(incumbent[INSTRUCTION], LEGAL_INSTRUCTION_3.id)
        self.assertNotEqual(turn_hash(RETRIEVAL_CONFIG, effective), turn_hash(RETRIEVAL_CONFIG, incumbent))
        self.assertEqual(effective_research_config(None)[INSTRUCTION], candidate)

    def test_answer_first_is_an_eval_override_that_changes_the_turn_hash(self) -> None:
        candidate = LEGAL_INSTRUCTION_ANSWER_FIRST_1.id
        self.assertTrue(valid_instruction(candidate))
        effective = effective_research_config(None, instruction=candidate)
        self.assertIsNone(check_research_config(effective))
        self.assertEqual(effective[INSTRUCTION], candidate)
        self.assertNotEqual(turn_hash(RETRIEVAL_CONFIG, effective), turn_hash(RETRIEVAL_CONFIG))
        self.assertEqual(effective_research_config(None)[INSTRUCTION], LEGAL_INSTRUCTION_CANNOT_TELL_2.id)

    def test_instruction_override_follows_registration_and_changes_the_turn_hash(self) -> None:
        """Cover the release key and an eval version in the turn hash."""
        released = RESEARCH_CONFIG[INSTRUCTION]
        assert valid_instruction(released)
        baseline = turn_hash(RETRIEVAL_CONFIG)
        previous = dict(RESEARCH_CONFIG)
        del previous[INSTRUCTION]
        self.assertNotEqual(baseline, turn_hash(RETRIEVAL_CONFIG, previous))
        self.assertEqual(baseline, turn_hash(RETRIEVAL_CONFIG, effective_research_config(None, instruction=released)))

        candidate = "legal-instruction-fictitious@1"
        self.assertFalse(valid_instruction(candidate))
        with patch.object(research, "INSTRUCTION_IDS", (*INSTRUCTION_IDS, candidate)):
            self.assertTrue(valid_instruction(candidate))
            effective = effective_research_config(None, instruction=candidate)
            self.assertIsNone(check_research_config(effective))
            self.assertEqual(effective, {**RESEARCH_CONFIG, INSTRUCTION: candidate})
            self.assertNotEqual(baseline, turn_hash(RETRIEVAL_CONFIG, effective))
        self.assertEqual(effective_research_config(None)[INSTRUCTION], released)

    def test_effective_research_config_merges_analysis_repair_alone_and_with_thinking(self) -> None:
        """Apply E57 independently of the two thinking overrides."""
        self.assertEqual(effective_research_config(None, analysis_repair="on"), {**RESEARCH_CONFIG, ANALYSIS_REPAIR: "on"})
        self.assertEqual(
            effective_research_config("off", repair_thinking=1, analysis_repair="on"),
            {**RESEARCH_CONFIG, THINKING_BUDGET: "off", REPAIR_THINKING: 1, ANALYSIS_REPAIR: "on"},
        )

    def test_release_unit_ships_sentence_and_admits_both_units(self) -> None:
        self.assertEqual(RESEARCH_CONFIG[RELEASE_UNIT], "sentence")
        self.assertEqual(RELEASE_UNITS, ("paragraph", "sentence"))
        for unit in RELEASE_UNITS:
            with self.subTest(unit=unit):
                self.assertTrue(valid_release_unit(unit))
                self.assertIsNone(check_research_config({**RESEARCH_CONFIG, RELEASE_UNIT: unit}))
        invalid_values: tuple[object, ...] = (None, True, 1, [], "", "fictitious-unit")
        for invalid in invalid_values:
            with self.subTest(value=invalid):
                self.assertFalse(valid_release_unit(invalid))
                self.assertEqual(check_research_config({**RESEARCH_CONFIG, RELEASE_UNIT: invalid}), RELEASE_UNIT)

    def test_release_unit_merges_with_the_other_overrides_and_moves_the_hash(self) -> None:
        baseline = turn_hash(RETRIEVAL_CONFIG)
        for unit in RELEASE_UNITS:
            with self.subTest(unit=unit):
                effective = effective_research_config(None, release_unit=unit)
                self.assertEqual(effective, {**RESEARCH_CONFIG, RELEASE_UNIT: unit})
                self.assertEqual(turn_hash(RETRIEVAL_CONFIG, effective) == baseline, unit == RESEARCH_CONFIG[RELEASE_UNIT])
        sampling = SAMPLING_IDS[-1]
        self.assertEqual(
            effective_research_config(1, repair_thinking=1, analysis_repair="on", sampling=sampling, release_unit="sentence"),
            {**RESEARCH_CONFIG, THINKING_BUDGET: 1, REPAIR_THINKING: 1, ANALYSIS_REPAIR: "on", SAMPLING: sampling,
             RELEASE_UNIT: "sentence"},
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
                REPAIR_THINKING, "nested_citations", ANALYSIS_REPAIR, PARAPHRASE_PINCITE, SAMPLING, INSTRUCTION,
            },
        )
