"""Operational partition expiry over an invented catalogue and the psql seam."""

import json
import re
import subprocess
import unittest
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo

from forms_harness import command_form
from test_stores import FakeHost

import gideon
from gideon.host import (
    audit,
    keptturns,
    partitiondrops,
    report,
    retention,
    stack,
    stores,
)
from gideon.host.partitiondrops import (
    PARTITIONED_TABLES,
    RETENTION_ROLE,
    YEAR_DAYS,
    DropResult,
    ListingEntry,
)
from gideon.host.report import Problem

ROOT = Path(__file__).resolve().parents[1]
RENDERED = "/fictional/rendered"
DIAGNOSTIC = "Fictitious private store diagnostic"
RUN_ID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
YEAR_SECONDS = int(timedelta(days=YEAR_DAYS).total_seconds())
BOUND = int(datetime(2035, 4, 1, tzinfo=UTC).timestamp())
START = BOUND + YEAR_SECONDS
RETENTION_PSQL = tuple(keptturns.psql_argv(
    RENDERED, RETENTION_ROLE, keptturns.KEEPER_DATABASE, "-v", "VERBOSITY=sqlstate",
))
AUDIT_PSQL = tuple(audit.audit_argv(RENDERED))


def parents(tables: Sequence[str] = PARTITIONED_TABLES) -> list[ListingEntry]:
    return [ListingEntry(table, None, "p", None) for table in tables]


def catalogue(entries: Sequence[ListingEntry]) -> str:
    return "".join(json.dumps(asdict(entry)) + "\n" for entry in entries)


def reply(stdout: str = "", *, code: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, stdout, stderr)


def host_for(entries: Sequence[ListingEntry], *replies: subprocess.CompletedProcess[str] | Exception) -> FakeHost:
    return FakeHost(Mock(side_effect=[reply(catalogue(entries)), *replies]), {})


class Contract(unittest.TestCase):
    def test_role_and_year_are_held_to_the_registries(self) -> None:
        self.assertIn(stores.RoleSpec(RETENTION_ROLE), stores.ROLE_SPECS)
        self.assertEqual(YEAR_DAYS, retention.RETENTION_DAYS["1y"])

    def test_both_lists_name_every_partitioned_parent_in_the_migrations(self) -> None:
        created = set()
        drop = ""
        for path in sorted((ROOT / "migrations").glob("*.sql")):
            sql = " ".join(re.sub(r"--[^\n]*|/\*.*?\*/", " ", path.read_text(encoding="utf-8"), flags=re.S).split())
            created.update(re.findall(
                r"\bCREATE TABLE (?:IF NOT EXISTS )?(?:public\.)?(\w+)\s*\([^;]*?\) PARTITION BY RANGE\b", sql,
                flags=re.I,
            ))
            definition = re.search(
                r"CREATE (?:OR REPLACE )?FUNCTION (?:public\.)?operational_partition_drop\(.*?\$function\$;",
                sql, flags=re.I,
            )
            if definition:
                drop = definition[0]
        array = re.search(r"\bARRAY\[(.*?)\]", drop)
        self.assertIsNotNone(array, "The drop function must declare its table array.")
        assert array is not None
        function_tables = re.findall(r"'([^']+)'", array[1])
        self.assertCountEqual(PARTITIONED_TABLES, created, "Update PARTITIONED_TABLES for the named parent(s).")
        self.assertCountEqual(function_tables, created, "Update the drop function for the named parent(s).")
        self.assertEqual(tuple(function_tables), PARTITIONED_TABLES)
        self.assertIn(f"interval '{YEAR_DAYS * 24} hours'", drop)


class Selection(unittest.TestCase):
    def test_cutoff_second_and_the_second_before_for_every_table_in_office_and_utc_months(self) -> None:
        utc_table = "maintenance_window_events"
        office = ZoneInfo("America/Chicago")
        months = (2, 3, 4)
        entries = parents()
        for table in PARTITIONED_TABLES:
            zone = UTC if table == utc_table else office
            for month in months:
                bound = int(datetime(2035, month, 1, tzinfo=zone).timestamp())
                entries.append(ListingEntry(table, f"{table}_fixture_{month:02d}", "r", bound))
        # Neither catalogue order nor the name says which partition expires first.
        entries.reverse()
        for month in months:
            utc_second = int(datetime(2035, month, 1, tzinfo=UTC).timestamp()) + YEAR_SECONDS
            office_second = int(datetime(2035, month, 1, tzinfo=office).timestamp()) + YEAR_SECONDS
            for second, utc_expired, office_expired in (
                (utc_second - 1, False, False), (utc_second, True, False),
                (office_second - 1, True, False), (office_second, True, True),
            ):
                with self.subTest(month=month, second=second):
                    expected = {}
                    for table in PARTITIONED_TABLES:
                        include_month = utc_expired if table == utc_table else office_expired
                        names = tuple(f"{table}_fixture_{m:02d}" for m in months if m < month or m == month and include_month)
                        if names:
                            expected[table] = names
                    selected = partitiondrops.select_partitions(entries, second)
                    self.assertEqual(selected.by_table, expected)
                    self.assertEqual(tuple(selected.by_table), tuple(expected))
                    self.assertEqual((selected.unlisted, selected.missing, selected.unreadable), ((), (), 0))

    def test_expiry_uses_bound_order_and_refuses_unreadable_or_unlisted_partitions(self) -> None:
        listing = [*parents(("fixture_parent", "fixture_unlisted")),
                   ListingEntry("fixture_parent", "fixture_a", "r", BOUND),
                   ListingEntry("fixture_parent", "fixture_z", "r", BOUND - 1),
                   ListingEntry("fixture_parent", "fixture_young", "r", BOUND + 0.5),
                   ListingEntry("fixture_parent", "fixture_default", "r", None),
                   ListingEntry("fixture_parent", "fixture_nested", "p", BOUND),
                   ListingEntry("fixture_parent", "fixture_foreign", "f", BOUND),
                   ListingEntry("fixture_unlisted", "fixture_other", "r", BOUND)]
        selected = partitiondrops.select_partitions(listing, START, ("fixture_parent", "fixture_missing"))
        self.assertEqual(selected, partitiondrops.Selection(
            cutoff=BOUND, by_table={"fixture_parent": ("fixture_z", "fixture_a")},
            unlisted=("fixture_unlisted",), missing=("fixture_missing",), unreadable=3,
        ))


class Stage(unittest.TestCase):
    def run_stage(self, host: FakeHost) -> DropResult:
        return partitiondrops.run(host, RENDERED, run_id=RUN_ID, start_second=START)

    def listing(self) -> list[ListingEntry]:
        table = PARTITIONED_TABLES[0]
        return [*parents(), ListingEntry(table, "fixture_second", "r", BOUND),
                ListingEntry(table, "fixture_first", "r", BOUND - 1)]

    def assert_calls(self, host: FakeHost, expected: dict[str, list[str]], *, called: int) -> None:
        self.assertEqual([argv for argv, _ in host.calls], [RETENTION_PSQL, AUDIT_PSQL, *([RETENTION_PSQL] * called)])
        query = host.calls[0][1] or ""
        for clause in (
            "pg_partitioned_table", "pg_inherits", "child.relispartition", "ns.nspname = 'public'",
            "pg_get_expr(child.relpartbound, child.oid)", "FOR VALUES FROM", "extract(epoch FROM upper_bound)",
            "pg_input_is_valid", "UNION ALL", "json_build_object",
        ):
            self.assertIn(clause, query)
        intent = host.calls[1][1] or ""
        self.assertTrue(intent.startswith("SELECT audit_log_ensure_partition(now());\n"))
        self.assertIn("\\set v_kind 'partition_drop'\n", intent)
        self.assertIn(f"\\set v_run_id '{RUN_ID}'\n", intent)
        self.assertIn("VALUES (:'v_run_id'::uuid, :'v_kind', NULL, NULL, NULL,", intent)
        (detail,) = (line for line in intent.splitlines() if line.startswith("\\set v_detail "))
        self.assertEqual(json.loads(detail.removeprefix("\\set v_detail '").removesuffix("'")), {
            "cutoff": BOUND, "days": YEAR_DAYS, "partitions": expected,
        })
        targets = [(table, partition) for table, names in expected.items() for partition in names]
        for (argv, sql), (table, partition) in zip(host.calls[2:], targets[:called], strict=True):
            for value in (table, partition, RUN_ID, gideon.__version__):
                self.assertNotIn(value, " ".join(argv))
            self.assertEqual(sql, (
                f"\\set v_table '{table}'\n\\set v_partition '{partition}'\n\\set v_run_id '{RUN_ID}'\n"
                f"\\set v_release '{gideon.__version__}'\n"
                "SELECT public.operational_partition_drop(:'v_table', :'v_partition', :'v_run_id'::uuid, :'v_release');\n"
            ))
        self.assertNotIn("partition_dropped", intent)

    def test_all_selected_months_drop_in_order_and_each_drop_counts_its_own_audit_row(self) -> None:
        entries = self.listing()
        other = PARTITIONED_TABLES[-1]
        entries.append(ListingEntry(other, "fixture_utc_month", "r", BOUND))
        host = host_for(entries, reply(), reply("dropped\n"), reply("dropped\n"), reply("dropped\n"))
        result = self.run_stage(host)
        self.assertEqual(result, DropResult(tables=len(PARTITIONED_TABLES), partitions=3, selected=3, dropped=3, audit_written=4))
        self.assert_calls(host, {PARTITIONED_TABLES[0]: ["fixture_first", "fixture_second"], other: ["fixture_utc_month"]}, called=3)
        self.assertEqual(partitiondrops.counts_text(result), (
            f"tables={len(PARTITIONED_TABLES)}, partitions=3, selected=3, dropped=3, busy=0, refused=0, "
            "unreadable=0, unlisted=0, missing=0"
        ))

    def test_empty_parents_and_young_months_need_no_intent_or_drop_call(self) -> None:
        entries = [*parents(), ListingEntry(PARTITIONED_TABLES[0], "fixture_young", "r", BOUND + 1)]
        host = host_for(entries)
        self.assertEqual(self.run_stage(host), DropResult(tables=len(PARTITIONED_TABLES), partitions=1))
        self.assertEqual(len(host.calls), 1)

    def test_each_outcome_counts_and_continues_to_the_next_month(self) -> None:
        table = PARTITIONED_TABLES[0]
        for outcome in ("busy", "dropped", "not-past", "not-listed", "not-a-partition"):
            with self.subTest(outcome=outcome):
                host = host_for(self.listing(), reply(), reply(outcome + "\n"), reply("dropped\n"))
                result = self.run_stage(host)
                self.assert_calls(host, {table: ["fixture_first", "fixture_second"]}, called=2)
                dropped = 2 if outcome == "dropped" else 1
                refused = outcome.startswith("not-")
                self.assertEqual((result.dropped, result.busy, result.refused, result.audit_written),
                                 (dropped, int(outcome == "busy"), int(refused), 1 + dropped))
                if refused:
                    assert result.problem is not None
                    self.assertIn(outcome, result.problem.problem)
                    self.assertIn(table, result.problem.problem)
                    self.assertNotIn("fixture_first", result.problem.problem)
                    self.assertIn("clock" if outcome == "not-past" else "apply", result.problem.fix)
                else:
                    self.assertIsNone(result.problem)

    def test_catalogue_discrepancies_fail_by_name_while_listed_months_still_drop(self) -> None:
        missing, table = PARTITIONED_TABLES[-1], PARTITIONED_TABLES[0]
        entries = [entry for entry in self.listing() if entry.table != missing]
        entries += [ListingEntry("fixture_unlisted", None, "p", None),
                    ListingEntry("fixture_unlisted", "fixture_unlisted_month", "r", BOUND),
                    ListingEntry(table, "fixture_default", "r", None)]
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                host = host_for(entries, reply(), reply("dropped\n"), reply("dropped\n"))
                result = self.run_stage(host)
                self.assert_calls(host, {table: ["fixture_first", "fixture_second"]}, called=2)
                self.assertEqual((result.unlisted, result.missing, result.unreadable), (("fixture_unlisted",), (missing,), 1))
                self.assertEqual((result.tables, result.partitions, result.selected, result.dropped, result.audit_written),
                                 (len(PARTITIONED_TABLES), 4, 2, 2, 3))
                assert result.problem is not None
                self.assertIn("fixture_unlisted", result.problem.problem)
                self.assertIn(missing, result.problem.problem)
                self.assertIn("unreadable partitions: 1", result.problem.problem)
                self.assertEqual(result.problem.fix, report.apply_fix())

    def test_an_unlisted_table_alone_is_not_fixed_by_apply(self) -> None:
        entries = [*self.listing(), ListingEntry("fixture_unlisted", None, "p", None)]
        host = host_for(entries, reply(), reply("dropped\n"), reply("dropped\n"))
        result = self.run_stage(host)
        self.assertEqual((result.dropped, result.unlisted, result.missing), (2, ("fixture_unlisted",), ()))
        assert result.problem is not None
        self.assertEqual(result.problem.problem, "unlisted tables: fixture_unlisted")
        self.assertNotIn("apply", result.problem.fix)
        self.assertIn("unlisted table", result.problem.fix)

    def test_failed_child_or_unknown_outcome_stops_remaining_calls_with_private_diagnostics(self) -> None:
        entries = self.listing()
        entries.append(ListingEntry(PARTITIONED_TABLES[0], "fixture_third", "r", BOUND))
        for installed in (False, True):
            with command_form(installed):
                for response, expected, apply in (
                    (reply("dropped\n", code=3, stderr=DIAGNOSTIC), "exit code 3", False),
                    (reply(DIAGNOSTIC), "invalid outcome", False),
                    (reply("dropped\nbusy\n"), "invalid outcome", False),
                    (OSError(DIAGNOSTIC), "command could not run", False),
                    (reply(code=3, stderr=f"ERROR:  42883\n{DIAGNOSTIC}"), "function is missing", True),
                    (reply(code=3, stderr=f"ERROR:  42P01\n{DIAGNOSTIC}"), "table is missing", True),
                ):
                    with self.subTest(installed=installed, expected=expected):
                        host = host_for(entries, reply(), reply("dropped\n"), response)
                        result = self.run_stage(host)
                        self.assert_calls(host, {PARTITIONED_TABLES[0]: ["fixture_first", "fixture_second", "fixture_third"]}, called=2)
                        self.assertEqual((result.selected, result.dropped, result.busy, result.refused, result.audit_written),
                                         (3, 1, 0, 0, 2))
                        assert result.problem is not None
                        self.assertIn(expected, result.problem.problem)
                        self.assertNotIn(DIAGNOSTIC, repr(result.problem))
                        self.assertEqual(result.problem.fix, report.apply_fix() if apply else
                                         f"Run {stack.logs_fix(RENDERED, 'postgres')}, then retry.")

    def test_failed_intent_write_calls_nothing_and_is_both_problems(self) -> None:
        for response in (reply(code=3, stderr=DIAGNOSTIC), OSError(DIAGNOSTIC)):
            with self.subTest(response=type(response).__name__):
                host = host_for(self.listing(), response)
                result = self.run_stage(host)
                self.assert_calls(host, {PARTITIONED_TABLES[0]: ["fixture_first", "fixture_second"]}, called=0)
                self.assertEqual((result.selected, result.dropped, result.audit_written), (2, 0, 0))
                self.assertIsNotNone(result.audit_problem)
                self.assertEqual(result.problem, result.audit_problem)
                self.assertNotIn(DIAGNOSTIC, repr(result.problem))

    def test_malformed_catalogue_line_or_failed_read_refuses_the_whole_read(self) -> None:
        valid = catalogue(self.listing())
        table = PARTITIONED_TABLES[0]
        malformed = (
            DIAGNOSTIC, "[]", '{"table": "fixture"}',
            catalogue([ListingEntry(table, "invalid name", "r", BOUND)]),
            catalogue([ListingEntry(table, "fixture_invalid", "x", BOUND)]),
            catalogue([ListingEntry(table, "fixture_invalid", "r", True)]),
            catalogue([ListingEntry(table, "fixture_invalid", "r", float("inf"))]),
            catalogue([ListingEntry("fixture_missing_parent", "fixture_orphan", "r", BOUND)]),
            catalogue([ListingEntry(table, None, "p", None)]),
        )
        responses: list[subprocess.CompletedProcess[str] | Exception] = [
            reply(valid + line.rstrip("\n") + "\n") for line in malformed
        ]
        responses.extend((reply(valid, code=3, stderr=DIAGNOSTIC), OSError(DIAGNOSTIC)))
        for installed in (False, True):
            with command_form(installed):
                for response in responses:
                    with self.subTest(installed=installed, response=type(response).__name__):
                        host = FakeHost(Mock(side_effect=[response]), {})
                        result = self.run_stage(host)
                        self.assertEqual(len(host.calls), 1)
                        self.assertEqual(result, DropResult(problem=result.problem))
                        assert result.problem is not None
                        self.assertIsInstance(result.problem, Problem)
                        self.assertNotIn(DIAGNOSTIC, repr(result.problem))
                        self.assertEqual(result.problem.fix, f"Run {stack.logs_fix(RENDERED, 'postgres')}, then retry.")
