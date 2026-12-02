"""The versioned wording reader over recorded questions."""

import ast
import sys
import unittest
from pathlib import Path

from test_host_import_boundary import absolute_targets
from test_turn_legs import turn_fixture

from gideon.turn import reach


class TurnReach(unittest.TestCase):
    def test_every_instance_rule_and_recorded_wordings(self) -> None:
        fixture = turn_fixture("every-instance.json")
        self.assertEqual(reach.EVERY_INSTANCE_RULE, fixture["rule"])
        for case in fixture["cases"]:
            with self.subTest(message=case["message"]):
                self.assertIs(reach.asks_for_every_instance(case["message"]), case["matches"])

    def test_reach_imports_only_the_standard_library(self) -> None:
        assert reach.__file__ is not None
        path = Path(reach.__file__)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target in absolute_targets(node, path):
                    with self.subTest(line=node.lineno, target=target):
                        self.assertIn(target.partition(".")[0], sys.stdlib_module_names)
