"""The conftest's environment guard: a test that leaves os.environ changed is red at its own teardown.

The guard's report names keys and never values, and it puts the environment
back so the next test on the same worker reads what it would have read.

Origin: a test borrowed an unrun IsolatedAsyncioTestCase's setUp, which cleared
os.environ under patch.dict, and handed its doCleanups to addCleanup. Without a
runner each borrowed cleanup failed inside an outcome that swallowed the error,
so the environment stayed cleared and a later test on the same worker read no
PATH. main's CI went red twice at v0.4.26 and v0.4.27, each time in that later
test.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from conftest import environment_leak

CONFTEST = Path(__file__).with_name("conftest.py")
PROBE_KEY = "FICTITIOUS_GUARD_PROBE"
PROBE_VALUE = "fictitious-probe-value"

PLANTED = f'''
import os
import unittest
from unittest.mock import patch


class Planted(unittest.TestCase):
    def test_a_removes_the_probe(self):
        del os.environ["{PROBE_KEY}"]

    def test_b_reads_the_probe_back(self):
        self.assertEqual(os.environ["{PROBE_KEY}"], "{PROBE_VALUE}")

    def test_c_changes_the_probe(self):
        os.environ["{PROBE_KEY}"] = "fictitious-changed-value"

    def test_d_adds_a_key(self):
        os.environ["FICTITIOUS_GUARD_ADDED"] = "fictitious-added-value"

    def test_e_restores_its_own_patch(self):
        with patch.dict(os.environ, {{}}, clear=True):
            self.assertNotIn("{PROBE_KEY}", os.environ)

    def test_f_reads_the_probe_last(self):
        self.assertEqual(os.environ["{PROBE_KEY}"], "{PROBE_VALUE}")
        self.assertNotIn("FICTITIOUS_GUARD_ADDED", os.environ)
'''


class EnvironmentLeakTests(TestCase):
    def test_an_unchanged_environment_is_no_leak(self) -> None:
        self.assertIsNone(environment_leak({"A": "1"}, {"A": "1"}))

    def test_each_difference_is_named_by_key_alone(self) -> None:
        leak = environment_leak(
            {"KEPT": "same", "GONE": "fictitious-gone", "MOVED": "fictitious-before"},
            {"KEPT": "same", "NEW": "fictitious-new", "MOVED": "fictitious-after"},
        )
        assert leak is not None
        self.assertIn("removed GONE", leak)
        self.assertIn("added NEW", leak)
        self.assertIn("changed MOVED", leak)
        self.assertIn("Fix:", leak)
        for value in ("fictitious-gone", "fictitious-new", "fictitious-before", "fictitious-after", "same"):
            self.assertNotIn(value, leak)


class GuardRunTests(TestCase):
    """The guard fires in a pytest run over a planted module beside a copy of the conftest."""

    def test_each_leak_is_red_at_its_cause_and_the_next_test_reads_a_restored_environment(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            shutil.copyfile(CONFTEST, root / "conftest.py")
            (root / "test_planted.py").write_text(PLANTED, encoding="utf-8")
            environment = os.environ.copy()
            environment[PROBE_KEY] = PROBE_VALUE
            environment.pop("FICTITIOUS_GUARD_ADDED", None)
            environment.pop("PYTEST_ADDOPTS", None)
            environment.pop("PYTEST_XDIST_WORKER", None)
            result = subprocess.run(
                [
                    sys.executable, "-m", "pytest", "-rA", "-p", "no:cacheprovider", "-p", "no:xdist",
                    "--rootdir", str(root), str(root / "test_planted.py"),
                ],
                cwd=root, env=environment, capture_output=True, text=True, check=False,
            )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        for name in ("test_a_removes_the_probe", "test_c_changes_the_probe", "test_d_adds_a_key"):
            self.assertIn(f"ERROR at teardown of Planted.{name}", output)
        self.assertIn(f"removed {PROBE_KEY}", output)
        self.assertIn(f"changed {PROBE_KEY}", output)
        self.assertIn("added FICTITIOUS_GUARD_ADDED", output)
        for name in ("test_b_reads_the_probe_back", "test_e_restores_its_own_patch", "test_f_reads_the_probe_last"):
            self.assertIn(f"PASSED test_planted.py::Planted::{name}", output)
            self.assertNotIn(f"ERROR test_planted.py::Planted::{name}", output)
        self.assertIn("6 passed, 3 errors", output)
        self.assertNotIn(PROBE_VALUE, output)
        self.assertNotIn("fictitious-changed-value", output)
        self.assertNotIn("fictitious-added-value", output)
