"""Contracts for the start-here card's commands, guidance, and discoverability."""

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
from gideon.host.startscreen import SITUATIONS, start_screen
from gideon.host.tree import START_HERE_CARD
from tools.exportboundary import absent_from_export

ROOT = Path(__file__).resolve().parent.parent
CARD = Path(START_HERE_CARD)
README = Path("README.md")
OBSERVABILITY = CARD.with_name("observability.md")
WORD_CAP = 800
MINIMUM_COMMANDS = 8
MINIMUM_ITEMS = 2
_CODE_SPAN = re.compile(r"`([^`\n]+)`")
_REFERENCE = re.compile(
    r"docs/runbooks/(?P<name>[A-Za-z0-9_-]+\.md)`?[ \t]*"
    r"§(?P<section>[0-9]+[a-z]?)(?![A-Za-z0-9]|\.[0-9])"
)
_HEADING = re.compile(r"^##[ \t]+(?P<section>[0-9]+[a-z]?)\.(?:[ \t]+|$)", re.MULTILINE)
_LINK_TARGET = re.compile(r"\]\((?P<target>[^)]+)\)")
_EXIT_TWO = re.compile(r"\bIt exits 0\b[^.]*?\band 2 when (?P<clause>.+?)(?:, for example\b|\.(?:\s|$)|$)")
_HEARTBEAT_COMMANDS = re.compile(r"`gideon status`.*?`gideon alerts test`")
_CORPUS_COMMANDS = {"index report", "index promote", "index retire", "index gc"}
_LIVING_ROOTS = tuple(map(Path, (
    "gideon", "tools", "tests", "compose", "config", "docs/runbooks", "docs/commands.md",
    "docs/OVERVIEW.md", "README.md", "docs/ARCHI.md", "docs/archi", "docs/agents", "CONTEXT.md",
)))
_RETIRED_CARD_NAME = " ".join(("operator", "card"))
_RETIRED_NAME_PATTERN = re.compile(r"\b" + r"[ \t]+".join(_RETIRED_CARD_NAME.split()) + r"\b", re.IGNORECASE)
_KEPT_NAME_LINES = {(Path("CONTEXT.md"), f"_avoid_: {_RETIRED_CARD_NAME}, cheat sheet")}
_STAND_INS = {
    "<tag>": "v9.9.9",
    "<label>": "example-set",
    "<YYYY-MM>": "2026-09",
    "<dir>": "/root/example-packet",
}


@dataclass(frozen=True, slots=True)
class Finding:
    """One start-here card contract problem at its source line."""

    path: Path
    line: int
    problem: str


def _card_text(root: Path) -> str | None:
    try:
        return (root / CARD).read_text(encoding="utf-8")
    except OSError:
        return None


def _code_lines(source: str) -> list[tuple[int, str]]:
    """Read inline code and shell fences with their source lines."""

    snippets: list[tuple[int, str]] = []
    in_fence = False
    for number, line in enumerate(source.splitlines(), 1):
        if line.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            snippets.append((number, line.strip()))
        else:
            snippets.extend((number, match.group(1)) for match in _CODE_SPAN.finditer(line))
    return snippets


def _cli_args(snippet: str) -> list[str] | None:
    for placeholder, stand_in in _STAND_INS.items():
        snippet = snippet.replace(placeholder, stand_in)
    try:
        words = shlex.split(snippet)
    except ValueError:
        return None
    if words and words[0] == "sudo":
        words = words[1:]
    if words and words[0] == "gideon":
        return words[1:]
    if not words or words[0] not in {"python3", "/usr/bin/python3"}:
        return None
    words = words[1:]
    if "-m" not in words:
        return None
    module_at = words.index("-m")
    if any(not word.startswith("-") for word in words[:module_at]):
        return None
    if len(words) <= module_at + 1 or words[module_at + 1] != "gideon":
        return None
    return words[module_at + 2 :]


def _commands(source: str) -> list[tuple[int, str, list[str]]]:
    return [
        (line, snippet, args)
        for line, snippet in _code_lines(source)
        if (args := _cli_args(snippet)) is not None
    ]


def _parse(parser: argparse.ArgumentParser, args: list[str]) -> tuple[argparse.Namespace | None, str]:
    """Parse one argv quietly: the namespace, or the usage error's last line (empty for help)."""

    stderr = io.StringIO()
    try:
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
            return parser.parse_args(args), ""
    except SystemExit as exc:
        if exc.code == 0:
            return None, ""
        return None, stderr.getvalue().splitlines()[-1] if stderr.getvalue() else "usage error"


def rule_commands(root: Path) -> list[Finding]:
    """Parse each complete product command without invoking its handler."""

    source = _card_text(root)
    if source is None:
        return [Finding(CARD, 1, "card is missing or unreadable")]
    commands = _commands(source)
    findings: list[Finding] = []
    parser = build_parser()
    for line, snippet, args in commands:
        parsed, error = _parse(parser, args)
        if error:
            findings.append(Finding(CARD, line, f"CLI usage error in {snippet!r}: {error}"))
        elif parsed is not None and getattr(parsed, "landing", None):
            findings.append(Finding(CARD, line, f"card names stub command {parsed.command_path}"))
    if len(commands) < MINIMUM_COMMANDS:
        findings.append(Finding(CARD, 1, f"found {len(commands)} commands; expected at least {MINIMUM_COMMANDS}"))
    return findings


def rule_pointers(root: Path) -> list[Finding]:
    """Resolve every numbered-section pointer on an item bullet."""

    source = _card_text(root)
    if source is None:
        return [Finding(CARD, 1, "card is missing or unreadable")]
    findings: list[Finding] = []
    in_section = False
    items = 0
    for number, line in enumerate(source.splitlines(), 1):
        if line.startswith("## "):
            in_section = True
        if not in_section or not line.startswith("- "):
            continue
        items += 1
        references = list(_REFERENCE.finditer(line))
        if not references:
            findings.append(Finding(CARD, number, "item has no runbook-section pointer"))
            continue
        for match in references:
            name = match.group("name")
            section = match.group("section")
            target = root / CARD.parent / name
            if not target.is_file():
                findings.append(Finding(CARD, number, f"runbook {name} is missing"))
            else:
                try:
                    headings = {heading.group("section") for heading in _HEADING.finditer(target.read_text(encoding="utf-8"))}
                except (OSError, UnicodeDecodeError):
                    findings.append(Finding(CARD, number, f"runbook {name} is unreadable"))
                else:
                    if section not in headings:
                        findings.append(Finding(CARD, number, f"{name} has no heading {section}"))
            if match.start() > 0 and line[match.start() - 1] == "[":
                link = _LINK_TARGET.match(line, match.end())
                if link is None or link.group("target") != name:
                    findings.append(Finding(CARD, number, f"link for {name} must target {name}"))
    if items < MINIMUM_ITEMS:
        findings.append(Finding(CARD, 1, f"found {items} items; expected at least {MINIMUM_ITEMS}"))
    return findings


def rule_start_screen(root: Path) -> list[Finding]:
    """Keep every start-screen command path on the card."""

    source = _card_text(root)
    if source is None:
        return [Finding(CARD, 1, "card is missing or unreadable")]
    parser = build_parser()
    paths: set[str] = set()
    for _line, _snippet, args in _commands(source):
        parsed, _error = _parse(parser, args)
        if parsed is not None and getattr(parsed, "command_path", None) and not getattr(parsed, "landing", None):
            paths.add(parsed.command_path)
    expected = {entry.path for situation in SITUATIONS for entry in situation.entries}
    return [Finding(CARD, 1, f"start-screen command {path} is absent") for path in sorted(expected - paths)]


def rule_guard_runbooks(root: Path) -> list[Finding]:
    """Hold each guard's runbook and section to a card item for its command."""

    source = _card_text(root)
    if source is None:
        return [Finding(CARD, 1, "card is missing or unreadable")]
    lines = source.splitlines()
    parser = build_parser()
    items: dict[tuple[str, bool], list[int]] = {}
    for number, _snippet, args in _commands(source):
        if not lines[number - 1].startswith("- "):
            continue
        parsed, _error = _parse(parser, args)
        if parsed is None:
            continue
        rollback = getattr(parsed, "rollback", False)
        if parsed.command_path == "upgrade" and not rollback and parsed.tag is None:
            continue
        items.setdefault((parsed.command_path, rollback), []).append(number)

    findings: list[Finding] = []
    for situation in SITUATIONS:
        for entry in situation.entries:
            guard = entry.guard
            if guard is None:
                continue
            matching = items.get((entry.path, "--rollback" in entry.fixed_args), [])
            references = {
                f"{CARD.parent / match['name']} §{match['section']}"
                for number in matching
                for match in _REFERENCE.finditer(lines[number - 1])
            }
            if guard.runbook not in references:
                line = matching[0] if matching else 1
                findings.append(Finding(CARD, line, f"{guard.word} guard requires {guard.runbook} on its card item"))
    return findings


def rule_size(root: Path) -> list[Finding]:
    """Hold the card to one page of text."""

    source = _card_text(root)
    if source is None:
        return [Finding(CARD, 1, "card is missing or unreadable")]
    count = 0
    for number, line in enumerate(source.splitlines(), 1):
        count += len(line.split())
        if count > WORD_CAP:
            return [Finding(CARD, number, f"card exceeds {WORD_CAP} words")]
    return []


def rule_root_line(root: Path) -> list[Finding]:
    """Keep the root and sudo policy clear on the card."""

    source = _card_text(root)
    if source is None:
        return [Finding(CARD, 1, "card is missing or unreadable")]
    collapsed = " ".join(source.split())
    missing = [phrase for phrase in ("runs as root", "office's policy") if phrase not in collapsed]
    return [Finding(CARD, 1, f"card lacks {phrase!r}") for phrase in missing]


def rule_links(root: Path) -> list[Finding]:
    """Keep the card discoverable from the documentation and start screen."""

    try:
        readme = (root / README).read_text(encoding="utf-8")
    except OSError:
        readme = ""
    findings: list[Finding] = []
    if CARD.as_posix() not in readme:
        findings.append(Finding(README, 1, "README does not name the card"))
    if root == ROOT and CARD.as_posix() not in start_screen():
        screen_path = Path("gideon/host/startscreen.py")
        source = (root / screen_path).read_text(encoding="utf-8")
        line = next((number for number, text in enumerate(source.splitlines(), 1) if "_EVERYTHING_ELSE" in text), 1)
        findings.append(Finding(screen_path, line, "start screen does not name the card"))
    return findings


def _numbered_sections(lines: list[str]) -> Iterator[tuple[int, int, str, str]]:
    """Yield each heading line, the next heading's line, its number, and its title."""

    headings = [
        (number, heading["section"], line[heading.end():])
        for number, line in enumerate(lines, 1)
        if (heading := _HEADING.match(line)) is not None
    ]
    headings.append((len(lines) + 1, "", ""))
    for (start, section, title), (stop, _, _) in zip(headings[:-1], headings[1:], strict=True):
        yield start, stop, section, title


def _heartbeat_findings(path: Path, line: int, text: str, clause: str) -> list[Finding]:
    findings: list[Finding] = []
    if f"exit 2 means {clause}" not in " ".join(text.split()):
        findings.append(Finding(path, line, "heartbeat exit 2 gloss must match the status exit line"))

    commands = _HEARTBEAT_COMMANDS.search(text)
    after_commands = text[commands.end():] if commands else ""
    if not any(
        "`heartbeat`" in sentence and re.search(r"\bTest\b", sentence)
        for sentence in re.split(r"[.!?]\s+", after_commands)
    ):
        findings.append(Finding(path, line, "heartbeat steps must run status, run alerts test, then use Test on the heartbeat contact point"))
    return findings


def rule_heartbeat(root: Path) -> list[Finding]:
    """Hold both Saturday instructions to observability's exit line and test steps."""

    try:
        lines = (root / OBSERVABILITY).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return [Finding(OBSERVABILITY, 1, "observability runbook is missing or unreadable")]
    section = next(((start, stop) for start, stop, number, _ in _numbered_sections(lines) if number == "4"), None)
    if section is None:
        return [Finding(OBSERVABILITY, 1, "observability runbook has no section 4")]
    start, stop = section
    status_section = lines[start:stop - 1]
    clause = next((" ".join(match["clause"].split()) for line in status_section if (match := _EXIT_TWO.search(line))), None)
    if clause is None:
        return [Finding(OBSERVABILITY, start, "section 4 has no status exit 2 clause")]

    findings: list[Finding] = []
    row = next(((number, line) for number, line in enumerate(status_section, start + 1) if line.startswith("| `Channel heartbeat` |")), None)
    if row is None:
        findings.append(Finding(OBSERVABILITY, start, "section 4 has no Channel heartbeat row"))
    else:
        number, text = row
        do_cell = text.rstrip(" |").rsplit("|", 1)[-1]
        findings.extend(_heartbeat_findings(OBSERVABILITY, number, do_cell, clause))

    source = _card_text(root)
    if source is None:
        findings.append(Finding(CARD, 1, "card is missing or unreadable"))
        return findings
    items = [(number, line) for number, line in enumerate(source.splitlines(), 1) if line.startswith("- ") and "Channel heartbeat" in line]
    if not items:
        findings.append(Finding(CARD, 1, "card has no Saturday heartbeat item"))
    for number, line in items:
        findings.extend(_heartbeat_findings(CARD, number, line, clause))
    return findings


def rule_corpus_situation(root: Path) -> list[Finding]:
    """Keep the corpus commands in a numbered situation that names the corpus."""

    source = _card_text(root)
    if source is None:
        return [Finding(CARD, 1, "card is missing or unreadable")]
    corpus = next(((start, stop) for start, stop, _, title in _numbered_sections(source.splitlines()) if re.search(r"\bcorpus\b", title, re.IGNORECASE)), None)
    if corpus is None:
        return [Finding(CARD, 1, "card has no numbered corpus situation")]

    start, stop = corpus
    parser = build_parser()
    present: set[str] = set()
    findings: list[Finding] = []
    for number, _, args in _commands(source):
        if args[:1] != ["index"]:
            continue
        parsed, _ = _parse(parser, args)
        if parsed is None:
            continue
        if start <= number < stop:
            present.add(parsed.command_path)
        else:
            findings.append(Finding(CARD, number, f"{parsed.command_path} belongs in the corpus situation"))
    findings.extend(Finding(CARD, start, f"corpus situation lacks {command}") for command in sorted(_CORPUS_COMMANDS - present))
    return findings


def rule_one_name(root: Path) -> list[Finding]:
    """Find the former card name in living text outside its glossary entry."""

    findings: list[Finding] = []
    for relative in _LIVING_ROOTS:
        if absent_from_export(relative, root):
            continue
        target = root / relative
        paths = sorted(target.rglob("*")) if target.is_dir() else [target]
        for path in paths:
            if path.is_symlink() or path.is_dir() or "__pycache__" in path.parts:
                continue
            source = path.relative_to(root)
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            except OSError:
                findings.append(Finding(source, 1, "living text path is missing or unreadable"))
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if _RETIRED_NAME_PATTERN.search(line) and (source, line.strip().casefold()) not in _KEPT_NAME_LINES:
                    findings.append(Finding(source, number, "use start-here card"))
    return findings


def render_findings(findings: list[Finding]) -> str:
    """Render each source location and problem."""

    return "\n".join(f"{item.path}:{item.line}: {item.problem}" for item in findings)


def _seed(root: Path) -> None:
    """Create two numbered card sections and fictitious runbooks."""

    runbooks = root / CARD.parent
    runbooks.mkdir(parents=True)
    (runbooks / "example.md").write_text(
        "# Example runbook\n\n## 1. First example\n\nExample step.\n\n## 2. Second example\n\nExample step.\n",
        encoding="utf-8",
    )
    exit_two = "the example reader could not check or the example command refused"
    heartbeat = (
        f"Run `gideon status` (exit 2 means {exit_two}), then `gideon alerts test`. "
        "Use Grafana's **Test** action on the `heartbeat` contact point."
    )
    (root / OBSERVABILITY).write_text(
        "# Example observability\n\n## 4. Example status\n\n"
        f"It exits 0 when the example is clear, 1 when the example page fires, and 2 when {exit_two}, "
        "for example when its sample is missing.\n\n"
        f"| `Channel heartbeat` | An example fires on Saturdays. | {heartbeat} |\n",
        encoding="utf-8",
    )
    examples = [
        f"gideon {entry.path} {entry.hint}".strip()
        for situation in SITUATIONS
        for entry in situation.entries
    ]
    examples = [
        example.replace("staging|target", "staging").replace("<tag>", "v9.9.9").replace("<dir>", "/root/example-packet")
        for example in examples
    ]
    halfway = len(examples) // 2
    first = ", ".join(f"`{example}`" for example in examples[:halfway])
    second = ", ".join(f"`{example}`" for example in examples[halfway:])
    (root / CARD).write_text(
        "# Example card\n\nEvery command runs as root; sudo follows the office's policy.\n\n"
        "## 1. First example\n\n"
        f"- Example commands: {first}. [docs/runbooks/example.md §1](example.md)\n\n"
        "## 2. Second example\n\n"
        f"- Example commands: {second}. [docs/runbooks/example.md §2](example.md)\n"
        f"- Example Saturday `Channel heartbeat`. {heartbeat} [docs/runbooks/observability.md §4](observability.md)\n",
        encoding="utf-8",
    )
    (root / README).write_text(f"Start: {CARD.as_posix()}\n", encoding="utf-8")


def _line_of(root: Path, needle: str) -> int:
    return next(number for number, line in enumerate((root / CARD).read_text(encoding="utf-8").splitlines(), 1) if needle in line)


class CommittedTree(unittest.TestCase):
    def test_card_contract(self) -> None:
        findings = [
            *rule_commands(ROOT),
            *rule_pointers(ROOT),
            *rule_start_screen(ROOT),
            *rule_guard_runbooks(ROOT),
            *rule_size(ROOT),
            *rule_root_line(ROOT),
            *rule_links(ROOT),
            *rule_heartbeat(ROOT),
            *rule_corpus_situation(ROOT),
            *rule_one_name(ROOT),
        ]
        if findings:
            self.fail(render_findings(findings))

    def test_upstream_page_and_proposals_nudge_name_the_maintaining_office(self) -> None:
        lines = (ROOT / CARD).read_text(encoding="utf-8").splitlines()
        for title, phrases in (
            ("Upstream watch notice", ("pages only the maintaining office",)),
            ("Proposals waiting", (
                "fired `gideon proposals` rows go to the developer for a ruling",
                "rated answers to `gideon feedback review --reviewer <role-id>`",
            )),
        ):
            with self.subTest(title=title):
                items = [line for line in lines if line.startswith("- ") and f"`{title}`" in line]
                self.assertEqual(len(items), 1)
                for phrase in phrases:
                    self.assertIn(phrase, items[0])


class SeededTrees(unittest.TestCase):
    def test_unknown_command_names_its_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            with (root / CARD).open("a", encoding="utf-8") as stream:
                stream.write("\n```bash\ngideon example-missing\n```\n")
            line = _line_of(root, "gideon example-missing")
            findings = rule_commands(root)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].line, line)
        self.assertIn("usage error", findings[0].problem)

    def test_stub_command_names_its_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            card = root / CARD
            card.write_text(card.read_text(encoding="utf-8").replace("`gideon status`", "`gideon registry gc`", 1), encoding="utf-8")
            line = _line_of(root, "gideon registry gc")
            findings = rule_commands(root)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].line, line)
        self.assertIn("stub command", findings[0].problem)

    def test_command_floor_names_its_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            card = root / CARD
            card.write_text(re.sub(r"`gideon [^`]+`", "Example command", card.read_text(encoding="utf-8")), encoding="utf-8")
            findings = rule_commands(root)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].line, 1)
        self.assertIn("expected at least", findings[0].problem)

    def test_renamed_heading_names_item_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            runbook = root / CARD.parent / "example.md"
            runbook.write_text(runbook.read_text(encoding="utf-8").replace("## 2.", "## 3."), encoding="utf-8")
            line = _line_of(root, "§2")
            findings = rule_pointers(root)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].line, line)
        self.assertIn("no heading 2", findings[0].problem)

    def test_item_without_pointer_names_its_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            card = root / CARD
            card.write_text(card.read_text(encoding="utf-8").replace("[docs/runbooks/example.md §2](example.md)", "Example guide", 1), encoding="utf-8")
            line = _line_of(root, "Example guide")
            findings = rule_pointers(root)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].line, line)
        self.assertIn("no runbook-section pointer", findings[0].problem)

    def test_wrong_link_target_names_item_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            card = root / CARD
            card.write_text(card.read_text(encoding="utf-8").replace("§2](example.md)", "§2](other.md)", 1), encoding="utf-8")
            line = _line_of(root, "other.md")
            findings = rule_pointers(root)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].line, line)
        self.assertIn("must target example.md", findings[0].problem)

    def test_item_floor_names_its_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            card = root / CARD
            card.write_text(card.read_text(encoding="utf-8").replace("- Example commands:", "Example commands:"), encoding="utf-8")
            findings = rule_pointers(root)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].line, 1)
        self.assertIn("expected at least", findings[0].problem)

    def test_missing_start_screen_command_names_its_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            card = root / CARD
            card.write_text(card.read_text(encoding="utf-8").replace("`gideon status`", ""), encoding="utf-8")
            findings = rule_start_screen(root)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].line, 1)
        self.assertIn("status is absent", findings[0].problem)

    def test_guard_runbooks_name_the_item_with_a_wrong_file_or_swapped_section(self) -> None:
        references = {
            entry.guard.word: entry.guard.runbook
            for situation in SITUATIONS
            for entry in situation.entries
            if entry.guard is not None
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            card = root / CARD
            source = (
                "# Fictitious maintenance card\n\n## 1. Example work\n\n"
                f"- Run `gideon restore --from staging`. {references['restore']}\n"
                f"- Run `gideon upgrade <tag>`. {references['upgrade']}\n"
                f"- Run `gideon upgrade --rollback`. {references['rollback']}\n"
            )
            card.write_text(source, encoding="utf-8")
            self.assertEqual(rule_guard_runbooks(root), [])
            restore_line = _line_of(root, "`gideon restore --from staging`")
            upgrade_line = _line_of(root, "`gideon upgrade <tag>`")
            rollback_line = _line_of(root, "`gideon upgrade --rollback`")

            wrong_file = source.replace(references["restore"].split(" §")[0], "docs/runbooks/fictitious.md")
            card.write_text(wrong_file, encoding="utf-8")
            self.assertEqual(rule_guard_runbooks(root), [
                Finding(CARD, restore_line, f"restore guard requires {references['restore']} on its card item"),
            ])

            swapped = source.splitlines(keepends=True)
            swapped[upgrade_line - 1] = swapped[upgrade_line - 1].replace(references["upgrade"], references["rollback"])
            swapped[rollback_line - 1] = swapped[rollback_line - 1].replace(references["rollback"], references["upgrade"])
            card.write_text("".join(swapped), encoding="utf-8")
            self.assertEqual(rule_guard_runbooks(root), [
                Finding(CARD, upgrade_line, f"upgrade guard requires {references['upgrade']} on its card item"),
                Finding(CARD, rollback_line, f"rollback guard requires {references['rollback']} on its card item"),
            ])

    def test_size_cap_names_crossing_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            card = root / CARD
            with card.open("a", encoding="utf-8") as stream:
                stream.write("\n" + "example " * WORD_CAP + "\n")
            line = len(card.read_text(encoding="utf-8").splitlines())
            findings = rule_size(root)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].line, line)
        self.assertIn("exceeds", findings[0].problem)

    def test_missing_root_line_names_its_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            card = root / CARD
            card.write_text(card.read_text(encoding="utf-8").replace("runs as root", "runs as example"), encoding="utf-8")
            findings = rule_root_line(root)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].line, 1)
        self.assertIn("runs as root", findings[0].problem)

    def test_missing_readme_link_names_its_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            (root / README).write_text("# Example project\n", encoding="utf-8")
            findings = rule_links(root)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].path, README)
        self.assertEqual(findings[0].line, 1)

    def test_heartbeat_names_the_line_with_a_narrower_gloss(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            card = root / CARD
            card.write_text(
                card.read_text(encoding="utf-8").replace(" or the example command refused", ""),
                encoding="utf-8",
            )
            line = _line_of(root, "Channel heartbeat")
            findings = rule_heartbeat(root)
        self.assertEqual(findings, [Finding(CARD, line, "heartbeat exit 2 gloss must match the status exit line")])

    def test_heartbeat_names_the_row_with_steps_out_of_order(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            runbook = root / OBSERVABILITY
            runbook.write_text(
                runbook.read_text(encoding="utf-8")
                .replace("Run `gideon status`", "Run `gideon alerts test`")
                .replace("then `gideon alerts test`", "then `gideon status`"),
                encoding="utf-8",
            )
            findings = rule_heartbeat(root)
        self.assertEqual([(finding.path, finding.line) for finding in findings], [(OBSERVABILITY, 7)])
        self.assertIn("then use Test", findings[0].problem)

    def test_heartbeat_names_the_line_missing_the_test_action(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            card = root / CARD
            card.write_text(
                card.read_text(encoding="utf-8").replace("Use Grafana's **Test** action on", "In Grafana, open"),
                encoding="utf-8",
            )
            line = _line_of(root, "Channel heartbeat")
            findings = rule_heartbeat(root)
        self.assertEqual([(finding.path, finding.line) for finding in findings], [(CARD, line)])
        self.assertIn("then use Test", findings[0].problem)

    def test_missing_corpus_heading_names_the_card(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            findings = rule_corpus_situation(root)
        self.assertEqual(findings, [Finding(CARD, 1, "card has no numbered corpus situation")])

    def test_corpus_situation_requires_parsed_commands_in_its_section(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            (root / CARD).write_text(
                "# Example card\n"
                "## 1. Example situation\n"
                "- `gideon index report`\n"
                "## 2. Corpus example\n"
                "- `gideon index report --fictitious-flag`\n"
                "- `gideon index promote example-generation`, `gideon index retire example-generation`, and `gideon index gc`\n",
                encoding="utf-8",
            )
            findings = rule_corpus_situation(root)
        self.assertEqual(findings, [
            Finding(CARD, 3, "index report belongs in the corpus situation"),
            Finding(CARD, 4, "corpus situation lacks index report"),
        ])

    def test_one_name_names_living_lines_outside_the_glossary_exception(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _seed(root)
            for name in ("gideon", "tools", "tests", "compose", "config"):
                (root / name).mkdir()
            for name in ("docs/commands.md", "docs/OVERVIEW.md"):
                (root / name).write_text("# Example\n", encoding="utf-8")
            example_name = " ".join(("Operator", "CARD"))
            architecture = Path("docs/ARCHI.md")
            (root / architecture).write_text(f"# Example\n\nRead the {example_name}.\n", encoding="utf-8")
            glossary = Path("CONTEXT.md")
            (root / glossary).write_text(
                f"**Start-here card**:\n_Avoid_: {example_name}, cheat sheet\n\n"
                f"**Example entry**:\n_Avoid_: {example_name}\n",
                encoding="utf-8",
            )
            records = root / "docs/release-notes"
            records.mkdir()
            (records / "example.md").write_text(f"Example record names the {example_name}.\n", encoding="utf-8")
            findings = rule_one_name(root)
        self.assertEqual(findings, [
            Finding(architecture, 3, "use start-here card"),
            Finding(glossary, 5, "use start-here card"),
        ])


if __name__ == "__main__":
    unittest.main()
