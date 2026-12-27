"""The serving tree's configuration entry and its import boundary."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

from test_evaluation_baselines import assert_import_boundary

from gideon.turn import configread
from gideon.turn.config import RETRIEVAL_CONFIG, OverrideRefusal, effective_config
from gideon.turn.research import SAMPLING_IDS, effective_research_config, turn_hash

ROOT = Path(__file__).resolve().parents[1]


def read_config(request: dict[str, object]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "gideon.turn.configread"], cwd=ROOT,
        input=json.dumps(request), capture_output=True, text=True, check=False, timeout=5,
    )


class ConfigRead(unittest.TestCase):
    def test_entry_answers_the_turns_own_configuration(self) -> None:
        for reranker in (False, True):
            for overrides, budget, sampling in (
                (None, None, None),
                ({"query_plan": "on"}, 2, SAMPLING_IDS[-1]),
                ({"fictitious-tree-key": "on"}, None, None),
                ({"query_plan": "fictitious-value"}, None, None),
            ):
                with self.subTest(reranker=reranker, overrides=overrides):
                    effective = effective_config(overrides, reranker=reranker)
                    if isinstance(effective, OverrideRefusal):
                        expected = f"refused {effective.state}\n"
                    else:
                        digest = turn_hash(effective, effective_research_config(budget, sampling=sampling))
                        expected = f"{digest} {effective['query_plan']}\n"
                    result = read_config({
                        "overrides": overrides, "reranker": reranker, "thinking_budget": budget, "sampling": sampling,
                    })
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (0, expected, ""))

    def test_optional_instruction_joins_the_turn_hash_and_null_keeps_the_four_key_answer(self) -> None:
        sampling = SAMPLING_IDS[-1]
        request: dict[str, object] = {"overrides": None, "reranker": True, "thinking_budget": 2, "sampling": sampling}
        original = read_config(request)
        self.assertEqual(original.returncode, 0)
        for version_id in (None, "legal-instruction-fictitious@1"):
            with self.subTest(instruction=version_id):
                result = read_config({**request, "instruction": version_id})
                research = effective_research_config(2, sampling=sampling, instruction=version_id)
                expected = f"{turn_hash(RETRIEVAL_CONFIG, research)} {RETRIEVAL_CONFIG['query_plan']}\n"
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, expected, ""))
                self.assertEqual(result.stdout == original.stdout, version_id is None)

    def test_entry_refuses_missing_or_extra_keys_and_non_string_instruction_values(self) -> None:
        required = {"overrides": None, "reranker": True, "thinking_budget": None, "sampling": None}
        extended = {**required, "instruction": "legal-instruction-fictitious@1"}
        for request in (required, extended):
            for key in required:
                with self.subTest(request=request, missing=key):
                    result = read_config({name: value for name, value in request.items() if name != key})
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (2, "", ""))
            with self.subTest(request=request, extra=True):
                result = read_config({**request, "fictitious": None})
                self.assertEqual((result.returncode, result.stdout, result.stderr), (2, "", ""))
        invalid: tuple[object, ...] = (True, False, 1, 1.5, [], {})
        for value in invalid:
            with self.subTest(instruction=value):
                result = read_config({**required, "instruction": value})
                self.assertEqual((result.returncode, result.stdout, result.stderr), (2, "", ""))

    def test_entry_imports_only_the_turns_configs(self) -> None:
        assert_import_boundary(self, configread, {"gideon.turn.config", "gideon.turn.research"})
