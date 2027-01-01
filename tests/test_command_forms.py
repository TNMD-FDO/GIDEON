"""Account for literal product commands and check how fixes render."""

import argparse
import ast
import re
import shlex
import unittest
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from pathlib import Path
from unittest.mock import patch

import test_apply
import test_index_reseed
import test_models_lock
from forms_harness import LONG_FORM, PLAIN_COMMAND_PREFIXES

from gideon.cli import build_parser
from gideon.host import derivedstores, logs, menu, models, report
from gideon.host.index.generations import COLLECTIONS
from gideon.host.render.stackroots import CI_STACK, DRILL_STACK, PRODUCTION_STACK

ROOT = Path(__file__).resolve().parent.parent
SOURCE_ROOTS = ("gideon", "tools")
REPORT_MODULE = "gideon/host/report.py"
ENTRIES = {
    "gideon/egress/__main__.py": "an egress service source: its refusals print inside its container, where no run was invoked",
    "gideon/egress/settings.py": "an egress service source: its refusals print inside its container, where no run was invoked",
    "gideon/host/acceptancewrap.py": "the standalone acceptance wrapper's KVM fix names the provision command whole",
    "gideon/host/gpus.py": "the GPU record's own text names the command that wrote it",
    "gideon/host/grafana.py": "the test alert's summary names the command that sent it",
    "gideon/host/nogpu.py": "the mode marker's own text names the declaring command",
    "gideon/host/render/grafana.py": "the page email tells an operator on the box what to run",
    "gideon/host/render/systemd.py": "the unit's ExecStart runs the long form from its WorkingDirectory",
    "gideon/host/render/yamlout.py": "the rendered file's own text names its command",
    "gideon/host/report.py": "the renderer holds the command forms",
    "gideon/host/steps/command.py": "the wrapper's own text and its fallback fix name the command",
    "gideon/host/harnesswrap.py": "the standalone harness wrapper imports no product code and names its provision fix whole",
    "gideon/host/siblingtree.py": "the standalone sibling wrapper imports no product code, so its fixes name the provision command whole",
    "gideon/host/steps/devwrappers.py": "the standalone read wrapper's fallback fix names the command independently of the invoking form",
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
OLD_LOG_COMMAND_ENTRIES = (
    ("gideon/host/apply.py", "journalctl -xe", "systemd's daemon reload has no GIDEON unit"),
    ("gideon/host/upgrade.py", "Read sudo journalctl -u ", "the restored tree may predate reading units by full name"),
    ("gideon/host/logs.py", "journalctl --version", "the journal reader asks for its tool's diagnostic"),
    ("gideon/host/boxstate.py", "/usr/bin/journalctl", "the root wrapper runs its journal tool by fixed path"),
    ("gideon/host/steps/runnerdaemon.py", "journalctl --user -u ", "the runner daemon belongs to the account's user manager and has no system unit in the logs registry"),
)
LOG_INSTRUCTION_ENTRIES = (
    ("gideon/worker/__main__.py", "check the worker's mounted secret and database logs", "the refusal prints inside the worker container"),
    ("tools/acceptance/vm.py", "Inspect the acceptance VM and its console log", "the VM console is outside GIDEON's log sources"),
    ("tools/acceptance/run.py", "the VM's console.log", "the VM console is outside GIDEON's log sources"),
    ("tools/pinwatch/pr.py", "git status, git log origin/main", "the log is the checkout's Git history"),
    ("gideon/host/logs.py", "Check that the system journal is readable", "diagnoses the journal reader's own failure"),
)
_RENDERERS = frozenset({"command", "apply_fix", "root_fix", "next_step"})
_APPLY_COMMAND = rf"(?:(?:sudo )?{LONG_FORM.pattern} |gideon )apply"
_APPLY_SENTENCE = re.compile(rf"\bRun {_APPLY_COMMAND}, then retry(?:\.|$)")
_LITERAL_APPLY = re.compile(_APPLY_COMMAND)
_ROOT_WORDING = "as root, for example with sudo"
_ROOT_PROBLEM = re.compile(
    r"\b(?:root is required|root privileges are required|must run as root|require root privileges)\b",
    re.IGNORECASE,
)
_COMPOSE_LOG_COMMAND = re.compile(
    r"(?<![\w-])docker(?:\s+|-)compose"
    r"(?:\s+-[^\s,;`]+(?:\s+(?!-)(?:'[^']*'|\"[^\"]*\"|[^\s,;`]+))?)*\s+logs\b",
    re.IGNORECASE,
)
_OLD_LOG_COMMAND = re.compile(
    r"(?<![\w-])(?:journalctl\s+(?:-{1,2}[\w]|[A-Z_][A-Z_0-9]*=|\0)|docker\s+logs\b)"
    rf"|{_COMPOSE_LOG_COMMAND.pattern}"
    r"|\b(?:run|read|inspect|check|review|use)\s+(?:sudo\s+)?`?(?:/usr/bin/)?journalctl(?=[\s.,;:!?)]|`|$)",
    re.IGNORECASE,
)
_LOG_INSTRUCTION = re.compile(
    r"\b(?:read|inspect|check|review)\b[^.!?;:\n]*?(?<!\{)\b(?:console\.log|logs?|journal)\b(?!\})",
    re.IGNORECASE,
)
_LITERAL_LOG_COMMAND = re.compile(rf"(?:(?:{LONG_FORM.pattern})|\bgideon)\s+logs\b")

type Sources = Mapping[str, ast.Module]
type LogEntries = tuple[tuple[str, str, str], ...]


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


def _is_logs_fix(node: ast.expr, names: Collection[str] = ()) -> bool:
    if isinstance(node, ast.Attribute):
        return node.attr.endswith("logs_fix")
    return isinstance(node, ast.Name) and (node.id.endswith("logs_fix") or node.id in names)


def _renders_logs_fix(node: ast.expr) -> bool:
    return isinstance(node, ast.Call) and _is_logs_fix(node.func)


class _ImportTimeCommands(ast.NodeVisitor):
    def __init__(self, imports: Mapping[str, str]) -> None:
        self.imports = imports
        self.logs_fix_names: set[str] = set()
        self.lines: list[int] = []

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self.logs_fix_names.update(
            name.asname or name.name for name in node.names if name.name.endswith("logs_fix")
        )

    def _bind_logs_fix(self, targets: Iterable[ast.expr], value: ast.expr) -> None:
        names = {target.id for target in targets if isinstance(target, ast.Name)}
        if _is_logs_fix(value, self.logs_fix_names):
            self.logs_fix_names.update(names)
        else:
            self.logs_fix_names.difference_update(names)

    def visit_Assign(self, node: ast.Assign) -> None:
        self.generic_visit(node)
        self._bind_logs_fix(node.targets, node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.generic_visit(node)
        if node.value is not None:
            self._bind_logs_fix((node.target,), node.value)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for expression in (*node.decorator_list, *node.bases, *node.keywords, *node.type_params):
            self.visit(expression)
        enclosing_names = self.logs_fix_names
        self.logs_fix_names = enclosing_names.copy()
        for statement in node.body:
            self.visit(statement)
        self.logs_fix_names = enclosing_names

    def visit_Call(self, node: ast.Call) -> None:
        if _report_call_name(node, self.imports) in _RENDERERS or _is_logs_fix(node.func, self.logs_fix_names):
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


def _next_label_findings(sources: Sources) -> list[str]:
    return [
        f"{path}:{node.lineno}: write the next step through report.next_step"
        for path, tree in sources.items() if path != REPORT_MODULE
        for node in _text_nodes(tree) if report.NEXT_LABEL in _text(node, lambda _: "\0")
    ]


def _log_text_findings(
    sources: Sources,
    matches: Callable[[ast.Module], Iterator[tuple[int, str]]],
    entries: LogEntries,
    fix: str,
) -> list[str]:
    matched = {path: tuple(matches(tree)) for path, tree in sources.items()}
    allowed: set[tuple[str, int]] = set()
    findings: list[str] = []
    for path, phrase, _reason in entries:
        lines = sorted({line for line, value in matched.get(path, ()) if phrase in value})
        if len(lines) == 1:
            allowed.add((path, lines[0]))
        else:
            issue = "ambiguous" if lines else "stale"
            line = lines[0] if lines else 1
            findings.append(f"{path}:{line}: {issue} entry {phrase!r}; name exactly one matching line")
    findings.extend(
        f"{path}:{line}: {fix}"
        for path, values in matched.items()
        for line in sorted({line for line, _ in values})
        if (path, line) not in allowed
    )
    return findings


def _old_log_command_lines(tree: ast.Module) -> Iterator[tuple[int, str]]:
    argv_words = {
        word for node in ast.walk(tree) if isinstance(node, (ast.List, ast.Tuple)) for word in node.elts
    }
    for node in _text_nodes(tree):
        value = _text(node)
        if _OLD_LOG_COMMAND.search(value) or (
            value.strip() in {"journalctl", "/usr/bin/journalctl"} and node not in argv_words
        ):
            yield node.lineno, value


def _old_log_command_findings(sources: Sources, entries: LogEntries = OLD_LOG_COMMAND_ENTRIES) -> list[str]:
    return _log_text_findings(sources, _old_log_command_lines, entries, "render the log read through stack.logs_fix")


def _log_value_reader(tree: ast.Module) -> Callable[[ast.expr], bool]:
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}

    def scope(node: ast.AST) -> ast.AST:
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                return node
        return tree

    # A sentence may interpolate a local that holds the generated command.
    log_values: dict[ast.AST, set[str]] = {}
    for assignment in ast.walk(tree):
        if isinstance(assignment, ast.Assign) and _renders_logs_fix(assignment.value):
            log_values.setdefault(scope(assignment), set()).update(
                target.id for target in assignment.targets if isinstance(target, ast.Name)
            )
        elif (
            isinstance(assignment, ast.AnnAssign) and isinstance(assignment.target, ast.Name)
            and assignment.value is not None and _renders_logs_fix(assignment.value)
        ):
            log_values.setdefault(scope(assignment), set()).add(assignment.target.id)

    def renders_log(node: ast.expr) -> bool:
        return _renders_logs_fix(node) or (
            isinstance(node, ast.Name) and node.id in log_values.get(scope(node), ())
        )

    return renders_log


def _log_instruction_lines(tree: ast.Module) -> Iterator[tuple[int, str]]:
    renders_log = _log_value_reader(tree)
    for node in _text_nodes(tree):
        value = _text(node)
        if not _LOG_INSTRUCTION.search(value) or _LITERAL_LOG_COMMAND.search(value):
            continue
        if isinstance(node, ast.JoinedStr) and any(
            isinstance(part, ast.FormattedValue) and renders_log(part.value) for part in node.values
        ):
            continue
        yield node.lineno, value


def _log_instruction_findings(sources: Sources, entries: LogEntries = LOG_INSTRUCTION_ENTRIES) -> list[str]:
    return _log_text_findings(sources, _log_instruction_lines, entries, "name the log read through stack.logs_fix")


def _log_name_findings(sources: Sources) -> list[str]:
    known: set[str] = set()
    for stack_name in (PRODUCTION_STACK, CI_STACK, DRILL_STACK):
        services, units = logs.source_names(stack_name)
        known.update(services, units)

    findings: list[str] = []
    for path, tree in sources.items():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (
                isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "stack"
                and func.attr in {"logs_fix", "production_logs_fix"}
            ):
                continue
            args = node.args[1:] if func.attr == "logs_fix" else node.args
            for arg in args:
                values = arg.value.elts if isinstance(arg, ast.Starred) and isinstance(arg.value, (ast.Tuple, ast.List)) else [arg]
                for value in values:
                    if isinstance(value, ast.Constant) and isinstance(value.value, str) and value.value not in known:
                        findings.append(f"{path}:{value.lineno}: use a registered log source in stack.{func.attr}; unknown name {value.value!r}")
    return findings


def _log_punctuation_findings(sources: Sources) -> list[str]:
    findings: list[str] = []
    for path, tree in sources.items():
        renders_log = _log_value_reader(tree)
        for node in _text_nodes(tree):
            if not isinstance(node, ast.JoinedStr):
                continue
            for part, following in zip(node.values, node.values[1:], strict=False):
                if not isinstance(part, ast.FormattedValue) or not renders_log(part.value):
                    continue
                if isinstance(following, ast.Constant) and isinstance(following.value, str):
                    tail = following.value.lstrip()
                    if tail and tail[0] in report._SENTENCE_PUNCTUATION:
                        continue
                    if not tail and following is node.values[-1]:
                        continue
                findings.append(f"{path}:{part.value.lineno}: end the logs command with sentence punctuation")
    return findings


def _test_compose_logs_findings(sources: Sources) -> list[str]:
    scan_modules = {"tests/test_command_forms.py", "tests/test_runbook_forms.py"}
    return [
        f"{path}:{node.lineno}: use forms_harness.assert_logs_fix or stack.logs_fix for a logs expectation"
        for path, tree in sources.items() if path.startswith("tests/") and path not in scan_modules
        for node in _text_nodes(tree) if _COMPOSE_LOG_COMMAND.search(_text(node))
    ]


_COLLECTION = COLLECTIONS[0].name
# These interpolations stand for a parser choice, typed value, or sequence of arguments.
_BOUND_VALUES: Mapping[str, Mapping[str, str]] = {
    "gideon/evaluation/command.py": {
        "set_flag": "", "flags": "", "selection": "--unsigned", "retry_budget": "off",
    },
    "gideon/evaluation/generation.py": {"COLLECTION": _COLLECTION},
    "gideon/evaluation/graded.py": {"flags": "--run <value> --against <value>"},
    "gideon/evaluation/pairing.py": {"path": "eval run --slice judgments --generation <value>"},
    "gideon/host/corpus/artifacts.py": {"command_path": "corpus install"},
    "gideon/host/corpus/install.py": {"COMMAND_PATH": "corpus install"},
    "gideon/host/index/inventory.py": {"row.collection": _COLLECTION},
    # The shared stack selector renders the same arguments for promote and retire.
    "gideon/host/index/promote.py": {"command": "index promote"},
    "gideon/host/index/retire.py": {"collection": _COLLECTION},
    "gideon/host/matterhold.py": {"COMMAND_PATH": "matters hold"},
}
# Some writers supply explicit command arguments immediately after the renderer call.
_BOUND_SUFFIXES: Mapping[tuple[str, str], tuple[str, ...]] = {
    ("gideon/host/checks/artifacts.py", "corpus cut"): (" --base <value> --add-courts <value>",),
    ("gideon/host/corpus/cut.py", "corpus cut"): (
        " --line <name> --courts <ids>", " --base <label> --add-courts <ids>",
        " --line <value> --courts <ids>",
    ),
    ("gideon/host/corpus/cut.py", "corpus install"): (" <value>",),
    ("gideon/host/corpus/record.py", "corpus install"): (" <value>",),
}
# These instructions name the required argument in prose or add it at the caller.
_INCOMPLETE_BOUND_COMMANDS = {
    (
        "gideon/host/corpus/record.py",
        "A label's counts are recorded once: make a new lockfile with gideon corpus cut, "
        "then install it with gideon corpus install.",
        "corpus install",
    ),
    ("gideon/host/rotate.py", "gideon secrets rotate", "secrets rotate"),
}


def _bound_sentences(source: str, tree: ast.Module) -> Iterator[tuple[int, str, dict[int, str]]]:
    imports = _report_imports(tree)
    if source == REPORT_MODULE:
        imports["command"] = "command"
    values = _BOUND_VALUES.get(source, {})
    paths: dict[ast.expr, str] = {}
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or _report_call_name(call, imports) != "command":
            continue
        path = call.args[0] if call.args else next((kw.value for kw in call.keywords if kw.arg == "path"), None)
        if isinstance(path, ast.JoinedStr) or isinstance(path, ast.Constant) and isinstance(path.value, str):
            paths[call] = _text(path, lambda value: values.get(ast.unparse(value), "<value>"))

    embedded: set[ast.expr] = set()
    for node in _text_nodes(tree):
        if not isinstance(node, ast.JoinedStr):
            continue
        pieces = []
        starts: dict[int, str] = {}
        offset = 0
        for part in node.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                text = part.value
            elif isinstance(part, ast.FormattedValue) and part.value in paths:
                path_text = paths[part.value]
                text = report.command(path_text)
                starts[offset] = path_text
                embedded.add(part.value)
            else:
                text = "<value>"
            pieces.append(text)
            offset += len(text)
        if starts:
            yield node.lineno, "".join(pieces), starts
    for call, path_text in paths.items():
        if call not in embedded:
            yield call.lineno, report.command(path_text), {0: path_text}


def _bound_findings(sources: Sources, parser: menu.CommandParser) -> tuple[int, list[str]]:
    sentences = 0
    findings = []
    for source, tree in sources.items():
        for line, sentence, starts in _bound_sentences(source, tree):
            sentences += 1
            runs = {run.prefix_start: run for run in report.positioned_command_runs(sentence)}
            for offset, path in starts.items():
                suffix = next((
                    tail for tail in _BOUND_SUFFIXES.get((source, path), ())
                    if sentence.startswith(tail, offset + len(report.command(path)))
                ), "")
                # Treat a multiword placeholder as one argument in the path oracle.
                shell_path = re.sub(r"<[^>]* [^>]*>", lambda match: shlex.quote(match[0]), path + suffix)
                expected = tuple(shlex.split(shell_path))
                run = runs.get(offset)
                if run is None:
                    findings.append(f"{source}:{line}: command {path!r} was not found in {sentence!r}")
                    continue
                bound = menu.command_bound(run.words, parser)
                if (
                    (source, sentence, path) in _INCOMPLETE_BOUND_COMMANDS
                    and bound == 0 and run.words[:len(expected)] == expected
                ):
                    continue
                if run.words[:bound] != expected:
                    findings.append(
                        f"{source}:{line}: {sentence!r} bounds {run.words[:bound]!r}, expected {expected!r}"
                    )
    return sentences, findings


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

    def test_sentences_keep_the_command_paths_their_writers_passed(self) -> None:
        sources = {path: tree for path, tree in self.sources.items() if path.startswith("gideon/")}
        with (
            patch.object(report, "_installed_form", True),
            patch.object(models.RealHost, "read_text", return_value=test_models_lock.VALID),
        ):
            sentences, findings = _bound_findings(sources, build_parser())
        self.assertGreaterEqual(sentences, 225)
        self.assertFalse(findings, "\n".join(findings))

    def test_command_bound_rule_finds_a_planted_argument_outside_the_path(self) -> None:
        source = "gideon/fixture.py"
        tree = ast.parse('sentence = f"Run {report.command(\'index report\')} <generation> to inspect it."')
        with patch.object(report, "_installed_form", True):
            sentences, findings = _bound_findings({source: tree}, build_parser())
        self.assertEqual(sentences, 1)
        finding, = findings
        self.assertIn(f"{source}:1:", finding)
        self.assertIn("bounds ('index', 'report', '<generation>'), expected ('index', 'report')", finding)

    def test_entries_name_no_ticket(self) -> None:
        findings = [
            f"{path}: {reason}"
            for path, reason in (
                *ENTRIES.items(), *ROOT_REFUSAL_EXEMPTIONS.items(),
                *((path, reason) for path, _, reason in OLD_LOG_COMMAND_ENTRIES + LOG_INSTRUCTION_ENTRIES),
            )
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

    def test_old_log_command_check_reads_text_and_requires_named_lines(self) -> None:
        path = "tools/fictitious.py"
        kept = ((path, "journalctl -xe", "the fictitious systemd reload"),)
        argv = 'host.run(["journalctl", "-xe"])\nhost.run(("sudo", "journalctl", "-xe"))\n'
        old = (
            'fix = "Read sudo journalctl -xe."\n'
            'fix = f"Run docker compose -f {manifest} logs fictitious-service."\n'
            'fix = "Run docker logs fictitious-container."\n'
            'fix = "Run journalctl CONTAINER_NAME=fictitious-container."\n'
            'fix = "Run journalctl."\n'
            'fix = "journalctl"\n'
            + argv
        )
        self.assertEqual(
            _old_log_command_findings({path: ast.parse(old)}, kept),
            [f"{path}:{line}: render the log read through stack.logs_fix" for line in (2, 3, 4, 5, 6)],
        )
        corrected = ast.parse(
            'fix = stack.logs_fix(root, "fictitious-service")\n'
            'problem = "docker compose failed before showing logs."\n'
            + argv
        )
        self.assertEqual(_old_log_command_findings({path: corrected}, ()), [])
        self.assertEqual(
            _old_log_command_findings({path: corrected}, kept),
            [f"{path}:1: stale entry 'journalctl -xe'; name exactly one matching line"],
        )
        ambiguous = ast.parse('fix = "Run journalctl -xe."\n' * 2)
        self.assertIn(
            f"{path}:1: ambiguous entry 'journalctl -xe'; name exactly one matching line",
            _old_log_command_findings({path: ambiguous}, kept),
        )

    def test_log_instruction_check_requires_a_command_or_a_named_line(self) -> None:
        path = "gideon/host/fictitious.py"
        kept = ((path, "VM console.log", "the fictitious guest's console"),)
        old = ast.parse(
            'fix = "Read the fictitious service logs, then retry."\n'
            'fix = "Inspect the VM console.log, then retry."\n'
            'fix = "Check that the system journal is readable."\n'
            'fix = "Review the container log and retry."\n'
        )
        self.assertEqual(
            _log_instruction_findings({path: old}, kept),
            [f"{path}:{line}: name the log read through stack.logs_fix" for line in (1, 3, 4)],
        )
        corrected = ast.parse(
            'gate_fix = "Review the failing query ids and run {logs}, then retry."\n'
            'def fix():\n'
            '    return f"Read the logs with {stack.logs_fix(root, \'fictitious-service\')}, then retry."\n'
            'def bound_fix():\n'
            '    command = stack.production_logs_fix("fictitious-service")\n'
            '    return f"Review the log with {command}, then retry."\n'
        )
        self.assertEqual(_log_instruction_findings({path: corrected}, ()), [])
        self.assertEqual(
            _log_instruction_findings({path: corrected}, kept),
            [f"{path}:1: stale entry 'VM console.log'; name exactly one matching line"],
        )
        ambiguous = ast.parse('fix = "Inspect the VM console.log, then retry."\n' * 2)
        self.assertIn(
            f"{path}:1: ambiguous entry 'VM console.log'; name exactly one matching line",
            _log_instruction_findings({path: ambiguous}, kept),
        )

    def test_log_name_check_reads_both_renderers_and_each_stack_registry(self) -> None:
        path = "gideon/host/fictitious.py"
        production_services, units = logs.source_names()
        ci_services, _ = logs.source_names(CI_STACK)
        drill_services, _ = logs.source_names(DRILL_STACK)
        name = "fictitious-unknown-log-source"
        valid = (
            f"fix = stack.logs_fix('/fictitious-root', {ci_services[-1]!r}, {drill_services[-1]!r})\n"
            f"fix = stack.production_logs_fix({production_services[0]!r}, {next(iter(units))!r})\n"
        )
        old = ast.parse(
            valid
            + f"fix = stack.logs_fix('/fictitious-root', {name!r})\n"
            f"fix = stack.production_logs_fix(*({name!r},))\n"
        )
        self.assertEqual(
            _log_name_findings({path: old}),
            [
                f"{path}:{line}: use a registered log source in stack.{renderer}; unknown name {name!r}"
                for line, renderer in ((3, "logs_fix"), (4, "production_logs_fix"))
            ],
        )
        self.assertEqual(_log_name_findings({path: ast.parse(valid)}), [])

    def test_log_punctuation_check_stops_the_command_before_prose(self) -> None:
        path = "gideon/host/fictitious.py"
        for call in (
            "stack.logs_fix(root, 'fictitious-service')",
            "stack.production_logs_fix('fictitious-service')",
            "record.reader_logs_fix(root)",
        ):
            with self.subTest(call=call):
                old = ast.parse(f'fix = f"Run {{{call}}} and retry."')
                self.assertEqual(
                    _log_punctuation_findings({path: old}),
                    [f"{path}:1: end the logs command with sentence punctuation"],
                )
                corrected = ast.parse(
                    f'fix = f"Run {{{call}}}, then retry."\n'
                    f'fix = f"Run `{{{call}}}`"\n'
                    f'fix = f"Run {{{call}}}"\n'
                )
                self.assertEqual(_log_punctuation_findings({path: corrected}), [])

    def test_log_punctuation_check_reads_bound_commands_in_their_own_scope(self) -> None:
        path = "tools/fictitious.py"
        bound = (
            'def fix(root):\n'
            '    read = stack.logs_fix(root, "fictitious-service")\n'
        )
        old = ast.parse(bound + '    return f"Run {read} and retry."\n')
        self.assertEqual(
            _log_punctuation_findings({path: old}),
            [f"{path}:3: end the logs command with sentence punctuation"],
        )
        corrected = ast.parse(
            bound + '    return f"Run {read}, then retry."\n'
            'def unrelated(read):\n'
            '    return f"Review {read} and retry."\n'
        )
        self.assertEqual(_log_punctuation_findings({path: corrected}), [])

    def test_test_compose_logs_check_finds_literals_outside_the_scan_modules(self) -> None:
        path = "tests/contract/fictitious.py"
        old = ast.parse('fix = f"docker compose -f {compose_file} logs fictitious-service"')
        self.assertEqual(
            _test_compose_logs_findings({
                path: old,
                "tests/test_command_forms.py": old,
                "tests/test_runbook_forms.py": old,
                "tools/fictitious.py": old,
            }),
            [f"{path}:1: use forms_harness.assert_logs_fix or stack.logs_fix for a logs expectation"],
        )
        corrected = ast.parse('fix = stack.logs_fix(root, "fictitious-service")')
        self.assertEqual(_test_compose_logs_findings({path: corrected}), [])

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

    def test_import_time_check_covers_logs_fix_calls_and_bindings(self) -> None:
        path = "tools/fictitious.py"
        bindings = (
            "from gideon.host.stack import logs_fix as imported_fix\n"
            "bound_fix = stack.logs_fix\n"
        )
        source = ast.parse(
            bindings
            + "FIX = stack.logs_fix(root, 'fictitious-service')\n"
            "class Example:\n"
            "    render = bound_fix\n"
            "    fix = render(root, 'fictitious-service')\n"
            "    def method(self, fix=record.reader_logs_fix(root),\n"
            "               fallback=imported_fix(root, 'fictitious-service')):\n"
            "        return _frontend_logs_fix(root)\n"
        )
        self.assertEqual(
            _import_time_findings({path: source}),
            [f"{path}:{line}: build the text in a function" for line in (3, 6, 7, 8)],
        )
        corrected = ast.parse(
            bindings
            + "def fix():\n"
            "    return stack.logs_fix(root, 'fictitious-service')\n"
            "class Example:\n"
            "    def fix(self):\n"
            "        return bound_fix(root, 'fictitious-service')\n"
            "    def method(self):\n"
            "        return record.reader_logs_fix(root) or imported_fix(root, 'fictitious-service')\n"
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

    def test_next_label_check_finds_the_label_outside_report(self) -> None:
        path = "gideon/host/fictitious.py"
        for expression in (
            'f"Next: {report.command(\'apply\')}"',
            '"Next: run gideon apply."',
        ):
            with self.subTest(expression=expression):
                planted = ast.parse(f"def finish():\n    print({expression})\n")
                self.assertEqual(
                    _next_label_findings({path: planted}),
                    [f"{path}:2: write the next step through report.next_step"],
                )
                self.assertEqual(_next_label_findings({REPORT_MODULE: planted}), [])
        corrected = ast.parse('def finish():\n    print(report.next_step("apply"))\n')
        self.assertEqual(_next_label_findings({path: corrected}), [])

    def test_next_steps_use_report(self) -> None:
        findings = _next_label_findings(self.sources)
        self.assertFalse(findings, "\n".join(findings))

    def test_literal_command_modules_have_current_entries(self) -> None:
        findings = _literal_command_findings(self.sources, ENTRIES, self.bare_form)
        self.assertFalse(findings, "\n".join(findings))

    def test_command_renderer_is_not_called_at_import(self) -> None:
        findings = _import_time_findings(self.sources)
        self.assertFalse(findings, "\n".join(findings))

    def test_old_log_commands_have_current_entries(self) -> None:
        findings = _old_log_command_findings(self.sources)
        self.assertFalse(findings, "\n".join(findings))

    def test_log_instructions_name_a_command_or_have_current_entries(self) -> None:
        findings = _log_instruction_findings(self.sources)
        self.assertFalse(findings, "\n".join(findings))

    def test_literal_log_source_names_are_registered(self) -> None:
        findings = _log_name_findings(self.sources)
        self.assertFalse(findings, "\n".join(findings))

    def test_log_commands_end_before_following_prose(self) -> None:
        findings = _log_punctuation_findings(self.sources)
        self.assertFalse(findings, "\n".join(findings))

    def test_tests_use_the_logs_renderer_for_expected_fixes(self) -> None:
        sources = {
            path.relative_to(ROOT).as_posix(): ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for path in sorted((ROOT / "tests").rglob("*.py"))
        }
        findings = _test_compose_logs_findings(sources)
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
                self.assertEqual(out.splitlines()[-1], report.next_step("index reseed"))
                self.assertEqual(report.next_step_command(out.splitlines()[-1]), f"{prefix} index reseed")

                self.host = test_index_reseed.FakeHost(self.root)
                code, out, err = self.run_reseed()
                self.assertEqual((code, err), (0, ""), out)
                self.assertEqual(out.splitlines()[-1], report.next_step("apply"))
                self.assertEqual(report.next_step_command(out.splitlines()[-1]), f"{prefix} apply")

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
