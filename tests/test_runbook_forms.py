"""Hold runbook command spellings to the places where each can be used."""

from __future__ import annotations

import argparse
import contextlib
import io
import re
import shlex
import tempfile
import unittest
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from gideon.cli import build_parser
from gideon.host import logs
from gideon.host.render.stackroots import CI_STACK, DRILL_STACK, PRODUCTION_STACK
from tools.exportboundary import absent_from_export

ROOT = Path(__file__).resolve().parent.parent
RUNBOOKS = Path("docs/runbooks")
INSTALL = "install-upgrade.md"
CARD = "start-here.md"

# Each phrase identifies the line whose long form is needed at that checkout.
LONG_FORM_ENTRIES = (
    ("built-images.md", "python3 -m gideon registry mirror", "the proposal branch carries the image pin being mirrored"),
    ("release-files.md", "python3 -m gideon registry mirror --to 127.0.0.1:5000", "the bump's checkout carries the frontend pin the contract modules pull"),
    ("built-images.md", "sudo python3 -m gideon eval run --slice extraction", "the rebuilt proposal image is checked before merge"),
    ("model-upgrade.md", "Command: `sudo python3 -B -m gideon render --diff`, then `sudo python3 -B -m gideon apply` from the proposal checkout.", "the proposal checkout must render and apply its own candidate"),
    ("model-upgrade.md", "Command: `sudo python3 -B -m gideon engine verify` from the proposal checkout.", "the proposal checkout supplies the candidate engine"),
    ("model-upgrade.md", "sudo python3 -B -m gideon eval run --slice guardrails --decision", "the decision runs against the proposal checkout"),
    ("model-upgrade.md", "sudo python3 -B -m gideon eval run --slice general-smoke", "the smoke run sits beside the proposal decision"),
    ("model-upgrade.md", "sudo python3 -B -m gideon eval run --slice research-qa-synthesis --keep \"<kept file>\"", "the proposal checkout keeps the incoming synthesis answers"),
    ("model-upgrade.md", 'sudo python3 -B -m gideon eval run --slice research-qa-synthesis --keep "<incumbent kept file>"', "keep the incumbent answers from the checkout serving that generator"),
    ("model-upgrade.md", 'sudo python3 -B -m gideon eval run --slice research-qa-synthesis --keep "<candidate kept file>"', "keep the candidate answers from the checkout serving that generator"),
    ("model-upgrade.md", "Restore the incoming model from the proposal checkout with `sudo python3 -B -m gideon apply`", "the proposal checkout restores its model after cross-judging"),
    ("model-upgrade.md", "verify the restored engine with `sudo python3 -B -m gideon engine verify`", "the restored incoming engine is verified from the proposal checkout"),
    ("model-upgrade.md", "run `sudo python3 -B -m gideon eval cross-judge --run \"<run id>\" --kept \"<kept file>\" --judge \"<repository>\"` from that checkout", "the comparison checkout's lock pins the other family's judge"),
    ("model-upgrade.md", "sudo python3 -B -m gideon eval cross-judge --self-agreement shipped", "the regrade runs from the checkout that pins the answering generator"),
    ("model-upgrade.md", "sudo python3 -B -m gideon eval cross-judge --self-agreement sampled", "the regrade runs from the checkout that pins the answering generator"),
    ("model-upgrade.md", "run `sudo python3 -B -m gideon eval cross-judge --close --run \"<run id>\" --kept \"<kept file>\"` from the proposal checkout", "an older install directory cannot parse the kept file it closes"),
    ("model-upgrade.md", "From the proposal checkout at the tag, `sudo python3 -B -m gideon render --diff`", "the tagged proposal is rendered before the installed release moves"),
    ("backup-restore.md", "sudo python3 -m gideon host provision` installs", "the first provision installs the command and prints the identity"),
    ("backup-restore.md", "sudo python3 -m gideon host provision` to print", "the rebuilt box has not yet installed the command"),
    ("backup-restore.md", "sudo python3 -m gideon render` from the checked-out release", "the previous release must render before a pending rollback restore"),
    ("backup-restore.md", "sudo python3 -B -m gideon index reseed`", "the checkout applying the release supplies the reseed command"),
    ("backup-restore.md", "sudo python3 -B -m gideon index reseed --rollback`", "the checkout that ran the reseed supplies its rollback"),
    ("install-upgrade.md", "sudo python3 -m gideon host provision --no-gpu", "the first provision declares the no-GPU mode"),
    ("install-upgrade.md", "Run sudo python3 -m gideon backup drill", "the install script prints its phase fix in the long form"),
    ("install-upgrade.md", "# On a first-provision box, use instead: sudo python3 -m gideon host provision", "the first provision has no installed command"),
    ("install-upgrade.md", "sudo python3 -m gideon uninstall", "the first removal run took the installed command away"),
    ("ci-runner.md", "sudo python3 -B -m gideon host provision --only gh-runner` from a tree at", "the repair runs from a checkout at main"),
    ("pin-watch-app-setup.md", "sudo python3 -B -m gideon registry mirror` and `sudo python3 -B -m gideon apply` from that checkout, `render --diff`", "the proposal checkout pins the frontend image being proven"),
    ("pin-watch-app-setup.md", "sudo python3 -B -m gideon registry mirror` and `sudo python3 -B -m gideon apply` from that checkout, with `render --diff`", "the proposal checkout pins the engine image being proven"),
)

UPGRADE_SCRIPT_ENTRIES = (
    (INSTALL, "sudo ./upgrade.sh <tag>` from the checkout", "the checkout script is the same upgrade command"),
)

BARE_SUBCOMMAND_ENTRIES: tuple[tuple[str, str, str], ...] = (
    ("built-images.md", "Until then `apply`, which brings", "describes when apply refuses at its registry stage"),
)
SUDO_GIDEON_ENTRIES: tuple[tuple[str, str, str], ...] = ()

OLD_LOG_COMMAND_ENTRIES = (
    (INSTALL, "current boot's kernel log", "EDAC and machine-check messages come from the kernel"),
    (INSTALL, "for the driver's Xid lines", "GPU driver Xid messages come from the kernel"),
    ("ci-runner.md", "journalctl -t gideon-session-hook", "the runner's session hook has its own journal tag"),
    ("observability.md", "check the journal's cap", "journal disk usage covers the whole journal"),
    ("observability.md", "Read the total journal usage", "journal disk usage covers the whole journal"),
)

LOG_INSTRUCTION_ENTRIES = (
    (INSTALL, "current boot's kernel log", "EDAC and machine-check messages come from the kernel"),
    (INSTALL, "Integrated Management Log at the management interface", "the server's management interface holds the DIMM log"),
    (INSTALL, "for the driver's Xid lines", "the instruction reads kernel messages and the server management log"),
    ("observability.md", "check the journal's cap", "journal disk usage covers the whole journal"),
    ("observability.md", "A counter then read every source", "the paragraph reports a past count across several data sources"),
    ("pin-watch-app-setup.md", "probes absent from the access log", "the line states the expected access logging behavior of the tested engine image"),
)

_LONG_FORM = re.compile(r"(?<![\w/])(?:/usr/bin/)?python3(?:[ \t]+-[^\s`]+)*[ \t\n]+-m[ \t\n]+gideon(?![\w-])")
_UPGRADE_SCRIPT = re.compile(r"upgrade\.sh")
_SUDO_GIDEON = re.compile(r"(?<![\w-])sudo[ \t\n]+gideon(?![\w-])")
_HEADING = re.compile(r"^## [0-9]+\.")
_FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
_SHELL_FENCES = {"bash", "sh", "shell", "console"}
_CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)(.*?)(?<!`)\1(?!`)")
_INSTRUCTION = re.compile(r"(?<![\w-])(?:run|re-run|then|use)[ \t]*$", re.IGNORECASE)
_OLD_LOG_COMMAND = re.compile(r"\b(?:journalctl\b|docker[ \t]+(?:logs\b|compose\b[^`\n;&|]*?[ \t]logs\b))")
_ABBREVIATED_LOG = re.compile(r"logs[ \t]+\S")
_LOG_INSTRUCTION = re.compile(r"\b(?:read|check|inspect|review|follow)\b[^.!?;:\n]*?\b(?:logs?|journals?)\b", re.IGNORECASE)
_LOG_COMMAND = re.compile(r"(?<![\w/-])gideon[ \t]+logs(?=[ \t`.,;:!?)]|$)(?P<arguments>[^`\n]*)")
_PLACEHOLDER = re.compile(r"<[^<>\n]+>")


@dataclass(frozen=True, slots=True)
class Finding:
    """A runbook problem with its source and repair."""

    path: Path
    line: int
    problem: str
    fix: str


def render_findings(findings: list[Finding]) -> str:
    """Render one source location, problem, and fix per line."""

    return "\n".join(f"{item.path}:{item.line}: {item.problem}; Fix: {item.fix}" for item in findings)


def _read_runbooks(root: Path) -> tuple[dict[str, list[str]], list[Finding]]:
    runbooks: dict[str, list[str]] = {}
    findings: list[Finding] = []
    for path in sorted((root / RUNBOOKS).glob("*.md")):
        relative = RUNBOOKS / path.name
        try:
            runbooks[path.name] = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            findings.append(Finding(relative, 1, "runbook is unreadable", "restore a readable runbook"))
    return runbooks, findings


def _matches(lines: list[str], pattern: re.Pattern[str], *, joined: bool = False) -> set[int]:
    found: set[int] = set()
    for index, line in enumerate(lines):
        window = line + ("\n" + lines[index + 1] if joined and index + 1 < len(lines) else "")
        if any(match.start() < len(line) for match in pattern.finditer(window)):
            found.add(index + 1)
    return found


def _section(lines: list[str], number: int) -> tuple[int, int] | None:
    heading = re.compile(rf"^## {number}\.(?:[ \t]|$)")
    start = next((index for index, line in enumerate(lines) if heading.match(line)), None)
    if start is None:
        return None
    end = next((index for index in range(start + 1, len(lines)) if _HEADING.match(lines[index])), len(lines))
    return start, end


def _first_provision_region(lines: list[str]) -> tuple[int, int] | None:
    """Return the one-based lines of section 1's heading and step 3."""

    first = _section(lines, 1)
    if first is None:
        return None
    for index in range(first[0] + 1, len(lines)):
        if lines[index].startswith("3. "):
            return first[0] + 1, index + 1
    return None


def _named_lines(
    root: Path, runbooks: dict[str, list[str]], matches: dict[str, set[int]], entries: tuple[tuple[str, str, str], ...]
) -> tuple[set[tuple[str, int]], list[Finding]]:
    kept: set[tuple[str, int]] = set()
    findings: list[Finding] = []
    for name, phrase, _reason in entries:
        if absent_from_export(RUNBOOKS / name, root):
            continue
        candidates = [
            number
            for number, line in enumerate(runbooks.get(name, []), 1)
            if phrase in line and number in matches.get(name, set())
        ]
        if len(candidates) == 1:
            kept.add((name, candidates[0]))
        else:
            problem = "stale entry" if not candidates else "ambiguous entry"
            findings.append(Finding(RUNBOOKS / name, candidates[0] if candidates else 1, f"{problem} {phrase!r}", "name exactly one matching command line and give its reason"))
    return kept, findings


def rule_long_form(root: Path, kept: tuple[tuple[str, str, str], ...] = LONG_FORM_ENTRIES) -> list[Finding]:
    """Find long-form commands outside the first provision and named checkout runs."""

    runbooks, findings = _read_runbooks(root)
    matches = {name: _matches(lines, _LONG_FORM, joined=True) for name, lines in runbooks.items()}
    allowed, named_findings = _named_lines(root, runbooks, matches, kept)
    findings.extend(named_findings)

    first_provision = _first_provision_region(runbooks.get(INSTALL, []))
    if first_provision is None:
        findings.append(Finding(RUNBOOKS / INSTALL, 1, "first-provision region moved", "restore the first section and its step 3 boundary"))
    else:
        heading, step_three = first_provision
        region = {number for number in matches[INSTALL] if number < step_three}
        if region:
            allowed.update((INSTALL, number) for number in region)
        else:
            findings.append(Finding(RUNBOOKS / INSTALL, heading, "first-provision region has no long form", "restore a long-form command or update the reader"))

    card = runbooks.get(CARD, [])
    first_heading = next((index for index, line in enumerate(card) if _HEADING.match(line)), None)
    if first_heading is None:
        findings.append(Finding(RUNBOOKS / CARD, 1, "card head region moved", "restore the first numbered section"))
    elif not any(number <= first_heading for number in matches[CARD]):
        findings.append(Finding(RUNBOOKS / CARD, 1, "card head has no long form", "restore a long-form command or update the reader"))
    else:
        allowed.update((CARD, number) for number in matches[CARD] if number <= first_heading)

    for name, numbers in matches.items():
        for number in sorted(numbers):
            if (name, number) not in allowed:
                findings.append(Finding(RUNBOOKS / name, number, "long-form command outside a kept line", "type gideon … or name this line with its reason"))
    return findings


def rule_upgrade_script(root: Path, kept: tuple[tuple[str, str, str], ...] = UPGRADE_SCRIPT_ENTRIES) -> list[Finding]:
    """Find script invocations outside records and the named equivalence."""

    runbooks, findings = _read_runbooks(root)
    matches = {name: _matches(lines, _UPGRADE_SCRIPT) for name, lines in runbooks.items()}
    allowed, named_findings = _named_lines(root, runbooks, matches, kept)
    findings.extend(named_findings)
    install = runbooks.get(INSTALL, [])
    first = _section(install, 1)
    if first is None:
        findings.append(Finding(RUNBOOKS / INSTALL, 1, "intro region moved", "restore the first numbered section"))
    else:
        allowed.update((INSTALL, number) for number in matches[INSTALL] if number <= first[0])
    for number in (5, 6):
        bounds = _section(install, number)
        if bounds is None:
            if number == 6:
                findings.append(Finding(RUNBOOKS / INSTALL, 1, "harness region moved", "restore section 6"))
            continue
        start, end = bounds
        region = {line for line in matches[INSTALL] if start + 1 <= line <= end}
        allowed.update((INSTALL, line) for line in region)
        if number == 6 and not region:
            findings.append(Finding(RUNBOOKS / INSTALL, start + 1, "harness region has no upgrade script", "restore its script record or update the reader"))
    for name, numbers in matches.items():
        for number in sorted(numbers):
            if (name, number) not in allowed:
                findings.append(Finding(RUNBOOKS / name, number, "upgrade script outside a kept line", "type gideon upgrade <tag>"))
    return findings


def _command_paths(parser: argparse.ArgumentParser) -> Iterator[str]:
    if path := parser.get_default("command_path"):
        yield path
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child in action.choices.values():
                yield from _command_paths(child)


def _bare_subcommands(lines: list[str], command: re.Pattern[str]) -> Iterator[tuple[int, str]]:
    marker = ""
    shell = False
    for number, line in enumerate(lines, 1):
        fence = _FENCE.match(line)
        if fence:
            delimiter, info = fence.groups()
            if not marker:
                marker = delimiter
                words = info.split(maxsplit=1)
                shell = bool(words and words[0] in _SHELL_FENCES)
            elif delimiter.startswith(marker) and not info.strip():
                marker = ""
            continue
        if marker:
            if shell and (match := command.match(line.lstrip())):
                yield number, " ".join(match[0].split())
            continue
        for span in _CODE_SPAN.finditer(line):
            if _INSTRUCTION.search(line, 0, span.start()) and (match := command.match(span[2])):
                yield number, " ".join(match[0].split())


def rule_bare_subcommand(root: Path, kept: tuple[tuple[str, str, str], ...] = BARE_SUBCOMMAND_ENTRIES) -> list[Finding]:
    """Find instructions that give a subcommand without the executable."""

    paths = sorted(set(_command_paths(build_parser())), key=lambda path: (-len(path), path))
    alternatives = [r"[ \t]+".join(map(re.escape, path.split())) for path in paths]
    command = re.compile(r"(?:" + "|".join(alternatives) + r")(?=[ \t]|$)")
    runbooks, findings = _read_runbooks(root)
    commands = {name: list(_bare_subcommands(lines, command)) for name, lines in runbooks.items()}
    matches = {name: {number for number, _ in bare} for name, bare in commands.items()}
    allowed, named_findings = _named_lines(root, runbooks, matches, kept)
    findings.extend(named_findings)

    first_provision = _first_provision_region(runbooks.get(INSTALL, []))
    for name, bare in commands.items():
        for number, path in bare:
            if (name, number) in allowed:
                continue
            prefix = "gideon"
            if name == INSTALL and first_provision is not None and number <= first_provision[1]:
                prefix = "sudo python3 -m gideon"
            findings.append(Finding(RUNBOOKS / name, number, f"bare subcommand {path!r}", f"type {prefix} {path}"))
    return findings


def rule_sudo_gideon(root: Path, kept: tuple[tuple[str, str, str], ...] = SUDO_GIDEON_ENTRIES) -> list[Finding]:
    """Find sudo before the installed command, which already takes root."""

    runbooks, findings = _read_runbooks(root)
    matches = {name: _matches(lines, _SUDO_GIDEON, joined=True) for name, lines in runbooks.items()}
    allowed, named_findings = _named_lines(root, runbooks, matches, kept)
    findings.extend(named_findings)
    for name, numbers in matches.items():
        for number in sorted(numbers):
            if (name, number) not in allowed:
                findings.append(Finding(RUNBOOKS / name, number, "sudo gideon", "type gideon …; the installed command takes root itself"))
    return findings


def rule_old_log_command(root: Path, kept: tuple[tuple[str, str, str], ...] = OLD_LOG_COMMAND_ENTRIES) -> list[Finding]:
    """Find journal, Docker, and abbreviated log commands outside the named lines."""

    runbooks, findings = _read_runbooks(root)
    matches = {
        name: _matches(lines, _OLD_LOG_COMMAND) | {
            number for number, line in enumerate(lines, 1)
            if any(_ABBREVIATED_LOG.match(span[2].strip()) for span in _CODE_SPAN.finditer(line))
        }
        for name, lines in runbooks.items()
    }
    allowed, named_findings = _named_lines(root, runbooks, matches, kept)
    findings.extend(named_findings)
    findings.extend(
        Finding(RUNBOOKS / name, number, "old log command", "type gideon logs <name> or name this line with its reason")
        for name, numbers in matches.items() for number in sorted(numbers) if (name, number) not in allowed
    )
    return findings


def rule_log_instruction(root: Path, kept: tuple[tuple[str, str, str], ...] = LOG_INSTRUCTION_ENTRIES) -> list[Finding]:
    """Find instructions to inspect logs without a log command on the same line."""

    runbooks, findings = _read_runbooks(root)
    matches = {
        name: _matches(lines, _LOG_INSTRUCTION) - _matches(lines, _LOG_COMMAND) for name, lines in runbooks.items()
    }
    allowed, named_findings = _named_lines(root, runbooks, matches, kept)
    findings.extend(named_findings)
    findings.extend(
        Finding(RUNBOOKS / name, number, "log instruction without a command", "name gideon logs <name> on this line")
        for name, numbers in matches.items() for number in sorted(numbers) if (name, number) not in allowed
    )
    return findings


def rule_log_names(root: Path) -> list[Finding]:
    """Check the arguments and source names of every gideon logs command."""

    runbooks, findings = _read_runbooks(root)
    parser = build_parser()
    sources: dict[str, set[str]] = {}
    for stack in (PRODUCTION_STACK, CI_STACK, DRILL_STACK):
        services, units = logs.source_names(stack)
        sources[stack] = {*services, *units}
    for name, lines in runbooks.items():
        for number, line in enumerate(lines, 1):
            for command in _LOG_COMMAND.finditer(line):
                text = command["arguments"].strip()
                if command.end() == len(line):
                    text = text.rstrip(".!?")
                # Keep even an unquoted placeholder such as <log source> in one word.
                words = _PLACEHOLDER.sub(lambda match: "_".join(match[0].split()), text)
                try:
                    with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                        args = parser.parse_args(["logs", *shlex.split(words)])
                except (ValueError, SystemExit) as exc:
                    if isinstance(exc, SystemExit) and exc.code == 0:  # --help has no source names.
                        continue
                    findings.append(Finding(RUNBOOKS / name, number, "invalid gideon logs arguments", "use the arguments from gideon logs --help"))
                    continue
                stack = args.stack or PRODUCTION_STACK
                for source in args.names:
                    if source not in sources[stack] and _PLACEHOLDER.fullmatch(source) is None:
                        findings.append(Finding(RUNBOOKS / name, number, f"unknown log source {source!r} on stack {stack}", "use a service or scheduled job name from that stack"))
    return findings


def _seed(root: Path) -> None:
    """Write fictitious runbooks with both permitted and disallowed lines."""

    runbooks = root / RUNBOOKS
    runbooks.mkdir(parents=True)
    (runbooks / "example.md").write_text("# Example\n`/usr/bin/python3 -B -m gideon status` in a proposal checkout.\n", encoding="utf-8")
    (runbooks / INSTALL).write_text(
        "# Install\n`./upgrade.sh` is a wrapper.\n## 6. Harness\n`./upgrade.sh <tag>` was run.\n"
        "## 1. Setup\n2. Provision\n```bash\nsudo python3 -m gideon host provision\n```\n"
        "3. Write site\n```bash\nsudo python3 -m gideon apply\n```\n"
        "## 2. Upgrade\nUse gideon upgrade.\n",
        encoding="utf-8",
    )
    (runbooks / CARD).write_text("# Card\nBefore provision: `sudo python3 -m gideon status`.\n## 1. Use\n- `sudo python3 -m gideon status`\n", encoding="utf-8")


class CommittedTree(unittest.TestCase):
    def test_runbook_forms(self) -> None:
        findings = [*rule_long_form(ROOT), *rule_upgrade_script(ROOT), *rule_bare_subcommand(ROOT), *rule_sudo_gideon(ROOT)]
        if findings:
            self.fail(render_findings(findings))

    def test_runbook_log_reads(self) -> None:
        findings = [*rule_old_log_command(ROOT), *rule_log_instruction(ROOT), *rule_log_names(ROOT)]
        if findings:
            self.fail(render_findings(findings))

    def test_reseed_section_gives_each_command_in_both_forms(self) -> None:
        lines = (ROOT / RUNBOOKS / "backup-restore.md").read_text(encoding="utf-8").splitlines()
        bounds = _section(lines, 8)
        assert bounds is not None
        section = "\n".join(lines[bounds[0]:bounds[1]])
        for prefix in ("gideon", "sudo python3 -B -m gideon"):
            for suffix in ("", " --rollback"):
                command = f"`{prefix} index reseed{suffix}`"
                with self.subTest(command=command):
                    self.assertEqual(section.count(command), 1)

    def test_model_upgrade_cross_judge_and_close_forms(self) -> None:
        lines = (ROOT / RUNBOOKS / "model-upgrade.md").read_text(encoding="utf-8").splitlines()
        cross_judge = _section(lines, 9)
        panel = _section(lines, 10)
        assert cross_judge is not None and panel is not None
        sequence = "\n".join(lines[cross_judge[0]:cross_judge[1]])
        stop = "sudo systemctl stop gideon-eval-nightly.timer"
        inactive = "systemctl is-active gideon-eval-nightly.service"
        self.assertEqual(sequence.count(f"`{stop}`"), 2)
        self.assertEqual(sequence.count(f"`{inactive}`"), 2)
        wrapper = 'sudo "/usr/local/sbin/<prefix>'
        cursor = 0
        for command in (
            f'{wrapper}eval-run" --slice research-qa-synthesis --keep',
            f'{wrapper}ci-eval-run" --worktree "<path>" --slice research-qa-synthesis --kind candidate --keep',
            'sudo python3 -B -m gideon eval run --slice research-qa-synthesis --keep "<kept file>"',
            stop,
            inactive,
            f'{wrapper}eval-cross-judge" --run "<run id>" --judge "<repository>"',
            'gideon eval cross-judge --run "<run id>" --kept "<kept file>" --judge "<repository>"',
            "sudo python3 -B -m gideon apply",
            stop,
            inactive,
            "sudo python3 -B -m gideon engine verify",
        ):
            position = sequence.find(f"`{command}`", cursor)
            self.assertGreaterEqual(position, cursor, command)
            cursor = position + len(command) + 2
        close = '`gideon eval cross-judge --close --run "<run id>" --kept "<kept file>"`'
        sitting = "\n".join(lines[panel[0]:panel[1]]).replace("\\\n  ", "")
        self.assertEqual(sitting.count(close), 1)
        forms = sitting.replace("`", "\n").splitlines()
        draw = '--reader "<role id>" --random "<random count>" --enriched "<enriched count>" --seed "<seed>"'
        for form in (
            f'panel-packets" --run "<run id>" {draw}',
            'panel-packets" --run "<run id>" --first-packet "<first packet digest>" '
            '--reader "<second role id>" --random "<second count>" --seed "<second seed>"',
            'eval-cross-judge" --self-agreement shipped --seed "<first seed>" --run "<run id>" --judge "<repository>"',
            'eval-cross-judge" --self-agreement sampled --seed "<second seed>" --run "<run id>" --judge "<repository>"',
            'panel-intake" --packet "<packet digest>" < "<grades file>"',
            f'panel-packets" --claims --run "<run id>" {draw}',
            'panel-intake" --packet "<claims packet digest>" < "<verdicts file>"',
            'eval-cross-judge" --close --run "<run id>"',
        ):
            self.assertEqual(forms.count(wrapper + form), 1, form)

    def test_model_upgrade_blind_pairs_commands_in_order(self) -> None:
        lines = (ROOT / RUNBOOKS / "model-upgrade.md").read_text(encoding="utf-8").splitlines()
        bounds = _section(lines, 14)
        assert bounds is not None
        section = "\n".join(lines[bounds[0]:bounds[1]])
        commands = re.findall(r"`((?:sudo python3 -B -m |gideon eval )[^\n`]+)`", section)
        self.assertEqual(commands, [
            'sudo python3 -B -m gideon eval run --slice research-qa-synthesis --keep "<incumbent kept file>"',
            'sudo python3 -B -m gideon eval run --slice research-qa-synthesis --keep "<candidate kept file>"',
            'sudo python3 -B -m tools.pairs.packets --incumbent "<incumbent kept file>" --candidate "<candidate kept file>" --reader "<role id>" --seed "<seed>" --out "<output directory>" --key "<key directory>/key.json"',
            'sudo python3 -B -m tools.pairs.intake "<key directory>/key.json" "<marks file>" --record "<marks record>" --dry-run',
            'sudo python3 -B -m tools.pairs.intake "<key directory>/key.json" "<marks file>" --record "<marks record>"',
            'gideon eval cross-judge --close --run "<incumbent run id>" --kept "<incumbent kept file>"',
            'gideon eval cross-judge --close --run "<candidate run id>" --kept "<candidate kept file>"',
        ])


class SeededTrees(unittest.TestCase):
    def test_old_log_commands_require_a_named_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            example = root / RUNBOOKS / "example.md"
            example.write_text(
                "Read `sudo journalctl -k -b` for kernel messages.\n"
                "Read `journalctl -u fictitious.service`.\n"
                "Run `docker compose -f /fictitious/compose.yaml logs fictitious`.\n"
                "Read `docker logs fictitious-container`.\n"
                "Read `logs <service>`.\n"
                "Run `docker compose ps` and `docker compose stop fictitious`.\n"
                "Run `gideon logs <service>`.\n",
                encoding="utf-8",
            )
            kept = (("example.md", "for kernel messages", "a fictitious kernel read"),)
            findings = rule_old_log_command(root, kept)
        self.assertEqual([(item.path.name, item.line, item.problem) for item in findings], [
            ("example.md", number, "old log command") for number in (2, 3, 4, 5)
        ])

    def test_log_instructions_need_a_command_on_their_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            example = root / RUNBOOKS / "example.md"
            example.write_text(
                "Read the worker's logs.\n"
                "Inspect the frontend journal.\n"
                "Check the management log on the management interface.\n"
                "Review the API logs using `gideon logs <service>`.\n"
                "Follow the journal after starting the job.\n"
                "The worker's log records each job.\n",
                encoding="utf-8",
            )
            kept = (("example.md", "management interface", "a fictitious management log"),)
            findings = rule_log_instruction(root, kept)
        self.assertEqual([(item.path.name, item.line, item.problem) for item in findings], [
            ("example.md", number, "log instruction without a command") for number in (1, 2, 5)
        ])

    def test_log_entries_must_match_one_current_finding(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            example = root / RUNBOOKS / "example.md"
            line = "Check the journal with `journalctl -k -b` for kernel messages.\n"
            example.write_text(
                line * 2 + "Inspect the journal with `gideon logs <service>` after migration.\n",
                encoding="utf-8",
            )
            entries = (
                ("example.md", "for kernel messages", "a fictitious kernel read"),
                ("example.md", "after migration", "a fictitious reason"),
                ("ci-runner.md", "the runner's hook", "the export omits the runner runbook"),
            )
            for rule, problem in (
                (rule_old_log_command, "old log command"),
                (rule_log_instruction, "log instruction without a command"),
            ):
                with self.subTest(rule=rule.__name__):
                    self.assertEqual([(item.path.name, item.problem) for item in rule(root, entries)], [
                        ("example.md", "ambiguous entry 'for kernel messages'"),
                        ("example.md", "stale entry 'after migration'"),
                        ("example.md", problem),
                        ("example.md", problem),
                    ])

    def test_log_commands_resolve_names_on_their_stack(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            example = root / RUNBOOKS / "example.md"
            example.write_text(
                "Run `gideon logs backup postgres`.\n"
                "Run `gideon logs --stack=ci gideon-api engine-relay`.\n"
                "Run `gideon logs drill-engine-relay --stack drill`.\n"
                "Run `gideon logs <source name> --stack ci`.\n"
                "Run `gideon logs gideon-generator --since \"$(uptime -s)\" --grep 'first line|second line'`.\n"
                "Run `gideon logs postgres` and `gideon logs fictitious-source`.\n"
                "Run `gideon logs <source> backup --stack ci`.\n"
                "```sh\n"
                "gideon logs engine-relay --stack drill\n"
                "```\n"
                "Run `gideon logs postgres --stack fictitious-stack`.\n",
                encoding="utf-8",
            )
            findings = rule_log_names(root)
        self.assertEqual([(item.path.name, item.line, item.problem) for item in findings], [
            ("example.md", 6, f"unknown log source 'fictitious-source' on stack {PRODUCTION_STACK}"),
            ("example.md", 7, f"unknown log source 'backup' on stack {CI_STACK}"),
            ("example.md", 9, f"unknown log source 'engine-relay' on stack {DRILL_STACK}"),
            ("example.md", 11, "invalid gideon logs arguments"),
        ])

    def test_regions_and_named_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            findings = rule_long_form(root, (("example.md", "/usr/bin/python3 -B -m gideon status", "a proposal checkout"),))
        self.assertEqual([(item.path.name, item.line) for item in findings], [(INSTALL, 12), (CARD, 4)])
        self.assertTrue(all("Fix: " in line for line in render_findings(findings).splitlines()))

    def test_stale_and_ambiguous_entries(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            example = root / RUNBOOKS / "example.md"
            with example.open("a", encoding="utf-8") as stream:
                stream.write("`/usr/bin/python3 -B -m gideon status` again.\n")
            findings = rule_long_form(root, (("example.md", "missing phrase", "a reason"), ("example.md", "/usr/bin/python3 -B -m gideon status", "a reason")))
        self.assertTrue(any("stale entry" in item.problem for item in findings))
        self.assertTrue(any("ambiguous entry" in item.problem for item in findings))

    def test_entry_for_a_runbook_the_export_omits(self) -> None:
        # An export tree lacks the omitted runbooks, so their entries are skipped there; a kept runbook's absence stays stale.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            omitted = (("ci-runner.md", "sudo python3 -m gideon host provision", "a runner checkout"),)
            long_form = rule_long_form(root, (*omitted, ("example.md", "/usr/bin/python3 -B -m gideon status", "a proposal checkout")))
            upgrade = rule_upgrade_script(root, (("ci-runner.md", "./upgrade.sh <tag>", "a runner checkout"),))
            kept_absent = rule_long_form(root, (("missing.md", "sudo python3 -m gideon status", "a reason"),))
        self.assertFalse(any(item.path.name == "ci-runner.md" for item in [*long_form, *upgrade]))
        self.assertTrue(any(item.path.name == "missing.md" and "stale entry" in item.problem for item in kept_absent))

    def test_empty_region_and_wrapped_command(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            install = root / RUNBOOKS / INSTALL
            install.write_text(install.read_text(encoding="utf-8").replace("sudo python3 -m gideon host provision", "gideon host provision"), encoding="utf-8")
            example = root / RUNBOOKS / "example.md"
            with example.open("a", encoding="utf-8") as stream:
                stream.write("`python3 -m\ngideon backup run`\n")
            findings = rule_long_form(root, (("example.md", "/usr/bin/python3 -B -m gideon status", "a proposal checkout"),))
        self.assertTrue(any("first-provision region has no long form" in item.problem for item in findings))
        self.assertTrue(any(item.path.name == "example.md" and item.line == 3 for item in findings))

    def test_upgrade_script_regions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            install = root / RUNBOOKS / INSTALL
            install.write_text(install.read_text(encoding="utf-8").replace("Use gideon upgrade.", "Use `./upgrade.sh <tag>`."), encoding="utf-8")
            findings = rule_upgrade_script(root, ())
        self.assertEqual([(item.path.name, item.line) for item in findings], [(INSTALL, 15)])
        self.assertIn("gideon upgrade <tag>", findings[0].fix)

    def test_named_upgrade_lines(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            install = root / RUNBOOKS / INSTALL
            install.write_text(install.read_text(encoding="utf-8").replace("Use gideon upgrade.", "Use `sudo ./upgrade.sh <tag>` from this example checkout."), encoding="utf-8")
            runner = root / RUNBOOKS / "example-runner.md"
            runner.write_text("# Example runner\n`./upgrade.sh <tag>` from this example runner.\n", encoding="utf-8")
            findings = rule_upgrade_script(root, ((INSTALL, "sudo ./upgrade.sh <tag>` from this example checkout", "an equivalent checkout command"), ("example-runner.md", "./upgrade.sh <tag>` from this example runner", "the runner's checkout")))
        self.assertEqual(findings, [])

    def test_empty_harness_region(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            install = root / RUNBOOKS / INSTALL
            install.write_text(install.read_text(encoding="utf-8").replace("`./upgrade.sh <tag>` was run.", "A run was recorded."), encoding="utf-8")
            findings = rule_upgrade_script(root, ())
        self.assertTrue(any("harness region has no upgrade script" in item.problem for item in findings))

    def test_bare_subcommand_instruction_and_shell_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            (root / RUNBOOKS / "example.md").write_text(
                "# Example\n"
                "Re-run `backup push --help`.\n"
                "`backup push` runs after the example job.\n"
                "| `apply` | An example stage |\n"
                "```sh\n"
                "  backup push\n"
                "```\n"
                "```\n"
                "apply finished in the example job.\n"
                "```\n",
                encoding="utf-8",
            )
            findings = rule_bare_subcommand(root, kept=())
        self.assertEqual([(item.path.name, item.line, item.fix) for item in findings], [
            ("example.md", 2, "type gideon backup push"),
            ("example.md", 6, "type gideon backup push"),
        ])

    def test_bare_subcommand_at_first_provision(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            install = root / RUNBOOKS / INSTALL
            install.write_text(
                install.read_text(encoding="utf-8").replace("2. Provision", "2. Run `host provision`."),
                encoding="utf-8",
            )
            findings = rule_bare_subcommand(root, kept=())
        self.assertEqual([(item.path.name, item.line, item.fix) for item in findings], [
            (INSTALL, 6, "type sudo python3 -m gideon host provision"),
        ])

    def test_sudo_gideon_on_one_line_and_wrapped(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            (root / RUNBOOKS / "example.md").write_text(
                "# Example\n"
                "Run `sudo gideon status`.\n"
                "Run `sudo\n"
                "gideon status`.\n"
                "Run `sudo systemctl start gideon-backup-drill.service`.\n"
                "Run `sudo gideon-example`.\n"
                "Run `sudo python3 -m gideon status`.\n",
                encoding="utf-8",
            )
            findings = rule_sudo_gideon(root)
        self.assertEqual([(item.path.name, item.line) for item in findings], [("example.md", 2), ("example.md", 3)])
        self.assertTrue(all(item.fix == "type gideon …; the installed command takes root itself" for item in findings))

    def test_stale_entries_for_bare_subcommand_and_sudo_gideon(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            kept = (("example.md", "in a proposal checkout", "an example reason"),)
            for rule in (rule_bare_subcommand, rule_sudo_gideon):
                with self.subTest(rule=rule.__name__):
                    findings = rule(root, kept)
                    self.assertEqual([(item.path.name, item.problem) for item in findings], [
                        ("example.md", "stale entry 'in a proposal checkout'"),
                    ])


if __name__ == "__main__":
    unittest.main()
