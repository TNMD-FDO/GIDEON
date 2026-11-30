"""Account for literal product commands and check how fixes render."""

import argparse
import ast
import re
import unittest
from pathlib import Path

import test_apply
import test_index_reseed

from gideon.cli import build_parser
from gideon.host import derivedstores, report

ROOT = Path(__file__).resolve().parent.parent
ENTRIES = {
    "gideon/egress/__main__.py": "an egress service source: its refusals print inside its container, where no run was invoked",
    "gideon/egress/settings.py": "an egress service source: its refusals print inside its container, where no run was invoked",
    "gideon/host/cas.py": "a worker source: its refusals print inside the worker's container, where no run was invoked",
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
}


def _literal_strings(tree: ast.AST) -> tuple[str, ...]:
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    }
    return tuple(
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
    )


class _ImportTimeCommands(ast.NodeVisitor):
    def __init__(self) -> None:
        self.lines: list[int] = []

    def visit_Call(self, node: ast.Call) -> None:
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "command"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "report"
        ):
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


class CommandForms(unittest.TestCase):
    def test_entries_name_no_ticket(self) -> None:
        findings = {
            path: reason for path, reason in ENTRIES.items() if "ticket" in reason.lower()
        }
        self.assertFalse(
            findings,
            "\n".join(f"{path}: {reason}" for path, reason in findings.items()),
        )

    def test_import_time_check_covers_class_bodies_and_defaults(self) -> None:
        tree = ast.parse(
            "fix = report.command('apply')\n"
            "class Example:\n"
            "    fix = report.command('render')\n"
            "    def method(self, fix=report.command('install')):\n"
            "        return report.command('upgrade')\n"
            "def deferred():\n"
            "    return report.command('models pull')\n"
            "name = report.command_name('apply')\n"
        )
        visitor = _ImportTimeCommands()
        visitor.visit(tree)
        self.assertEqual(visitor.lines, [1, 3, 4])

    def test_literal_command_modules_have_current_entries(self) -> None:
        subparsers = [
            action
            for action in build_parser()._actions
            if isinstance(action, argparse._SubParsersAction)
        ]
        self.assertEqual(len(subparsers), 1)
        words = sorted(subparsers[0].choices, key=len, reverse=True)
        long_form = re.compile(r"\bpython(?:3)? -m gideon\b")
        bare_form = re.compile(r"\bgideon (?:" + "|".join(map(re.escape, words)) + r")\b")

        found: set[str] = set()
        for path in sorted((ROOT / "gideon").rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            if any(
                long_form.search(value) or bare_form.search(value)
                for value in _literal_strings(tree)
            ):
                found.add(path.relative_to(ROOT).as_posix())

        missing = found - ENTRIES.keys()
        stale = ENTRIES.keys() - found
        findings = [
            f"{path}: render the command through the report module or add an entry explaining why the text stands"
            for path in sorted(missing)
        ]
        findings.extend(
            f"{path}: delete the entry once the module names no literal command"
            for path in sorted(stale)
        )
        self.assertFalse(findings, "\n".join(findings))

    def test_command_renderer_is_not_called_at_import(self) -> None:
        findings: list[str] = []
        for path in sorted((ROOT / "gideon").rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            visitor = _ImportTimeCommands()
            visitor.visit(tree)
            findings.extend(
                f"{path.relative_to(ROOT).as_posix()}:{line}: build the text in a function"
                for line in visitor.lines
            )
        self.assertFalse(findings, "\n".join(findings))


class ReseedCommandForms(test_index_reseed.ReseedTestCase):
    def test_root_refusal_names_the_requested_reseed_form(self) -> None:
        self.host.euid = 42
        for installed, prefix in ((False, "sudo python3 -m gideon"), (True, "gideon")):
            report.set_installed_form(installed)
            for rollback, suffix in ((False, ""), (True, " --rollback")):
                with self.subTest(installed=installed, rollback=rollback):
                    code, out, err = self.run_reseed(rollback=rollback)

                    self.assertEqual((code, out), (2, ""))
                    self.assertIn("root privileges are required.", err)
                    self.assertTrue(err.rstrip().endswith(f"Fix: Run {prefix} index reseed{suffix}."), err)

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
