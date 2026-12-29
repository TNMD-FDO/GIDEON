"""Pin-watch rows over a temporary checkout and injected hosted version readings."""

import os
import subprocess
import sys
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from test_pinwatch import PinWatchHost

from gideon.host.sysio import RealHost
from tools.pinwatch import cli
from tools.pinwatch.paths import (
    RESEARCH_NOTES_PATH,
    TOOLCHAIN_CHECK_PATH,
    TOOLCHAIN_PINS_PATH,
)
from tools.pinwatch.pins import Pin
from tools.pinwatch.toolchain import read_pins

# The public export keeps these tests and omits the development pins.
EXAMPLE_PINS = f"""BASE=docker.io/library/ubuntu:99.99
BASE_DIGEST=sha256:{"a" * 64}
PYTHON_VERSION=9000.0.1
PYTHON_URL=https://github.com/actions/python-versions/releases/download/9000.0.1-1/python-9000.0.1-linux-99.99-x64.tar.gz
PYTHON_SHA256={"b" * 64}
GIT_VERSION=9000.0.2
GIT_COMMIT={"c" * 40}
"""
PYTHON = (sys.executable, "--version")
GIT = ("git", "--version")
IMAGE = {
    "RUNNER_ENVIRONMENT": "github-hosted",
    "ImageOS": "example-os",
    "ImageVersion": "example-build",
}


class ToolchainRows(TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / RESEARCH_NOTES_PATH).mkdir(parents=True)
        (self.root / "requirements-dev.txt").write_text("")
        self.path = self.root / TOOLCHAIN_PINS_PATH
        self.path.parent.mkdir(parents=True)
        self.path.write_text(EXAMPLE_PINS)
        pins = read_pins(EXAMPLE_PINS)
        self.python = pins["PYTHON_VERSION"]
        self.git = pins["GIT_VERSION"]
        self.readings = {
            PYTHON: subprocess.CompletedProcess(
                PYTHON, 0, f"Python {self.python}\n", ""
            ),
            GIT: subprocess.CompletedProcess(GIT, 0, f"git version {self.git}\n", ""),
        }
        self.enterContext(patch.dict(os.environ, IMAGE))
        self.host = RealHost()
        self.watch = PinWatchHost()
        self.probes: list[tuple[str, ...]] = []
        self.enterContext(patch.object(self.host, "run", side_effect=self.command))
        self.writes = self.enterContext(patch.object(self.host, "write_text"))
        # Keep two ordinary rows in the real loop without consulting any upstream.
        ordinary = []
        for name in ("images.example", "host.example"):
            pin = Mock(spec=Pin, id=name)
            pin.current.return_value = "example"
            pin.resolve.return_value = None
            ordinary.append(pin)
        self.enterContext(patch.object(cli, "pin_registry", return_value=ordinary))

    def command(
        self, argv: Sequence[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(argv)
        if command in self.readings:
            self.probes.append(command)
            return self.readings[command]
        self.assertIn(
            command[:2],
            {("git", "rev-parse"), ("git", "fetch"), ("git", "show"), ("gh", "pr")},
        )
        if command[:2] == ("gh", "pr"):
            self.assertEqual(command[2], "list")
        return self.watch.run(argv)

    def check(self, *args: str, status: int = 0) -> str:
        self.probes.clear()
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = cli.main(args, root=self.root, host=self.host)
        self.assertEqual(result, status, stdout.getvalue() + stderr.getvalue())
        self.assertEqual(stderr.getvalue(), "")
        self.writes.assert_not_called()
        lines = stdout.getvalue().splitlines()
        expected = ["images.example: current — example"]
        if "--only" not in args:
            expected.append("host.example: current — example")
        self.assertEqual(lines[: len(expected)], expected)
        self.assertLessEqual(len(lines), len(expected) + 1)
        return lines[-1] if len(lines) > len(expected) else ""

    def test_export_has_no_row(self) -> None:
        self.path.unlink()
        self.assertEqual(self.check(), "")
        self.assertEqual(self.probes, [])

    def test_off_host_skips_even_an_invalid_file(self) -> None:
        self.path.write_text("example-invalid")
        for runner in ("self-hosted", ""):
            with (
                self.subTest(runner=runner),
                patch.dict(os.environ, RUNNER_ENVIRONMENT=runner),
            ):
                self.assertEqual(
                    self.check(),
                    "hosted-toolchain: skipped — not on a GitHub-hosted runner",
                )
                self.assertEqual(self.probes, [])

    def test_matching_hosted_tools_are_current(self) -> None:
        self.assertEqual(
            self.check(),
            f"hosted-toolchain: current — example-os example-build | Python {self.python} | git {self.git}",
        )
        self.assertEqual(self.probes, [PYTHON, GIT])

    def test_drift_names_each_changed_pair_in_one_row_even_in_dry_run(self) -> None:
        for python, git in ((True, False), (False, True), (True, True)):
            with self.subTest(python=python, git=git):
                hosted_python = "9000.1.2" if python else self.python
                hosted_git = "9000.3.4" if git else self.git
                self.readings[PYTHON].stdout = f"Python {hosted_python}"
                self.readings[GIT].stdout = f"git version {hosted_git}"
                row = self.check(status=1)
                self.assertEqual(row, self.check("--dry-run", status=1))
                self.assertTrue(
                    row.startswith(
                        "hosted-toolchain: failed — example-os example-build | "
                    )
                )
                self.assertEqual(
                    f"Python hosted {hosted_python}, pinned {self.python}" in row,
                    python,
                )
                self.assertEqual(
                    f"git hosted {hosted_git}, pinned {self.git}" in row, git
                )
                for part in (
                    ". Fix: Open a workflow ticket",
                    "URL",
                    "SHA-256",
                    "git tag commit",
                    TOOLCHAIN_CHECK_PATH,
                ):
                    self.assertIn(part, row)

    def test_failed_probe_with_matching_stdout_and_malformed_reading_both_fail(
        self,
    ) -> None:
        self.readings[GIT].returncode = 7
        self.assertIn("git --version exited 7", self.check(status=1))
        self.readings[GIT] = subprocess.CompletedProcess(GIT, 0, "unreadable\n", "")
        self.assertIn("cannot read git --version", self.check(status=1))

    def test_only_omits_the_row(self) -> None:
        self.readings[GIT].returncode = 7
        self.assertEqual(self.check("--only", "images.example"), "")
        self.assertEqual(self.probes, [])

    def test_invalid_pins_fail_before_probing(self) -> None:
        self.path.write_text("UNKNOWN=example\n")
        self.assertIn("pins line 1 (UNKNOWN)", self.check(status=1))
        self.assertEqual(self.probes, [])
