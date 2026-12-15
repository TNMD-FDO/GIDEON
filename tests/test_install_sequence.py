"""Contracts for install prerequisites, matching steps, and release verification.

Prerequisite labels accept both ``**Hardware** — text`` and ``**Hardware.** text``.
"""

from __future__ import annotations

import re
import unittest
from base64 import b64decode, b64encode
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from test_start_here_card import _cli_args

from gideon.host.lock import load_host_lock
from gideon.host.models import load_models_lock

ROOT = Path(__file__).resolve().parent.parent
README = Path("README.md")
RUNBOOK = Path("docs/runbooks/install-upgrade.md")
SIGNERS = Path("config/release-signers")
_ROTATION = "docs/runbooks/release-files.md §12"
_HEADING = re.compile(r"^## (?!#)")
_STEP = re.compile(r"^(\d+)\. ")
_LABEL = re.compile(r"^- \*\*(?P<label>[^*]+)\*\* (?P<text>.*)$")
_VERSION = re.compile(r"\b\d+\.\d+(?:\.\d+)?\b")
_GB = re.compile(r"\b(\d+) GB\b")
_NOUN = re.compile(r"^\s+(VRAM|RAM|data volume)\b", re.IGNORECASE)
_SSH_KEY_TYPE = re.compile(
    r"ssh-ed25519|ssh-rsa|ecdsa-sha2-\S+|sk-ssh-ed25519@openssh\.com"
    r"|sk-ecdsa-sha2-nistp256@openssh\.com"
)
_FINGERPRINT = re.compile(r"SHA256:[A-Za-z0-9+/]{43}(?![A-Za-z0-9+/])")
_VERIFY_TAG = re.compile(
    rf"git -c gpg\.ssh\.allowedSignersFile={re.escape(SIGNERS.as_posix())} verify-tag (?P<tag>\S+)"
)
_SIGNED_NAME = "git for-each-ref --format='%(tag)' refs/tags/<tag>"
_HEAD_CHECK = "git log -1 --format=%D"


@dataclass(frozen=True, slots=True)
class Finding:
    """One actionable problem at a document line."""

    path: Path
    line: int
    problem: str
    fix: str


@dataclass(frozen=True, slots=True)
class Expected:
    os_lts: str
    platform: str
    profile: str
    models: tuple[str, ...]
    count: int
    vram_gb: int
    dram_gb: int
    data_volume_gb: int


@dataclass(frozen=True, slots=True)
class Line:
    number: int
    text: str


@dataclass(frozen=True, slots=True)
class Step:
    number: int
    line: int
    commands: tuple[str, ...]


def _scope(path: Path, source: str) -> list[Line]:
    lines = [Line(number, text) for number, text in enumerate(source.splitlines(), 1)]
    opening = "## Install" if path == README else "## 1."
    start = next(
        (index for index, line in enumerate(lines) if line.text.startswith(opening)),
        None,
    )
    if start is None:
        return []
    end = next(
        (
            index
            for index in range(start + 1, len(lines))
            if _HEADING.match(lines[index].text)
        ),
        len(lines),
    )
    return lines[start:end]


def _steps(scope: list[Line]) -> list[Step]:
    """Read top-level numbered items and their fenced command lines."""

    steps: list[Step] = []
    index = 0
    while index < len(scope):
        match = _STEP.match(scope[index].text)
        if match is None:
            index += 1
            continue
        start = scope[index]
        index += 1
        commands: list[str] = []
        in_fence = False
        fence_indent = 0
        while index < len(scope):
            line = scope[index].text
            if _STEP.match(line) or (line and not line[0].isspace()):
                break
            stripped = line.strip()
            if stripped.startswith("```"):
                if not in_fence:
                    fence_indent = len(line) - len(line.lstrip())
                in_fence = not in_fence
            elif in_fence:
                commands.append(
                    line[fence_indent:] if line.startswith(" " * fence_indent) else line
                )
            index += 1
        steps.append(Step(int(match.group(1)), start.number, tuple(commands)))
    return steps


def _items(scope: list[Line], start: int) -> dict[str, Line]:
    """Join wrapped bullets below one prerequisite heading."""

    items: dict[str, Line] = {}
    current_label: str | None = None
    current: Line | None = None
    for line in scope[start + 1 :]:
        if line.text.startswith("### ") or _STEP.match(line.text):
            break
        match = _LABEL.match(line.text)
        if match:
            if current_label is not None and current is not None:
                items[current_label] = current
            current_label = match.group("label").removesuffix(".")
            current = Line(line.number, match.group("text"))
        elif line.text and not line.text[0].isspace():
            break
        elif current is not None and line.text.strip():
            current = Line(current.number, f"{current.text} {line.text.strip()}")
    if current_label is not None and current is not None:
        items[current_label] = current
    return items


def rule_prerequisites(path: Path, source: str, expected: Expected) -> list[Finding]:
    """Hold each install list to the host and reference-profile requirements."""

    scope = _scope(path, source)
    if not scope:
        return [
            Finding(
                path,
                1,
                "install section is missing",
                f"Restore the install section in {path}.",
            )
        ]
    headings = [
        index for index, line in enumerate(scope) if line.text == "### Before you begin"
    ]
    steps = _steps(scope)
    findings: list[Finding] = []

    def add(line: int, problem: str, item: str, authority: str) -> None:
        findings.append(
            Finding(
                path,
                line,
                problem,
                f"Correct the {item} item in {path} from {authority}.",
            )
        )

    if len(headings) != 1:
        findings.append(
            Finding(
                path,
                scope[0].number,
                f"found {len(headings)} Before you begin lists; expected one",
                f"Keep one Before you begin list in {path} before step 1.",
            )
        )
        if not headings:
            return findings
    heading = headings[0]
    if steps and scope[heading].number > steps[0].line:
        findings.append(
            Finding(
                path,
                scope[heading].number,
                "Before you begin follows step 1",
                f"Move the Before you begin list in {path} before step 1.",
            )
        )
    items = _items(scope, heading)
    os_item = items.get("Operating system")
    hardware = items.get("Hardware")
    if os_item is None:
        add(
            scope[heading].number,
            "Operating system item is missing",
            "Operating system",
            "host.lock and models.lock",
        )
    else:
        versions = _VERSION.findall(os_item.text)
        if versions != [expected.os_lts]:
            add(
                os_item.number,
                f"Operating system version {versions!r} differs from host.lock",
                "Operating system",
                "host.lock os_lts",
            )
        if not re.search(rf"(?<!\w){re.escape(expected.platform)}(?!\w)", os_item.text):
            add(
                os_item.number,
                "Operating system architecture differs from the reference profile",
                "Operating system",
                "models.lock requires.platform",
            )
    if hardware is None:
        add(
            scope[heading].number, "Hardware item is missing", "Hardware", "models.lock"
        )
        return findings
    if f"`{expected.profile}`" not in hardware.text:
        add(
            hardware.number,
            "Hardware profile name differs from the reference profile",
            "Hardware",
            "models.lock reference",
        )
    for model in expected.models:
        if model not in hardware.text:
            add(
                hardware.number,
                f"GPU model {model!r} from the reference profile is missing",
                "Hardware",
                "models.lock requires.gpu.cards",
            )
    if not re.search(rf"(?<!\d){expected.count}\s*×", hardware.text):
        add(
            hardware.number,
            "GPU count before × differs from the reference profile",
            "Hardware",
            "models.lock requires.gpu.count",
        )
    figures = list(_GB.finditer(hardware.text))
    if len(figures) != 3:
        add(
            hardware.number,
            f"Hardware has {len(figures)} GB figures; expected three",
            "Hardware",
            "models.lock requires",
        )
    values: dict[str, list[int]] = {"vram": [], "ram": [], "data volume": []}
    for figure in figures:
        noun_match = _NOUN.match(hardware.text[figure.end() :])
        if noun_match is None:
            add(
                hardware.number,
                f"{figure.group(0)} has no VRAM, RAM, or data volume noun",
                "Hardware",
                "models.lock requires",
            )
        else:
            values[noun_match.group(1).lower()].append(int(figure.group(1)))
    for noun, value, field in (
        ("vram", expected.vram_gb, "requires.gpu.vram_gb"),
        ("ram", expected.dram_gb, "requires.dram_gb"),
        ("data volume", expected.data_volume_gb, "requires.data_volume_gb"),
    ):
        if values[noun] != [value]:
            add(
                hardware.number,
                f"Hardware {noun} {values[noun]!r} differs from models.lock",
                "Hardware",
                f"models.lock {field}",
            )
    return findings


def rule_sequence(readme_source: str, runbook_source: str) -> list[Finding]:
    """Hold the two install sequences to the same steps and fenced commands."""

    readme_scope = _scope(README, readme_source)
    runbook_scope = _scope(RUNBOOK, runbook_source)
    readme_steps = _steps(readme_scope)
    runbook_steps = _steps(runbook_scope)
    findings: list[Finding] = []

    def fix(step: int) -> str:
        return (
            f"Correct step {step} in {README} and {RUNBOOK} together; "
            "neither file is authoritative."
        )

    for path, scope, steps in (
        (README, readme_scope, readme_steps),
        (RUNBOOK, runbook_scope, runbook_steps),
    ):
        if not steps:
            findings.append(
                Finding(
                    path,
                    scope[0].number if scope else 1,
                    "install scope has no steps",
                    fix(1),
                )
            )
        elif not any(step.commands for step in steps):
            findings.append(
                Finding(
                    path,
                    steps[0].line,
                    "no step has a fenced command",
                    fix(steps[0].number),
                )
            )

    if len(readme_steps) != len(runbook_steps):
        first_unpaired = min(len(readme_steps), len(runbook_steps))
        extra_steps = (
            readme_steps if len(readme_steps) > len(runbook_steps) else runbook_steps
        )
        path = README if extra_steps is readme_steps else RUNBOOK
        findings.append(
            Finding(
                path,
                extra_steps[first_unpaired].line,
                f"install step counts differ: {len(readme_steps)} and {len(runbook_steps)}",
                fix(first_unpaired + 1),
            )
        )
    for number, (readme_step, runbook_step) in enumerate(
        zip(readme_steps, runbook_steps, strict=False), 1
    ):
        if _comparable_lines(readme_step.commands) != _comparable_lines(runbook_step.commands):
            findings.append(
                Finding(
                    RUNBOOK,
                    runbook_step.line,
                    f"step {number} fenced command lines differ",
                    fix(number),
                )
            )
    return findings


def _signer_fingerprints(source: str) -> tuple[set[str], list[Finding]]:
    """Read the SSH public key blobs in an allowed-signers file."""

    fingerprints: set[str] = set()
    findings: list[Finding] = []
    for number, line in enumerate(source.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        tokens = line.split()
        key_type = next(
            (
                index
                for index, token in enumerate(tokens)
                if _SSH_KEY_TYPE.fullmatch(token)
            ),
            len(tokens),
        )
        if key_type + 1 < len(tokens):
            try:
                blob = b64decode(tokens[key_type + 1], validate=True)
            except ValueError:
                pass
            else:
                digest = b64encode(sha256(blob).digest()).decode("ascii").rstrip("=")
                fingerprints.add(f"SHA256:{digest}")
                continue
        findings.append(
            Finding(
                SIGNERS,
                number,
                "line has no readable SSH public key",
                f"Repair the key type and base64 blob in {SIGNERS} at line {number}.",
            )
        )
    if not fingerprints:
        findings.append(
            Finding(
                SIGNERS,
                1,
                "signers file has no key",
                f"Restore a release signing key in {SIGNERS} at line 1. See {_ROTATION}.",
            )
        )
    return fingerprints, findings


def rule_fingerprint(path: Path, source: str, signers_text: str) -> list[Finding]:
    """Check the documented fingerprints and the first checkout's verification."""

    signers, findings = _signer_fingerprints(signers_text)
    scope = _scope(path, source)
    steps = _steps(scope)
    printed = [
        (number, fingerprint)
        for number, text in enumerate(source.splitlines(), 1)
        for fingerprint in _FINGERPRINT.findall(text)
    ]

    def add(line: int, problem: str, fix: str) -> None:
        findings.append(Finding(path, line, problem, f"In {path} at line {line}, {fix}"))

    for line, fingerprint in printed:
        if fingerprint not in signers:
            add(
                line,
                f"fingerprint {fingerprint} matches no key in {SIGNERS}",
                f"use the fingerprint of a key in {SIGNERS}. See {_ROTATION}.",
            )

    first = next((step for step in steps if step.number == 1), None)
    if first is None:
        add(scope[0].number if scope else 1, "install step 1 is missing", "restore step 1.")
        return findings
    end = next(
        (step.line for step in steps if step.number == 2 and step.line > first.line),
        scope[-1].number + 1,
    )
    if not any(first.line <= line < end for line, _ in printed):
        add(
            first.line,
            "step 1 prints no fingerprint",
            "print the release key's fingerprint.",
        )

    verification = [
        (index, match["tag"])
        for index, command in enumerate(first.commands)
        if (match := _VERIFY_TAG.fullmatch(command.strip()))
    ]
    if not verification:
        add(
            first.line,
            f"step 1 has no fenced verify-tag command against {SIGNERS}",
            f"verify `refs/tags/<tag>` against `{SIGNERS}` in the fenced block.",
        )
    for _, tag in verification:
        if not tag.startswith("refs/tags/") or tag == "refs/tags/":
            add(
                first.line,
                f"step 1 verifies {tag!r} without a full tag ref",
                "pass `refs/tags/<tag>` to `git verify-tag`.",
            )

    for check, noun in ((_SIGNED_NAME, "signed tag name"), (_HEAD_CHECK, "HEAD check")):
        position = next(
            (
                index
                for index, command in enumerate(first.commands)
                if command.strip() == check
            ),
            None,
        )
        if position is None:
            add(
                first.line,
                f"step 1 has no fenced {noun}",
                f"add `{check}` after verification.",
            )
        elif verification and position < verification[0][0]:
            add(
                first.line,
                f"step 1 places the {noun} before verification",
                f"move `{check}` after verification.",
            )
    return findings


def _comparable_lines(commands: tuple[str, ...]) -> tuple[str | tuple[str, ...], ...]:
    """Compare product commands by parsed words and other lines verbatim."""

    return tuple(
        tuple(args) if (args := _cli_args(line)) is not None else line
        for line in commands
    )


def render_findings(findings: list[Finding]) -> str:
    return "\n".join(
        f"{item.path}:{item.line}: {item.problem}. Fix: {item.fix}" for item in findings
    )


class CommittedTree(unittest.TestCase):
    def test_install_prerequisites(self) -> None:
        host_result = load_host_lock(ROOT / "host.lock")
        models_result = load_models_lock(ROOT / "models.lock")
        self.assertTrue(host_result.ok, host_result.errors)
        self.assertTrue(models_result.ok, models_result.errors)
        assert host_result.lock is not None
        assert models_result.lock is not None
        profile = models_result.lock.profile(models_result.lock.reference)
        self.assertIsNotNone(profile)
        assert profile is not None
        requires = profile.requires
        expected = Expected(
            host_result.lock.os_lts,
            requires.platform,
            profile.name,
            tuple(card.model for card in requires.gpu.cards),
            requires.gpu.count,
            requires.gpu.vram_gb,
            requires.dram_gb,
            requires.data_volume_gb,
        )
        findings = []
        for path in (README, RUNBOOK):
            findings.extend(
                rule_prerequisites(
                    path, (ROOT / path).read_text(encoding="utf-8"), expected
                )
            )
        if findings:
            self.fail(render_findings(findings))

    def test_install_sequences(self) -> None:
        findings = rule_sequence(
            (ROOT / README).read_text(encoding="utf-8"),
            (ROOT / RUNBOOK).read_text(encoding="utf-8"),
        )
        if findings:
            self.fail(render_findings(findings))

    def test_release_fingerprints(self) -> None:
        signers = (ROOT / SIGNERS).read_text(encoding="utf-8")
        findings = []
        for path in (README, RUNBOOK):
            findings.extend(
                rule_fingerprint(path, (ROOT / path).read_text(encoding="utf-8"), signers)
            )
        if findings:
            self.fail(render_findings(findings))


def _fictitious_signer(blob: bytes) -> tuple[str, str]:
    key = b64encode(blob).decode("ascii")
    digest = b64encode(sha256(blob).digest()).decode("ascii").rstrip("=")
    return f'example namespaces="git" ssh-ed25519 {key}\n', f"SHA256:{digest}"


class SeededText(unittest.TestCase):
    expected = Expected(
        "987.65", "example_64", "3x111v-777d",
        ("Example Accelerator", "Fictitious GPU"), 3, 111, 777, 9999
    )
    source = (
        "# Example\n\n## Install\n\n### Before you begin\n\n"
        "- **Operating system** — Ubuntu Server 987.65 on example_64.\n"
        "- **Hardware** — `3x111v-777d`: 3 × Example Accelerator or Fictitious GPU,\n"
        "  111 GB VRAM per GPU, 777 GB RAM, 9999 GB data volume.\n\n"
        "1. First step:\n\n   ```bash\n   example command\n   ```\n\n## Later\n"
    )
    signer, fingerprint = _fictitious_signer(b"fictitious release key")
    other_signer, other_fingerprint = _fictitious_signer(b"another fictitious release key")
    verify = (
        "git -c gpg.ssh.allowedSignersFile=config/release-signers verify-tag refs/tags/<tag>"
    )
    signed_name = _SIGNED_NAME
    head_check = _HEAD_CHECK
    release_source = (
        "## Install\n\n1. Clone and verify.\n\n"
        f"   ```bash\n   {verify}\n   {signed_name}\n   {head_check}\n   ```\n\n"
        f"   Expect `{fingerprint}`.\n\n2. Provision.\n\n## Later\n"
    )

    def check_fingerprint(self, source: str, problem: str) -> Finding:
        findings = rule_fingerprint(README, source, self.signer)
        self.assertEqual(len(findings), 1, render_findings(findings))
        finding = findings[0]
        self.assertIn(problem, finding.problem)
        self.assertEqual(finding.path, README)
        self.assertGreater(finding.line, 0)
        self.assertIn(f"{README} at line {finding.line}", finding.fix)
        return finding

    def check(self, source: str, problem: str) -> None:
        findings = rule_prerequisites(README, source, self.expected)
        self.assertTrue(
            any(problem in finding.problem for finding in findings),
            render_findings(findings),
        )
        for finding in findings:
            self.assertEqual(finding.path, README)
            self.assertGreater(finding.line, 0)
            self.assertIn(str(README), finding.fix)

    def check_sequence(
        self, readme_source: str, runbook_source: str, problem: str
    ) -> None:
        findings = rule_sequence(readme_source, runbook_source)
        self.assertTrue(
            any(problem in finding.problem for finding in findings),
            render_findings(findings),
        )
        for finding in findings:
            self.assertGreater(finding.line, 0)
            self.assertIn(str(finding.path), finding.fix)
            self.assertIn("step ", finding.fix)
            self.assertIn("neither file is authoritative", finding.fix)

    def runbook_source(self) -> str:
        return self.source.replace("## Install", "## 1. Example sequence")

    def period_source(self) -> str:
        return self.source.replace("** —", ".**")

    def test_valid_wrapped_list(self) -> None:
        self.assertEqual(rule_prerequisites(README, self.source, self.expected), [])
        self.assertEqual(
            _steps(_scope(README, self.source))[0].commands, ("example command",)
        )

    def test_valid_period_label_list(self) -> None:
        self.assertIn("- **Hardware.** `", self.period_source())
        self.assertEqual(
            rule_prerequisites(README, self.period_source(), self.expected), []
        )

    def test_period_label_wrong_figure(self) -> None:
        self.check(
            self.period_source().replace("111 GB VRAM", "112 GB VRAM"), "Hardware vram"
        )

    def test_period_label_wrong_os_version(self) -> None:
        self.check(
            self.period_source().replace("987.65", "987.66"), "Operating system version"
        )

    def test_missing_list(self) -> None:
        self.check(
            self.source.replace("### Before you begin", "### Later"),
            "Before you begin lists",
        )

    def test_list_after_step_one(self) -> None:
        before, after = self.source.split("### Before you begin\n\n", 1)
        self.check(
            before + "1. First step:\n\n" + "### Before you begin\n\n" + after,
            "follows step 1",
        )

    def test_wrong_os_version(self) -> None:
        self.check(self.source.replace("987.65", "987.66"), "Operating system version")

    def test_wrong_architecture(self) -> None:
        self.check(
            self.source.replace("example_64", "other_64"),
            "Operating system architecture",
        )

    def test_wrong_figure(self) -> None:
        self.check(self.source.replace("111 GB VRAM", "112 GB VRAM"), "Hardware vram")

    def test_ram_and_vram_swapped(self) -> None:
        source = self.source.replace("111 GB VRAM", "777 GB VRAM").replace(
            "777 GB RAM", "111 GB RAM"
        )
        self.check(source, "Hardware vram")
        self.check(source, "Hardware ram")

    def test_figure_without_noun(self) -> None:
        self.check(
            self.source.replace("111 GB VRAM", "111 GB"),
            "has no VRAM, RAM, or data volume noun",
        )

    def test_extra_gb_figure(self) -> None:
        self.check(
            self.source.replace(
                "9999 GB data volume", "9999 GB data volume, 7 GB cache"
            ),
            "GB figures",
        )

    def test_wrong_model(self) -> None:
        for model in self.expected.models:
            with self.subTest(model=model):
                self.check(
                    self.source.replace(model, "Other Accelerator"),
                    f"GPU model {model!r} from the reference profile is missing",
                )

    def test_wrong_count(self) -> None:
        self.check(self.source.replace("3 ×", "4 ×"), "GPU count")

    def test_matching_sequences(self) -> None:
        self.assertEqual(rule_sequence(self.source, self.runbook_source()), [])

    def test_product_spelling_matches(self) -> None:
        readme = self.source.replace("example command", "sudo python3 -m gideon apply")
        runbook = self.runbook_source().replace("example command", "gideon apply")
        self.assertEqual(rule_sequence(readme, runbook), [])

    def test_different_product_commands(self) -> None:
        readme = self.source.replace("example command", "sudo python3 -m gideon apply")
        runbook = self.runbook_source().replace("example command", "gideon status")
        self.check_sequence(readme, runbook, "step 1 fenced command lines differ")

    def test_unequal_step_counts(self) -> None:
        runbook = self.runbook_source().replace(
            "## Later",
            "2. Second step:\n\n   ```bash\n   example follow-up\n   ```\n\n## Later",
        )
        self.check_sequence(self.source, runbook, "step counts differ")

    def test_one_step_command_differs(self) -> None:
        runbook = self.runbook_source().replace(
            "example command", "example replacement"
        )
        self.check_sequence(self.source, runbook, "step 1 fenced command lines differ")
        runbook = self.runbook_source().replace("example command", "example command ")
        self.check_sequence(self.source, runbook, "step 1 fenced command lines differ")

    def test_empty_scope(self) -> None:
        readme = self.source.replace("## Install", "## Other")
        self.check_sequence(readme, self.runbook_source(), "install scope has no steps")

    def test_steps_without_commands(self) -> None:
        runbook = self.runbook_source().replace(
            "   ```bash\n   example command\n   ```", "   No command yet."
        )
        self.check_sequence(self.source, runbook, "no step has a fenced command")

    def test_fingerprint_matches(self) -> None:
        self.assertEqual(rule_fingerprint(README, self.release_source, self.signer), [])

    def test_wrong_fingerprint(self) -> None:
        source = self.release_source.replace(self.fingerprint, self.other_fingerprint)
        finding = self.check_fingerprint(source, "matches no key")
        self.assertIn("docs/runbooks/release-files.md §12", finding.fix)

    def test_fingerprint_missing_from_step_one(self) -> None:
        source = self.release_source.replace(f"   Expect `{self.fingerprint}`.\n\n", "")
        source = source.replace("2. Provision.", f"2. Provision. `{self.fingerprint}`")
        self.check_fingerprint(source, "step 1 prints no fingerprint")

    def test_wrong_fingerprint_outside_step_one(self) -> None:
        later = f"2. Provision. `{self.other_fingerprint}`"
        source = self.release_source.replace("2. Provision.", later)
        finding = self.check_fingerprint(source, "matches no key")
        self.assertEqual(finding.line, source.splitlines().index(later) + 1)
        self.assertIn("docs/runbooks/release-files.md §12", finding.fix)

    def test_signers_with_comments_only(self) -> None:
        findings = rule_fingerprint(README, self.release_source, "# Example signers\n\n")
        signers_findings = [finding for finding in findings if finding.path == SIGNERS]
        self.assertEqual(len(signers_findings), 1, render_findings(findings))
        self.assertIn("has no key", signers_findings[0].problem)
        self.assertIn("config/release-signers at line 1", signers_findings[0].fix)

    def test_signers_line_without_readable_key(self) -> None:
        for line in ("example ssh-ed25519\n", "example ssh-ed25519 not*base64\n"):
            with self.subTest(line=line):
                findings = rule_fingerprint(
                    README, self.release_source, self.signer + line
                )
                self.assertEqual(len(findings), 1, render_findings(findings))
                self.assertEqual(findings[0].path, SIGNERS)
                self.assertIn("no readable SSH public key", findings[0].problem)
                self.assertIn(f"{SIGNERS} at line 2", findings[0].fix)

    def test_fingerprint_matches_either_signer(self) -> None:
        signers = self.signer + self.other_signer
        for fingerprint in (self.fingerprint, self.other_fingerprint):
            with self.subTest(fingerprint=fingerprint):
                source = self.release_source.replace(self.fingerprint, fingerprint)
                self.assertEqual(rule_fingerprint(README, source, signers), [])

    def test_wrong_fingerprint_outside_install_section(self) -> None:
        later = f"Rotated key: `{self.other_fingerprint}`."
        source = self.release_source + f"\n{later}\n"
        finding = self.check_fingerprint(source, "matches no key")
        self.assertEqual(finding.line, source.splitlines().index(later) + 1)

    def test_missing_signed_name(self) -> None:
        source = self.release_source.replace(f"   {self.signed_name}\n", "")
        finding = self.check_fingerprint(source, "no fenced signed tag name")
        self.assertIn(self.signed_name, finding.fix)

    def test_signed_name_precedes_verification(self) -> None:
        source = self.release_source.replace(
            f"   {self.verify}\n   {self.signed_name}\n",
            f"   {self.signed_name}\n   {self.verify}\n",
        )
        self.check_fingerprint(source, "places the signed tag name before verification")

    def test_bare_tag_verification(self) -> None:
        source = self.release_source.replace(
            self.verify, self.verify.replace("refs/tags/<tag>", "<tag>")
        )
        finding = self.check_fingerprint(source, "without a full tag ref")
        self.assertIn("refs/tags/<tag>", finding.fix)

    def test_missing_tag_verification(self) -> None:
        source = self.release_source.replace(f"   {self.verify}\n", "")
        self.check_fingerprint(source, "no fenced verify-tag command")

    def test_missing_head_check(self) -> None:
        source = self.release_source.replace(f"   {self.head_check}\n", "")
        self.check_fingerprint(source, "no fenced HEAD check")

    def test_head_check_precedes_verification(self) -> None:
        source = self.release_source.replace(
            f"   {self.verify}\n   {self.signed_name}\n   {self.head_check}\n",
            f"   {self.head_check}\n   {self.verify}\n   {self.signed_name}\n",
        )
        self.check_fingerprint(source, "places the HEAD check before verification")


if __name__ == "__main__":
    unittest.main()
