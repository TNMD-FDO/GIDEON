"""The serving tree's configuration entry and its import boundary."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

from test_evaluation_baselines import assert_import_boundary

from gideon.turn import configread
from gideon.turn.config import OverrideRefusal, effective_config
from gideon.turn.research import SAMPLING_IDS, effective_research_config, turn_hash

ROOT = Path(__file__).resolve().parents[1]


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
                    result = subprocess.run(
                        [sys.executable, "-m", "gideon.turn.configread"], cwd=ROOT,
                        input=json.dumps({"overrides": overrides, "reranker": reranker,
                                          "thinking_budget": budget, "sampling": sampling}),
                        capture_output=True, text=True, check=False, timeout=5,
                    )
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (0, expected, ""))

    def test_entry_imports_only_the_turns_configs(self) -> None:
        assert_import_boundary(self, configread, {"gideon.turn.config", "gideon.turn.research"})
