"""Standing panel figures and metrics reads over invented sittings."""

import json
import re
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

from test_improvement_omissionruns import reader_context
from test_improvement_proposals import ReadOnlyHost, _reader_argv

from gideon.evaluation import panel_record
from gideon.host.report import Problem
from gideon.improvement import panelsittings, triggers
from gideon.improvement.sections import read_fix
from gideon.improvement.sections.triggers import evaluate_trigger, render_row

ROOT = Path(__file__).resolve().parent.parent
SITTINGS_PATH = ROOT / "tests/fixtures/improvement/panel-sittings.jsonl"
BOARD_PATH = ROOT / "compose/grafana/dashboards/evaluation.json"
EXPECTED_FIGURES = {panelsittings.PANEL_DISAGREEMENT_PCT: (20.0, 66.7, 50.0, 100.0, 0.0)}


class PanelFigures(unittest.TestCase):
    def setUp(self) -> None:
        lines = tuple(SITTINGS_PATH.read_text(encoding="utf-8").splitlines())
        rows = panelsittings.parse_rows(lines)
        self.assertIsInstance(rows, tuple)
        assert isinstance(rows, tuple)
        self.sittings = rows

    def test_parse_rows_keeps_every_recording_in_input_order(self) -> None:
        lines = SITTINGS_PATH.read_text(encoding="utf-8").splitlines()
        expected = [(row["packet_digest"], row["kind"]) for row in map(json.loads, lines)]
        self.assertEqual([(sitting.packet_digest, sitting.kind) for sitting in self.sittings], expected)

    def test_definition_matches_the_panel_record(self) -> None:
        self.assertEqual(panelsittings.DEFINITION_ID, panel_record.DEFINITION)

    def test_version_pattern_matches_the_board_order(self) -> None:
        board = json.loads(BOARD_PATH.read_text(encoding="utf-8"))
        panel = next(panel for panel in board["panels"] if panel["title"] == "Judge and panel disagreement by release")
        [target] = panel["targets"]
        match = re.search(r"ORDER BY regexp_match\(product_version, '([^']+)'\)", target["rawSql"])
        assert match is not None
        self.assertEqual(panelsittings.VERSION_PATTERN, match[1])

    def test_figures_use_standing_random_parts_in_version_order(self) -> None:
        for sittings in (self.sittings, self.sittings[::-1]):
            self.assertEqual(panelsittings.figures(iter(sittings)), EXPECTED_FIGURES)

    def test_only_rehearsals_second_readers_and_an_empty_standing_random_part_supply_no_figure(self) -> None:
        sittings = (
            sitting for sitting in self.sittings
            if sitting.kind != panel_record.SITTING or sitting.product_version == "0.4.11"
        )
        self.assertEqual(panelsittings.figures(sittings), {})

    def test_fallback_verdicts_use_the_committed_condition(self) -> None:
        loaded = triggers.load_trigger_registry(triggers.default_triggers_path())
        assert loaded.registry is not None, loaded.errors
        trigger = loaded.registry.by_id["judge-fallback"]
        for versions, expected, progress in (
            ({"0.4.9", "0.4.10", "0.4.11"}, "fired", "2 of 2 measured"),
            ({"0.4.10"}, "not yet measurable", "1 of 2 measured"),
            ({"0.4.9", "0.4.10", "0.4.11", "0.4.12"}, "not fired", "2 of 2 measured"),
        ):
            with self.subTest(versions=versions):
                figures = panelsittings.figures(s for s in self.sittings if s.product_version in versions)
                row = render_row(evaluate_trigger(trigger, figures))
                self.assertEqual(row.state, expected)
                self.assertIn(progress, row.detail)


class PanelRead(unittest.TestCase):
    def test_reads_the_whole_record_once_through_the_metrics_query(self) -> None:
        host = ReadOnlyHost(run_stdout=SITTINGS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(panelsittings.read(reader_context(host)), EXPECTED_FIGURES)
        self.assertEqual(host.calls, [(_reader_argv(), panel_record.SITTINGS_SQL)])
        self.assertFalse(host.write_attempted)

    def test_empty_record_reads_no_figures(self) -> None:
        host = ReadOnlyHost()
        self.assertEqual(panelsittings.read(reader_context(host)), {})
        self.assertEqual(host.calls, [(_reader_argv(), panel_record.SITTINGS_SQL)])

    def test_query_problem_passes_through(self) -> None:
        problem = Problem("fictional query failure", "Restore the fictional metrics reader.")
        query = Mock(return_value=problem)
        context = replace(reader_context(ReadOnlyHost()), query=query)
        self.assertIs(panelsittings.read(context), problem)
        query.assert_called_once_with(panel_record.SITTINGS_SQL)

    def test_unreadable_lines_are_counted_without_quoting_them(self) -> None:
        line = SITTINGS_PATH.read_text(encoding="utf-8").splitlines()[0]
        sentinel = "FICTIONAL_PRIVATE_PANEL_INPUT"
        malformed = (f'{{"{sentinel}":', json.dumps([sentinel]), json.dumps({**json.loads(line), "kind": sentinel}))
        host = ReadOnlyHost(run_stdout="\n".join((line, *malformed)))
        result = panelsittings.read(reader_context(host))
        assert isinstance(result, Problem)
        self.assertEqual(result.problem, f"metrics reader returned {len(malformed)} unreadable panel sitting rows")
        self.assertEqual(result.fix, read_fix())
        self.assertNotIn(sentinel, result.problem + result.fix)
        self.assertEqual(host.calls, [(_reader_argv(), panel_record.SITTINGS_SQL)])
