"""Contract checks for the filtered export boundary and its text exemptions.

The research-note citation allowlist exempts only named source files, and each
file leaves it when its comments no longer cite excluded research notes.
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
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from gideon.evaluation import evalset
from tools.exportboundary import (
    EXCLUDED_PREFIXES,
    absent_from_export,
    excluded_modules,
    in_export_tree,
    is_excluded,
    is_file_prefix,
    text_pattern,
)

ROOT = Path(__file__).resolve().parent.parent
ATTRIBUTES_PATH = Path(".gitattributes")
# The list itself and the pin watch's paths module, which names excluded paths.
TEXT_RULE_EXEMPT = (
    "tools/exportboundary.py",
    "tools/pinwatch/paths.py",
)
# Files whose comments cite research notes, each leaving when reworded; none
# is left, and the seeded case holds the mechanism.
RESEARCH_NOTE_TEXT_EXEMPT: tuple[str, ...] = ()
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


def _attribute_entries(text: str) -> tuple[tuple[int, str, bool], ...]:
    entries: list[tuple[int, str, bool]] = []
    for line_number, line in enumerate(text.splitlines(), 1):
        fields = line.split()
        if "export-ignore" in fields and fields.index("export-ignore") > 0:
            raw_prefix = fields[0]
            entries.append((line_number, raw_prefix.rstrip("/"), raw_prefix.endswith("/")))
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
                "Create .gitattributes with one export-ignore line per prefix.",
            )
        ]
    entries = _attribute_entries(text)
    mirrored = {prefix for _line, prefix, _has_trailing_slash in entries}
    allowed = set(EXCLUDED_PREFIXES)
    findings: list[Finding] = []
    for prefix in EXCLUDED_PREFIXES:
        if prefix in mirrored:
            continue
        line = len(text.splitlines()) + 1
        rendered = prefix if is_file_prefix(root, prefix) else prefix + "/"
        findings.append(
            _finding(
                root,
                path,
                line,
                f"excluded prefix {prefix!r} has no export-ignore line",
                f"Add {rendered} export-ignore to .gitattributes.",
            )
        )
    for line, prefix, has_trailing_slash in entries:
        if prefix not in allowed or not (root / prefix).exists():
            continue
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
    for line, prefix, _has_trailing_slash in entries:
        if prefix in allowed:
            continue
        findings.append(
            _finding(
                root,
                path,
                line,
                f"export-ignore line names unknown prefix {prefix!r}",
                "Remove the stray export-ignore line or add the prefix to tools/exportboundary.py.",
            )
        )
    return findings


def rule_archive(root: Path) -> list[Finding]:
    """Find excluded members emitted by Git's worktree-attribute archive."""

    command = ["git", "archive", "--worktree-attributes", "--format=tar", "HEAD"]
    result = subprocess.run(command, cwd=root, capture_output=True, check=False)
    if result.returncode != 0:
        return [
            _finding(
                root,
                root / ".git",
                0,
                f"git archive refused with exit code {result.returncode}",
                "Run git archive --worktree-attributes --format=tar HEAD from the repository root.",
            )
        ]
    findings: list[Finding] = []
    with tarfile.open(fileobj=BytesIO(result.stdout), mode="r:") as archive:
        for member in archive.getmembers():
            if is_excluded(member.name):
                findings.append(
                    _finding(
                        root,
                        root / member.name,
                        0,
                        f"excluded path {member.name!r} is present in the Git archive",
                        "Add the excluded prefix's export-ignore line to .gitattributes.",
                    )
                )
    return findings


def rule_held_out(root: Path) -> list[Finding]:
    """Find kept held-out sidecars whose case files are excluded."""

    findings: list[Finding] = []
    for path in sorted((root / evalset.SET_ROOT).rglob(f"*{evalset.HELD_OUT_SUFFIX}")):
        if not path.is_file():
            continue
        case_path = path.with_name(path.name.removesuffix(evalset.HELD_OUT_SUFFIX) + ".jsonl")
        case_relative = case_path.relative_to(root).as_posix()
        relative = path.relative_to(root).as_posix()
        if is_excluded(case_relative) and not is_excluded(relative):
            findings.append(
                _finding(
                    root,
                    path,
                    0,
                    f"held-out list beside excluded case file {case_relative!r} is kept",
                    f"Add {relative} to EXCLUDED_PREFIXES and its export-ignore line to .gitattributes in the commit that writes the list.",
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
    note citation allowlist is the rule's only other tolerance.
    """

    findings: list[Finding] = []
    patterns = {prefix: text_pattern(root, prefix) for prefix in EXCLUDED_PREFIXES}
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
        for line_number, line in enumerate(text.splitlines(), 1):
            for prefix, pattern in patterns.items():
                if pattern.search(line) is None:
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


class CommittedTree(unittest.TestCase):
    def test_release_signers_are_carried(self) -> None:
        path = Path("config/release-signers")
        self.assertTrue((ROOT / path).is_file())
        self.assertFalse(is_excluded(path.as_posix()))
        self.assertFalse(absent_from_export(path, ROOT))

    def test_lookup_exports_the_synthetic_list_only(self) -> None:
        slice_dir = evalset.SET_ROOT / "slices" / "research-qa-lookup"
        harvest = slice_dir / "harvest.ids"
        synthetic = slice_dir / "synthetic.ids"
        self.assertTrue(is_excluded(harvest.as_posix()))
        self.assertEqual(absent_from_export(harvest, ROOT), in_export_tree(ROOT))
        self.assertFalse(is_excluded(synthetic.as_posix()))
        self.assertTrue((ROOT / synthetic).is_file())

    def test_synthetic_only_slices_export_the_cases_slice_and_held_out_list(self) -> None:
        for category in ("unanswerable", "trap", "poisoned-premise"):
            case_file = evalset.SET_ROOT / "research-qa" / f"synthetic-{category}.jsonl"
            id_list = evalset.SET_ROOT / "slices" / f"research-qa-{category}" / "synthetic.ids"
            for path in (case_file, evalset.held_out_path(case_file), id_list):
                with self.subTest(path=path):
                    self.assertFalse(is_excluded(path.as_posix()))
                    self.assertTrue((ROOT / path).is_file())

    def test_committed_attributes(self) -> None:
        items = rule_attributes(ROOT)
        if items:
            self.fail(render_findings(items))

    def test_committed_archive(self) -> None:
        if in_export_tree(ROOT):
            self.skipTest("an exported tree has no Git history to archive")
        items = rule_archive(ROOT)
        if items:
            self.fail(render_findings(items))

    def test_committed_held_out_sidecars(self) -> None:
        items = rule_held_out(ROOT)
        if items:
            self.fail(render_findings(items))

    def test_committed_text(self) -> None:
        items = rule_text(ROOT)
        if items:
            self.fail(render_findings(items))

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

    def test_archive_reports_excluded_member(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".scratch").mkdir()
            (root / ".scratch" / "secret.md").write_text("secret\n", encoding="utf-8")
            (root / ".gitattributes").write_text("*.sh text eol=lf\n", encoding="utf-8")
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.name", "Export Boundary Test")
            _git(root, "config", "user.email", "export-boundary@example.test")
            _git(root, "add", ".")
            _git(root, "commit", "-m", "seed")
            items = rule_archive(root)
        self.assertTrue(items)
        self.assertEqual(items[0].path, Path(".scratch"))
        self.assertEqual(items[0].line, 0)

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
