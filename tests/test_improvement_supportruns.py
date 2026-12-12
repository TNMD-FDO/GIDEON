"""Release run selection and pooled support figures over invented rows."""

import ast
import unittest
from datetime import datetime

from test_improvement_omissionruns import (
    NOW,
    _replace_column,
    reader_context,
    tag_listing,
)
from test_improvement_proposals import (
    ROOT,
    SUPPORT_RUNS_PATH,
    ReadOnlyHost,
    _reader_argv,
    _tag_argv,
)

from gideon.evaluation import slices, span_grounding
from gideon.host.report import Problem
from gideon.improvement import omissionruns, supportruns
from gideon.improvement.measures import Figures
from gideon.improvement.sections import read_fix


class SupportReader(unittest.TestCase):
    def setUp(self) -> None:
        first, second = SUPPORT_RUNS_PATH.read_text(encoding="utf-8").strip().split("\n\n")
        self.newest = tuple(first.splitlines())
        self.preceding = tuple(second.splitlines())
        self.tags = tag_listing(self.newest + self.preceding)

    def _host(self, lines: tuple[str, ...]) -> ReadOnlyHost:
        host = ReadOnlyHost(run_stdout="\n".join(lines))
        host.tag_stdout = self.tags
        return host

    def _read(self, lines: tuple[str, ...]) -> Figures | Problem:
        return supportruns.read(reader_context(self._host(lines)))

    def test_statement_shares_omission_qualification_and_projects_only_aggregates(self) -> None:
        host = self._host(self.newest)
        self.assertEqual(supportruns.read(reader_context(host)), {"unsupported_claim_share": (0.1667,)})
        raw_sql = supportruns.statement(NOW.timestamp())
        self.assertEqual(host.calls, [(_reader_argv(), raw_sql), (_tag_argv(), None)])
        self.assertFalse(host.write_attempted)
        self.assertIn(
            omissionruns.qualifying_runs(supportruns.SLICES).format(
                cutoff=omissionruns.run_cutoff(NOW.timestamp()),
            ),
            raw_sql,
        )
        sql = " ".join(raw_sql.split())
        for clause in (
            "WHERE run.stack = 'production' AND NOT run.partial AND run.kind IN ('manual', 'nightly', 'weekly-off')",
            "CASE WHEN NOT (result.metrics ? 'problem') THEN result.run_id END AS result_run_id",
            "CASE WHEN NOT (result.metrics ? 'problem') "
            f"AND result.support->>'definition' = '{span_grounding.DEFINITION_ID}' "
            "AND jsonb_typeof(result.support->'claims') = 'array' "
            "THEN result.support->'claims' END AS support_claims",
            "slice, product_version, git_sha, overrides::text, count(result_run_id), count(support_claims), "
            "coalesce(sum(claims.graded), 0), coalesce(sum(claims.unsupported), 0), "
            "coalesce(sum(claims.attribution_missing), 0)",
            "count(*) FILTER (WHERE claim ? 'verdict') AS graded",
            "count(*) FILTER (WHERE claim->>'verdict' = 'unsupported') AS unsupported",
            "count(*) FILTER (WHERE claim->>'failed' = 'attribution-missing') AS attribution_missing",
            "GROUP BY run_id, started_at, slice, product_version, git_sha, overrides",
        ):
            with self.subTest(clause=clause):
                self.assertIn(clause, sql)
        projections = sql.replace("result.metrics ? 'problem'", "").replace("result.support->", "")
        self.assertNotRegex(
            projections,
            r"\b(?:metrics|judge|reason|case_id|chunk_ids|question|answer)\b"
            r"|\bresult\.support\b|\bSELECT \*|\.\*",
        )

    def test_reader_pin_and_answerable_slices_match_the_writer(self) -> None:
        self.assertEqual(supportruns.DEFINITION_ID, span_grounding.DEFINITION_ID)
        answerable = {
            name for name in slices.SLICE_RUNNERS
            if name.startswith("research-qa-") and name != "research-qa-unanswerable"
        }
        self.assertCountEqual(supportruns.SLICES, answerable)
        self.assertEqual(len(self.newest), len(answerable))
        self.assertEqual({line.split("|")[2] for line in self.newest}, answerable)

    def test_aggregates_and_overrides_parse_in_order(self) -> None:
        retrieval, synthesis, *_ = self.newest
        synthesis = _replace_column(synthesis, 5, '{"research":{"door":"fictional|door"}}')
        rows = supportruns.parse_rows((synthesis, retrieval))
        assert not isinstance(rows, Problem)
        self.assertEqual([row.slice for row in rows], ["research-qa-synthesis", "research-qa-retrieval"])
        self.assertEqual(rows[0].overrides, {"research": {"door": "fictional|door"}})
        self.assertNotIn("fictional|door", repr(rows))
        columns = retrieval.split("|")
        row = rows[1]
        self.assertEqual(row.run_id, columns[0])
        self.assertEqual(row.start, datetime.fromisoformat(columns[1]))
        self.assertEqual((row.product_version, row.git_sha), tuple(columns[3:5]))
        self.assertEqual(
            (row.result_rows, row.measured_rows, row.graded, row.unsupported, row.attribution_missing),
            tuple(map(int, columns[-5:])),
        )

    def test_each_unreadable_line_is_counted_without_quoting_input(self) -> None:
        line = self.newest[0]
        sentinel = "FICTIONAL_PRIVATE_SUPPORT_INPUT"
        malformed = (
            sentinel,
            _replace_column(line, 0, "fictional-id"),
            _replace_column(line, 1, "2099-02-30T00:00:00Z"),
            _replace_column(line, 1, "2099-01-10 02:00:00"),
            _replace_column(line, 2, "research-qa-unanswerable"),
            _replace_column(line, 3, "fictional version"),
            _replace_column(line, 4, "z" * 40),
            _replace_column(line, 5, f'{{"{sentinel}":'),
            _replace_column(line, 5, f'["{sentinel}"]'),
            _replace_column(line, 6, "-1"),
            _replace_column(line, 7, "1.5"),
            _replace_column(line, 8, "-1"),
            _replace_column(line, 9, "no"),
            _replace_column(line, 10, ""),
            line.rsplit("|", 1)[0],
        )
        for index, bad in enumerate(malformed):
            with self.subTest(index=index):
                self.assertEqual(
                    supportruns.parse_rows((line, bad)),
                    Problem("metrics reader returned 1 unreadable support run rows", read_fix()),
                )
        host = self._host((line, *malformed))
        problem = supportruns.read(reader_context(host))
        self.assertEqual(
            problem,
            Problem(f"metrics reader returned {len(malformed)} unreadable support run rows", read_fix()),
        )
        self.assertNotIn(sentinel, repr(problem))
        self.assertEqual(host.calls, [(_reader_argv(), supportruns.statement(NOW.timestamp()))])

    def test_empty_and_refused_reads(self) -> None:
        sql_call = (_reader_argv(), supportruns.statement(NOW.timestamp()))
        host = self._host(())
        self.assertEqual(supportruns.read(reader_context(host)), {})
        self.assertEqual(host.calls, [sql_call])

        host = ReadOnlyHost(run_rc=9, run_stdout=self.newest[0], run_stderr="FICTIONAL_SQL_DIAGNOSTIC")
        self.assertEqual(
            supportruns.read(reader_context(host)),
            Problem("metrics reader failed with exit code 9", read_fix()),
        )
        self.assertEqual(host.calls, [sql_call])

        host = self._host(self.newest)
        host.tag_rc = 7
        self.assertEqual(
            supportruns.read(reader_context(host)), Problem(omissionruns.TAG_PROBLEM, omissionruns.TAG_FIX),
        )
        self.assertEqual(host.calls, [sql_call, (_tag_argv(), None)])

    def test_newer_nonplain_or_unreleased_runs_do_not_replace_the_reading(self) -> None:
        for slice_name, column, value in (
            ("research-qa-retrieval", 5, '{"research-qa":{"unsigned":true}}'),
            ("research-qa-existence", 5, '{"research":{}}'),
            ("research-qa-retrieval", 4, "e" * 40),
            ("research-qa-retrieval", 3, "1000.0.9"),
        ):
            with self.subTest(slice=slice_name, value=value):
                original = next(line.split("|") for line in self.newest if line.split("|")[2] == slice_name)
                original[0] = "00000000-0000-4000-8000-0000000001ff"
                original[1] = "2099-01-22T09:00:00Z"
                original[-3:] = ["2", "2", "0"]
                original[column] = value
                self.assertEqual(
                    self._read((*self.newest, "|".join(original))), self._read(self.newest),
                )

    def test_weekly_shipped_run_supplies_figures_and_arm_is_dropped(self) -> None:
        shipped = self.newest[0].split("|")
        shipped[0] = "00000000-0000-4000-8000-0000000001fd"
        shipped[1] = "2099-01-22T09:00:00Z"
        shipped[-2] = "2"
        arm = shipped.copy()
        arm[0] = "00000000-0000-4000-8000-0000000001fe"
        arm[1] = "2099-01-23T09:00:00Z"
        arm[5] = '{"research":{"baseline":"floor-0"}}'
        arm[-2] = "3"
        measured = ("|".join(shipped), *self.newest[1:])
        graded = sum(int(line.split("|")[-3]) for line in measured)
        unsupported = sum(int(line.split("|")[-2]) for line in measured)
        self.assertNotEqual(unsupported, sum(int(line.split("|")[-2]) for line in self.newest))
        self.assertEqual(
            self._read((*self.newest, "|".join(shipped), "|".join(arm))),
            {"unsupported_claim_share": (round(unsupported / graded, 4),)},
        )

    def test_incomplete_versions_cannot_fill_each_others_slices(self) -> None:
        for missing in range(len(self.newest)):
            with self.subTest(slice=self.newest[missing].split("|")[2]):
                partial = self.newest[:missing] + self.newest[missing + 1:]
                self.assertEqual(self._read(partial), {})
                self.assertEqual(self._read(partial + self.preceding[missing:missing + 1]), {})
                self.assertEqual(
                    self._read(partial + self.preceding), {"unsupported_claim_share": (0.2857,)},
                )

    def test_unheaded_slice_withholds_the_version_even_though_others_graded(self) -> None:
        unheaded = _replace_column(self.newest[-1], 10, "1")
        self.assertEqual(
            self._read(self.preceding + self.newest[:-1] + (unheaded,)),
            {"unsupported_claim_share": (0.2857,)},
        )

    def test_zero_claim_slice_contributes_zero_and_full_version_pools_counts(self) -> None:
        zero = next(line for line in self.newest if "|research-qa-lookup|" in line)
        self.assertEqual(zero.split("|")[-5:], ["1", "1", "0", "0", "0"])
        self.assertEqual(
            self._read(self.preceding + tuple(reversed(self.newest))),
            {"unsupported_claim_share": (0.1667, 0.2857)},
        )
        all_zero = tuple(f"{line.rsplit('|', 3)[0]}|0|0|0" for line in self.newest)
        self.assertEqual(self._read(all_zero), {})

    def test_newest_run_in_each_version_controls_its_position_and_reading(self) -> None:
        candidate = self.preceding[0].split("|")
        candidate[0] = "00000000-0000-4000-8000-0000000001ff"
        candidate[1] = "2099-01-22T09:00:00Z"
        candidate[-3:] = ["4", "4", "0"]
        lines = self.newest + self.preceding
        self.assertEqual(
            self._read(lines + ("|".join(candidate),)), {"unsupported_claim_share": (0.5556, 0.1667)},
        )
        candidate[-4:] = ["0", "0", "0", "0"]
        self.assertEqual(
            self._read(lines + ("|".join(candidate),)), {"unsupported_claim_share": (0.1667,)},
        )

    def test_release_readers_keep_evaluation_imports_lazy_and_the_writer_separate(self) -> None:
        for module in ("supportruns", "omissionruns"):
            path = ROOT / "gideon" / "improvement" / f"{module}.py"
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = tuple(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    names = tuple(f"{node.module}.{alias.name}" for alias in node.names)
                else:
                    continue
                for name in names:
                    self.assertNotIn("span_grounding", name)
                    if node in tree.body:
                        self.assertFalse(name.startswith("gideon.evaluation"), name)
