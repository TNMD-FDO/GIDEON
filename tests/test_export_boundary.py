"""Contract checks for the filtered export boundary.

Each boundary prefix and note pattern must have a matching attribute entry.
Extra entries and kept note patterns ordered before omitted ones are findings.
The Git archive must carry the kept release notes, omit excluded paths, and
have a file beneath every directory it keeps.

The boundary list and the pin watch's paths module may name excluded paths.
The research-note citation allowlist exempts only named source files, and each
file leaves it when its comments no longer cite excluded research notes.
Kept Markdown links must stay within the boundary. Python import checks derive
omitted module names from the prefixes and inspect nested and relative imports.
They have no allowlist and report files that cannot be parsed.
Seeded trees exercise each rule.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import tarfile
import tempfile
import unittest
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path, PurePosixPath
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from gideon.evaluation import evalset, retirements
from tools.exportboundary import (
    EXCLUDED_PREFIXES,
    KEPT_NOTE_PATTERNS,
    OMITTED_NOTE_PATTERNS,
    absent_from_export,
    candidate_paths,
    excluded_modules,
    in_export_tree,
    is_excluded,
    is_file_prefix,
    omitted_note_text_pattern,
    text_pattern,
)

ROOT = Path(__file__).resolve().parent.parent
ATTRIBUTES_PATH = Path(".gitattributes")
RELEASE_NOTES = "docs/release-notes/"
# The list itself and the pin watch's paths module, which names excluded paths.
TEXT_RULE_EXEMPT = (
    "tools/exportboundary.py",
    "tools/pinwatch/paths.py",
)
# Files whose comments cite research notes, each leaving when reworded; none
# is left, and the seeded case holds the mechanism.
RESEARCH_NOTE_TEXT_EXEMPT: tuple[str, ...] = ()
# A kept file whose behaviour checks a path under an omitted prefix, the one
# prefix it may name, and why.
TEXT_PREFIX_TOLERATED: dict[str, tuple[str, str]] = {
    "gideon/host/siblingtree.py": (
        ".claude",
        "the sibling wrapper accepts only a worktree under the agent harness's worktrees directory",
    ),
    "gideon/host/harnesswrap.py": (
        "tools/judgments",
        "the build box's grading verb checks its entry point in the install home's copy at each call",
    ),
}
_TEXT_ROOTS = (Path("gideon"), Path("compose"), Path("config"), Path("tools"))
_TEXT_FILES = (Path(".github/workflows/ci.yml"), Path("README.md"))
_SKIP_DIRECTORIES = {
    ".git",
    ".venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "__pycache__",
}


@dataclass(frozen=True, slots=True)
class Finding:
    """One actionable export-boundary finding."""

    path: Path
    line: int
    problem: str
    fix: str


def _finding(root: Path, path: Path, line: int, problem: str, fix: str) -> Finding:
    return Finding(path.relative_to(root), line, problem, fix)


def _attribute_entries(text: str) -> tuple[tuple[int, str, str], ...]:
    entries: list[tuple[int, str, str]] = []
    for line_number, line in enumerate(text.splitlines(), 1):
        fields = line.split()
        if not fields or fields[0].startswith("#"):
            continue
        entries.extend(
            (line_number, fields[0], attribute)
            for attribute in fields[1:]
            if attribute in ("export-ignore", "-export-ignore")
        )
    return tuple(entries)


def rule_attributes(root: Path) -> list[Finding]:
    """Find differences between the boundary list and its attributes mirror."""

    path = root / ATTRIBUTES_PATH
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return [
            _finding(
                root,
                path,
                1,
                ".gitattributes is missing",
                "Create .gitattributes with the export-ignore prefixes and release-note patterns.",
            )
        ]
    entries = _attribute_entries(text)
    mirrored = {raw.rstrip("/") for _, raw, attr in entries if attr == "export-ignore"}
    allowed = set(EXCLUDED_PREFIXES)
    note_attributes = {
        **dict.fromkeys(OMITTED_NOTE_PATTERNS, "export-ignore"),
        **dict.fromkeys(KEPT_NOTE_PATTERNS, "-export-ignore"),
    }
    findings: list[Finding] = []
    next_line = len(text.splitlines()) + 1
    for prefix in EXCLUDED_PREFIXES:
        if prefix in mirrored:
            continue
        rendered = prefix if is_file_prefix(root, prefix) else prefix + "/"
        findings.append(
            _finding(
                root,
                path,
                next_line,
                f"excluded prefix {prefix!r} has no export-ignore line",
                f"Add {rendered} export-ignore to .gitattributes.",
            )
        )
    mirrored_patterns = {(raw, attr) for _, raw, attr in entries}
    for pattern, attribute in note_attributes.items():
        if (pattern, attribute) in mirrored_patterns:
            continue
        findings.append(
            _finding(
                root,
                path,
                next_line,
                f"release-note pattern {pattern!r} has no {attribute} line",
                f"Add {pattern} {attribute} to .gitattributes.",
            )
        )
    last_omitted_line = max(
        (
            line
            for line, raw, attr in entries
            if raw in OMITTED_NOTE_PATTERNS and attr == "export-ignore"
        ),
        default=0,
    )
    for line, raw, attribute in entries:
        if note_attributes.get(raw) == attribute:
            if attribute == "-export-ignore" and line < last_omitted_line:
                findings.append(
                    _finding(
                        root,
                        path,
                        line,
                        f"kept release-note pattern {raw!r} is out of order",
                        "Move the -export-ignore line after all omitted release-note patterns.",
                    )
                )
            continue
        prefix = raw.rstrip("/")
        if attribute != "export-ignore" or prefix not in allowed:
            findings.append(
                _finding(
                    root,
                    path,
                    line,
                    f"{attribute} line names unknown prefix or pattern {raw!r}",
                    f"Remove the stray {attribute} line or mirror its rule in tools/exportboundary.py.",
                )
            )
            continue
        if not (root / prefix).exists():
            continue
        has_trailing_slash = raw.endswith("/")
        expected_trailing_slash = not is_file_prefix(root, prefix)
        if has_trailing_slash == expected_trailing_slash:
            continue
        rendered = prefix + ("/" if expected_trailing_slash else "")
        findings.append(
            _finding(
                root,
                path,
                line,
                f"export-ignore line for {prefix!r} has the wrong path shape",
                f"Use {rendered} export-ignore in .gitattributes.",
            )
        )
    return findings


def rule_archive(root: Path) -> list[Finding]:
    """Find excluded archive members, empty directories, and release-note mismatches."""

    outputs: list[bytes] = []
    for arguments in (
        ("archive", "--worktree-attributes", "--format=tar", "HEAD"),
        ("ls-tree", "-r", "--name-only", "-z", "HEAD", "--", RELEASE_NOTES),
    ):
        command = ["git", *arguments]
        rendered = " ".join(command)
        try:
            result = subprocess.run(command, cwd=root, capture_output=True, check=False)
        except OSError as error:
            return [
                _finding(
                    root,
                    root / ".git",
                    0,
                    f"git {arguments[0]} could not run: {error}",
                    f"Make Git available and run {rendered} from the repository root.",
                )
            ]
        if result.returncode != 0:
            return [
                _finding(
                    root,
                    root / ".git",
                    0,
                    f"git {arguments[0]} refused with exit code {result.returncode}",
                    f"Run {rendered} from the repository root.",
                )
            ]
        outputs.append(result.stdout)
    archive_bytes, tree_bytes = outputs

    findings: list[Finding] = []
    archived_notes: set[str] = set()
    archived_directories: set[str] = set()
    directories_with_files: set[str] = set()
    with tarfile.open(fileobj=BytesIO(archive_bytes), mode="r:") as archive:
        for member in archive:
            if member.isdir():
                archived_directories.add(member.name)
            else:
                directories_with_files.update(
                    str(parent) for parent in PurePosixPath(member.name).parents
                )
            if is_excluded(member.name):
                findings.append(
                    _finding(
                        root,
                        root / member.name,
                        0,
                        f"excluded path {member.name!r} is present in the Git archive",
                        "Restore its export-ignore rule in .gitattributes.",
                    )
                )
            elif member.name.startswith(RELEASE_NOTES) and not member.isdir():
                archived_notes.add(member.name)
    expected_notes = {
        name for name in os.fsdecode(tree_bytes).split("\0") if name and not is_excluded(name)
    }
    for name in sorted(expected_notes ^ archived_notes):
        if name in expected_notes:
            problem = f"kept release note {name!r} is missing from the Git archive"
            fix = "Check the note patterns in .gitattributes and put the kept -export-ignore line after the omitted line."
        else:
            problem = f"archived release note {name!r} is absent from the HEAD listing"
            fix = "Check that the archive and tree listing both describe the same HEAD."
        findings.append(_finding(root, root / name, 0, problem, fix))
    for name in sorted(archived_directories - directories_with_files):
        findings.append(
            _finding(
                root,
                root / name,
                0,
                f"directory {name!r} is kept in the Git archive with no file beneath it",
                f"Omit {name + '/'!r} whole in .gitattributes and tools/exportboundary.py, or keep a file in it.",
            )
        )
    return findings


def rule_held_out(root: Path) -> list[Finding]:
    """Find kept held-out sidecars whose case files are excluded."""

    return _rule_case_sidecars(root, evalset.HELD_OUT_SUFFIX, "held-out list", "list")


def rule_retirements(root: Path) -> list[Finding]:
    """Find kept retirement sidecars whose case files are excluded."""

    return _rule_case_sidecars(root, retirements.RETIREMENT_SUFFIX, "retirement record", "record")


def _rule_case_sidecars(root: Path, suffix: str, label: str, kind: str) -> list[Finding]:
    findings: list[Finding] = []
    for path in sorted((root / evalset.SET_ROOT).rglob(f"*{suffix}")):
        if not path.is_file():
            continue
        case_path = path.with_name(path.name.removesuffix(suffix) + ".jsonl")
        case_relative = case_path.relative_to(root).as_posix()
        relative = path.relative_to(root).as_posix()
        if is_excluded(case_relative) and not is_excluded(relative):
            findings.append(
                _finding(
                    root,
                    path,
                    0,
                    f"{label} beside excluded case file {case_relative!r} is kept",
                    f"Add {relative} to EXCLUDED_PREFIXES and its export-ignore line to .gitattributes "
                    f"in the commit that writes the {kind}.",
                )
            )
    return findings


def rule_intake_files(root: Path) -> list[Finding]:
    """Find candidates, judgments queries and follow-ups, and sign-offs the export keeps."""

    findings: list[Finding] = []
    case, queries, ids, reference = candidate_paths("eval-v*", ("*",), ("*",))
    for pattern, label in (
        (case, "candidates case file"),
        (queries, "judgments queries file"),
        ("eval/sets/eval-v*/judgments/followups.jsonl", "judgments follow-ups file"),
        (ids, "candidate slice list"),
        (reference, "candidate reference"),
        ("eval/sets/eval-v*/research-qa/signoffs.jsonl", "sign-offs file"),
    ):
        for path in sorted(root.glob(pattern)):
            relative = path.relative_to(root).as_posix()
            if not path.is_file() or is_excluded(relative):
                continue
            findings.append(
                _finding(
                    root,
                    path,
                    0,
                    f"{label} is kept in the export",
                    f"Add {relative!r} to EXCLUDED_PREFIXES in tools/exportboundary.py and "
                    f"{relative} export-ignore to .gitattributes in the commit that writes the file.",
                )
            )
    return findings


def _text_files(root: Path) -> tuple[Path, ...]:
    paths: list[Path] = []
    candidates = [root / path for path in _TEXT_ROOTS]
    candidates.extend(root / path for path in _TEXT_FILES)
    for candidate in candidates:
        if candidate.is_file():
            if not is_excluded(candidate.relative_to(root).as_posix()):
                paths.append(candidate)
            continue
        if not candidate.is_dir():
            continue
        for path in candidate.rglob("*"):
            relative = path.relative_to(root)
            if (
                not path.is_file()
                or any(part in _SKIP_DIRECTORIES for part in relative.parts)
                or relative.is_relative_to(Path(".claude/worktrees"))
                or is_excluded(relative.as_posix())
            ):
                continue
            paths.append(path)
    return tuple(sorted(paths))


def rule_text(
    root: Path, *, exempt: tuple[str, ...] = RESEARCH_NOTE_TEXT_EXEMPT
) -> list[Finding]:
    """Find excluded paths named by text in the scoped kept source files.

    The scope is the source roots plus the two single files ci.yml and README.md,
    which holds the README to naming no path the export omits. The named research-
    note citation allowlist and the one prefix a file's behaviour checks
    (TEXT_PREFIX_TOLERATED) are the rule's only other tolerances.
    """

    findings: list[Finding] = []
    patterns = {prefix: text_pattern(root, prefix) for prefix in EXCLUDED_PREFIXES}
    note_pattern = omitted_note_text_pattern()
    for path in _text_files(root):
        relative = path.relative_to(root).as_posix()
        if relative in exempt or any(
            relative == prefix or relative.startswith(prefix + "/")
            for prefix in TEXT_RULE_EXEMPT
        ):
            continue
        try:
            text = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        tolerated = TEXT_PREFIX_TOLERATED.get(relative, ("", ""))[0]
        for line_number, line in enumerate(text.splitlines(), 1):
            for prefix, pattern in patterns.items():
                if prefix == tolerated or pattern.search(line) is None:
                    continue
                findings.append(
                    _finding(
                        root,
                        path,
                        line_number,
                        f"text names excluded prefix {prefix!r}",
                        f"Remove or retarget the {prefix!r} reference.",
                    )
                )
            for match in note_pattern.finditer(line):
                note = match.group()
                findings.append(
                    _finding(
                        root,
                        path,
                        line_number,
                        f"text names omitted release note {note!r}",
                        f"Remove or retarget the {note!r} reference.",
                    )
                )
    return findings


_INLINE_LINK = re.compile(
    r"\[[^\]\n]*\]\(\s*(?:<(?P<bracket>[^>\n]*)>|(?P<bare>[^)\s]+))"
)
_FENCE = re.compile(r"^\s*(?P<marker>`{3,}|~{3,})")
_INLINE_CODE = re.compile(r"(?P<ticks>`+).*?(?P=ticks)", re.DOTALL)


def _without_code(text: str) -> str:
    result: list[str] = []
    fence_character: str | None = None
    fence_length = 0
    for line in text.splitlines(keepends=True):
        fence = _FENCE.match(line)
        if fence_character is not None:
            if (
                fence is not None
                and fence.group("marker")[0] == fence_character
                and len(fence.group("marker")) >= fence_length
            ):
                fence_character = None
                fence_length = 0
            result.append("\n" if line.endswith("\n") else "")
            continue
        if fence is not None:
            marker = fence.group("marker")
            fence_character = marker[0]
            fence_length = len(marker)
            result.append("\n" if line.endswith("\n") else "")
            continue
        result.append(line)
    # The budget test's stripper, keeping a span's newlines so line numbers hold.
    return _INLINE_CODE.sub(lambda match: "\n" * match.group(0).count("\n"), "".join(result))


def _markdown_files(root: Path) -> tuple[Path, ...]:
    paths: list[Path] = []
    for path in root.rglob("*.md"):
        relative_path = path.relative_to(root)
        if (
            not path.is_file()
            or any(part in _SKIP_DIRECTORIES for part in relative_path.parts)
            or relative_path.is_relative_to(Path(".claude/worktrees"))
        ):
            continue
        relative = relative_path.as_posix()
        if is_excluded(relative):
            continue
        paths.append(path)
    return tuple(sorted(paths))


def rule_links(root: Path) -> list[Finding]:
    """Find inline Markdown links from kept documents into excluded paths."""

    findings: list[Finding] = []
    for path in _markdown_files(root):
        text = _without_code(path.read_text(encoding="utf-8"))
        for line_number, line in enumerate(text.splitlines(), 1):
            for match in _INLINE_LINK.finditer(line):
                target = match.group("bracket") or match.group("bare")
                parsed = urlsplit(target)
                if not target or target.startswith(("#", "//")) or parsed.scheme:
                    continue
                target_path = unquote(parsed.path)
                if not target_path:
                    continue
                resolved = (path.parent / target_path).resolve()
                try:
                    relative = resolved.relative_to(root.resolve()).as_posix()
                except ValueError:
                    continue
                if not is_excluded(relative):
                    continue
                findings.append(
                    _finding(
                        root,
                        path,
                        line_number,
                        f"inline link resolves to excluded path {relative!r}",
                        "Remove the link or replace it with backticked text kept by the export.",
                    )
                )
    return findings


def _python_files(root: Path) -> tuple[Path, ...]:
    paths: list[Path] = []
    for directory, subdirectories, files in os.walk(root):
        current = Path(directory)
        subdirectories[:] = [
            name
            for name in subdirectories
            if name not in _SKIP_DIRECTORIES
            and not is_excluded((current / name).relative_to(root).as_posix())
        ]
        for name in files:
            path = current / name
            if name.endswith(".py") and not is_excluded(path.relative_to(root).as_posix()):
                paths.append(path)
    return tuple(sorted(paths))


def _imported_names(node: ast.Import | ast.ImportFrom, package: tuple[str, ...]) -> list[str]:
    """Return the module names a statement may load, a relative one resolved."""

    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    base: list[str] = []
    if node.level:
        if node.level - 1 > len(package):
            return []
        base = list(package[: len(package) - (node.level - 1)])
    if node.module:
        base.extend(node.module.split("."))
    if not base:
        return []
    module = ".".join(base)
    return [module, *(f"{module}.{alias.name}" for alias in node.names if alias.name != "*")]


def rule_imports(root: Path) -> list[Finding]:
    """Find kept Python files importing a module the export omits.

    Every ``import`` and ``from`` statement is read, nested and relative ones
    included, and a ``from`` importing an omitted module by name counts. A
    module named only as a string is out of the rule's reach.
    """

    omitted = excluded_modules()
    findings: list[Finding] = []
    for path in _python_files(root):
        try:
            tree = ast.parse(path.read_bytes(), filename=str(path))
        except (SyntaxError, ValueError) as error:
            line = getattr(error, "lineno", None) or 1
            findings.append(
                _finding(
                    root,
                    path,
                    line,
                    "kept Python file does not parse, so its imports are unread",
                    "Fix the file so it parses.",
                )
            )
            continue
        package = path.relative_to(root).parent.parts
        for node in ast.walk(tree):
            if not isinstance(node, ast.Import | ast.ImportFrom):
                continue
            hit = next(
                (
                    module
                    for name in _imported_names(node, package)
                    for module in omitted
                    if name == module or name.startswith(module + ".")
                ),
                None,
            )
            if hit is None:
                continue
            findings.append(
                _finding(
                    root,
                    path,
                    node.lineno,
                    f"import names omitted module {hit!r}",
                    "Import a kept module, or move the code it needs to a kept one.",
                )
            )
    return findings


def findings(root: Path) -> list[Finding]:
    """Return all boundary findings in rule order."""

    all_findings: list[Finding] = []
    all_findings.extend(rule_attributes(root))
    all_findings.extend(rule_archive(root))
    all_findings.extend(rule_held_out(root))
    all_findings.extend(rule_retirements(root))
    all_findings.extend(rule_intake_files(root))
    all_findings.extend(rule_text(root))
    all_findings.extend(rule_links(root))
    all_findings.extend(rule_imports(root))
    return all_findings


def render_findings(items: list[Finding]) -> str:
    """Render findings in the repository's one-line contract shape."""

    return "\n".join(
        f"{item.path}:{item.line}: {item.problem}. Fix: {item.fix}" for item in items
    )


def _git(root: Path, *arguments: str) -> None:
    result = subprocess.run(
        ["git", *arguments], cwd=root, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise AssertionError(f"git {' '.join(arguments)} failed: {result.stderr}")


def _commit_seed(root: Path) -> None:
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Export Boundary Test")
    _git(root, "config", "user.email", "export-boundary@example.test")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "seed")


class CommittedTree(unittest.TestCase):
    def test_release_signers_are_carried(self) -> None:
        path = Path("config/release-signers")
        self.assertTrue((ROOT / path).is_file())
        self.assertFalse(is_excluded(path.as_posix()))
        self.assertFalse(absent_from_export(path, ROOT))

    def test_harness_instruction_files_are_omitted(self) -> None:
        for path in (Path("AGENTS.md"), Path("opencode.json")):
            with self.subTest(path=path):
                self.assertTrue(is_excluded(path.as_posix()))
                self.assertEqual(absent_from_export(path, ROOT), in_export_tree(ROOT))

    def test_lookup_exports_the_synthetic_list_only(self) -> None:
        slice_dir = evalset.SET_ROOT / "slices" / "research-qa-lookup"
        harvest = slice_dir / "harvest.ids"
        synthetic = slice_dir / "synthetic.ids"
        self.assertTrue(is_excluded(harvest.as_posix()))
        self.assertEqual(absent_from_export(harvest, ROOT), in_export_tree(ROOT))
        self.assertFalse(is_excluded(synthetic.as_posix()))
        self.assertTrue((ROOT / synthetic).is_file())

    def test_synthetic_only_slices_export_their_lists_and_cases(self) -> None:
        for category in ("unanswerable", "trap", "poisoned-premise"):
            case_file = evalset.SET_ROOT / "research-qa" / f"synthetic-{category}.jsonl"
            id_list = evalset.SET_ROOT / "slices" / f"research-qa-{category}" / "synthetic.ids"
            for path in (case_file, evalset.held_out_path(case_file), id_list):
                with self.subTest(path=path):
                    self.assertFalse(is_excluded(path.as_posix()))
                    self.assertTrue((ROOT / path).is_file())
        last_mile = evalset.SET_ROOT / "slices" / "pipe-last-mile" / "synthetic.ids"
        self.assertFalse(is_excluded(last_mile.as_posix()))
        self.assertTrue((ROOT / last_mile).is_file())

    def test_committed_attributes(self) -> None:
        items = rule_attributes(ROOT)
        if items:
            self.fail(render_findings(items))

    def test_reference_importer_and_its_tests_are_omitted(self) -> None:
        attributes = (ROOT / ATTRIBUTES_PATH).read_text().splitlines()
        for path in ("tools/references.py", "tests/test_references_tool.py"):
            with self.subTest(path=path):
                self.assertIn(path, EXCLUDED_PREFIXES)
                self.assertTrue(is_excluded(path))
                if not in_export_tree(ROOT):
                    self.assertIn(f"{path} export-ignore", attributes)

    def test_discovery_exports_cases_and_ids_without_documents(self) -> None:
        documents = evalset.SET_ROOT / "build-gates" / "discovery-50"
        self.assertIn(documents.as_posix(), EXCLUDED_PREFIXES)
        self.assertTrue(is_excluded((documents / "discovery-001.pdf").as_posix()))
        self.assertFalse(is_excluded(documents.with_suffix(".jsonl").as_posix()))
        self.assertFalse(is_excluded((evalset.SET_ROOT / "slices" / "discovery-50" / "sample.ids").as_posix()))
        marks = documents.with_suffix(".marks.jsonl")
        transcriptions = documents.with_suffix(".transcriptions.jsonl")
        self.assertFalse(is_excluded(marks.as_posix()))
        self.assertTrue(is_excluded(transcriptions.as_posix()))
        attributes = (ROOT / ATTRIBUTES_PATH).read_text().splitlines()
        self.assertIn(f"{documents.as_posix()}/ export-ignore", attributes)
        self.assertIn(f"{transcriptions.as_posix()} export-ignore", attributes)
        self.assertNotIn(f"{marks.as_posix()} export-ignore", attributes)

    def test_committed_archive(self) -> None:
        if in_export_tree(ROOT):
            self.skipTest("an exported tree has no Git history to archive")
        items = rule_archive(ROOT)
        if items:
            self.fail(render_findings(items))

    def test_exported_tree_has_no_omitted_notes(self) -> None:
        if in_export_tree(ROOT):
            notes = sorted(
                path.relative_to(ROOT).as_posix() for path in (ROOT / RELEASE_NOTES).glob("*")
            )
            self.assertEqual([note for note in notes if is_excluded(note)], [])

    def test_committed_held_out_sidecars(self) -> None:
        items = rule_held_out(ROOT)
        if items:
            self.fail(render_findings(items))

    def test_committed_retirement_sidecars(self) -> None:
        items = rule_retirements(ROOT)
        if items:
            self.fail(render_findings(items))

    def test_committed_intake_files(self) -> None:
        items = rule_intake_files(ROOT)
        if items:
            self.fail(render_findings(items))

    def test_committed_text(self) -> None:
        items = rule_text(ROOT)
        if items:
            self.fail(render_findings(items))

    def test_each_tolerated_prefix_is_still_named_by_its_file(self) -> None:
        for relative, (prefix, _) in TEXT_PREFIX_TOLERATED.items():
            with self.subTest(path=relative):
                text = (ROOT / relative).read_text(encoding="utf-8")
                self.assertIn(prefix, EXCLUDED_PREFIXES)
                self.assertIsNotNone(text_pattern(ROOT, prefix).search(text))

    def test_committed_links(self) -> None:
        items = rule_links(ROOT)
        if items:
            self.fail(render_findings(items))

    def test_committed_imports(self) -> None:
        items = rule_imports(ROOT)
        if items:
            self.fail(render_findings(items))


class SeededTrees(unittest.TestCase):
    def test_held_out_sidecar_beside_excluded_case_file_is_reported(self) -> None:
        excluded_case = evalset.SET_ROOT / "fictional" / "excluded.jsonl"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            case_path = root / excluded_case
            case_path.parent.mkdir(parents=True)
            case_path.write_text('{"id":"fictional-case"}\n', encoding="utf-8")
            sidecar = evalset.held_out_path(case_path)
            sidecar.write_text("fictional-case\n", encoding="utf-8")
            kept_case = root / evalset.SET_ROOT / "fictional" / "cases.jsonl"
            kept_case.write_text('{"id":"fictional-kept-case"}\n', encoding="utf-8")
            evalset.held_out_path(kept_case).write_text("fictional-kept-case\n", encoding="utf-8")
            with patch("tools.exportboundary.EXCLUDED_PREFIXES", (*EXCLUDED_PREFIXES, excluded_case.as_posix())):
                items = rule_held_out(root)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].path, evalset.held_out_path(excluded_case))
        self.assertEqual(items[0].line, 0)
        self.assertIn(excluded_case.as_posix(), items[0].problem)
        self.assertIn("EXCLUDED_PREFIXES", items[0].fix)
        self.assertIn(".gitattributes", items[0].fix)

    def test_retirement_sidecar_beside_excluded_case_file_is_reported(self) -> None:
        suite = evalset.SET_ROOT / "research-qa"
        excluded_case = suite / "fictional-excluded.jsonl"
        kept_case = suite / "fictional-kept.jsonl"
        sidecar = retirements.path_for(excluded_case)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / suite).mkdir(parents=True)
            for case_path, case_id in ((excluded_case, "research-qa-901"), (kept_case, "research-qa-902")):
                (root / case_path).write_text(f'{{"id":"{case_id}"}}\n', encoding="utf-8")
                record = retirements.Retirement(case_id, "2089-01-02", "Fictitious retirement reason.")
                (root / retirements.path_for(case_path)).write_text(retirements.serialize(record), encoding="utf-8")
            exclusions = (*EXCLUDED_PREFIXES, excluded_case.as_posix())
            with patch("tools.exportboundary.EXCLUDED_PREFIXES", exclusions):
                items = rule_retirements(root)
            with patch("tools.exportboundary.EXCLUDED_PREFIXES", (*exclusions, sidecar.as_posix())):
                self.assertEqual(rule_retirements(root), [])

        self.assertEqual(items, [Finding(
            sidecar,
            0,
            f"retirement record beside excluded case file {excluded_case.as_posix()!r} is kept",
            f"Add {sidecar.as_posix()} to EXCLUDED_PREFIXES and its export-ignore line to .gitattributes "
            "in the commit that writes the record.",
        )])

    def test_intake_files_are_reported_until_listed(self) -> None:
        intake_files = {
            evalset.SET_ROOT.parent / version / filename: problem
            for version in ("eval-v901", "eval-v903")
            for filename, problem in (
                ("research-qa/candidates.jsonl", "candidates case file is kept in the export"),
                ("judgments/queries.jsonl", "judgments queries file is kept in the export"),
                ("judgments/followups.jsonl", "judgments follow-ups file is kept in the export"),
                ("slices/fictitious-slice/candidates.ids", "candidate slice list is kept in the export"),
                ("research-qa/signoffs.jsonl", "sign-offs file is kept in the export"),
            )
        }
        for name in ("fictitious-slice", "another-slice"):
            intake_files[Path("eval/reference") / name / "candidates.json"] = "candidate reference is kept in the export"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for relative in intake_files:
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('{"id":"fictional-reviewed-question"}\n', encoding="utf-8")
            items = rule_intake_files(root)
            self.assertEqual(len(items), len(intake_files))
            self.assertEqual({item.path: item.problem for item in items}, intake_files)
            for item in items:
                prefix = item.path.as_posix()
                self.assertEqual(item.line, 0)
                self.assertIn(f"{prefix!r} to EXCLUDED_PREFIXES in tools/exportboundary.py", item.fix)
                self.assertIn(f"{prefix} export-ignore to .gitattributes", item.fix)
                self.assertIn("in the commit that writes the file", item.fix)
            excluded = (*EXCLUDED_PREFIXES, *(path.as_posix() for path in intake_files))
            with patch("tools.exportboundary.EXCLUDED_PREFIXES", excluded):
                self.assertEqual(rule_intake_files(root), [])

    def test_attributes_reports_missing_and_stray_lines(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ATTRIBUTES_PATH).write_text(
                "docs/1-plans/ export-ignore\nunknown export-ignore\n",
                encoding="utf-8",
            )
            items = rule_attributes(root)
        self.assertEqual(items[0].path, ATTRIBUTES_PATH)
        self.assertEqual(items[0].line, 3)
        self.assertIn("Add .scratch/ export-ignore", items[0].fix)
        self.assertEqual(items[-1].line, 2)
        self.assertIn("tools/exportboundary.py", items[-1].fix)

    def test_attributes_reports_existing_file_with_directory_shape(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "CLAUDE.md").write_text("development\n", encoding="utf-8")
            (root / ATTRIBUTES_PATH).write_text(
                "CLAUDE.md/ export-ignore\n", encoding="utf-8"
            )
            items = rule_attributes(root)
        shape_findings = [item for item in items if "wrong path shape" in item.problem]
        self.assertEqual(len(shape_findings), 1)
        self.assertEqual(shape_findings[0].path, ATTRIBUTES_PATH)
        self.assertEqual(shape_findings[0].line, 1)
        self.assertIn("Use CLAUDE.md export-ignore", shape_findings[0].fix)

    def test_attributes_reports_missing_stray_and_misordered_note_patterns(self) -> None:
        prefixes = "".join(f"{prefix} export-ignore\n" for prefix in EXCLUDED_PREFIXES)
        omitted = "".join(f"{pattern} export-ignore\n" for pattern in OMITTED_NOTE_PATTERNS)
        kept = "".join(f"{pattern} -export-ignore\n" for pattern in KEPT_NOTE_PATTERNS)
        stray = f"{RELEASE_NOTES}v99.*.md -export-ignore\n"
        cases = (
            (omitted, "has no -export-ignore line", kept.strip()),
            (kept, "has no export-ignore line", omitted.strip()),
            (omitted + kept + stray, "unknown prefix or pattern", "Remove the stray"),
            (kept + omitted, "out of order", "after all omitted"),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for attributes, problem, fix in cases:
                with self.subTest(problem=problem):
                    (root / ATTRIBUTES_PATH).write_text(prefixes + attributes, encoding="utf-8")
                    items = rule_attributes(root)
                    self.assertEqual(len(items), 1, render_findings(items))
                    self.assertEqual(items[0].path, ATTRIBUTES_PATH)
                    self.assertIn(problem, items[0].problem)
                    self.assertIn(fix, items[0].fix)

    def test_archive_reports_excluded_member(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".scratch").mkdir()
            (root / ".scratch" / "secret.md").write_text("secret\n", encoding="utf-8")
            (root / ".gitattributes").write_text("*.sh text eol=lf\n", encoding="utf-8")
            _commit_seed(root)
            items = rule_archive(root)
        self.assertTrue(items)
        self.assertEqual(items[0].path, Path(".scratch"))
        self.assertEqual(items[0].line, 0)

    def test_archive_reports_directories_with_no_file_beneath_them(self) -> None:
        omitted_file = Path("examples/empty/nested/omitted.txt")
        kept_file = Path("examples/empty-kept/nested/kept.txt")
        empty = Path("examples/empty")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for file in (omitted_file, kept_file):
                path = root / file
                path.parent.mkdir(parents=True)
                path.write_text("A seeded archive file.\n", encoding="utf-8")
            attributes = root / ATTRIBUTES_PATH
            attributes.write_text(f"{omitted_file.as_posix()} export-ignore\n", encoding="utf-8")
            _commit_seed(root)

            items = rule_archive(root)
            self.assertEqual([item.path for item in items], [empty, omitted_file.parent])
            for item in items:
                self.assertEqual(item.line, 0)
                self.assertIn(f"directory {item.path.as_posix()!r}", item.problem)
                self.assertIn("kept in the Git archive with no file beneath it", item.problem)
                self.assertIn(".gitattributes and tools/exportboundary.py", item.fix)
                self.assertIn("or keep a file in it", item.fix)

            attributes.write_text(f"{empty.as_posix()}/ export-ignore\n", encoding="utf-8")
            self.assertEqual(rule_archive(root), [])

    def test_archive_reports_omitted_and_missing_kept_notes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / RELEASE_NOTES).mkdir(parents=True)
            omitted = Path(RELEASE_NOTES) / "v0.3.701.md"
            kept = Path(RELEASE_NOTES) / "v0.3.0.md"
            for note in (omitted, kept):
                (root / note).write_text("A seeded release note.\n", encoding="utf-8")
            attributes = root / ATTRIBUTES_PATH
            attributes.write_text("*.sh text eol=lf\n", encoding="utf-8")
            _commit_seed(root)

            items = rule_archive(root)
            self.assertEqual([item.path for item in items], [omitted])
            self.assertIn("is present", items[0].problem)

            omit_lines = "".join(f"{pattern} export-ignore\n" for pattern in OMITTED_NOTE_PATTERNS)
            attributes.write_text(omit_lines, encoding="utf-8")
            items = rule_archive(root)
            self.assertEqual([item.path for item in items], [kept, Path("docs"), Path(RELEASE_NOTES)])
            self.assertIn("is missing", items[0].problem)
            self.assertIn("-export-ignore", items[0].fix)
            for item in items[1:]:
                self.assertIn("kept in the Git archive with no file beneath it", item.problem)

            keep_lines = "".join(f"{pattern} -export-ignore\n" for pattern in KEPT_NOTE_PATTERNS)
            attributes.write_text(omit_lines + keep_lines, encoding="utf-8")
            (root / RELEASE_NOTES / "v99.0.0.md").write_text("An uncommitted note.\n", encoding="utf-8")
            self.assertEqual(rule_archive(root), [])

    def test_text_reports_excluded_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "gideon" / "source.py"
            path.parent.mkdir()
            path.write_text("docs/1-plans/F_example\nscratchpad\n", encoding="utf-8")
            excluded = root / "tools" / "tracker.py"
            excluded.parent.mkdir()
            excluded.write_text("docs/1-plans/ignored\n", encoding="utf-8")
            exempt = root / "tools" / "pinwatch" / "paths.py"
            exempt.parent.mkdir()
            exempt.write_text("docs/agents/tooling.md\n", encoding="utf-8")
            boundary = root / "tools" / "exportboundary.py"
            boundary.write_text("docs/1-plans/ignored\n", encoding="utf-8")
            sibling = exempt.with_name("reader.py")
            sibling.write_text("docs/agents/tooling.md\n", encoding="utf-8")
            items = rule_text(root)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].path, Path("gideon/source.py"))
        self.assertEqual(items[0].line, 1)
        self.assertIn("Remove or retarget", items[0].fix)
        self.assertEqual(items[1].path, Path("tools/pinwatch/reader.py"))
        self.assertEqual(items[1].line, 1)

    def test_research_note_allowlist_exempts_only_the_named_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            listed_name = "gideon/api/listed-research-note.py"
            listed = root / listed_name
            listed.parent.mkdir(parents=True)
            listed.write_text("docs/research/example.md\n", encoding="utf-8")
            sibling = listed.with_name("sibling-research-note.py")
            sibling.write_text("docs/research/example.md\n", encoding="utf-8")
            items = rule_text(root, exempt=(listed_name,))
        self.assertEqual(
            [item.path for item in items],
            [Path("gideon/api/sibling-research-note.py")],
        )

    def test_text_reports_omitted_note_path(self) -> None:
        note = f"{RELEASE_NOTES}v0.3.701.md"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "gideon" / "source.py"
            path.parent.mkdir()
            path.write_text(f'NOTE = "{note}"\n', encoding="utf-8")
            items = rule_text(root)
        self.assertEqual([(item.path, item.line) for item in items], [(Path("gideon/source.py"), 1)])
        self.assertIn(note, items[0].problem)

    def test_text_reports_excluded_prefix_in_readme(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "README.md").write_text(
                "The tracker is .scratch/, committed despite the name.\n"
                "See README.dev.md for the private half.\n"
                "Nothing here names an omitted path.\n",
                encoding="utf-8",
            )
            items = rule_text(root)
        self.assertEqual(
            [(item.path.as_posix(), item.line) for item in items],
            [("README.md", 1), ("README.md", 2)],
        )
        self.assertIn(".scratch", items[0].problem)
        self.assertIn("README.dev.md", items[1].problem)

    def test_links_reports_excluded_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "docs" / "kept.md"
            path.parent.mkdir()
            path.write_text("[secret](../.scratch/secret.md)\n", encoding="utf-8")
            items = rule_links(root)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].path, Path("docs/kept.md"))
        self.assertEqual(items[0].line, 1)
        self.assertIn("backticked text", items[0].fix)

    def test_links_reports_omitted_note_target(self) -> None:
        note = f"{RELEASE_NOTES}v0.3.701.md"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "kept.md").write_text(f"[Patch note]({note})\n", encoding="utf-8")
            items = rule_links(root)
        self.assertEqual([(item.path, item.line) for item in items], [(Path("kept.md"), 1)])
        self.assertIn(note, items[0].problem)

    def test_imports_report_omitted_modules(self) -> None:
        sources = {
            "gideon/absolute.py": "import json\nfrom tools.judgments import kit\n",
            "gideon/dotted.py": "import tools.tracker\n",
            "gideon/nested.py": "def load():\n    from tools.signoffs import x\n    return x\n",
            "tools/synthetic/draft.py": "from ..judgments import kit\n",
            "tools/by_name.py": "from tools import tracker\n",
            "tools/relative.py": "from . import judgments\n",
            "tools/kept.py": (
                "# tools.judgments is named here only in a comment\n"
                "from tools.segmenter import draft\n"
                'NAME = "tools.judgments"\n'
            ),
            "tools/judgments/kit.py": "import tools.tracker\n",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for relative, text in sources.items():
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            items = rule_imports(root)
        self.assertEqual(
            [(item.path.as_posix(), item.line) for item in items],
            [
                ("gideon/absolute.py", 2),
                ("gideon/dotted.py", 1),
                ("gideon/nested.py", 2),
                ("tools/by_name.py", 1),
                ("tools/relative.py", 1),
                ("tools/synthetic/draft.py", 1),
            ],
        )
        self.assertIn("'tools.judgments'", items[0].problem)
        self.assertIn("'tools.tracker'", items[3].problem)
        self.assertIn("Import a kept module", items[0].fix)

    def test_imports_report_an_unparsed_kept_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "gideon" / "broken.py"
            path.parent.mkdir()
            path.write_text("import json\ndef broken(:\n", encoding="utf-8")
            items = rule_imports(root)
        self.assertEqual([(item.path, item.line) for item in items], [(Path("gideon/broken.py"), 2)])
        self.assertIn("does not parse", items[0].problem)


class HelperContracts(unittest.TestCase):
    def test_release_note_paths_follow_the_export_patterns(self) -> None:
        cases = (
            ("v0.2.1", True),
            ("v0.3.12", True),
            ("v0.3.202", True),
            ("v0.2.0", False),
            ("v0.3.0", False),
            ("v0.4.0", False),
            ("v0.4.18", False),
            ("v0.10.0", False),
            ("v0.30.1", False),
        )
        pattern = omitted_note_text_pattern()
        for version, omitted in cases:
            with self.subTest(version=version):
                note = f"{RELEASE_NOTES}{version}.md"
                self.assertEqual(is_excluded(note), omitted)
                self.assertEqual(pattern.findall(f"See {note}."), [note] if omitted else [])

        template = f"{RELEASE_NOTES}TEMPLATE.md"
        self.assertTrue(is_excluded(template))
        self.assertIsNotNone(text_pattern(ROOT, template).search(template))
        self.assertIsNone(pattern.search(template))

    def test_excluded_modules_follow_the_list_spelling(self) -> None:
        names = excluded_modules()
        self.assertIn("tools.judgments", names)
        self.assertIn("tools.tracker", names)
        self.assertIn("tests.test_archi", names)
        self.assertNotIn("CLAUDE", names)
        self.assertFalse(any(name.startswith(("docs.1", "eval.sets")) for name in names))
        with patch(
            "tools.exportboundary.EXCLUDED_PREFIXES",
            ("tools/fictional", "tools/fictional_file.py", "docs/not-a-module", "README.dev.md"),
        ):
            self.assertEqual(excluded_modules(), ("tools.fictional", "tools.fictional_file"))

    def test_file_prefix_shape(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "CLAUDE.md").write_text("development\n", encoding="utf-8")
            (root / "docs" / "agents").mkdir(parents=True)
            self.assertTrue(is_file_prefix(root, "CLAUDE.md"))
            self.assertFalse(is_file_prefix(root, "docs/agents"))
            self.assertFalse(is_file_prefix(root, "missing"))

    def test_absent_from_export_contract(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertTrue(absent_from_export(".scratch/missing.md", root))
            (root / ".scratch").mkdir()
            self.assertFalse(absent_from_export(".scratch", root))
            self.assertFalse(absent_from_export("gideon/missing.py", root))

    def test_export_tree_detection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / EXCLUDED_PREFIXES[0]).mkdir()
            self.assertFalse(in_export_tree(root))
            empty = root / "empty"
            empty.mkdir()
            self.assertTrue(in_export_tree(empty))
        self.assertEqual(in_export_tree(ROOT), not (ROOT / ".scratch").exists())


if __name__ == "__main__":
    unittest.main()
