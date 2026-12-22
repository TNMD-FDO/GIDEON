"""Check CI runner routing, labels, Docker context, concurrency, job limits, guards, gate flags, and crash reporting."""

from __future__ import annotations

import copy
import json
import re
import unittest
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

from gideon.host.steps import runnerdaemon
from gideon.host.steps.services import RUNNER_INSTANCES

WORKFLOW = Path(__file__).resolve().parent.parent / ".github/workflows/ci.yml"
_CONTEXT_JOBS = {"mirror-images", "frontend-contract", "search-sentinel"}
_DOCKER_ENV_ASSIGNMENT = re.compile(r"\b(DOCKER_CONTEXT|DOCKER_HOST)\s*=")
_PRIVATE_PUSH = re.compile(
    r"github\.event_name\s*==\s*'push'\s*&&\s*github\.event\.repository\.private"
)
_FROM_JSON = re.compile(r"fromJSON\('([^']+)'\)")
_HOSTED_FALLBACK = re.compile(r"\|\|\s*'ubuntu-latest'\s*}}$")
_BOX_LABEL = re.compile(r"['\"]self-hosted['\"]")
_CHECKOUT = re.compile(r"actions/checkout@[^@\s]+")
_RUNNER_KIND = r"runner\.environment\s*==\s*"
_SELF_HOSTED = re.compile(_RUNNER_KIND + "'self-hosted'")
_FAILURE_GUARD = re.compile(r"failure\s*\(\s*\)\s*&&\s*" + _SELF_HOSTED.pattern)
_STEP_GUARD = re.compile(
    _RUNNER_KIND + r"'(?P<environment>github-hosted|self-hosted)'"
    r"(?:\s*&&\s*github\.event_name\s*(?P<event>==|!=)\s*'pull_request')?"
)
_PULL_REQUEST_GATE = "runner.environment == 'github-hosted' && github.event_name == 'pull_request'"
_HOSTED_GATE = "runner.environment == 'github-hosted' && github.event_name != 'pull_request'"
_BOX_GATE = "runner.environment == 'self-hosted'"
_PRIVATE_LIMIT = 30
_PUBLIC_LIMIT = 60
_TIMEOUT = re.compile(
    r"\$\{\{\s*fromJSON\(\s*github\.event\.repository\.private\s*&&\s*"
    r"'(?P<private>\d+)'\s*\|\|\s*'(?P<public>\d+)'\s*\)\s*}}"
)
_MARKER_ID = "mark-job-start"
_TEMP_FILE = r"\$RUNNER_TEMP/[\w-][\w.-]*"
_MARKER_WRITE = re.compile(rf':\s*>\s*"(?P<path>{_TEMP_FILE})"')

# Recognize the listing's small shell grammar. Only find's metadata output can
# be captured, and printf receives literal strings or the captured listings.
_REPORT_FIND = re.compile(
    r"if\s+!\s+(?P<reports>newer|standing)=\$\("
    r"find\s+/var/crash\s+-maxdepth\s+1\s+-type\s+f\s+-name\s+'\*\.crash'"
    rf'(?:\s+-newer\s+"(?P<marker>{_TEMP_FILE})")?'
    r"\s+-printf\s+'[^']*'\)\s*;\s*then"
)
_LISTING_TEST = re.compile(
    r"(?:if|elif)\s+\[\[\s+"
    rf'(?:!\s+-d\s+/var/crash|-f\s+"(?P<marker>{_TEMP_FILE})"|-n\s+"\$(?:newer|standing)")'
    r"\s+\]\]\s*;\s*then"
)
_LISTING_LINE = re.compile(
    r"else|fi|exit\s+0|printf\s+'%s\\n'"
    r'''(?:\s+(?:'[^']*'|"\$(?:newer|standing)"))+(?:\s+\|\|\s+exit\s+0)?'''
)


def _can_name_box(runner: object) -> bool:
    if isinstance(runner, list):
        return "self-hosted" in runner
    if isinstance(runner, str):
        return runner == "self-hosted" or _BOX_LABEL.search(runner) is not None
    return False


def _label_set(runner: object) -> set[str] | None:
    if not isinstance(runner, list) or not all(isinstance(label, str) for label in runner):
        return None
    return {label.casefold() for label in runner}


def _crash_report_findings(steps: list[dict[str, Any]], listing_indices: list[int]) -> list[str]:
    findings: list[str] = []
    markers = [index for index, step in enumerate(steps) if step.get("id") == _MARKER_ID]
    marker_path = None
    if markers == [0]:
        marker = steps[0]
        write = _MARKER_WRITE.fullmatch(str(marker.get("run", "")).strip())
        condition = str(marker.get("if", "")).strip()
        if write and "uses" not in marker and _SELF_HOSTED.fullmatch(condition):
            marker_path = write.group("path")
    if marker_path is None:
        findings.append("checks: crash report marker")

    if listing_indices != [len(steps) - 1]:
        findings.append("checks: crash report listing")
        return findings
    listing = steps[listing_indices[0]]
    lines = [text.strip() for text in str(listing.get("run", "")).splitlines() if text.strip()]
    marker_tests: set[str] = set()
    newer_tests: set[str | None] = set()
    valid = "uses" not in listing
    for line in lines:
        if report_find := _REPORT_FIND.fullmatch(line):
            if report_find.group("reports") == "newer":
                newer_tests.add(report_find["marker"])
            elif report_find["marker"] is not None:
                valid = False
        elif listing_test := _LISTING_TEST.fullmatch(line):
            if listing_test["marker"] is not None:
                marker_tests.add(listing_test["marker"])
        elif not _LISTING_LINE.fullmatch(line):
            valid = False
    if (
        not valid
        or len(marker_tests) != 1
        or newer_tests != marker_tests
        or (marker_path is not None and newer_tests != {marker_path})
    ):
        findings.append("checks: crash report listing")
    if marker_path is not None and marker_tests and marker_tests != {marker_path}:
        findings.append("checks: crash report marker")
    return findings


def workflow_findings(workflow: dict[str, Any]) -> list[str]:
    """Name each workflow, runner, or step contract the parsed workflow violates."""

    findings: list[str] = []
    jobs = workflow["jobs"]
    checks = jobs["checks"]
    if "concurrency" in workflow:
        findings.append("workflow: concurrency")
    for variable in ("DOCKER_CONTEXT", "DOCKER_HOST"):
        if variable in (workflow.get("env") or {}):
            findings.append(f"workflow: {variable}")
    for name in sorted(_CONTEXT_JOBS - jobs.keys()):
        findings.append(f"{name}: DOCKER_CONTEXT")
    for name, job in jobs.items():
        env = job.get("env") or {}
        if name in _CONTEXT_JOBS:
            if env.get("DOCKER_CONTEXT") != runnerdaemon.CONTEXT_NAME:
                findings.append(f"{name}: DOCKER_CONTEXT")
        elif "DOCKER_CONTEXT" in env:
            findings.append(f"{name}: DOCKER_CONTEXT")
        if "DOCKER_HOST" in env:
            findings.append(f"{name}: DOCKER_HOST")
        for index, step in enumerate(job.get("steps", [])):
            # A run command can also set a variable for its Docker child or
            # write an assignment to the job's environment file.
            assigned = _DOCKER_ENV_ASSIGNMENT.findall(step.get("run", ""))
            for variable in ("DOCKER_CONTEXT", "DOCKER_HOST"):
                if variable in (step.get("env") or {}) or variable in assigned:
                    findings.append(f"{name}: step {index} {variable}")
        if "concurrency" in job:
            findings.append(f"{name}: concurrency")
        runner = job["runs-on"]
        guarded = _PRIVATE_PUSH.search(str(job.get("if", ""))) or _PRIVATE_PUSH.search(
            str(runner)
        )
        if _can_name_box(runner) and not guarded:
            findings.append(f"{name}: private push guard")

    runner = checks["runs-on"]
    if not isinstance(runner, str) or _HOSTED_FALLBACK.search(runner) is None:
        findings.append("checks: hosted fallback")
    label_match = _FROM_JSON.search(runner) if isinstance(runner, str) else None
    try:
        labels = json.loads(label_match.group(1)) if label_match else None
    except json.JSONDecodeError:
        labels = None
    checks_labels = _label_set(labels)
    box_labels = {
        name: _label_set(job["runs-on"])
        for name, job in jobs.items()
        if name != "checks" and _can_name_box(job["runs-on"])
    }
    if box_labels:
        label_sets = list(box_labels.values())
        common_labels = max(label_sets, key=label_sets.count)
        for name, job_labels in box_labels.items():
            if job_labels != common_labels:
                findings.append(f"{name}: box label set")
    if (
        not box_labels
        or checks_labels is None
        or "self-hosted" not in checks_labels
        or any(
            job_labels is None
            or "self-hosted" not in job_labels
            or not checks_labels - job_labels
            or not job_labels - checks_labels
            for job_labels in box_labels.values()
        )
    ):
        findings.append("checks: box labels")
    first_labels = {label.casefold() for label in RUNNER_INSTANCES[0].labels}
    checks_instance_labels = {label.casefold() for label in RUNNER_INSTANCES[-1].labels}
    if checks_labels is None or not checks_labels <= checks_instance_labels or checks_labels <= first_labels:
        findings.append("checks: routing")
    for name, job_labels in box_labels.items():
        if job_labels is None or not job_labels <= first_labels or job_labels <= checks_instance_labels:
            findings.append(f"{name}: routing")
    timeout = _TIMEOUT.fullmatch(str(checks.get("timeout-minutes", "")).strip())
    if timeout is None:
        findings.append("checks: timeout")
    else:
        if int(timeout.group("private")) != _PRIVATE_LIMIT:
            findings.append("checks: private timeout")
        if int(timeout.group("public")) != _PUBLIC_LIMIT:
            findings.append("checks: public timeout")

    steps = checks["steps"]
    hosted: dict[str | None, list[str]] = {"==": [], "!=": [], None: []}
    box: list[str] = []
    checkout_seen = False
    listing_indices: list[int] = []
    for index, step in enumerate(steps):
        if not checkout_seen and _CHECKOUT.fullmatch(str(step.get("uses", ""))):
            checkout_seen = True
            if "if" in step:
                findings.append(f"checks: step {index} environment guard")
            continue
        condition = str(step.get("if", "")).strip()
        if _FAILURE_GUARD.fullmatch(condition):
            listing_indices.append(index)
            continue
        guard = _STEP_GUARD.fullmatch(condition)
        if guard is None or (
            guard.group("environment") == "self-hosted" and guard.group("event") is not None
        ):
            findings.append(f"checks: step {index} environment guard")
            continue
        run = step.get("run", "")
        if "-m tools.gate" not in run:
            continue
        if guard.group("environment") == "self-hosted":
            box.append(run)
        else:
            hosted[guard.group("event")].append(run)

    if hosted[None]:
        findings.append("checks: hosted gate events")
    for event, required, forbidden, finding in (
        ("==", {"--all", "--pin-selection"}, {"--masked"}, "checks: pull request gate flags"),
        ("!=", {"--all"}, {"--masked", "--pin-selection"}, "checks: hosted gate flags"),
    ):
        commands = hosted[event]
        if len(commands) != 1 or not required.issubset(commands[0].split()) or forbidden.intersection(commands[0].split()):
            findings.append(finding)
    if len(box) != 1 or not {"--all", "--masked"}.issubset(box[0].split()) or "--pin-selection" in box[0].split():
        findings.append("checks: box gate flags")
    findings.extend(_crash_report_findings(steps, listing_indices))
    return findings


class CiWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workflow: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))

    def seeded_findings(self, workflow: dict[str, Any]) -> list[str]:
        return workflow_findings(yaml.safe_load(yaml.safe_dump(workflow)))

    def gate_step(self, workflow: dict[str, Any], condition: str) -> dict[str, Any]:
        steps = [
            step for step in workflow["jobs"]["checks"]["steps"]
            if step.get("if") == condition and "-m tools.gate" in step.get("run", "")
        ]
        self.assertEqual(len(steps), 1, f"expected one gate step with {condition}")
        return steps[0]

    def test_checked_in_workflow_follows_runner_contract(self) -> None:
        self.assertEqual(workflow_findings(self.workflow), [])

    def test_seeded_context_jobs_require_the_provisioned_job_context(self) -> None:
        for name in sorted(_CONTEXT_JOBS):
            for case in ("missing job", "missing context", "wrong context"):
                with self.subTest(job=name, case=case):
                    seed = copy.deepcopy(self.workflow)
                    if case == "missing job":
                        del seed["jobs"][name]
                    elif case == "missing context":
                        del seed["jobs"][name]["env"]["DOCKER_CONTEXT"]
                    else:
                        seed["jobs"][name]["env"]["DOCKER_CONTEXT"] = "example-other-context"
                    self.assertIn(f"{name}: DOCKER_CONTEXT", self.seeded_findings(seed))

    def test_seeded_other_jobs_cannot_choose_a_context(self) -> None:
        for name in ("checks", "smoke", "example-job"):
            with self.subTest(job=name):
                seed = copy.deepcopy(self.workflow)
                if name == "example-job":
                    seed["jobs"][name] = {"runs-on": "ubuntu-latest"}
                seed["jobs"][name].setdefault("env", {})["DOCKER_CONTEXT"] = runnerdaemon.CONTEXT_NAME
                self.assertIn(f"{name}: DOCKER_CONTEXT", self.seeded_findings(seed))

    def test_seeded_context_must_be_at_job_level(self) -> None:
        for name in self.workflow["jobs"]:
            with self.subTest(job=name):
                seed = copy.deepcopy(self.workflow)
                seed["jobs"][name]["steps"][0]["env"] = {"DOCKER_CONTEXT": runnerdaemon.CONTEXT_NAME}
                self.assertIn(f"{name}: step 0 DOCKER_CONTEXT", self.seeded_findings(seed))
                if name in _CONTEXT_JOBS:
                    del seed["jobs"][name]["env"]["DOCKER_CONTEXT"]
                    findings = self.seeded_findings(seed)
                    self.assertIn(f"{name}: DOCKER_CONTEXT", findings)
                    self.assertIn(f"{name}: step 0 DOCKER_CONTEXT", findings)

    def test_seeded_docker_host_is_rejected_at_job_and_step_level(self) -> None:
        for name in self.workflow["jobs"]:
            with self.subTest(job=name):
                seed = copy.deepcopy(self.workflow)
                job = seed["jobs"][name]
                job.setdefault("env", {})["DOCKER_HOST"] = "unix:///example/docker.sock"
                job["steps"][0]["env"] = {"DOCKER_HOST": "unix:///example/docker.sock"}
                findings = self.seeded_findings(seed)
                self.assertIn(f"{name}: DOCKER_HOST", findings)
                self.assertIn(f"{name}: step 0 DOCKER_HOST", findings)

    def test_seeded_step_commands_cannot_override_the_daemon(self) -> None:
        for variable, command in (
            ("DOCKER_CONTEXT", "DOCKER_CONTEXT=example-other-context docker info"),
            ("DOCKER_HOST", "echo 'DOCKER_HOST=unix:///example/docker.sock' >> \"$GITHUB_ENV\""),
        ):
            with self.subTest(variable=variable):
                seed = copy.deepcopy(self.workflow)
                steps = seed["jobs"]["mirror-images"]["steps"]
                index = next(i for i, step in enumerate(steps) if "run" in step)
                steps[index]["run"] = command
                self.assertIn(f"mirror-images: step {index} {variable}", self.seeded_findings(seed))

    def test_seeded_workflow_environment_cannot_choose_a_daemon(self) -> None:
        for variable, value in (
            ("DOCKER_CONTEXT", runnerdaemon.CONTEXT_NAME),
            ("DOCKER_HOST", "unix:///example/docker.sock"),
        ):
            with self.subTest(variable=variable):
                seed = copy.deepcopy(self.workflow)
                seed["env"] = {variable: value}
                self.assertIn(f"workflow: {variable}", self.seeded_findings(seed))

    def test_seeded_workflow_concurrency_is_rejected(self) -> None:
        seed = copy.deepcopy(self.workflow)
        seed["concurrency"] = {"group": "seeded", "cancel-in-progress": False}
        self.assertIn("workflow: concurrency", self.seeded_findings(seed))

    def test_seeded_box_job_concurrency_is_rejected(self) -> None:
        seed = copy.deepcopy(self.workflow)
        seed["jobs"]["smoke"]["concurrency"] = "seeded"
        self.assertIn("smoke: concurrency", self.seeded_findings(seed))

    def test_seeded_box_job_label_drop_fails_equality_alone(self) -> None:
        seed = copy.deepcopy(self.workflow)
        label_to_drop = next(
            label for label in RUNNER_INSTANCES[0].labels if label.casefold() != "self-hosted"
        )
        seed["jobs"]["smoke"]["runs-on"].remove(label_to_drop)

        findings = self.seeded_findings(seed)

        self.assertIn("smoke: box label set", findings)
        self.assertNotIn("smoke: routing", findings)
        self.assertNotIn("checks: routing", findings)
        self.assertNotIn("checks: box labels", findings)

    def test_seeded_box_job_requires_private_push(self) -> None:
        seed = copy.deepcopy(self.workflow)
        seed["jobs"]["sample-box-job"] = {"runs-on": ["self-hosted", "test-label"]}
        self.assertIn("sample-box-job: private push guard", self.seeded_findings(seed))

    def test_seeded_checks_expression_requires_private_push(self) -> None:
        seed = copy.deepcopy(self.workflow)
        checks = seed["jobs"]["checks"]
        match = _PRIVATE_PUSH.search(checks["runs-on"])
        self.assertIsNotNone(match)
        assert match is not None
        checks["runs-on"] = checks["runs-on"].replace(match.group(0), "true")
        self.assertIn("checks: private push guard", self.seeded_findings(seed))

    def test_seeded_checks_runner_requires_hosted_fallback_and_instance_routing(self) -> None:
        for case, finding in (
            ("fallback", "checks: hosted fallback"),
            ("labels", "checks: routing"),
        ):
            with self.subTest(case=case):
                seed = copy.deepcopy(self.workflow)
                checks = seed["jobs"]["checks"]
                runner = checks["runs-on"]
                if case == "fallback":
                    checks["runs-on"] = runner.replace("'ubuntu-latest'", "'test-runner'")
                else:
                    match = _FROM_JSON.search(runner)
                    self.assertIsNotNone(match)
                    assert match is not None
                    labels = json.loads(match.group(1))
                    labels.append("test-only-label")
                    checks["runs-on"] = runner.replace(match.group(1), json.dumps(labels))
                findings = self.seeded_findings(seed)
                self.assertIn(finding, findings)
                if case == "labels":
                    self.assertNotIn("checks: box labels", findings)

    def test_seeded_checks_shared_labels_fail_separation_and_routing(self) -> None:
        seed = copy.deepcopy(self.workflow)
        runner = seed["jobs"]["checks"]["runs-on"]
        match = _FROM_JSON.search(runner)
        self.assertIsNotNone(match)
        assert match is not None
        seed["jobs"]["checks"]["runs-on"] = runner.replace(
            match.group(1), json.dumps(["self-hosted", "linux", "x64"])
        )

        findings = self.seeded_findings(seed)

        self.assertIn("checks: box labels", findings)
        self.assertIn("checks: routing", findings)

    def test_seeded_box_job_shared_labels_fail_separation_and_routing(self) -> None:
        for name in self.workflow["jobs"]:
            if name == "checks":
                continue
            with self.subTest(job=name):
                seed = copy.deepcopy(self.workflow)
                seed["jobs"][name]["runs-on"] = ["self-hosted", "linux", "x64"]

                findings = self.seeded_findings(seed)

                self.assertIn("checks: box labels", findings)
                self.assertIn(f"{name}: routing", findings)

    def test_seeded_checks_requires_timeout(self) -> None:
        for case, value in (("dropped", None), ("plain number", 30)):
            with self.subTest(case=case):
                seed = copy.deepcopy(self.workflow)
                if value is None:
                    del seed["jobs"]["checks"]["timeout-minutes"]
                else:
                    seed["jobs"]["checks"]["timeout-minutes"] = value
                self.assertIn("checks: timeout", self.seeded_findings(seed))

    def test_seeded_checks_timeout_holds_each_repository_limit(self) -> None:
        limit = self.workflow["jobs"]["checks"]["timeout-minutes"]
        for old, new, finding, other in (
            (f"'{_PRIVATE_LIMIT}'", "'45'", "checks: private timeout", "checks: public timeout"),
            (f"'{_PUBLIC_LIMIT}'", "'30'", "checks: public timeout", "checks: private timeout"),
        ):
            with self.subTest(finding=finding):
                self.assertEqual(limit.count(old), 1)
                seed = copy.deepcopy(self.workflow)
                seed["jobs"]["checks"]["timeout-minutes"] = limit.replace(old, new)
                findings = self.seeded_findings(seed)
                self.assertIn(finding, findings)
                self.assertNotIn(other, findings)
                self.assertNotIn("checks: timeout", findings)

    def test_seeded_checks_step_requires_environment_guard(self) -> None:
        seed = copy.deepcopy(self.workflow)
        del seed["jobs"]["checks"]["steps"][0]["if"]
        findings = self.seeded_findings(seed)
        self.assertIn("checks: step 0 environment guard", findings)
        self.assertIn("checks: crash report marker", findings)

    def test_seeded_second_step_beside_checkout_requires_environment_guard(self) -> None:
        seed = copy.deepcopy(self.workflow)
        steps = seed["jobs"]["checks"]["steps"]
        checkout = next(
            index for index, step in enumerate(steps) if _CHECKOUT.fullmatch(step.get("uses", ""))
        )
        index = checkout + 1
        steps.insert(index, {"name": "Test step", "run": "echo 'Test step'"})
        self.assertIn(f"checks: step {index} environment guard", self.seeded_findings(seed))

    def test_seeded_gate_flags_are_checked_for_each_runner(self) -> None:
        for condition, command, finding in (
            (_PULL_REQUEST_GATE, "python -m tools.gate --all", "checks: pull request gate flags"),
            (_PULL_REQUEST_GATE, "python -m tools.gate --pin-selection", "checks: pull request gate flags"),
            (_PULL_REQUEST_GATE, "python -m tools.gate --all --pin-selection --masked", "checks: pull request gate flags"),
            (_HOSTED_GATE, "python -m tools.gate --masked", "checks: hosted gate flags"),
            (_HOSTED_GATE, "python -m tools.gate --all --masked", "checks: hosted gate flags"),
            (_HOSTED_GATE, "python -m tools.gate --all --pin-selection", "checks: hosted gate flags"),
            (_BOX_GATE, ".venv/bin/python -m tools.gate --masked", "checks: box gate flags"),
            (_BOX_GATE, ".venv/bin/python -m tools.gate --all", "checks: box gate flags"),
            (_BOX_GATE, ".venv/bin/python -m tools.gate --all --masked --pin-selection", "checks: box gate flags"),
        ):
            with self.subTest(condition=condition, command=command):
                seed = copy.deepcopy(self.workflow)
                self.gate_step(seed, condition)["run"] = command
                self.assertIn(finding, self.seeded_findings(seed))

    def test_seeded_pull_request_gate_is_required(self) -> None:
        seed = copy.deepcopy(self.workflow)
        step = self.gate_step(seed, _PULL_REQUEST_GATE)
        seed["jobs"]["checks"]["steps"].remove(step)
        self.assertIn("checks: pull request gate flags", self.seeded_findings(seed))

    def test_seeded_hosted_gate_events_must_be_complementary(self) -> None:
        for condition, replacement in (
            (_PULL_REQUEST_GATE, _HOSTED_GATE),
            (_HOSTED_GATE, _PULL_REQUEST_GATE),
        ):
            with self.subTest(replacement=replacement):
                seed = copy.deepcopy(self.workflow)
                self.gate_step(seed, condition)["if"] = replacement
                findings = self.seeded_findings(seed)
                self.assertIn("checks: pull request gate flags", findings)
                self.assertIn("checks: hosted gate flags", findings)

    def test_seeded_hosted_gate_without_event_is_rejected(self) -> None:
        for condition in (_PULL_REQUEST_GATE, _HOSTED_GATE):
            with self.subTest(condition=condition):
                seed = copy.deepcopy(self.workflow)
                self.gate_step(seed, condition)["if"] = "runner.environment == 'github-hosted'"
                self.assertIn("checks: hosted gate events", self.seeded_findings(seed))

    def test_seeded_step_guards_reject_extra_or_wrong_event_clauses(self) -> None:
        for condition, replacement in (
            (_PULL_REQUEST_GATE, _PULL_REQUEST_GATE + " && always()"),
            (_HOSTED_GATE, "runner.environment == 'github-hosted' && github.event_name == 'push'"),
            (_BOX_GATE, _BOX_GATE + " && github.event_name == 'pull_request'"),
            (_BOX_GATE, _BOX_GATE + " && github.event_name != 'pull_request'"),
        ):
            with self.subTest(replacement=replacement):
                seed = copy.deepcopy(self.workflow)
                step = self.gate_step(seed, condition)
                index = seed["jobs"]["checks"]["steps"].index(step)
                step["if"] = replacement
                self.assertIn(f"checks: step {index} environment guard", self.seeded_findings(seed))

    def test_step_guards_allow_whitespace_around_clauses(self) -> None:
        seed = copy.deepcopy(self.workflow)
        for condition in (_PULL_REQUEST_GATE, _HOSTED_GATE, _BOX_GATE):
            step = self.gate_step(seed, condition)
            step["if"] = "  " + condition.replace(" && ", "  &&  ").replace(" == ", "  ==  ") + "  "
        listing = seed["jobs"]["checks"]["steps"][-1]
        listing["if"] = (
            "  " + listing["if"].replace("()", "( )").replace(" && ", "  &&  ")
            .replace(" == ", "  ==  ") + "  "
        )
        self.assertEqual(self.seeded_findings(seed), [])

    def test_seeded_crash_report_listing_requires_failure_on_the_box(self) -> None:
        condition = self.workflow["jobs"]["checks"]["steps"][-1]["if"]
        for replacement in (
            condition.replace("failure()", "always()"),
            condition.replace("failure()", "cancelled()"),
            condition.replace("'self-hosted'", "'github-hosted'"),
            condition + " && github.event_name == 'pull_request'",
        ):
            with self.subTest(condition=replacement):
                seed = copy.deepcopy(self.workflow)
                steps = seed["jobs"]["checks"]["steps"]
                steps[-1]["if"] = replacement
                findings = self.seeded_findings(seed)
                self.assertIn(f"checks: step {len(steps) - 1} environment guard", findings)
                self.assertIn("checks: crash report listing", findings)

    def test_seeded_crash_report_listing_must_be_unique_and_last(self) -> None:
        for case in ("duplicate", "before gate"):
            with self.subTest(case=case):
                seed = copy.deepcopy(self.workflow)
                steps = seed["jobs"]["checks"]["steps"]
                if case == "duplicate":
                    steps.append(copy.deepcopy(steps[-1]))
                else:
                    gate_index = steps.index(self.gate_step(seed, _BOX_GATE))
                    steps.insert(gate_index, steps.pop())
                self.assertIn("checks: crash report listing", self.seeded_findings(seed))

    def test_seeded_crash_report_listing_cannot_use_an_action(self) -> None:
        seed = copy.deepcopy(self.workflow)
        seed["jobs"]["checks"]["steps"][-1]["uses"] = "example/test-action@test-ref"
        self.assertIn("checks: crash report listing", self.seeded_findings(seed))

    def test_seeded_crash_report_listing_needs_the_report_and_marker_paths(self) -> None:
        seed = copy.deepcopy(self.workflow)
        seed["jobs"]["checks"]["steps"][-1]["run"] = "printf '%s\\n' 'Test message'\nexit 0\n"
        self.assertIn("checks: crash report listing", self.seeded_findings(seed))

    def test_seeded_crash_report_listing_allows_metadata_commands_only(self) -> None:
        for action in ("-exec printf '%s\\n' {} +", "-delete", "-fprint /tmp/test-output"):
            with self.subTest(action=action):
                seed = copy.deepcopy(self.workflow)
                listing = seed["jobs"]["checks"]["steps"][-1]
                listing["run"] = listing["run"].replace(" -printf ", f" {action} -printf ", 1)
                self.assertIn("checks: crash report listing", self.seeded_findings(seed))

    def test_seeded_crash_report_listing_cannot_read_contents(self) -> None:
        seed = copy.deepcopy(self.workflow)
        listing = seed["jobs"]["checks"]["steps"][-1]
        listing["run"] = "cat /var/crash/test-report.crash\n" + listing["run"]
        self.assertIn("checks: crash report listing", self.seeded_findings(seed))

    def test_seeded_crash_report_listing_filters_new_reports_by_the_marker(self) -> None:
        for replacement in ("", ' -newer "$RUNNER_TEMP/test-marker"'):
            with self.subTest(replacement=replacement):
                seed = copy.deepcopy(self.workflow)
                listing = seed["jobs"]["checks"]["steps"][-1]
                listing["run"] = re.sub(r' -newer "[^"]+"', replacement, listing["run"], count=1)
                self.assertIn("checks: crash report listing", self.seeded_findings(seed))

    def test_seeded_crash_report_marker_is_required_before_checkout(self) -> None:
        for case in ("removed", "after checkout"):
            with self.subTest(case=case):
                seed = copy.deepcopy(self.workflow)
                steps = seed["jobs"]["checks"]["steps"]
                marker = steps.pop(0)
                if case == "after checkout":
                    steps.insert(1, marker)
                self.assertIn("checks: crash report marker", self.seeded_findings(seed))

    def test_seeded_crash_report_marker_requires_the_plain_box_guard(self) -> None:
        seed = copy.deepcopy(self.workflow)
        marker = seed["jobs"]["checks"]["steps"][0]
        marker["if"] = marker["if"].replace("'self-hosted'", "'github-hosted'")
        self.assertIn("checks: crash report marker", self.seeded_findings(seed))

    def test_seeded_crash_report_marker_path_matches_listing_and_uses_runner_temp(self) -> None:
        for path in ("$RUNNER_TEMP/test-marker", "/tmp/test-marker"):
            with self.subTest(path=path):
                seed = copy.deepcopy(self.workflow)
                marker = seed["jobs"]["checks"]["steps"][0]
                marker["run"] = re.sub(r'"[^"]+"', f'"{path}"', marker["run"], count=1)
                self.assertIn("checks: crash report marker", self.seeded_findings(seed))
