"""Mounted service import boundaries and the inert parent initializer."""

import ast
import sys
import unittest
from collections.abc import Iterator
from pathlib import Path

from gideon import guardrail
from gideon.host.index.generations import COLLECTIONS
from gideon.host.render.api import API_SERVICE_NAME
from gideon.host.render.parse import parse_service_names
from gideon.host.render.services import declared_sources
from gideon.host.render.worker import WORKER_SERVICE_NAME
from gideon.turn.generation import TURN_COLLECTION

REPO_ROOT = Path(__file__).resolve().parent.parent
PARENT_INITIALIZER = REPO_ROOT / "gideon/__init__.py"
FILE_SOURCE_PARENTS = tuple(sorted({
    REPO_ROOT / parent / "__init__.py"
    for source in declared_sources()[API_SERVICE_NAME]
    if Path(source).suffix == ".py"
    for parent in Path(source).parents
    if len(parent.parts) > 1
}))
SHARED_TURN_SOURCES = (
    "gideon/turn/__init__.py", "gideon/turn/instruction.py", "gideon/turn/config.py", "gideon/turn/configread.py",
    "gideon/turn/amendment.py",
    "gideon/turn/asserted.py",
    "gideon/turn/casenames.py",
    "gideon/turn/matterquery.py",
    "gideon/turn/fusion.py", "gideon/turn/tier.py", "gideon/turn/states.py", "gideon/host/index/serving.py",
    "gideon/api/errors.py", "gideon/turn/events.py", "gideon/turn/prompt.py",
    "gideon/turn/generator.py", "gideon/turn/research.py", "gideon/turn/history.py", "gideon/turn/finalset.py",
    "gideon/turn/measures.py",
    "gideon/turn/notice.py", "gideon/turn/lookedfor.py", "gideon/turn/plan.py", "gideon/turn/citation.py", "gideon/turn/scope.py",
    "gideon/turn/partynames.py",
    "gideon/turn/hold.py", "gideon/turn/kinds.py", "gideon/turn/pincite.py", "gideon/turn/quotes.py",
    "gideon/turn/freeform.py", "gideon/turn/details.py", "gideon/turn/lean.py", "gideon/turn/links.py",
    "gideon/turn/heading.py",
    "gideon/extraction/__init__.py", "gideon/extraction/contract.py", "gideon/extraction/grammar.py",
)
ALLOWED_DEPENDENCIES = frozenset(
    {"starlette", "uvicorn", "httpx", "anyio", "procrastinate", "lxml", "eyecite", "tiktoken",
     guardrail.TRIP_DRIVER_MODULE}
)
# The adapter imports a library the image carries and the dev venv does not, so
# its callers import it where it is used and refuse by name when it is missing.
_CASE_ADAPTER = "gideon.casecite.adapter"
DEFERRED_MODULES = frozenset({_CASE_ADAPTER})
# The converter and the PDF readers load the parse image's PDF libraries inside
# their functions alone, so the worker, which declares the package, never imports them.
DEFERRED_DEPENDENCIES = {
    "gideon/parse/converter.py": frozenset({"docling"}),
    "gideon/parse/layout.py": frozenset({"docling_core"}),
    "gideon/parse/ocr.py": frozenset({"numpy", "rapidocr"}),
    "gideon/parse/pdf.py": frozenset({"docling_parse", "pypdfium2"}),
    "gideon/parse/properties.py": frozenset({"pypdfium2"}),
}
_FIX = (
    "Keep service imports at module level and limited to the standard library, "
    "the image dependencies, or the service's declared sources."
)


def service_files(sources: tuple[str, ...]) -> frozenset[Path]:
    """Return Python files under one service's declared sources."""

    files: set[Path] = set()
    for source in sources:
        path = REPO_ROOT / source
        if path.is_dir():
            files.update(
                candidate
                for candidate in path.rglob("*.py")
                if "__pycache__" not in candidate.parts
            )
        elif path.suffix == ".py" and path.is_file():
            files.add(path)
    return frozenset(files)


def module_name(path: Path) -> str:
    """Return the dotted module name represented by a repository path."""

    relative = path.relative_to(REPO_ROOT).with_suffix("")
    parts = list(relative.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def package_name(path: Path) -> str:
    """Return the importing package for a repository module path."""

    name = module_name(path)
    return name if path.name == "__init__.py" else name.rpartition(".")[0]


def declared_modules(sources: tuple[str, ...]) -> frozenset[str]:
    """Return module names from one service's declared files."""

    return frozenset(module_name(path) for path in service_files(sources))


def api_modules() -> frozenset[str]:
    """Return gideon-api's declared modules, the planted cases' set."""

    return declared_modules(declared_sources()[API_SERVICE_NAME])


def _imports(tree: ast.Module) -> Iterator[tuple[ast.Import | ast.ImportFrom, bool]]:
    """Yield imports and whether they execute at module import time."""

    def visit(node: ast.AST, module_level: bool) -> Iterator[tuple[ast.Import | ast.ImportFrom, bool]]:
        for child in ast.iter_child_nodes(node):
            child_level = module_level and not isinstance(
                child, (ast.FunctionDef, ast.AsyncFunctionDef)
            )
            if isinstance(child, (ast.Import, ast.ImportFrom)):
                yield child, child_level
            yield from visit(child, child_level)

    yield from visit(tree, True)


def _relative_base(node: ast.ImportFrom, path: Path) -> str:
    if node.level == 0:
        return node.module or ""
    parts = package_name(path).split(".") if package_name(path) else []
    remove = node.level - 1
    if remove > len(parts):
        return ""
    parts = parts[: len(parts) - remove]
    if node.module:
        parts.extend(node.module.split("."))
    return ".".join(parts)


def _location(path: Path, node: ast.AST) -> str:
    return f"{path.relative_to(REPO_ROOT)}:{getattr(node, 'lineno', 0)}"


def _error(path: Path, node: ast.AST, reason: str) -> str:
    return f"{_location(path, node)}: {reason} Fix: {_FIX}"


def _internal_import_error(
    path: Path,
    node: ast.Import | ast.ImportFrom,
    dotted: str,
    module_level: bool,
    modules: frozenset[str],
) -> str | None:
    if dotted == "gideon" or (dotted.startswith("gideon.") and dotted not in modules):
        return _error(
            path,
            node,
            f"`{dotted}` is outside the service's declared sources or is a bare "
            "gideon package name.",
        )
    if dotted == _CASE_ADAPTER and path.relative_to(REPO_ROOT).parts[:2] in (
        ("gideon", "turn"), ("gideon", "api"),
    ) and (module_level or module_name(path) != "gideon.turn.objects"):
        return _error(path, node, f"`{dotted}` must be deferred in gideon/turn/objects.py.")
    if not module_level and dotted not in DEFERRED_MODULES:
        return _error(path, node, f"`{dotted}` is a deferred import inside gideon.")
    return None


def import_violations(
    path: Path, source: str, modules: frozenset[str], *,
    allowed_dependencies: frozenset[str] = ALLOWED_DEPENDENCIES,
    deferred_dependencies: frozenset[str] = frozenset(),
) -> list[str]:
    """Return import violations against one service's declared modules."""

    tree = ast.parse(source, filename=str(path))
    problems: list[str] = []
    for node, module_level in _imports(tree):
        if isinstance(node, ast.Import):
            targets = [alias.name for alias in node.names]
        else:
            base = _relative_base(node, path)
            targets = [base] if base else []
            if base == "gideon" and node.level:
                problems.append(_error(path, node, "a relative import reaches the bare gideon package."))
                continue
            if base == "gideon" and node.level == 0:
                targets = [f"{base}.{alias.name}" for alias in node.names]
            elif base.startswith("gideon"):
                targets = []
                for alias in node.names:
                    name = f"{base}.{alias.name}"
                    # A service may mount individual submodules of a host package.
                    targets.append(name if name in modules or name in DEFERRED_MODULES else base)
        for dotted in dict.fromkeys(targets):
            top = dotted.partition(".")[0]
            if top != "gideon":
                deferred = top in deferred_dependencies and not module_level
                if top not in sys.stdlib_module_names and top not in allowed_dependencies and not deferred:
                    problems.append(
                        _error(
                            path,
                            node,
                            f"`{dotted}` is neither stdlib nor an allowed image dependency.",
                        )
                    )
                continue
            violation = _internal_import_error(path, node, dotted, module_level, modules)
            if violation is not None:
                problems.append(violation)
    return problems


def shared_turn_import_violations(path: Path, source: str) -> list[str]:
    """Check that shared turn dependencies stay within the standard-library closure."""

    modules = {module_name(REPO_ROOT / relative) for relative in SHARED_TURN_SOURCES}
    problems: list[str] = []
    for node, _ in _imports(ast.parse(source, filename=str(path))):
        if isinstance(node, ast.Import):
            targets = [alias.name for alias in node.names]
        else:
            base = _relative_base(node, path)
            # A package import can name a submodule, so check each target in that form.
            targets = (
                [f"{base}.{alias.name}" for alias in node.names]
                if any(name.startswith(f"{base}.") for name in modules) else [base]
            )
        for name in targets:
            if name not in modules and name.partition(".")[0] not in sys.stdlib_module_names:
                problems.append(
                    f"{_location(path, node)}: `{name}` is outside the shared turn dependencies. "
                    "Fix: import the standard library or a listed module."
                )
    return problems


def initializer_violations(path: Path, source: str, *, version_required: bool = True) -> list[str]:
    """Return violations of the inert parent-package initializer contract."""

    tree = ast.parse(source, filename=str(path))
    body = list(tree.body)
    valid_docstring = ast.get_docstring(tree) is not None
    valid_version = bool(
        len(body) == 2
        and isinstance(body[1], ast.Assign)
        and len(body[1].targets) == 1
        and isinstance(body[1].targets[0], ast.Name)
        and body[1].targets[0].id == "__version__"
        and isinstance(body[1].value, ast.Constant)
        and isinstance(body[1].value.value, str)
    )
    if valid_docstring and (valid_version if version_required else len(body) == 1):
        return []
    expected = "a module docstring and one string __version__ assignment" if version_required else "a module docstring"
    line = body[-1].lineno if body else 1
    return [
        f"{path.relative_to(REPO_ROOT)}:{line}: The initializer must contain only {expected}. "
        "Fix: keep only those statements in the parent initializer."
    ]


class ServiceImportBoundary(unittest.TestCase):
    def test_each_declaring_service_imports_only_its_sources(self) -> None:
        for service, sources in declared_sources().items():
            files = service_files(sources)
            with self.subTest(service=service):
                self.assertTrue(files)
            modules = declared_modules(sources)
            dependencies = frozenset() if service in parse_service_names() else ALLOWED_DEPENDENCIES
            for path in sorted(files):
                with self.subTest(service=service, path=path):
                    deferred = DEFERRED_DEPENDENCIES.get(path.relative_to(REPO_ROOT).as_posix(), frozenset())
                    self.assertEqual(
                        import_violations(
                            path, path.read_text(), modules,
                            allowed_dependencies=dependencies, deferred_dependencies=deferred,
                        ),
                        [],
                    )

    def test_the_converter_defers_its_one_image_library(self) -> None:
        self.assertEqual(DEFERRED_DEPENDENCIES["gideon/parse/converter.py"], frozenset({"docling"}))
        path = REPO_ROOT / "gideon/parse/converter.py"
        deferred = DEFERRED_DEPENDENCIES["gideon/parse/converter.py"]
        sources = declared_sources()
        for service in (*parse_service_names(), WORKER_SERVICE_NAME):
            with self.subTest(service=service):
                modules = declared_modules(sources[service])
                inside = "def load() -> None:\n    from docling.document_converter import DocumentConverter\n"
                self.assertEqual(
                    import_violations(path, inside, modules, allowed_dependencies=frozenset(),
                                      deferred_dependencies=deferred),
                    [],
                )
                for source in ("import docling\n", "def load() -> None:\n    import onnxruntime\n"):
                    problems = import_violations(path, source, modules, allowed_dependencies=frozenset(),
                                                 deferred_dependencies=deferred)
                    self.assertEqual(len(problems), 1)
                    self.assertIn("neither stdlib nor an allowed image dependency", problems[0])

    def test_worker_snapshot_requires_the_declared_feedback_shapes(self) -> None:
        path = REPO_ROOT / "gideon/host/owuitables.py"
        modules = declared_modules(declared_sources()[WORKER_SERVICE_NAME])
        shapes = "gideon.host.owuifeedbackshapes"
        self.assertIn(module_name(path), modules)
        self.assertIn(shapes, modules)
        source = path.read_text()
        self.assertEqual(import_violations(path, source, modules), [])
        self.assertTrue(import_violations(path, source, modules - {shapes}))

    def test_parse_image_refuses_imports_of_other_services_dependencies(self) -> None:
        sources = declared_sources()
        for service in parse_service_names():
            with self.subTest(service=service):
                modules = declared_modules(sources[service])
                path = REPO_ROOT / "gideon/parse/server.py"
                self.assertEqual(
                    import_violations(path, "import socket", modules, allowed_dependencies=frozenset()), [],
                )
                problems = import_violations(path, "import httpx", modules, allowed_dependencies=frozenset())
                self.assertEqual(len(problems), 1)
                self.assertIn("neither stdlib nor an allowed image dependency", problems[0])

    def test_parent_initializer_contains_only_version_and_docstring(self) -> None:
        self.assertEqual(
            initializer_violations(PARENT_INITIALIZER, PARENT_INITIALIZER.read_text()), []
        )

    def test_file_source_parents_contain_only_a_docstring(self) -> None:
        for path in FILE_SOURCE_PARENTS:
            with self.subTest(path=path):
                self.assertEqual(initializer_violations(path, path.read_text(), version_required=False), [])

    def test_turn_collection_is_registered(self) -> None:
        self.assertIn(TURN_COLLECTION, {collection.name for collection in COLLECTIONS})

    def test_turn_http_clients_are_mounted_with_their_dependencies(self) -> None:
        modules = api_modules()
        for name, dependencies in (
            ("rerank.py", {"httpx"}),
            ("matterlegs.py", {"httpx", "psycopg"}),
            ("repair.py", {"anyio", "httpx"}),
        ):
            with self.subTest(name=name):
                path = REPO_ROOT / "gideon/turn" / name
                self.assertIn(module_name(path), modules)
                source = path.read_text()
                imports = {
                    alias.name.partition(".")[0]
                    for node, _ in _imports(ast.parse(source)) if isinstance(node, ast.Import)
                    for alias in node.names
                }
                self.assertLessEqual(dependencies, imports)
                self.assertEqual(import_violations(path, source, modules), [])

    def test_matter_snapshot_and_status_are_mounted_with_their_dependencies(self) -> None:
        modules = api_modules()
        for name in ("readycount", "matterstatus"):
            with self.subTest(name=name):
                path = REPO_ROOT / "gideon/turn" / f"{name}.py"
                self.assertIn(module_name(path), modules)
                self.assertEqual(import_violations(path, path.read_text(encoding="utf-8"), modules), [])

    def test_carry_and_cited_cases_are_mounted_record_readers_and_provenance_stays_driver_free(self) -> None:
        modules = api_modules()
        for reader in ("carry", "citedcases"):
            with self.subTest(reader=reader):
                path = REPO_ROOT / f"gideon/turn/{reader}.py"
                self.assertIn(module_name(path), modules)
                source = path.read_text(encoding="utf-8")
                self.assertEqual(import_violations(path, source, modules), [])
                dependencies = {
                    name for node, _ in _imports(ast.parse(source))
                    for name in ([alias.name for alias in node.names] if isinstance(node, ast.Import) else [node.module])
                }
                self.assertLessEqual({"anyio", guardrail.TRIP_DRIVER_MODULE}, dependencies)
        provenance = REPO_ROOT / "gideon/turn/provenance.py"
        code = ast.parse(provenance.read_text(encoding="utf-8"))
        for node, _ in _imports(code):
            names = {alias.name for alias in node.names}
            if isinstance(node, ast.ImportFrom):
                names.add(node.module or "")
            self.assertTrue(names.isdisjoint({
                "carry", "gideon.turn.carry", "citedcases", "gideon.turn.citedcases", "anyio", guardrail.TRIP_DRIVER_MODULE,
            }))

    def test_shared_turn_modules_only_use_standard_library_dependencies(self) -> None:
        for relative in SHARED_TURN_SOURCES:
            path = REPO_ROOT / relative
            with self.subTest(path=relative):
                self.assertEqual(shared_turn_import_violations(path, path.read_text(encoding="utf-8")), [])

    def test_shared_turn_imports_require_each_gideon_module_to_be_listed(self) -> None:
        path = REPO_ROOT / "gideon/turn/research.py"
        self.assertEqual(shared_turn_import_violations(path, "from . import config"), [])
        for statement in (
            "import gideon.turn.endpoint",
            "from gideon.turn.endpoint import TurnEndpoint",
            "from gideon.turn import endpoint",
            "from . import config, endpoint",
        ):
            with self.subTest(statement=statement):
                error, = shared_turn_import_violations(path, statement)
                self.assertIn("`gideon.turn.endpoint` is outside the shared turn dependencies", error)

    def test_only_the_image_only_adapter_may_be_imported_where_used(self) -> None:
        self.assertEqual(DEFERRED_MODULES, {"gideon.casecite.adapter"})
        path = REPO_ROOT / "gideon/worker/caselaw.py"
        modules = declared_modules(declared_sources()[WORKER_SERVICE_NAME])
        allowed = "def deferred() -> None:\n    from gideon.casecite.adapter import find_citations\n"
        self.assertEqual(import_violations(path, allowed, modules), [])
        refused = "def deferred() -> None:\n    from gideon.casecite.found import FoundCitation\n"
        errors = import_violations(path, refused, modules)
        self.assertEqual(len(errors), 1)
        self.assertIn("deferred import", errors[0])

    def test_api_and_turn_defer_the_case_adapter_only_in_objects(self) -> None:
        sources = declared_sources()[API_SERVICE_NAME]
        self.assertTrue({"gideon/extraction", "gideon/casecite"} <= set(sources))
        modules = declared_modules(sources)
        loader = REPO_ROOT / "gideon/turn/objects.py"
        for statement in (
            "from gideon.casecite.adapter import extract_indexed_case_cites",
            "from gideon.casecite import adapter",
            "from ..casecite import adapter",
            "import gideon.casecite.adapter",
        ):
            with self.subTest(statement=statement):
                deferred = f"def load() -> None:\n    {statement}\n"
                self.assertEqual(import_violations(loader, deferred, modules), [])
                for path, source in (
                    (loader, statement),
                    (REPO_ROOT / "gideon/turn/endpoint.py", deferred),
                    (REPO_ROOT / "gideon/api/app.py", deferred),
                ):
                    with self.subTest(path=path):
                        error, = import_violations(path, source, modules)
                        self.assertIn("must be deferred in gideon/turn/objects.py", error)

    def test_unlisted_import_at_module_and_function_scope_is_rejected(self) -> None:
        path = REPO_ROOT / "gideon/api/app.py"
        modules = api_modules()
        for source in ("import not_in_the_image\n", "def deferred() -> None:\n    import not_in_the_image\n"):
            with self.subTest(source=source):
                errors = import_violations(path, source, modules)
                self.assertTrue(errors)
                self.assertIn("app.py", errors[0])
                self.assertIn("Fix:", errors[0])

    def test_deferred_gideon_import_is_rejected(self) -> None:
        path = REPO_ROOT / "gideon/api/app.py"
        modules = api_modules()
        errors = import_violations(path, "def deferred() -> None:\n    from .settings import Settings\n", modules)
        self.assertTrue(errors)
        self.assertIn("deferred import", errors[0])
        self.assertIn(":2:", errors[0])

    def test_bare_package_import_is_rejected(self) -> None:
        path = REPO_ROOT / "gideon/api/app.py"
        modules = api_modules()
        errors = import_violations(path, "from gideon import host\n", modules)
        self.assertTrue(errors)
        self.assertIn("bare gideon package", errors[0])

    def test_deferred_dependency_import_is_allowed(self) -> None:
        path = REPO_ROOT / "gideon/api/app.py"
        modules = api_modules()
        self.assertEqual(
            import_violations(path, "def deferred() -> None:\n    import httpx\n", modules), []
        )

    def test_trip_driver_is_an_ordinary_image_dependency(self) -> None:
        path = REPO_ROOT / "gideon/api/app.py"
        source = f"import {guardrail.TRIP_DRIVER_MODULE}\n"
        modules = api_modules()
        self.assertEqual(import_violations(path, source, modules), [])

    def test_shared_judge_import_requires_its_own_declared_source(self) -> None:
        path = REPO_ROOT / "gideon/api/app.py"
        sources = declared_sources()[API_SERVICE_NAME]
        source = "from gideon.guardrail import judge\n"
        self.assertEqual(import_violations(path, source, declared_modules(sources)), [])
        api_only = ("gideon/api",)
        errors = import_violations(path, source, declared_modules(api_only))
        self.assertTrue(errors)
        self.assertIn("gideon.guardrail", errors[0])
        self.assertIn("service's declared sources", errors[0])

    def test_hook_can_import_the_allowlist_alone_from_parse(self) -> None:
        path = REPO_ROOT / "gideon/api/process.py"
        sources = declared_sources()[API_SERVICE_NAME]
        modules = declared_modules(sources)
        self.assertEqual({module for module in modules if module.startswith("gideon.parse")},
                         {"gideon.parse.allowlist"})
        statement = "from gideon.parse.allowlist import accepted_sentence"
        self.assertEqual(import_violations(path, statement, modules), [])
        without_allowlist = tuple(source for source in sources if source != "gideon/parse/allowlist.py")
        error, = import_violations(path, statement, declared_modules(without_allowlist))
        self.assertIn("gideon.parse.allowlist", error)
        self.assertIn("service's declared sources", error)
        for statement in ("from gideon.parse.limits import BOUND_REASONS", "from gideon.parse import filetype"):
            with self.subTest(statement=statement):
                self.assertTrue(import_violations(path, statement, modules))

    def test_parent_initializer_rejects_an_added_statement(self) -> None:
        for path in (PARENT_INITIALIZER, *FILE_SOURCE_PARENTS):
            with self.subTest(path=path):
                source = path.read_text() + "\nanswer = 1\n"
                errors = initializer_violations(path, source, version_required=path == PARENT_INITIALIZER)
                self.assertTrue(errors)
                self.assertIn("initializer", errors[0])
                self.assertIn("Fix:", errors[0])


if __name__ == "__main__":
    unittest.main()
