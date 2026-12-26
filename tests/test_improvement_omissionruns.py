"""Release run selection and figure coverage for the omission reader."""

import re
import subprocess
import unittest
from datetime import UTC, datetime, timedelta
from typing import cast
from unittest.mock import call, patch

from test_improvement_proposals import (
    OMISSION_RUNS_PATH,
    RENDERED,
    ROOT,
    ReadOnlyHost,
    _reader_argv,
    _tag_argv,
)

from gideon.evaluation import omission
from gideon.host.report import Problem
from gideon.host.sysio import Host
from gideon.improvement import omissionruns, triggers
from gideon.improvement.feedback import SectionRatings
from gideon.improvement.sections import (
    FEEDBACK_WINDOW_DAYS,
    Context,
    read_fix,
    read_rows,
)

NOW = datetime(2099, 1, 30, 4, 5, 6, tzinfo=UTC)
BASELINE_FIGURES = {
    "false_abstentions_absent_from_pool": (1,),
    "judgments_gate_failed": (0,),
    "judgments_gold_beyond_depth": (4,),
}


def fixture_readings() -> tuple[tuple[str, ...], tuple[str, ...]]:
    newest, preceding = OMISSION_RUNS_PATH.read_text(encoding="utf-8").strip().split("\n\n")
    return tuple(newest.splitlines()), tuple(preceding.splitlines())


def tag_listing(lines: tuple[str, ...]) -> str:
    versions = {tuple(line.split("|")[3:5]) for line in lines}
    newest = max(version for version, _ in versions)
    return "".join(
        f"v{version}\ttag\t{'d' * 40}\tcommit\t{sha}\n"
        if version == newest else f"v{version}\tcommit\t{sha}\t\t\n"
        for version, sha in sorted(versions)
    )


def reader_context(host: ReadOnlyHost, registry: triggers.TriggerRegistry | None = None) -> Context:
    io = cast(Host, host)
    return Context(
        host=io,
        checkout_root=ROOT,
        rendered_dir=RENDERED,
        registry=triggers.TriggerRegistry(1, (), {}, ()) if registry is None else registry,
        build_box=True,
        query=lambda sql: read_rows(io, RENDERED, sql),
        feedback=lambda: SectionRatings((), 0, 0, "listed", FEEDBACK_WINDOW_DAYS),
        candidates=dict,
        kept_turns=lambda: "off",
        now=NOW.timestamp,
    )


def _replace_column(line: str, index: int, value: str) -> str:
    columns = line.split("|")
    columns[index] = value
    return "|".join(columns)


class OmissionReader(unittest.TestCase):
    def setUp(self) -> None:
        self.newest, self.preceding = fixture_readings()
        self.tags = tag_listing(self.newest + self.preceding)

    def _host(self, lines: tuple[str, ...], *, tags: str | None = None) -> ReadOnlyHost:
        host = ReadOnlyHost(run_stdout="\n".join(lines))
        host.tag_stdout = self.tags if tags is None else tags
        return host

    def test_statement_reads_only_the_omission_aggregates_and_run_columns(self) -> None:
        host = self._host(self.newest)
        self.assertEqual(omissionruns.read(reader_context(host)), BASELINE_FIGURES)
        self.assertEqual(len(host.calls), 2)
        argv, raw_sql = host.calls[0]
        self.assertEqual(argv, _reader_argv())
        self.assertEqual(host.calls[1], (_tag_argv(), None))
        self.assertFalse(host.write_attempted)
        assert raw_sql is not None
        sql = " ".join(raw_sql.split())

        for clause in (
            "FROM eval_runs AS run",
            "JOIN index_generations AS generation ON generation.gen_id = run.generation_id",
            "LEFT JOIN eval_results AS result ON result.run_id = run.run_id "
            "AND result.run_started_at = run.started_at",
            "slice, product_version, git_sha, verdict, overrides::text",
            "count(result_run_id), count(omission)",
            "CASE WHEN jsonb_typeof(result.metrics->'omission') = 'object' "
            f"AND result.metrics->'omission'->>'definition' = '{omission.DEFINITION_ID}' "
            "THEN result.metrics->'omission' END AS omission",
            "sum((omission->>'outside_final_set_beyond_depth')::bigint)",
            "count(*) FILTER (WHERE omission->'abstained' = 'true'::jsonb "
            "AND (omission->>'absent_from_pool')::bigint > 0)",
            "GROUP BY run_id, started_at, slice, product_version, git_sha, verdict, overrides",
        ):
            with self.subTest(clause=clause):
                self.assertIn(clause, sql)
        without_omission = sql.replace("result.metrics->'omission'", "omission")
        self.assertNotRegex(without_omission, r"\b(?:metrics|judge|case_id|question|answer)\b|\bSELECT \*|\.\*")

    def test_statement_limits_reads_to_recent_clean_complete_production_runs(self) -> None:
        sql = " ".join(omissionruns.statement(NOW.timestamp()).split())
        cutoff = (NOW - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
        for clause in (
            "WHERE run.stack = 'production' AND NOT run.partial",
            "AND run.kind IN ('manual', 'nightly', 'weekly-off')",
            "AND run.git_dirty IS FALSE AND run.git_sha IS NOT NULL",
            "AND generation.promoted_at <= run.started_at",
            "AND (generation.retired_at IS NULL OR generation.retired_at >= run.started_at)",
            f"run.started_at >= '{cutoff}'",
            f"result.run_started_at >= '{cutoff}'",
        ):
            with self.subTest(clause=clause):
                self.assertIn(clause, sql)
        slice_clause = re.search(r"AND run\.slice IN \(([^)]+)\)", sql)
        assert slice_clause is not None
        expected_slices = {line.split("|")[2] for line in self.newest}
        self.assertEqual(len(expected_slices), 10)
        self.assertCountEqual(re.findall(r"'([^']+)'", slice_clause[1]), expected_slices)

    def test_reader_and_writer_use_the_same_omission_definition(self) -> None:
        self.assertEqual(omissionruns.DEFINITION_ID, omission.DEFINITION_ID)

    def test_weekly_shipped_run_supplies_figures_and_arm_is_dropped(self) -> None:
        # The query admits weekly rows and leaves candidate rows in the CI record.
        shipped = self.newest[0].split("|")
        shipped[0] = "00000000-0000-4000-8000-0000000000fd"
        shipped[1] = "2099-01-22T09:00:00Z"
        shipped[9] = "8"
        arm = shipped.copy()
        arm[0] = "00000000-0000-4000-8000-0000000000fe"
        arm[1] = "2099-01-23T09:00:00Z"
        arm[6] = '{"judgments":{"baseline":"floor-0"}}'
        arm[9] = "12"
        host = self._host((*self.newest, "|".join(shipped), "|".join(arm)))
        self.assertEqual(omissionruns.read(reader_context(host)), {
            **BASELINE_FIGURES, "judgments_gold_beyond_depth": (int(shipped[9]),),
        })

    def test_malformed_lines_are_counted_without_quoting_input(self) -> None:
        line = self.newest[0]
        sentinel = "FICTIONAL_PRIVATE_INPUT"
        malformed = (
            sentinel,
            _replace_column(line, 0, "fictional-id"),
            _replace_column(line, 1, "2099-02-30T00:00:00Z"),
            _replace_column(line, 1, "2099-01-10 02:00:00"),
            _replace_column(line, 2, "fictional-slice"),
            _replace_column(line, 3, "fictional version"),
            _replace_column(line, 4, "c" * 39),
            _replace_column(line, 4, "z" * 40),
            _replace_column(line, 5, "fictional-verdict"),
            _replace_column(line, 6, f'{{"{sentinel}":'),
            _replace_column(line, 6, f'["{sentinel}"]'),
            _replace_column(line, 7, "-1"),
            _replace_column(line, 8, "1.5"),
            _replace_column(line, 9, "-1"),
            _replace_column(line, 10, ""),
            line.rsplit("|", 1)[0],
        )
        for index, bad in enumerate(malformed):
            with self.subTest(index=index):
                self.assertEqual(
                    omissionruns.parse_rows((line, bad)),
                    Problem("metrics reader returned 1 unreadable omission run rows", read_fix()),
                )

        host = self._host((line, *malformed))
        result = omissionruns.read(reader_context(host))
        self.assertIsInstance(result, Problem)
        assert isinstance(result, Problem)
        self.assertEqual(result.problem, f"metrics reader returned {len(malformed)} unreadable omission run rows")
        self.assertEqual(result.fix, read_fix())
        self.assertNotIn(sentinel, result.problem + result.fix)
        for bad in malformed:
            self.assertNotIn(bad, result.problem + result.fix)
        self.assertEqual(len(host.calls), 1)

    def test_empty_record_has_no_figures_or_tag_listing(self) -> None:
        host = ReadOnlyHost()
        self.assertEqual(omissionruns.read(reader_context(host)), {})
        self.assertEqual(host.calls, [(_reader_argv(), omissionruns.statement(NOW.timestamp()))])

    def test_failed_metrics_read_refuses_before_listing_tags(self) -> None:
        host = ReadOnlyHost(run_rc=9, run_stdout=self.newest[0], run_stderr="FICTIONAL_SQL_DIAGNOSTIC")
        self.assertEqual(
            omissionruns.read(reader_context(host)),
            Problem("metrics reader failed with exit code 9", read_fix()),
        )
        self.assertEqual(host.calls, [(_reader_argv(), omissionruns.statement(NOW.timestamp()))])

    def test_failed_tag_listing_returns_one_problem_without_diagnostics(self) -> None:
        diagnostic = "FICTIONAL_GIT_DIAGNOSTIC"
        query = subprocess.CompletedProcess(_reader_argv(), 0, self.newest[0], "")
        for failure in (
            FileNotFoundError(diagnostic),
            subprocess.CompletedProcess(_tag_argv(), 7, self.tags, diagnostic),
        ):
            with self.subTest(failure=type(failure).__name__):
                host = ReadOnlyHost()
                with patch.object(host, "run", side_effect=(query, failure)) as run:
                    result = omissionruns.read(reader_context(host))
                self.assertIsInstance(result, Problem)
                assert isinstance(result, Problem)
                self.assertEqual(result.problem, "release tags could not be read")
                self.assertIn("release checkout", result.fix)
                self.assertNotIn(diagnostic, result.problem + result.fix)
                self.assertEqual(run.call_args_list, [
                    call(list(_reader_argv()), input=omissionruns.statement(NOW.timestamp())),
                    call(list(_tag_argv())),
                ])

    def test_overrides_and_missing_or_mismatched_release_provenance_are_excluded(self) -> None:
        for slice_name, column, value in (
            ("judgments", 6, '{"judgments":{"baseline":"off|fictional"}}'),
            ("research-qa-retrieval", 6, '{"research-qa":{"definition":"fictional-qa@1","unsigned":true}}'),
            ("research-qa-existence", 6, '{"research":{}}'),
            ("judgments", 4, "e" * 40),
            ("judgments", 3, "1000.0.9"),
        ):
            with self.subTest(slice=slice_name, value=value):
                original = next(line for line in self.newest if line.split("|")[2] == slice_name)
                candidate = original.split("|")
                candidate[0] = "00000000-0000-4000-8000-0000000000ff"
                candidate[1] = "2099-01-20T09:00:00Z"
                candidate[5] = "fail"
                candidate[9:] = ["8", "6"]
                candidate[column] = value
                host = self._host(("|".join(candidate), *self.newest))
                self.assertEqual(omissionruns.read(reader_context(host)), BASELINE_FIGURES)

    def test_newest_run_per_slice_and_version_supplies_both_judgments_figures(self) -> None:
        duplicate = self.newest[0].split("|")
        duplicate[0] = "00000000-0000-4000-8000-0000000000ff"
        duplicate[1] = "2099-01-10T02:00:00.010000Z"
        duplicate[5] = "fail"
        duplicate[9:] = ["0", "6"]
        host = self._host((*self.preceding, *reversed(self.newest), "|".join(duplicate)))
        self.assertEqual(omissionruns.read(reader_context(host)), {
            "false_abstentions_absent_from_pool": (1, 2),
            "judgments_gate_failed": (0, 1),
            "judgments_gold_beyond_depth": (4, 7),
        })

    def test_newest_unmeasured_run_hides_older_firing_judgments(self) -> None:
        host = self._host((self.preceding[0],))
        self.assertEqual(omissionruns.read(reader_context(host)), {
            "judgments_gate_failed": (1,),
            "judgments_gold_beyond_depth": (7,),
        })
        for result_count in ("0", "30"):
            with self.subTest(result_count=result_count):
                unmeasured = self.newest[0].split("|")
                unmeasured[0] = "00000000-0000-4000-8000-0000000000ff"
                unmeasured[1] = "2099-01-10T02:00:00.900000Z"
                unmeasured[5] = "fail"
                unmeasured[-4:] = [result_count, "0", "0", "0"]
                host = self._host((*self.preceding, *self.newest, "|".join(unmeasured)))
                self.assertEqual(omissionruns.read(reader_context(host)), {})

    def test_replan_needs_every_slice_at_each_position(self) -> None:
        for lines, expected in (
            (self.newest[:-1], ()),
            (self.newest, (1,)),
            (self.newest + self.preceding[:-1], (1,)),
            (self.newest + self.preceding, (1, 2)),
        ):
            with self.subTest(runs=len(lines)):
                host = self._host(lines)
                figures = omissionruns.read(reader_context(host))
                self.assertNotIsInstance(figures, Problem)
                assert not isinstance(figures, Problem)
                if expected:
                    self.assertEqual(figures["false_abstentions_absent_from_pool"], expected)
                else:
                    self.assertNotIn("false_abstentions_absent_from_pool", figures)

    def test_release_without_a_run_does_not_interrupt_slice_readings(self) -> None:
        unused = f"v1000.0.4\tcommit\t{'f' * 40}\t\t\n"
        host = self._host(self.newest + self.preceding, tags=self.tags + unused)
        self.assertEqual(omissionruns.read(reader_context(host)), {
            "false_abstentions_absent_from_pool": (1, 2),
            "judgments_gate_failed": (0, 1),
            "judgments_gold_beyond_depth": (4, 7),
        })
