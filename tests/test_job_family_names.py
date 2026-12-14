"""Keep the corpus jobs' cross-module imports on public names."""

import ast
import tempfile
import unittest
from collections.abc import Iterable, Iterator
from importlib.util import resolve_name
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOST_OWNERS = (
    "caselaw", "agreement", "overruled", "staging", "fetch", "worker",
    "index/lexical", "index/dense", "index/dupes",
)
SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
Finding = tuple[int, str]


def module_name(path: Path) -> str:
    parts = path.with_suffix("").parts
    return ".".join(parts[:-1] if path.name == "__init__.py" else parts)


def scope_nodes(nodes: Iterable[ast.AST]) -> Iterator[ast.AST]:
    """Walk a scope, leaving nested bodies to their own import bindings."""
    for node in nodes:
        yield node
        children = ast.iter_child_nodes(node)
        if isinstance(node, SCOPES):
            children = (child for child in children if child not in node.body)
        yield from scope_nodes(children)


def imported_names(node: ast.Import | ast.ImportFrom, package: str) -> Iterator[tuple[int, str, str]]:
    if isinstance(node, ast.Import):
        for item in node.names:
            top = item.name.partition(".")[0]
            yield item.lineno, item.asname or top, item.name if item.asname else top
    else:
        base = resolve_name("." * node.level + (node.module or ""), package)
        for item in node.names:
            yield item.lineno, item.asname or item.name, f"{base}.{item.name}"


def attribute_name(node: ast.Attribute, bindings: dict[str, str]) -> str | None:
    parts = []
    base: ast.expr = node
    while isinstance(base, ast.Attribute):
        parts.append(base.attr)
        base = base.value
    if isinstance(base, ast.Name) and base.id in bindings:
        return ".".join((bindings[base.id], *reversed(parts)))
    return None


def scope_findings(
    body: list[ast.stmt], importer: str, package: str, owners: set[str],
    outer: dict[str, str], *, class_body: bool = False,
) -> Iterator[Finding]:
    nodes = list(scope_nodes(body))
    bindings = outer.copy()
    for node in nodes:
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bindings.pop(node.id, None)
        elif isinstance(node, SCOPES):
            bindings.pop(node.name, None)

    def private_read(line: int, target: str) -> Iterator[Finding]:
        owner, _, name = target.rpartition(".")
        if owner in owners and owner != importer and name.startswith("_") and not name.startswith("__"):
            yield line, target

    imports = {node: list(imported_names(node, package)) for node in nodes
               if isinstance(node, (ast.Import, ast.ImportFrom))}
    active = bindings.copy()
    for names in imports.values():
        bindings.update((name, target) for _, name, target in names)

    for node in nodes:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for line, name, target in imports[node]:
                active[name] = target
                if isinstance(node, ast.ImportFrom):
                    yield from private_read(line, target)
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            attribute = attribute_name(node, active)
            if attribute is not None:
                yield from private_read(node.lineno, attribute)
        elif isinstance(node, SCOPES):
            if isinstance(node, ast.ClassDef):
                enclosing = active.copy()
            else:
                enclosing = (outer if class_body else bindings).copy()
                for arg in ast.iter_child_nodes(node.args):
                    if isinstance(arg, ast.arg):
                        enclosing.pop(arg.arg, None)
            yield from scope_findings(
                node.body, importer, package, owners, enclosing,
                class_body=isinstance(node, ast.ClassDef),
            )


def violations(root: Path, owners: set[str]) -> list[str]:
    problems: list[str] = []
    for path in sorted(path for directory in ("gideon", "tools") for path in (root / directory).rglob("*.py")):
        relative = path.relative_to(root)
        importer = module_name(relative)
        package = importer if path.name == "__init__.py" else importer.rpartition(".")[0]
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(relative))
        findings = set(scope_findings(tree.body, importer, package, owners, {}))
        problems.extend(f"{relative}:{line}: {name}" for line, name in sorted(findings))
    return problems


class JobFamilyNames(unittest.TestCase):
    def test_family_reads_public_names(self) -> None:
        host = {Path("gideon/host") / f"{name}.py" for name in HOST_OWNERS}
        for path in sorted(host):
            self.assertTrue((ROOT / path).is_file(), f"missing job family owner: {path}")
        worker = ROOT / "gideon/worker"
        self.assertTrue((worker / "__init__.py").is_file(), "missing worker package")
        worker_files = {path.relative_to(ROOT) for path in worker.rglob("*.py") if path.is_file()}
        self.assertTrue(worker_files - {Path("gideon/worker/__init__.py")}, "worker package has no job modules")
        self.assertEqual(violations(ROOT, {module_name(path) for path in host | worker_files}), [])

    def test_finds_private_reads_and_from_imports_in_a_temporary_tree(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sources = {
                "gideon/worker/staging.py": (
                    "import gideon.worker.staging as own\n"
                    "own._local\n"
                    "from .staging import _local\n"
                ),
                "gideon/host/probe.py": (
                    "import gideon.worker.staging\n"
                    "gideon.worker.staging._plain\n"
                    "from gideon.worker.staging import _direct\n"
                    "from gideon.worker import staging\n"
                    "staging._through_package\n"
                    "def run():\n"
                    "    import gideon.worker.staging as stage\n"
                    "    stage._aliased\n"
                    "    from ..worker import staging as relative\n"
                    "    relative._through_relative\n"
                    "    from ..worker.staging import _relative as renamed\n"
                    "import gideon.worker.staging as reused\n"
                    "reused._before_rebinding\n"
                    "import json as reused\n"
                    "reused._unrelated\n"
                ),
                "tools/clean.py": (
                    "from gideon.worker import staging as stage\n"
                    "stage.public\n"
                    "stage.__name__\n"
                    "from gideon.worker.staging import __doc__\n"
                    "def local(stage):\n"
                    "    return stage._unrelated\n"
                ),
            }
            for relative, source in sources.items():
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(source, encoding="utf-8")
            self.assertEqual(violations(root, {"gideon.worker.staging"}), [
                "gideon/host/probe.py:2: gideon.worker.staging._plain",
                "gideon/host/probe.py:3: gideon.worker.staging._direct",
                "gideon/host/probe.py:5: gideon.worker.staging._through_package",
                "gideon/host/probe.py:8: gideon.worker.staging._aliased",
                "gideon/host/probe.py:10: gideon.worker.staging._through_relative",
                "gideon/host/probe.py:11: gideon.worker.staging._relative",
                "gideon/host/probe.py:13: gideon.worker.staging._before_rebinding",
            ])
