"""Keep frontend event shapes out of the Research service's sources."""

import ast
import re
import unittest
from collections.abc import Iterable, Iterator
from pathlib import Path
from tempfile import TemporaryDirectory

from test_service_import_boundary import REPO_ROOT, service_files

from gideon.host.render.api import API_SERVICE_NAME
from gideon.host.render.services import declared_sources

_EVENTS_MODULE = Path("gideon/turn/events.py")
# General uses the frontend's status event to display and store reasoning progress.
_GENERAL_PROGRESS = Path("gideon/api/progress.py")
_FRONTEND_EVENT_NAMES = frozenset({
    "status", "message", "replace", "source", "citation", "files", "embeds",
    "chat:message:delta", "chat:message", "chat:message:files", "chat:message:embeds",
    "chat:message:error", "chat:completion", "response:completion", "chat:title", "chat:tags",
    "notification", "confirmation", "input", "execute", "chat:reload", "chat:list",
    "chat:active", "chat:tasks:cancel", "chat:message:tasks", "chat:message:follow_ups",
    "chat:outlet", "chat:message:favorite", "context_compaction", "request:user_input",
})


def _frontend_event_name(value: object) -> bool:
    return isinstance(value, str) and (value in _FRONTEND_EVENT_NAMES or value.startswith("terminal:"))


def _literal_fields(node: ast.Dict) -> Iterator[tuple[str, ast.expr]]:
    for key, value in zip(node.keys, node.values, strict=True):
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            yield key.value, value


def _event_uses(path: Path, tree: ast.Module) -> Iterator[tuple[int, str]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in _literal_fields(node):
                if key == "type" and isinstance(value, ast.Constant) and _frontend_event_name(value.value):
                    yield value.lineno, f"frontend event type {value.value!r}"
                if (
                    key == "event" and isinstance(value, ast.Dict)
                    and {"type", "data"} <= {name for name, _ in _literal_fields(value)}
                ):
                    yield value.lineno, "frontend event chunk"
        elif (
            isinstance(node, ast.Constant) and isinstance(node.value, str)
            and ":" in node.value and _frontend_event_name(node.value)
        ):
            yield node.lineno, f"frontend event name {node.value!r}"

    if path != _EVENTS_MODULE:
        return
    for statement in tree.body:
        match statement:
            case (
                ast.Assign(targets=[ast.Name(id="EventKind")], value=definition)
                | ast.AnnAssign(target=ast.Name(id="EventKind"), value=ast.expr() as definition)
                | ast.TypeAlias(name=ast.Name(id="EventKind"), value=definition)
            ):
                for member in ast.walk(definition):
                    if isinstance(member, ast.Constant) and _frontend_event_name(member.value):
                        yield member.lineno, f"frontend event in EventKind {member.value!r}"


def _assert_no_frontend_events(
    case: unittest.TestCase, sources: Iterable[Path], *, root: Path = REPO_ROOT,
    exempt: Path | None = _GENERAL_PROGRESS,
) -> None:
    findings: list[str] = []
    for source in sorted(sources):
        path = source.relative_to(root)
        if path == exempt:
            continue
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(path))
        findings.extend(f"{path}:{line}: {reason}" for line, reason in _event_uses(path, tree))
    if findings:
        case.fail("\n".join((*findings, "Keep frontend events in the frontend adapter.")))


class FrontendEventBoundary(unittest.TestCase):
    def setUp(self) -> None:
        self.sources = service_files(declared_sources()[API_SERVICE_NAME])

    def test_declared_api_sources_use_service_events(self) -> None:
        self.assertIn(REPO_ROOT / _EVENTS_MODULE, self.sources)
        _assert_no_frontend_events(self, self.sources)

    def test_planted_frontend_event_shapes_are_caught(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / _EVENTS_MODULE
            path.parent.mkdir(parents=True)
            control = 'ordinary = {"status": "status", "source": "source", "event": {"time": 1}}\n'
            path.write_text(control, encoding="utf-8")
            _assert_no_frontend_events(self, (path,), root=root)
            for source, finding in (
                ('value = {"type": "status", "data": {}}', "frontend event type 'status'"),
                ('value = {"event": {"type": "fictitious", "data": {}}}', "frontend event chunk"),
                ('value = "chat:completion"', "frontend event name 'chat:completion'"),
                ('value = "terminal:fictitious"', "frontend event name 'terminal:fictitious'"),
                ('EventKind = Literal["passage", "source"]', "frontend event in EventKind 'source'"),
            ):
                with self.subTest(finding=finding):
                    path.write_text(control + source + "\n", encoding="utf-8")
                    with self.assertRaisesRegex(AssertionError, re.escape(f"{_EVENTS_MODULE}:2: {finding}")):
                        _assert_no_frontend_events(self, (path,), root=root)

    def test_general_progress_needs_its_exemption(self) -> None:
        source = REPO_ROOT / _GENERAL_PROGRESS
        self.assertIn(source, self.sources)
        _assert_no_frontend_events(self, (source,))
        with self.assertRaisesRegex(AssertionError, rf"{re.escape(str(_GENERAL_PROGRESS))}:\d+: frontend event type"):
            _assert_no_frontend_events(self, (source,), exempt=None)
