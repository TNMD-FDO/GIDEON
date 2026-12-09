"""Account for literal product commands and check how fixes render."""

import argparse
import ast
import re
import unittest
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path

import test_apply
import test_index_reseed
from forms_harness import LONG_FORM, PLAIN_COMMAND_PREFIXES

from gideon.cli import build_parser
from gideon.host import derivedstores, report

ROOT = Path(__file__).resolve().parent.parent
SOURCE_ROOTS = ("gideon", "tools")
REPORT_MODULE = "gideon/host/report.py"
ENTRIES = {
    "gideon/egress/__main__.py": "an egress service source: its refusals print inside its container, where no run was invoked",
    "gideon/egress/settings.py": "an egress service source: its refusals print inside its container, where no run was invoked",
    "gideon/host/gpus.py": "the GPU record's own text names the command that wrote it",
    "gideon/host/grafana.py": "the test alert's summary names the command that sent it",
    "gideon/host/nogpu.py": "the mode marker's own text names the declaring command",
    "gideon/host/render/grafana.py": "the page email tells an operator on the box what to run",
    "gideon/host/render/systemd.py": "the unit's ExecStart runs the long form from its WorkingDirectory",
    "gideon/host/render/yamlout.py": "the rendered file's own text names its command",
    "gideon/host/report.py": "the renderer holds the command forms",
    "gideon/host/sessionhook.py": "the standalone hook gives the operator the installed tables-read command",
    "gideon/host/steps/command.py": "the wrapper's own text and its fallback fix name the command",
    "gideon/host/steps/services.py": "the runner wrappers' own text names the command that writes them",
    "gideon/host/steps/site_dirs.py": "the backup keypair's name is the service account's, not a command",
    "gideon/host/uninstall.py": "the run removes the installed wrapper, so its fixes name the long form from the checkout",
    "gideon/worker/settings.py": "a worker source: its refusals print inside the worker's container, where no run was invoked",
    "tools/acceptance/rehearsal.py": "the acceptance VM runs this version probe from its own checkout",
    "tools/mask.py": "the standalone mask imports no product code and directs the operator to a checkout at main",
    "tools/pinwatch/pr.py": "the instructions are part of a pull request read off the box",
}
ROOT_REFUSAL_EXEMPTIONS = {
    "gideon/host/uninstall.py": "the run removes the installed command and tells the operator to use a checkout",
}
_RENDERERS = frozenset({"command", "apply_fix", "root_fix"})
_APPLY_COMMAND = rf"(?:(?:sudo )?{LONG_FORM.pattern} |gideon )apply"
_APPLY_SENTENCE = re.compile(rf"\bRun {_APPLY_COMMAND}, then retry(?:\.|$)")
_LITERAL_APPLY = re.compile(_APPLY_COMMAND)
_ROOT_WORDING = "as root, for example with sudo"
_ROOT_PROBLEM = re.compile(
    r"\b(?:root is required|root privileges are required|must run as root|require root privileges)\b",
    re.IGNORECASE,
)

type Sources = Mapping[str, ast.Module]


def _text_nodes(tree: ast.Module) -> Iterator[ast.Constant | ast.JoinedStr]:
    ignored = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            # The literal pieces will be read together as one f-string.
            ignored.update(id(value) for value in node.values if isinstance(value, ast.Constant))
            yield node
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in ignored:
            yield node


def _text(node: ast.AST, formatted: Callable[[ast.expr], str] | None = None) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if not isinstance(node, ast.JoinedStr):
        return ""
    pieces: list[str] = []
    for value in node.values:
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            pieces.append(value.value)
        elif isinstance(value, ast.FormattedValue):
            pieces.append(formatted(value.value) if formatted is not None else "\0")
    return "".join(pieces)


def _report_imports(tree: ast.Module) -> dict[str, str]:
    return {
        name.asname or name.name: name.name
        for statement in tree.body
        if isinstance(statement, ast.ImportFrom) and statement.module == "gideon.host.report"
        for name in statement.names
        if name.name in _RENDERERS
    }


def _report_call_name(call: ast.Call, imports: Mapping[str, str] | None = None) -> str | None:
    func = call.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "report":
        return func.attr
    if isinstance(func, ast.Name) and imports is not None:
        return imports.get(func.id)
    return None


def _return_values(nodes: Iterable[ast.AST]) -> Iterator[ast.expr | None]:
    for node in nodes:
        if isinstance(node, ast.Return):
            yield node.value
        elif isinstance(node, (ast.stmt, ast.ExceptHandler, ast.match_case)) and not isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            yield from _return_values(ast.iter_child_nodes(node))


def _forwarding_helpers(tree: ast.Module, returns_fix: Callable[[ast.expr], bool]) -> set[str]:
    helpers: set[str] = set()
    for statement in tree.body:
        if not isinstance(statement, ast.FunctionDef):
            continue
        returned = tuple(_return_values(statement.body))
        if returned and all(value is not None and returns_fix(value) for value in returned):
            helpers.add(statement.name)
    return helpers


def _calls_helper(node: ast.expr, helpers: set[str]) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in helpers


class _ImportTimeCommands(ast.NodeVisitor):
    def __init__(self, imports: Mapping[str, str]) -> None:
        self.imports = imports
        self.lines: list[int] = []

    def visit_Call(self, node: ast.Call) -> None:
        if _report_call_name(node, self.imports) in _RENDERERS:
            self.lines.append(node.lineno)
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for expression in (
            *node.decorator_list,
            *node.args.defaults,
            *node.args.kw_defaults,
        ):
            if expression is not None:
                self.visit(expression)
        for argument in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            if argument.annotation is not None:
                self.visit(argument.annotation)
        if node.args.vararg is not None and node.args.vararg.annotation is not None:
            self.visit(node.args.vararg.annotation)
        if node.args.kwarg is not None and node.args.kwarg.annotation is not None:
            self.visit(node.args.kwarg.annotation)
        if node.returns is not None:
            self.visit(node.returns)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for expression in (*node.args.defaults, *node.args.kw_defaults):
            if expression is not None:
                self.visit(expression)


def _literal_command_findings(
    sources: Sources, entries: Mapping[str, str], bare_form: re.Pattern[str],
) -> list[str]:
    found = {
        path for path, tree in sources.items()
        if any(LONG_FORM.search(value) or bare_form.search(value)
               for value in map(_text, _text_nodes(tree)))
    }
    return [
        f"{path}: render the command through the report module or add an entry explaining why the text stands"
        for path in sorted(found - entries.keys())
    ] + [
        f"{path}: delete the entry once the module names no literal command"
        for path in sorted(entries.keys() - found)
    ]


def _import_time_findings(sources: Sources) -> list[str]:
    findings: list[str] = []
    for path, tree in sources.items():
        visitor = _ImportTimeCommands(_report_imports(tree))
        visitor.visit(tree)
        findings.extend(f"{path}:{line}: build the text in a function" for line in visitor.lines)
    return findings


def _apply_sentence_lines(tree: ast.Module) -> Iterator[int]:
    imports = _report_imports(tree)

    def renders_apply(node: ast.expr) -> bool:
        if not isinstance(node, ast.Call) or _report_call_name(node, imports) != "command":
            return False
        if node.args:
            return _text(node.args[0]) == "apply"
        return any(kw.arg == "path" and _text(kw.value) == "apply" for kw in node.keywords)

    helpers = _forwarding_helpers(tree, renders_apply)

    def formatted(node: ast.expr) -> str:
        if renders_apply(node) or _calls_helper(node, helpers) or _LITERAL_APPLY.fullmatch(_text(node)):
            return "gideon apply"
        return "\0"

    for node in _text_nodes(tree):
        if _APPLY_SENTENCE.search(_text(node, formatted)):
            yield node.lineno


def _apply_sentence_findings(sources: Sources) -> list[str]:
    return [
        f"{path}:{line}: render the apply sentence through report.apply_fix"
        for path, tree in sources.items() if path != REPORT_MODULE
        for line in _apply_sentence_lines(tree)
    ]


def _root_refusals_without_fix(tree: ast.Module) -> Iterator[int]:
    imports = _report_imports(tree)

    def renders_root_fix(node: ast.expr) -> bool:
        return isinstance(node, ast.Call) and _report_call_name(node, imports) == "root_fix"

    helpers = _forwarding_helpers(tree, renders_root_fix)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        arguments = (*node.args, *(kw.value for kw in node.keywords))
        if any(_ROOT_PROBLEM.search(_text(arg)) for arg in arguments) and not any(
            renders_root_fix(arg) or _calls_helper(arg, helpers) for arg in arguments
        ):
            yield node.lineno


def _root_sentence_findings(sources: Sources, exemptions: Mapping[str, str]) -> list[str]:
    findings: list[str] = []
    used_exemptions: set[str] = set()
    for path, tree in sources.items():
        if path == REPORT_MODULE:
            continue
        findings.extend(
            f"{path}:{node.lineno}: render the root sentence through report.root_fix"
            for node in _text_nodes(tree) if _ROOT_WORDING in _text(node)
        )
        if not path.startswith("gideon/"):
            continue
        for line in _root_refusals_without_fix(tree):
            if path in exemptions:
                used_exemptions.add(path)
            else:
                findings.append(f"{path}:{line}: pass report.root_fix to this root refusal")
    findings.extend(
        f"{path}: delete the root-refusal exemption once the module uses report.root_fix"
        for path in sorted(exemptions.keys() - used_exemptions)
    )
    return findings


def _sudo_false_findings(sources: Sources) -> list[str]:
    findings: list[str] = []
    for path, tree in sources.items():
        if path == REPORT_MODULE:
            continue
        imports = _report_imports(tree)
        findings.extend(
            f"{path}:{node.lineno}: reserve sudo=False for report.root_fix"
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and _report_call_name(node, imports) == "command"
            and any(kw.arg == "sudo" and isinstance(kw.value, ast.Constant) and kw.value.value is False
                    for kw in node.keywords)
        )
    return findings


class CommandForms(unittest.TestCase):
    sources: Sources
    bare_form: re.Pattern[str]

    @classmethod
    def setUpClass(cls) -> None:
        cls.sources = {
            path.relative_to(ROOT).as_posix(): ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for root in SOURCE_ROOTS
            for path in sorted((ROOT / root).rglob("*.py"))
        }
        subparsers = [
            action for action in build_parser()._actions if isinstance(action, argparse._SubParsersAction)
        ]
        assert len(subparsers) == 1
        words = sorted(subparsers[0].choices, key=len, reverse=True)
        cls.bare_form = re.compile(r"\bgideon (?:" + "|".join(map(re.escape, words)) + r")\b")

    def test_entries_name_no_ticket(self) -> None:
        findings = [
            f"{path}: {reason}"
            for path, reason in (*ENTRIES.items(), *ROOT_REFUSAL_EXEMPTIONS.items())
            if "ticket" in reason.lower()
        ]
        self.assertFalse(findings, "\n".join(findings))

    def test_import_time_check_covers_class_bodies_and_defaults(self) -> None:
        path = "tools/fictitious.py"
        source = (
            "fix = report.command('apply')\n"
            "class Example:\n"
            "    fix = report.apply_fix()\n"
            "    def method(self, fix=report.root_fix('install')):\n"
            "        return report.command('upgrade')\n"
            "def deferred():\n"
            "    return report.command('models pull')\n"
            "name = report.command_name('apply')\n"
        )
        self.assertEqual(
            _import_time_findings({path: ast.parse(source)}),
            [f"{path}:{line}: build the text in a function" for line in (1, 3, 4)],
        )
        corrected = ast.parse(
            "def fix():\n"
            "    return report.command('apply')\n"
            "class Example:\n"
            "    def fix(self):\n"
            "        return report.apply_fix()\n"
            "    def method(self):\n"
            "        return report.root_fix('install')\n"
        )
        self.assertEqual(_import_time_findings({path: corrected}), [])

    def test_import_time_check_follows_directly_imported_renderers(self) -> None:
        path = "tools/fictitious.py"
        source = ast.parse(
            "from gideon.host.report import apply_fix, root_fix as fix_for_root\n"
            "FIX = apply_fix()\n"
            "ROOT_FIX = fix_for_root('status')\n"
        )
        self.assertEqual(
            _import_time_findings({path: source}),
            [f"{path}:{line}: build the text in a function" for line in (2, 3)],
        )
        corrected = ast.parse(
            "from gideon.host.report import apply_fix\n"
            "def fix():\n"
            "    return apply_fix()\n"
        )
        self.assertEqual(_import_time_findings({path: corrected}), [])

    def test_literal_command_check_catches_both_long_spellings_under_tools(self) -> None:
        path = "tools/fictitious.py"
        corrected = ast.parse("def fix():\n    return f\"Run {report.command('--version')}.\"")
        for prefix in ("python3 -m gideon", "python3 -B -m gideon"):
            with self.subTest(prefix=prefix):
                source = ast.parse(f"def fix():\n    return 'Run sudo {prefix} --version.'")
                self.assertEqual(
                    _literal_command_findings({path: source}, {}, self.bare_form),
                    [f"{path}: render the command through the report module or add an entry explaining why the text stands"],
                )
                self.assertEqual(_literal_command_findings({path: corrected}, {}, self.bare_form), [])
        self.assertEqual(
            _literal_command_findings({path: corrected}, {path: "a guest probe"}, self.bare_form),
            [f"{path}: delete the entry once the module names no literal command"],
        )

    def test_apply_sentence_check_reads_rendered_values_and_literal_commands(self) -> None:
        path = "gideon/host/fictitious.py"
        helper = (
            "from gideon.host.report import command\n"
            "def _apply_command():\n"
            "    return command(path='apply')\n"
        )
        for preamble, expression in (
            ("", 'f"Run {report.command(\'apply\')}, then retry. {detail}"'),
            (helper, 'f"Run {_apply_command()}, then retry"'),
            ("", '"Run sudo python3 -m gideon apply, then retry."'),
            ("", '"Run gideon apply, then retry."'),
        ):
            with self.subTest(expression=expression):
                tree = ast.parse(f"{preamble}def fix():\n    return {expression}\n")
                line = preamble.count("\n") + 2
                self.assertEqual(
                    _apply_sentence_findings({path: tree}),
                    [f"{path}:{line}: render the apply sentence through report.apply_fix"],
                )
                corrected = ast.parse(f"{preamble}def fix():\n    return report.apply_fix()\n")
                self.assertEqual(_apply_sentence_findings({path: corrected}), [])

        descriptive = ast.parse(
            '"Run gideon apply, then retry."\n'
            'fix = f"Run {report.command(\'apply\')}, then retry install."\n'
            'fix = f"Run {report.command(\'apply\')} to converge, then retry."\n'
            'fix = f"Run {report.command(\'render\')}, then retry."\n'
            'fix = f"Run {unrelated()}, then retry."\n'
        )
        self.assertEqual(_apply_sentence_findings({path: descriptive}), [])

    def test_root_sentence_check_catches_retired_wording_in_a_private_helper(self) -> None:
        path = "tools/fictitious.py"
        old = ast.parse(
            "def _root_fix():\n"
            '    return f"Run {report.command(\'status\')} as root, for example with sudo."\n'
        )
        self.assertEqual(
            _root_sentence_findings({path: old}, {}),
            [f"{path}:2: render the root sentence through report.root_fix"],
        )
        corrected = ast.parse(
            '"""The old wording was as root, for example with sudo."""\n'
            "def _root_fix():\n"
            '    return report.root_fix("status")\n'
        )
        self.assertEqual(_root_sentence_findings({path: corrected}, {}), [])

    def test_root_refusal_check_requires_the_shared_fix_for_each_problem(self) -> None:
        path = "gideon/host/fictitious.py"
        for problem in (
            "root is required", "root privileges are required",
            "this command must run as root", "generated secrets require root privileges",
        ):
            with self.subTest(problem=problem):
                prefix = f"def check():\n    return Problem(problem={problem!r}, fix="
                old = ast.parse(prefix + '"Ask an administrator to run status.")')
                self.assertEqual(
                    _root_sentence_findings({path: old}, {}),
                    [f"{path}:2: pass report.root_fix to this root refusal"],
                )
                corrected = ast.parse(prefix + 'report.root_fix("status"))')
                self.assertEqual(_root_sentence_findings({path: corrected}, {}), [])

        delegated = ast.parse(
            "def _root_fix(path):\n"
            "    return report.root_fix(path)\n"
            "def run():\n"
            '    return refusal("status", "root is required.", _root_fix("status"))\n'
        )
        self.assertEqual(_root_sentence_findings({path: delegated}, {}), [])

    def test_root_refusal_exemption_must_name_a_current_exception(self) -> None:
        path = "gideon/host/uninstall.py"
        prefix = 'def run():\n    return refusal("uninstall", "root is required.", '
        old = ast.parse(prefix + '"Run from the checkout.")')
        self.assertEqual(_root_sentence_findings({path: old}, ROOT_REFUSAL_EXEMPTIONS), [])
        corrected = ast.parse(prefix + 'report.root_fix("uninstall"))')
        self.assertEqual(
            _root_sentence_findings({path: corrected}, ROOT_REFUSAL_EXEMPTIONS),
            [f"{path}: delete the root-refusal exemption once the module uses report.root_fix"],
        )
        self.assertEqual(_root_sentence_findings({path: corrected}, {}), [])

    def test_sudo_false_check_reserves_the_argument_for_report(self) -> None:
        path = "tools/fictitious.py"
        old = ast.parse('def fix():\n    return report.command("status", sudo=False)\n')
        self.assertEqual(
            _sudo_false_findings({path: old}),
            [f"{path}:2: reserve sudo=False for report.root_fix"],
        )
        self.assertEqual(_sudo_false_findings({REPORT_MODULE: old}), [])
        corrected = ast.parse('def fix():\n    return report.root_fix("status")\n')
        self.assertEqual(_sudo_false_findings({path: corrected}), [])

    def test_literal_command_modules_have_current_entries(self) -> None:
        findings = _literal_command_findings(self.sources, ENTRIES, self.bare_form)
        self.assertFalse(findings, "\n".join(findings))

    def test_command_renderer_is_not_called_at_import(self) -> None:
        findings = _import_time_findings(self.sources)
        self.assertFalse(findings, "\n".join(findings))

    def test_apply_sentence_uses_report(self) -> None:
        findings = _apply_sentence_findings(self.sources)
        self.assertFalse(findings, "\n".join(findings))

    def test_root_sentence_and_refusals_use_report(self) -> None:
        findings = _root_sentence_findings(self.sources, ROOT_REFUSAL_EXEMPTIONS)
        self.assertFalse(findings, "\n".join(findings))

    def test_sudo_false_is_reserved_for_report(self) -> None:
        findings = _sudo_false_findings(self.sources)
        self.assertFalse(findings, "\n".join(findings))


class ReseedCommandForms(test_index_reseed.ReseedTestCase):
    def test_root_refusal_names_the_requested_reseed_form(self) -> None:
        self.host.euid = 42
        for installed, prefix in PLAIN_COMMAND_PREFIXES.items():
            report.set_installed_form(installed)
            for rollback, suffix in ((False, ""), (True, " --rollback")):
                with self.subTest(installed=installed, rollback=rollback):
                    code, out, err = self.run_reseed(rollback=rollback)

                    self.assertEqual((code, out), (2, ""))
                    self.assertEqual(
                        err,
                        "gideon index reseed: root privileges are required. "
                        f"Fix: Run {prefix} index reseed{suffix} as root, for example with sudo.\n",
                    )

    def test_reseed_refusals_and_next_lines_follow_the_run_form(self) -> None:
        for installed, prefix in ((False, "sudo python3 -m gideon"), (True, "gideon")):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                self.host = host = test_index_reseed.FakeHost(self.root)
                host.job = 73

                code, out, err = self.run_reseed()
                self.assertEqual((code, err), (1, ""), out)
                self.assertTrue(out.startswith("preconditions: refuse"), out)
                self.assertTrue(out.rstrip().endswith(
                    f"Fix: Wait for the job to finish. Run {prefix} index reseed again."
                ), out)

                host.job = None
                host.reader_authorized = False
                code, out, err = self.run_reseed()
                self.assertEqual((code, err), (1, ""), out)
                compare = next(row for row in out.splitlines() if row.startswith("compare: refuse"))
                self.assertTrue(compare.endswith(
                    f"Fix: Run {prefix} index reseed --rollback. Then run {prefix} apply."
                ), compare)

                code, out, err = self.run_reseed(rollback=True)
                self.assertEqual((code, err), (0, ""), out)
                self.assertEqual(out.splitlines()[-1], f"Next: {prefix} index reseed")

                self.host = test_index_reseed.FakeHost(self.root)
                code, out, err = self.run_reseed()
                self.assertEqual((code, err), (0, ""), out)
                self.assertEqual(out.splitlines()[-1], f"Next: {prefix} apply")

    def test_blocked_apply_names_rollback_and_then_the_retry(self) -> None:
        marker = derivedstores.OPENSEARCH_RESEED_ASIDE
        for installed, prefix in ((False, "sudo python3 -m gideon"), (True, "gideon")):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                host = test_apply.ApplyHost(test_apply.healthy_commands(), test_apply.base_files())
                host.files[str(marker / "fictitious-preserved-data")] = "fictitious contents"

                code, out, err = test_apply.apply(host)

                self.assertEqual((code, err), (1, ""), out)
                self.assertEqual(out.splitlines(), [
                    f"preconditions: refuse — an unfinished OpenSearch reseed left {marker} "
                    f"Fix: Run {prefix} index reseed --rollback, then run {prefix} apply again.",
                ])


if __name__ == "__main__":
    unittest.main()
