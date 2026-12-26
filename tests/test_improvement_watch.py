"""Trigger evaluation and measure figures for the read-only report."""

import json
import os
import subprocess
import unittest
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import get_args
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from test_improvement_feedback import SITE_PATH, SITE_TEXT
from test_improvement_omissionruns import fixture_readings, reader_context, tag_listing
from test_improvement_panelsittings import SITTINGS_PATH
from test_improvement_proposals import (
    DEMAND_MAP_ROWS_PATH,
    REGISTRY_PATH,
    SUPPORT_RUNS_PATH,
    ReadOnlyHost,
)
from test_improvement_ratingwindows import _reading, _turn
from test_improvement_shape import NOW

from gideon.evaluation import evalset, judgments, panel_record
from gideon.host import site
from gideon.host.report import Problem
from gideon.host.sysio import Command, PathLike
from gideon.improvement import candidatesfile, candidateswait, triggers
from gideon.improvement.feedback import SectionRatings
from gideon.improvement.measures import READERS
from gideon.improvement.sections import (
    FEEDBACK_WINDOW_DAYS,
    Context,
    SectionReport,
    shape,
    window_cutoff,
)
from gideon.improvement.sections.triggers import (
    TRIGGERS_SECTION,
    evaluate_clause,
    evaluate_trigger,
    render_row,
)

ROOT = Path(__file__).resolve().parent.parent


def _clause(
    op: triggers.TriggerOp,
    *,
    value: int | float = 4,
    runs: int = 1,
    figure: str = "fictional_metric",
) -> triggers.Clause:
    return triggers.Clause(figure=figure, op=op, value=value, runs=runs)


def _trigger(
    *clauses: triggers.Clause,
    baseline: int | float | None = None,
    combinator: triggers.ConditionCombinator = "all",
) -> triggers.Trigger:
    return triggers.Trigger(
        id="fictional-trigger",
        reopens="§99.9",
        register="E99",
        measure="unavailable",
        state="watching",
        condition=triggers.Condition(tuple(clauses), combinator=combinator),
        says="This sentence is fictitious and must not appear in a row.",
        ruled=None,
        baseline=baseline,
    )


class ClauseEvaluation(unittest.TestCase):
    """The condition grammar's comparisons and release counts are deterministic."""

    def test_operator_boundaries(self) -> None:
        cases: tuple[tuple[triggers.TriggerOp, int, str], ...] = (
            ("above", 3, "fails"),
            ("above", 4, "fails"),
            ("above", 5, "holds"),
            ("at-least", 3, "fails"),
            ("at-least", 4, "holds"),
            ("at-least", 5, "holds"),
            ("below", 3, "holds"),
            ("below", 4, "fails"),
            ("below", 5, "fails"),
        )
        for op, number, expected in cases:
            with self.subTest(op=op, number=number):
                verdict = evaluate_clause(_clause(op), {"fictional_metric": (number,)})
                self.assertEqual(verdict.state, expected)
                self.assertEqual(verdict.values, (number,))
                self.assertEqual(verdict.measured, 1)

    def test_runs_accept_enough_values_and_refuse_too_few(self) -> None:
        clause = _clause("above", value=2, runs=2)
        enough = evaluate_clause(clause, {"fictional_metric": (3, 4, 1)})
        self.assertEqual(enough.state, "holds")
        self.assertEqual(enough.values, (3, 4))
        self.assertEqual(enough.measured, 2)

        exactly = evaluate_clause(clause, {"fictional_metric": (3, 4)})
        self.assertEqual(exactly.state, "holds")
        self.assertEqual(exactly.values, (3, 4))

        too_few = evaluate_clause(clause, {"fictional_metric": (3,)})
        self.assertEqual(too_few.state, "unmeasurable")
        self.assertEqual(too_few.measured, 1)

    def test_missing_figure_is_unmeasurable(self) -> None:
        verdict = evaluate_clause(_clause("above"), {})
        self.assertEqual(verdict.state, "unmeasurable")
        self.assertEqual(verdict.values, ())
        self.assertEqual(verdict.measured, 0)


class TriggerEvaluation(unittest.TestCase):
    """The condition's combinator decides how clause verdicts combine."""

    def test_trigger_verdict_precedence(self) -> None:
        failing_and_missing = _trigger(
            _clause("above", figure="failure"),
            _clause("above", figure="missing"),
        )
        self.assertEqual(
            evaluate_trigger(failing_and_missing, {"failure": (0,)}).state,
            "not fired",
        )

        holding = _trigger(_clause("at-least", value=4))
        self.assertEqual(
            evaluate_trigger(holding, {"fictional_metric": (4,)}).state,
            "fired",
        )

        not_measurable = _trigger(_clause("at-least"))
        self.assertEqual(evaluate_trigger(not_measurable, {}).state, "not yet measurable")

    def test_any_verdict_requires_a_hold_to_fire_or_all_failures_to_rule_it_out(self) -> None:
        trigger = _trigger(
            _clause("at-least", figure="fictional_first"),
            _clause("at-least", figure="fictional_second"),
            combinator="any",
        )
        for figures, expected in (
            ({"fictional_first": (1,), "fictional_second": (4,)}, "fired"),
            ({"fictional_second": (4,)}, "fired"),
            ({"fictional_first": (1,), "fictional_second": (2,)}, "not fired"),
            ({"fictional_first": (1,)}, "not yet measurable"),
            ({}, "not yet measurable"),
        ):
            with self.subTest(figures=figures):
                self.assertEqual(evaluate_trigger(trigger, figures).state, expected)

    def test_any_row_adds_its_leading_word_to_the_existing_clause_detail(self) -> None:
        clauses = (
            _clause("at-least", value=12, figure="fictional_first"),
            _clause("below", value=8, figure="fictional_second"),
        )
        figures = {"fictional_first": (12,), "fictional_second": (2,)}
        expected = "fictional_first 12 at-least 12; fictional_second 2 below 8; reopens §99.9 (E99)"
        all_row = render_row(evaluate_trigger(_trigger(*clauses), figures))
        any_row = render_row(evaluate_trigger(_trigger(*clauses, combinator="any"), figures))
        self.assertEqual(all_row.detail, expected)
        self.assertEqual(any_row.detail, f"any: {expected}")

    def test_rows_render_each_verdict_baseline_and_run_count(self) -> None:
        trigger = _trigger(_clause("above", value=2, runs=2), baseline=1)
        cases: tuple[tuple[Mapping[str, tuple[int | float, ...]], str, str], ...] = (
            ({"fictional_metric": (3, 4)}, "fired", "2 of 2 measured"),
            ({"fictional_metric": (1, 3)}, "not fired", "2 of 2 measured"),
            ({"fictional_metric": (3,)}, "not yet measurable", "1 of 2 measured"),
        )
        for figures, state, measured in cases:
            with self.subTest(state=state):
                row = render_row(evaluate_trigger(trigger, figures))
                self.assertEqual(row.name, trigger.id)
                self.assertEqual(row.state, state)
                self.assertIn("fictional_metric", row.detail)
                self.assertIn("on 2 runs", row.detail)
                self.assertIn(measured, row.detail)
                self.assertIn("reopens §99.9 (E99)", row.detail)
                self.assertIn("baseline 1", row.detail)
                self.assertNotIn(trigger.says, row.detail)
        missing = render_row(evaluate_trigger(trigger, {}))
        self.assertIn("unmeasured", missing.detail)


class MeasureHost:
    """Dict-backed filesystem seam for committed eval-set measure reads."""

    def __init__(
        self,
        files: Mapping[str, str] | None = None,
        directories: tuple[str, ...] = (),
    ) -> None:
        self.files = dict(files or {})
        self.directories = set(directories)

    def run(
        self,
        argv: Command,
        *,
        check: bool = False,
        input: str | None = None,
        cwd: PathLike | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del check, input, cwd, env, timeout, passthrough
        return subprocess.CompletedProcess(list(argv), 0, "", "")

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        key = os.fspath(path)
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def exists(self, path: PathLike) -> bool:
        key = os.fspath(path)
        return key in self.files or key in self.directories

    def listdir(self, path: PathLike) -> list[str]:
        key = os.fspath(path).rstrip("/")
        if key not in self.directories:
            raise FileNotFoundError(key)
        prefix = f"{key}/"
        children = {
            child[len(prefix) :].split("/", 1)[0]
            for child in (*self.files, *self.directories)
            if child.startswith(prefix) and child != key
        }
        return sorted(children)


def _context(host: MeasureHost) -> Context:
    registry = triggers.TriggerRegistry(1, (), {}, ())
    return Context(
        host=host,  # type: ignore[arg-type]
        checkout_root=ROOT,
        rendered_dir=Path("/etc/gideon/rendered"),
        registry=registry,
        build_box=False,
        query=lambda _sql: (),
        feedback=lambda: SectionRatings((), 0, 0, "listed", FEEDBACK_WINDOW_DAYS),
        candidates=dict,
        kept_turns=lambda: "off",
        now=lambda: 0.0,
    )


def _judgment(query_id: str, index: int, assessment: str) -> judgments.Judgment:
    return judgments.Judgment(
        query_id=query_id,
        source_id=f"fictional/source-{index}",
        sha256=f"{index:064x}",
        start=0,
        end=1,
        grade=2,
        grader="CHU-attorney-1" if assessment == "primary" else "TRAD-attorney-1",
        assessment=assessment,
    )


class EvalSetReader(unittest.TestCase):
    """The eval-set reader counts unique ids without exposing judgments text."""

    def setUp(self) -> None:
        self.set_root = ROOT / evalset.SET_ROOT
        self.judgments_path = self.set_root / judgments.JUDGMENTS_PATH
        self.held_out = evalset.held_out_path(self.set_root / "judgments" / "queries.jsonl")

    def test_absent_judgments_file_is_zero_without_a_parse(self) -> None:
        host = MeasureHost()
        result = READERS["eval-set"].read(_context(host))
        self.assertEqual(result, {"judged_queries": (0,), "held_out_ids": (0,)})

    def test_primary_count_deduplicates_query_ids_and_excludes_second_grades(self) -> None:
        records = (
            _judgment("judgments-001", 1, "primary"),
            _judgment("judgments-001", 1, "second"),
            _judgment("judgments-002", 2, "primary"),
        )
        text = "".join(judgments.serialize(record) for record in records)
        host = MeasureHost({os.fspath(self.judgments_path): text})
        result = READERS["eval-set"].read(_context(host))
        self.assertEqual(result, {"judged_queries": (2,), "held_out_ids": (0,)})

    def test_malformed_judgments_return_the_parser_fix_without_line_text(self) -> None:
        sentinel = "FICTIONAL_MALFORMED_JUDGMENTS_LINE"
        host = MeasureHost({os.fspath(self.judgments_path): f"{sentinel}\n"})
        result = READERS["eval-set"].read(_context(host))
        self.assertIsInstance(result, Problem)
        assert isinstance(result, Problem)
        self.assertEqual(result.fix, judgments.JUDGMENT_LINE_FIX)
        self.assertNotIn(sentinel, result.problem)
        self.assertNotIn(sentinel, result.fix)

    def test_held_out_list_absent_empty_and_repeated_ids(self) -> None:
        absent = READERS["eval-set"].read(_context(MeasureHost()))
        self.assertEqual(absent, {"judged_queries": (0,), "held_out_ids": (0,)})

        empty_host = MeasureHost({os.fspath(self.held_out): ""})
        empty = READERS["eval-set"].read(_context(empty_host))
        self.assertEqual(empty, {"judged_queries": (0,), "held_out_ids": (0,)})

        repeated_host = MeasureHost(
            {
                os.fspath(self.held_out): (
                    "fictional-id\nfictional-shared-id\nfictional-shared-id\n"
                    " fictional-shared-id \nfictional-other-id\n\n"
                ),
            }
        )
        repeated = READERS["eval-set"].read(_context(repeated_host))
        self.assertEqual(repeated, {"judged_queries": (0,), "held_out_ids": (3,)})

    def test_held_out_read_failure_returns_a_problem_without_diagnostics(self) -> None:
        sentinel = "FICTIONAL_HELD_OUT_READ_DIAGNOSTIC"
        for error in (OSError(sentinel), UnicodeError(sentinel)):
            with self.subTest(error=type(error).__name__):
                host = MeasureHost({os.fspath(self.held_out): "fictional-id\n"})
                with patch.object(host, "read_text", side_effect=error):
                    result = READERS["eval-set"].read(_context(host))
                self.assertIsInstance(result, Problem)
                assert isinstance(result, Problem)
                self.assertEqual(result.problem, "held-out judgments list could not be read")
                self.assertIn("Restore the eval set", result.fix)
                self.assertNotIn(sentinel, result.problem)
                self.assertNotIn(sentinel, result.fix)


class ReaderVocabulary(unittest.TestCase):
    """Every available measure declares exactly its vocabulary figures."""

    def test_readers_match_the_measure_registry(self) -> None:
        self.assertEqual(set(get_args(triggers.TriggerMeasure.__value__)), set(triggers.MEASURES))
        expected = set(triggers.MEASURES) - {"unavailable"}
        self.assertEqual(set(READERS), expected)
        for measure, reader in READERS.items():
            with self.subTest(measure=measure):
                self.assertEqual(reader.figures, triggers.MEASURES[measure])


class CandidatesReader(unittest.TestCase):
    """The waiting figures count review markers and use the office's date."""

    path = Path("/fictional/office/queue.txt")
    question = "Which fictional comet owns the midnight telescope?"

    def setUp(self) -> None:
        loaded = triggers.load_trigger_registry(REGISTRY_PATH)
        assert loaded.registry is not None
        self.trigger = loaded.registry.by_id["eval-set-cut"]
        config = site.load_site_text(SITE_TEXT).config
        assert config is not None
        self.clock = datetime(2040, 5, 25, 23, 30, tzinfo=ZoneInfo(config.office.timezone))

    def _host(self, text: str) -> ReadOnlyHost:
        return ReadOnlyHost(files={str(self.path): text, str(SITE_PATH): SITE_TEXT})

    def _reviewed(self, index: int, *, days_ago: int) -> str:
        on = self.clock.date() - timedelta(days=days_ago)
        return candidatesfile.format_block("CSA-6", on, self.question, f"fictional-queue-{index}")

    def test_reviewed_queue_fires_at_either_committed_bound(self) -> None:
        assert self.trigger.condition is not None
        count_clause, age_clause = self.trigger.condition.clauses
        count_bound, age_bound = int(count_clause.value), int(age_clause.value)
        for count, days, expected in (
            (count_bound, 0, "fired"),
            (count_bound - 1, age_bound - 1, "not fired"),
            (1, age_bound, "fired"),
        ):
            with self.subTest(count=count, days=days):
                text = "\n".join(
                    self._reviewed(index, days_ago=days if index == count - 1 else 0)
                    for index in range(count)
                )
                host = self._host(text)
                source = candidateswait.source(host, self.path, SITE_PATH, self.clock.timestamp)
                figures = source.read()
                self.assertEqual(figures, {"accepted_waiting": (count,), "oldest_waiting_days": (days,)})
                assert not isinstance(figures, Problem)
                row = render_row(evaluate_trigger(self.trigger, figures))
                self.assertEqual(row.state, expected)
                self.assertNotIn(self.question, repr(source))
                self.assertNotIn(self.question, repr(figures))
                self.assertNotIn(self.question, repr(row))

    def test_taken_and_unmarked_paragraphs_are_ignored(self) -> None:
        reviewed = self._reviewed(1, days_ago=3)
        taken = self._reviewed(2, days_ago=150).replace("# reviewed ", "# taken eval-v817 ", 1)
        unmarked = f"{self.question}\n# block fictional-queue-3\n"
        host = self._host("\n".join((reviewed, taken, unmarked)))
        source = candidateswait.source(host, self.path, SITE_PATH, self.clock.timestamp)
        self.assertEqual(source.read(), {"accepted_waiting": (1,), "oldest_waiting_days": (3,)})

    def test_absent_file_has_zero_figures_without_loading_the_site(self) -> None:
        host = ReadOnlyHost(directories=(str(self.path.parent),))
        source = candidateswait.source(host, self.path, SITE_PATH, self.clock.timestamp)
        with patch.object(site, "load_site", wraps=site.load_site) as load_site:
            self.assertEqual(source.read(), {"accepted_waiting": (0,), "oldest_waiting_days": (0,)})
        load_site.assert_not_called()

    def test_future_review_counts_with_zero_days(self) -> None:
        host = self._host(self._reviewed(1, days_ago=-2))
        source = candidateswait.source(host, self.path, SITE_PATH, self.clock.timestamp)
        self.assertEqual(source.read(), {"accepted_waiting": (1,), "oldest_waiting_days": (0,)})

    def test_unreadable_file_refuses_by_path_without_the_read_error_text(self) -> None:
        host = self._host(self._reviewed(1, days_ago=3))
        source = candidateswait.source(host, self.path, SITE_PATH, self.clock.timestamp)
        with patch.object(host, "read_bytes", side_effect=PermissionError(self.question)):
            result = source.read()
        assert isinstance(result, Problem)
        self.assertIn(str(self.path), result.problem)
        self.assertIn("sudo", result.fix)
        self.assertNotIn(self.question, repr(result))

    def test_malformed_marker_refuses_by_index_without_the_line_text(self) -> None:
        reviewed = self._reviewed(1, days_ago=3)
        for marker in ("# reviewed CSA-6 2040-02-31", f"# {self.question}"):
            with self.subTest(marker=marker):
                host = self._host(f"{reviewed}\n{marker}\n{self.question}\n")
                source = candidateswait.source(host, self.path, SITE_PATH, self.clock.timestamp)
                result = source.read()
                assert isinstance(result, Problem)
                self.assertEqual(result.problem, "candidate block 2 has a malformed marker")
                self.assertIn("# reviewed", result.fix)
                self.assertIn("# taken", result.fix)
                self.assertNotIn(self.question, repr(result))


class CommittedRunTriggers(unittest.TestCase):
    def setUp(self) -> None:
        loaded = triggers.load_trigger_registry(REGISTRY_PATH)
        assert loaded.registry is not None
        self.registry = loaded.registry

    def test_abstention_floor_uses_both_figures_over_consecutive_windows(self) -> None:
        trigger = self.registry.by_id["abstention-floor"]
        assert trigger.condition is not None
        rated, down_pct = trigger.condition.clauses
        for downs, state, newest_share in (
            ((4, 4), "fired", 67),
            ((3, 4), "not fired", 50),
            ((4, 3), "not fired", 67),
            ((4,), "not yet measurable", 67),
        ):
            with self.subTest(downs=downs):
                turns = tuple(
                    _turn(
                        "floor", "down" if index < down else "up",
                        int(window_cutoff(NOW, window * FEEDBACK_WINDOW_DAYS)) - 1, f"{window}-{index}",
                    )
                    for window, down in enumerate(downs) for index in range(6)
                )
                records = tuple(record for record, _ in turns)
                sql = shape.statement({record.message_id for record in records})
                host = ReadOnlyHost(run_stdout_by_sql={sql: "\n".join(line for _, line in turns)})
                reading = _reading(records, source="listed", covered_days=len(downs) * FEEDBACK_WINDOW_DAYS)
                context = replace(
                    reader_context(host, self.registry), candidates=dict,
                    feedback=Mock(return_value=reading), now=lambda: NOW,
                )
                result = TRIGGERS_SECTION.render(context)
                assert isinstance(result, SectionReport)
                row = next(row for row in result.rows if row.name == trigger.id)
                self.assertEqual(row.state, state)
                self.assertEqual(row.detail, (
                    f"{rated.figure} 6 {rated.op} {rated.value} on {rated.runs} runs "
                    f"({len(downs)} of {rated.runs} measured); "
                    f"{down_pct.figure} {newest_share} {down_pct.op} {down_pct.value} on {down_pct.runs} runs "
                    f"({len(downs)} of {down_pct.runs} measured); reopens {trigger.reopens} ({trigger.register})"
                ))
                self.assertEqual(sum(statement == sql for _, statement in host.calls), 1)

    def test_judge_fallback_reads_the_standing_panel_figures(self) -> None:
        trigger = self.registry.by_id["judge-fallback"]
        assert trigger.condition is not None
        [clause] = trigger.condition.clauses
        lines = SITTINGS_PATH.read_text(encoding="utf-8").splitlines()
        releases = [(json.loads(line)["product_version"], line) for line in lines]
        cases = (
            ({"0.4.11"}, "unmeasured", 0, "not yet measurable"),
            ({"0.4.10"}, "66.7", 1, "not yet measurable"),
            ({"0.4.9", "0.4.10", "0.4.11"}, "66.7", 2, "fired"),
            ({"0.4.9", "0.4.10", "0.4.11", "0.4.12"}, "20.0", 2, "not fired"),
        )
        for versions, newest, measured, state in cases:
            with self.subTest(versions=versions):
                stdout = "\n".join(line for version, line in releases if version in versions)
                host = ReadOnlyHost(run_stdout_by_sql={panel_record.SITTINGS_SQL: stdout})
                result = TRIGGERS_SECTION.render(replace(reader_context(host, self.registry), candidates=dict))
                assert isinstance(result, SectionReport)
                row = next(row for row in result.rows if row.name == trigger.id)
                self.assertEqual(row.state, state)
                self.assertIn(
                    f"{clause.figure} {newest} {clause.op} {clause.value} "
                    f"on {clause.runs} runs ({measured} of {clause.runs} measured)",
                    row.detail,
                )
                self.assertEqual(sum(sql == panel_record.SITTINGS_SQL for _, sql in host.calls), 1)

    def test_slip_path_reports_the_number_of_measurable_windows(self) -> None:
        # [FICTIONAL TEST ONLY] The older reply is alternately complete or unverdicted.
        newest, previous, _, unverdicted, *_ = DEMAND_MAP_ROWS_PATH.read_text(encoding="utf-8").splitlines()
        slip = self.registry.by_id["slip-path"]
        assert slip.condition is not None
        clause, = slip.condition.clauses
        for older, measured, state in (
            (previous, 2, "not fired"),
            (unverdicted, 1, "not yet measurable"),
        ):
            with self.subTest(measured=measured):
                host = ReadOnlyHost(run_stdout_by_sql={"ORDER BY window_index": f"{newest}\n{older}"})
                result = TRIGGERS_SECTION.render(replace(reader_context(host, self.registry), candidates=dict))
                assert isinstance(result, SectionReport)
                row = next(row for row in result.rows if row.name == slip.id)
                self.assertEqual(row.state, state)
                self.assertIn(f"{clause.figure} {json.loads(newest)['after']} {clause.op} {clause.value}", row.detail)
                self.assertIn(f"{measured} of {clause.runs} measured", row.detail)

    def test_missing_readings_never_fire_a_committed_trigger(self) -> None:
        newest, preceding = fixture_readings()
        replan = self.registry.by_id["re-plan"]
        assert replan.condition is not None
        above_line = int(replan.condition.clauses[0].value) + 1
        newest = tuple(
            f"{line.rsplit('|', 1)[0]}|{above_line}"
            if line.split("|")[2] == "research-qa-treatment" else line
            for line in newest
        )
        tags = tag_listing(newest + preceding)
        for lines, replan_readings in (
            ((), 0),
            (newest, 1),
            (newest + preceding[:-1], 1),
        ):
            with self.subTest(runs=len(lines)):
                host = ReadOnlyHost(run_stdout_by_sql={"count(omission)": "\n".join(lines)})
                host.tag_stdout = tags
                result = TRIGGERS_SECTION.render(replace(reader_context(host, self.registry), candidates=dict))
                self.assertIsInstance(result, SectionReport)
                assert isinstance(result, SectionReport)
                self.assertNotIn("fired", {row.state for row in result.rows})
                by_id = {row.name: row for row in result.rows}
                for trigger in self.registry.watching:
                    if trigger.measure == "omission":
                        self.assertIn(by_id[trigger.id].state, ("not yet measurable", "not fired"))
                self.assertEqual(by_id[replan.id].state, "not yet measurable")
                self.assertEqual(by_id["eval-set-cut"].state, "not yet measurable")
                self.assertIn(f"{replan_readings} of 2 measured", by_id[replan.id].detail)

    def test_support_check_needs_the_full_series(self) -> None:
        first, second = SUPPORT_RUNS_PATH.read_text(encoding="utf-8").strip().split("\n\n")
        newest, preceding = tuple(first.splitlines()), tuple(second.splitlines())
        support = self.registry.by_id["support-check"]
        assert support.condition is not None
        required = support.condition.clauses[0].runs
        tags = tag_listing(newest + preceding)
        for lines, measured, state in (
            ((), 0, "not yet measurable"),
            (newest[:-1], 0, "not yet measurable"),
            (newest + preceding[:-1], 1, "not yet measurable"),
            (newest + preceding, 2, "fired"),
        ):
            with self.subTest(runs=len(lines)):
                host = ReadOnlyHost(run_stdout_by_sql={"count(support_claims)": "\n".join(lines)})
                host.tag_stdout = tags
                result = TRIGGERS_SECTION.render(replace(reader_context(host, self.registry), candidates=dict))
                assert isinstance(result, SectionReport)
                row = next(row for row in result.rows if row.name == support.id)
                self.assertEqual(row.state, state)
                self.assertIn(f"{measured} of {required} measured", row.detail)

    def test_all_condition_renders_both_figures_in_clause_order(self) -> None:
        trigger = self.registry.by_id["stage-1-reranker"]
        row = render_row(evaluate_trigger(trigger, {
            "judgments_gate_failed": (0,),
            "judgments_gold_beyond_depth": (4,),
        }))
        self.assertEqual(row.state, "not fired")
        self.assertEqual(
            row.detail,
            "judgments_gate_failed 0 at-least 1; judgments_gold_beyond_depth 4 at-least 1; "
            f"reopens {trigger.reopens} ({trigger.register})",
        )


if __name__ == "__main__":
    unittest.main()
