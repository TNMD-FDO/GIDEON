"""Contracts for shared section helpers, imports, and registration."""

import ast
import unittest
from dataclasses import MISSING, fields
from datetime import UTC, datetime, timedelta
from importlib import import_module
from importlib.util import resolve_name
from pathlib import Path
from unittest.mock import Mock, call

from gideon.host.report import Problem
from gideon.improvement import proposals, sections
from gideon.improvement.sections import (
    FEEDBACK_WINDOW_DAYS,
    TIME_FORMAT,
    Context,
    parse_lenient,
    parse_lines,
    read_fix,
    utc_time,
    window_cutoff,
)
from gideon.turn import finalset, plan, turnlog

ROOT = Path(__file__).resolve().parent.parent
IMPROVEMENT = ROOT / "gideon" / "improvement"
SECTIONS = IMPROVEMENT / "sections"
SECTION_PACKAGE = "gideon.improvement.sections"
NOW = 2_000_000_000.25
PARSE_PROBLEM = "fictional metrics read returned {count} unreadable rows"


def _source_tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _imported_names(node: ast.Import | ast.ImportFrom, package: str) -> tuple[str, ...]:
    if isinstance(node, ast.Import):
        return tuple(alias.name for alias in node.names)

    target = node.module or ""
    if node.level:
        target = resolve_name("." * node.level + target, package)
    return tuple(f"{target}.{alias.name}" for alias in node.names)


class SharedSectionHelpers(unittest.TestCase):
    def test_context_readers_have_no_defaults(self) -> None:
        bound = [field for field in fields(Context) if field.init]
        self.assertTrue({"query", "feedback", "candidates", "kept_turns"} <= {f.name for f in bound})
        for field in bound:
            with self.subTest(reader=field.name):
                self.assertIs(field.default, MISSING)
                self.assertIs(field.default_factory, MISSING)

    def test_window_cutoff_uses_default_and_explicit_days(self) -> None:
        self.assertEqual(window_cutoff(NOW), NOW - FEEDBACK_WINDOW_DAYS * 24 * 60 * 60)
        days = 90
        self.assertEqual(window_cutoff(NOW, days), NOW - days * 24 * 60 * 60)

    def test_utc_time_formats_known_instants(self) -> None:
        for seconds, expected in (
            (0, "1970-01-01T00:00:00Z"),
            (1_234_567_890, "2009-02-13T23:31:30Z"),
        ):
            with self.subTest(seconds=seconds):
                self.assertEqual(utc_time(seconds), expected)

    def test_formatted_cutoff_matches_datetime_subtraction(self) -> None:
        cutoff = datetime.fromtimestamp(NOW, UTC) - timedelta(days=FEEDBACK_WINDOW_DAYS)
        self.assertEqual(utc_time(window_cutoff(NOW)), cutoff.strftime(TIME_FORMAT))

    def test_lenient_read_keeps_order_and_filters_only_unreadable_counts(self) -> None:
        values = {"fictional-first": 2, "fictional-second": 0}
        lines = ("fictional-old", "fictional-first", "fictional-recent", "fictional-second")
        self.assertEqual(parse_lenient(lines, values.get), ((2, 0), 2))
        count = Mock(side_effect=lambda line: line != "fictional-old")
        self.assertEqual(parse_lenient(lines, values.get, count_unreadable=count), ((2, 0), 1))
        self.assertEqual(count.call_args_list, [call("fictional-old"), call("fictional-recent")])

    def test_parse_lines_returns_readable_rows_in_input_order(self) -> None:
        values = {"fictional-row-a": 0, "fictional-row-b": 2}
        lines = ("fictional-row-b", "fictional-row-a")
        self.assertEqual(parse_lines(lines, values.get, PARSE_PROBLEM), (2, 0))

    def test_parse_lines_counts_unreadable_rows_without_quoting_input(self) -> None:
        lines = (
            "fictional-unreadable-sentinel-a",
            "fictional-readable-row",
            "fictional-unreadable-sentinel-b",
        )
        read = Mock(side_effect={"fictional-readable-row": 1}.get)
        result = parse_lines(lines, read, PARSE_PROBLEM)

        self.assertEqual(read.call_args_list, [call(line) for line in lines])
        self.assertIsInstance(result, Problem)
        assert isinstance(result, Problem)
        self.assertEqual(result.problem, PARSE_PROBLEM.format(count=2))
        self.assertEqual(result.fix, read_fix())
        for line in lines:
            with self.subTest(line=line):
                self.assertNotIn(line, result.problem)
                self.assertNotIn(line, result.fix)

    def test_parse_lines_returns_empty_tuple_for_empty_input(self) -> None:
        read = Mock()
        self.assertEqual(parse_lines((), read, PARSE_PROBLEM), ())
        read.assert_not_called()


class SectionPackage(unittest.TestCase):
    def test_turn_log_words_match_the_writer(self) -> None:
        self.assertEqual(sections.TURN_LOG_TABLE, turnlog.TURN_LOG_TABLE)
        self.assertEqual(sections.ROUTES, plan.PLAN_INTENTS)
        self.assertEqual(sections.SUPPORT_LEVELS, finalset.SUPPORT_LEVELS)

    def test_shared_constants_are_defined_only_in_the_package_home(self) -> None:
        names = {"COUNTED_STATE", "SECONDS_PER_DAY", "TURN_LOG_TABLE", "ROUTES", "SUPPORT_LEVELS", "UNROUTED"}
        definitions: dict[str, list[Path]] = {name: [] for name in names}
        for path in (*sorted(SECTIONS.rglob("*.py")), IMPROVEMENT / "keptfeedback.py"):
            for node in ast.walk(_source_tree(path)):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    if node.id in names:
                        definitions[node.id].append(path)
                    self.assertNotEqual(node.id, "_SECONDS_PER_DAY")
        for name, paths in definitions.items():
            with self.subTest(name=name):
                self.assertEqual(paths, [SECTIONS / "__init__.py"])

    def test_utc_format_literal_is_written_in_the_package_home(self) -> None:
        paths = {
            path
            for path in IMPROVEMENT.rglob("*.py")
            if any(
                isinstance(node, ast.Constant) and node.value == "%Y-%m-%dT%H:%M:%SZ"
                for node in ast.walk(_source_tree(path))
            )
        }
        self.assertEqual(paths, {SECTIONS / "__init__.py"})

    def test_section_modules_and_omission_reader_do_not_import_timedelta(self) -> None:
        for path in (*sorted(SECTIONS.rglob("*.py")), IMPROVEMENT / "omissionruns.py"):
            with self.subTest(path=path.relative_to(ROOT)):
                for node in ast.walk(_source_tree(path)):
                    if isinstance(node, (ast.Import, ast.ImportFrom)):
                        self.assertNotIn(
                            "timedelta", {alias.name for alias in node.names}, f"line {node.lineno}"
                        )

    def test_package_home_and_sections_do_not_import_section_modules(self) -> None:
        paths = sorted(SECTIONS.rglob("*.py"))
        modules = {
            ".".join(path.relative_to(ROOT).with_suffix("").parts)
            for path in paths
            if path.name != "__init__.py"
        }
        for path in paths:
            with self.subTest(path=path.relative_to(ROOT)):
                package = ".".join(path.parent.relative_to(ROOT).parts)
                other_sections = modules - {f"{package}.{path.stem}"}
                for node in ast.walk(_source_tree(path)):
                    if not isinstance(node, (ast.Import, ast.ImportFrom)):
                        continue
                    for target in _imported_names(node, package):
                        self.assertFalse(
                            any(
                                target == name or target.startswith(f"{name}.")
                                for name in other_sections
                            ),
                            f"line {node.lineno} imports {target}",
                        )

    def test_sections_have_matching_names_and_register_in_report_order(self) -> None:
        names = ("triggers", "feedback", "review", "guardrail", "shape", "upstream", "demand", "challenger")
        self.assertEqual(len(proposals.SECTIONS), len(names))
        for name, registered in zip(names, proposals.SECTIONS, strict=True):
            with self.subTest(section=name):
                module = import_module(f"{SECTION_PACKAGE}.{name}")
                class_name = f"{name.capitalize()}Section"
                section_class = getattr(module, class_name)
                section = getattr(module, f"{name.upper()}_SECTION")
                self.assertEqual(section_class.__name__, class_name)
                self.assertEqual(section_class.__module__, module.__name__)
                self.assertIs(type(section), section_class)
                self.assertEqual(section.name, name)
                self.assertIs(registered, section)
