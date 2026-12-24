"""Hold every bash `run:` step under .github/workflows parseable by `bash -n`.

A quoting fault in a step's script otherwise first fails on `main`'s push run,
as the smoke job's skip echo did (run 51177174338). Each `${{ }}` expression is
replaced by a plain word before the parse, since Actions substitutes it first.
"""

from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github/workflows"
_EXPRESSION = re.compile(r"\$\{\{.*?}}", re.DOTALL)
_BASH_SHELLS = {"bash", "sh"}


def _shell(step: dict[str, Any], job: dict[str, Any], workflow: dict[str, Any]) -> str:
    for source in (step, job.get("defaults", {}).get("run", {}), workflow.get("defaults", {}).get("run", {})):
        shell = source.get("shell")
        if isinstance(shell, str):
            return shell.split()[0]
    return "bash"


def shell_findings(name: str, workflow: dict[str, Any]) -> list[str]:
    """Name each bash step whose script `bash -n` refuses, with bash's reason."""

    findings: list[str] = []
    for job_id, job in (workflow.get("jobs") or {}).items():
        for index, step in enumerate(job.get("steps") or []):
            script = step.get("run")
            if not isinstance(script, str) or _shell(step, job, workflow) not in _BASH_SHELLS:
                continue
            parsed = subprocess.run(
                ["bash", "-n"],
                input=_EXPRESSION.sub("GHA_EXPRESSION", script),
                capture_output=True,
                text=True,
                check=False,
            )
            if parsed.returncode != 0:
                label = step.get("name", f"step {index}")
                findings.append(f"{name}: {job_id}: {label}: {parsed.stderr.strip()}")
    return findings


class WorkflowShellTests(unittest.TestCase):
    def test_every_bash_step_parses(self) -> None:
        paths = sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])
        self.assertTrue(paths)
        findings: list[str] = []
        for path in paths:
            findings.extend(shell_findings(path.name, yaml.safe_load(path.read_text(encoding="utf-8"))))
        self.assertEqual(findings, [])

    def test_seeded_quote_fault_is_named(self) -> None:
        workflow = {"jobs": {"smoke": {"steps": [
            {"name": "broken", "shell": "bash", "run": "echo 'a cycle's worktree'"},
            {"name": "sound", "shell": "bash", "run": "echo \"a cycle's worktree\""},
        ]}}}
        findings = shell_findings("seeded.yml", workflow)
        self.assertEqual(len(findings), 1)
        self.assertTrue(findings[0].startswith("seeded.yml: smoke: broken: "), findings[0])

    def test_expression_and_other_shells(self) -> None:
        steps: list[dict[str, str]] = [
            {"name": "expression", "run": "python3 -m tools.pinwatch ${{ inputs.dry_run == true && '--dry-run' || '' }}"},
            {"name": "python", "shell": "python", "run": "print('a cycle's')"},
        ]
        defaults = {"shell": "bash"}
        workflow: dict[str, Any] = {"defaults": {"run": defaults}, "jobs": {"job": {"steps": steps}}}
        self.assertEqual(shell_findings("seeded.yml", workflow), [])
        defaults["shell"] = "bash --noprofile --norc -eo pipefail {0}"
        steps.append({"name": "unclosed", "run": "if true; then echo"})
        self.assertEqual(len(shell_findings("seeded.yml", workflow)), 1)


if __name__ == "__main__":
    unittest.main()
