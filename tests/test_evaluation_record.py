"""The evaluation recorder: one transaction, bound values, and host constants.

The binding's round trip runs through a test-side model of ``psql``'s
single-quote substitution, byte for byte. The id-taking reads bind the run id
as the reader role. The metrics and support statements never name ``judge``,
and the grades read projects only the judge facts it needs. The newest-run
read's statement is restricted to status fields. Only the grades read selects
the engine columns.
"""

import json
import os
import re
import subprocess
import unittest
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import gideon
from gideon.evaluation import record, span_grounding
from gideon.evaluation.results import LEFT_OUT_FIX, LEFT_OUT_KEY, WEB_SEARCH_OFF
from gideon.host import audit, stack, stores
from gideon.host.report import Problem
from gideon.host.stack import exec_argv
from gideon.host.sysio import Command, PathLike

RENDERED = "/etc/gideon/rendered"
NOW = datetime(2026, 9, 19, 12, 0, tzinfo=UTC)
PSQL = tuple(
    exec_argv(
        RENDERED,
        "postgres",
        "psql",
        "-U",
        "gideon_eval",
        "-d",
        "gideon",
        "-v",
        "ON_ERROR_STOP=1",
        "--single-transaction",
        "-f",
        "-",
    )
)
READER_PSQL = tuple(
    exec_argv(
        RENDERED,
        record.POSTGRES_SERVICE,
        "psql",
        "-U",
        record.METRICS_ROLE,
        "-d",
        record.EVAL_DATABASE,
        "-v",
        "ON_ERROR_STOP=1",
        "-tA",
        "-f",
        "-",
    )
)


class FakeHost:
    def __init__(self, rc: int = 0, stdout: str = "") -> None:
        self.rc = rc
        self.stdout = stdout
        self.calls: list[tuple[tuple[str, ...], str | None]] = []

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
        del check, cwd, env, timeout, passthrough
        self.calls.append((tuple(argv), input))
        return subprocess.CompletedProcess(list(argv), self.rc, self.stdout, "diagnostic with row values")

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        raise NotImplementedError

    def write_text(self, path: PathLike, text: str, *, encoding: str = "utf-8", mode: int = 0o644) -> None:
        raise NotImplementedError

    def exists(self, path: PathLike) -> bool:
        raise NotImplementedError

    def listdir(self, path: PathLike) -> list[str]:
        raise NotImplementedError

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        raise NotImplementedError

    def stat(self, path: PathLike) -> os.stat_result:
        raise NotImplementedError

    def chmod(self, path: PathLike, mode: int) -> None:
        raise NotImplementedError

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        raise NotImplementedError

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        raise NotImplementedError

    def geteuid(self) -> int:
        return 0


def run_row(**overrides: object) -> record.RunRow:
    values: dict[str, object] = {
        "run_id": "11111111-2222-4333-8444-555555555555",
        "started_at": NOW,
        "finished_at": datetime(2026, 9, 19, 12, 0, 1, tzinfo=UTC),
        "product_version": gideon.__version__,
        "corpus_lockfile": None,
        "eval_set_version": "eval-v-fictitious-test",
        "hardware_profile": "fixture-profile",
        "stack": "production",
        "generation_id": None,
        "kind": "manual",
        "slice": "extraction",
        "overrides": {"z": 2, "a": 1},
        "repeats": 1,
        "git_sha": "a" * 40,
        "git_dirty": False,
        "set_digest": "b" * 64,
        "verdict": "pass",
        "forced": False,
        "partial": False,
        "decision": None,
    }
    values.update(overrides)
    return record.RunRow(**values)  # type: ignore[arg-type]


def result_row(case_id: str, **overrides: object) -> record.ResultRow:
    values: dict[str, object] = {
        "run_id": "11111111-2222-4333-8444-555555555555",
        "run_started_at": NOW,
        "case_id": case_id,
        "repeat": 1,
        "verdict": "pass",
        "metrics": {"zeta": {"misses": 0}, "alpha": {"hits": 1}},
        "judge": None,
        "provenance_ref": None,
        "latency_ms": 1.25,
    }
    values.update(overrides)
    return record.ResultRow(**values)  # type: ignore[arg-type]


def read_psql_set(line: str, name: str) -> str:
    """Read one psql single-quoted ``\\set`` value without using production code."""

    prefix = f"\\set {name} '"
    assert line.startswith(prefix)
    encoded = line[len(prefix) : -1]
    value: list[str] = []
    index = 0
    while index < len(encoded):
        character = encoded[index]
        if character == "\\":
            if index + 1 >= len(encoded):
                raise AssertionError("unterminated psql escape")
            value.append(encoded[index + 1])
            index += 2
        elif character == "'" and index + 1 < len(encoded) and encoded[index + 1] == "'":
            value.append("'")
            index += 2
        else:
            value.append(character)
            index += 1
    return "".join(value)


class Constants(unittest.TestCase):
    def test_writer_constants_follow_the_host_contract(self) -> None:
        self.assertEqual(record.EVAL_ROLE, "gideon_eval")
        self.assertEqual(record.EVAL_ROLE, next(spec.name for spec in stores.ROLE_SPECS if spec.name == record.EVAL_ROLE))
        self.assertEqual(record.EVAL_DATABASE, stores._SCHEMA_DATABASE)
        self.assertEqual(record.EVAL_DATABASE, audit._AUDIT_DATABASE)
        self.assertEqual(record.POSTGRES_SERVICE, stores._POSTGRES_SERVICE)
        self.assertEqual(record.POSTGRES_SERVICE, audit._POSTGRES_SERVICE)

    def test_reader_role_follows_the_metrics_read_role(self) -> None:
        self.assertEqual(record.METRICS_ROLE, "gideon_ro_metrics")
        self.assertEqual(
            record.METRICS_ROLE,
            next(spec.name for spec in stores.ROLE_SPECS if spec.name == record.METRICS_ROLE),
        )

    def test_public_reader_argv_uses_the_metrics_role_and_reader_flags(self) -> None:
        argv = tuple(record.reader_argv(RENDERED))
        self.assertEqual(argv, READER_PSQL)
        self.assertEqual(argv[argv.index("-U") + 1], record.METRICS_ROLE)
        self.assertEqual(argv[argv.index("-d") + 1], record.EVAL_DATABASE)
        self.assertIn("-tA", argv)
        self.assertNotIn("--single-transaction", argv)


class WriteRows(unittest.TestCase):
    def test_engine_conditions_default_to_unknown(self) -> None:
        row = run_row()
        self.assertIsNone(row.engine_in_flight_max)
        self.assertIsNone(row.engine_preemptions)

    def test_engine_conditions_bind_integers_and_unknowns_after_decision(self) -> None:
        for maximum, preemptions in ((7, 3), (0, 0), (None, None)):
            with self.subTest(maximum=maximum, preemptions=preemptions):
                host = FakeHost()
                self.assertIsNone(record.write_rows(
                    host, RENDERED,
                    run_row(engine_in_flight_max=maximum, engine_preemptions=preemptions), (),
                ))
                sql = host.calls[0][1]
                assert sql is not None
                insert = sql[sql.index("INSERT INTO eval_runs"):]
                self.assertIn(
                    "decision, engine_in_flight_max, engine_preemptions, gated_cases, kept_lines, kept_sha256) VALUES (",
                    insert,
                )
                expected: list[str] = []
                for name, value in (("engine_in_flight_max", maximum), ("engine_preemptions", preemptions)):
                    if value is None:
                        self.assertNotIn(f"\\set {name} ", sql)
                        expected.append("NULL")
                    else:
                        line = next(line for line in sql.splitlines() if line.startswith(f"\\set {name} "))
                        self.assertEqual(int(read_psql_set(line, name)), value)
                        expected.append(f":'{name}'::integer")
                self.assertTrue(insert.rstrip().endswith(", ".join([*expected, "NULL", "NULL", "NULL"]) + ");"))

    def test_gated_cases_default_to_null_and_bind_integers_before_the_kept_pin(self) -> None:
        self.assertIsNone(run_row().gated_cases)
        for count in (39, 0, None):
            with self.subTest(count=count):
                host = FakeHost()
                self.assertIsNone(record.write_rows(
                    host, RENDERED, run_row(gated_cases=count), (),
                ))
                sql = host.calls[0][1]
                assert sql is not None
                insert = sql[sql.index("INSERT INTO eval_runs"):]
                self.assertIn("engine_preemptions, gated_cases, kept_lines, kept_sha256) VALUES (", insert)
                if count is None:
                    self.assertNotIn("\\set gated_cases ", sql)
                    self.assertTrue(insert.rstrip().endswith(", NULL, NULL, NULL);"))
                else:
                    line = next(line for line in sql.splitlines() if line.startswith("\\set gated_cases "))
                    self.assertEqual(int(read_psql_set(line, "gated_cases")), count)
                    self.assertTrue(insert.rstrip().endswith(", :'gated_cases'::integer, NULL, NULL);"))

    def test_kept_pin_is_bound_in_the_last_two_columns_or_is_sql_null(self) -> None:
        unpinned = run_row()
        pinned = run_row(kept_lines=3, kept_sha256="e" * 64)
        self.assertEqual((unpinned.kept_lines, unpinned.kept_sha256), (None, None))
        for row in (unpinned, pinned):
            with self.subTest(kept_lines=row.kept_lines):
                host = FakeHost()
                self.assertIsNone(record.write_rows(host, RENDERED, row, ()))
                _, sql = host.calls[0]
                assert sql is not None
                insert = next(line for line in sql.splitlines() if line.startswith("INSERT INTO eval_runs"))
                self.assertIn("gated_cases, kept_lines, kept_sha256) VALUES (", insert)
                if row.kept_lines is None:
                    self.assertTrue(insert.endswith(", NULL, NULL);"), insert)
                    self.assertNotIn("\\set kept_", sql)
                else:
                    self.assertTrue(insert.endswith(", :'kept_lines'::integer, :'kept_sha256');"), insert)
                    for name, value in (("kept_lines", str(row.kept_lines)), ("kept_sha256", row.kept_sha256)):
                        line = next(line for line in sql.splitlines() if line.startswith(f"\\set {name} "))
                        self.assertEqual(read_psql_set(line, name), value)

    def test_invalid_kept_pins_refuse_before_host_io(self) -> None:
        digest = "e" * 64
        for lines, sha256, problem in (
            (None, digest, "both be present or both be absent"),
            (3, None, "both be present or both be absent"),
            (0, digest, "kept_lines must be a positive integer"),
            (3, digest.upper(), "64 lowercase hexadecimal characters"),
            (3, digest[:-1], "64 lowercase hexadecimal characters"),
            (3, "g" + digest[1:], "64 lowercase hexadecimal characters"),
            (3, digest + "\n", "CR, LF, or NUL"),
        ):
            with self.subTest(lines=lines, sha256=sha256):
                host = FakeHost()
                refusal = record.write_rows(host, RENDERED, run_row(kept_lines=lines, kept_sha256=sha256), ())
                self.assertIn(problem, refusal or "")
                self.assertEqual(host.calls, [])

    def test_batch_binds_values_and_starts_with_both_partition_calls(self) -> None:
        host = FakeHost()
        self.assertIsNone(record.write_rows(host, RENDERED, run_row(), (result_row("case-z"), result_row("case-a"))))
        self.assertEqual(len(host.calls), 1)
        argv, sql = host.calls[0]
        self.assertEqual(argv, PSQL)
        assert sql is not None
        self.assertTrue(sql.startswith("\\set run_started_at '2026-09-19T12:00:00+00:00'\n"))
        first = sql.index("SELECT eval_runs_ensure_partition")
        second = sql.index("SELECT eval_results_ensure_partition")
        insert = sql.index("INSERT INTO eval_runs")
        result_a = sql.index("\\set result_0_case_id 'case-a'")
        result_z = sql.index("\\set result_1_case_id 'case-z'")
        self.assertLess(first, second)
        self.assertLess(second, insert)
        self.assertLess(result_a, result_z)
        self.assertIn("\\set overrides '{\"a\": 1, \"z\": 2}'", sql)
        self.assertIn("\\set forced 'false'", sql)
        self.assertIn("\\set partial 'false'", sql)
        self.assertIn("forced, partial, decision", sql)
        self.assertIn("\\set result_0_metrics '{\"alpha\": {\"hits\": 1}, \"zeta\": {\"misses\": 0}}'", sql)
        self.assertIn("::jsonb", sql)
        self.assertEqual(sql.count("INSERT INTO eval_results"), 2)
        for value in ("11111111-2222-4333-8444-555555555555", "case-a", "case-z"):
            self.assertNotIn(value, " ".join(argv))
        self.assertIn("-v", argv)
        self.assertIn("ON_ERROR_STOP=1", argv)
        self.assertIn("--single-transaction", argv)

    def test_line_breaks_and_nul_are_refused_before_host_io(self) -> None:
        for value in ("bad\nvalue", "bad\rvalue", "bad\x00value"):
            with self.subTest(value=repr(value)):
                host = FakeHost()
                problem = record.write_rows(host, RENDERED, run_row(run_id=value), ())
                self.assertIn("CR, LF, or NUL", problem or "")
                self.assertEqual(host.calls, [])
                problem = record.write_rows(
                    host, RENDERED, run_row(), (result_row("case", support={"claims": [{"chunk_ids": [value]}]}),),
                )
                self.assertIn("CR, LF, or NUL", problem or "")
                self.assertEqual(host.calls, [])
                host = FakeHost()
                problem = record.write_rows(
                    host,
                    RENDERED,
                    run_row(),
                    (result_row("case", judge={"reason": value}),),
                )
                self.assertIn("CR, LF, or NUL", problem or "")
                self.assertEqual(host.calls, [])

    def test_judge_json_binding_round_trips_through_psql_escaping(self) -> None:
        judge = {"answer": 'a "quote", a \\slash, an apostrophe\'s §'}
        host = FakeHost()
        self.assertIsNone(record.write_rows(host, RENDERED, run_row(), (result_row("case", judge=judge),)))
        sql = host.calls[0][1]
        assert sql is not None
        line = next(line for line in sql.splitlines() if line.startswith("\\set result_0_judge "))
        encoded = read_psql_set(line, "result_0_judge")
        expected = json.dumps(judge, sort_keys=True, ensure_ascii=True)
        self.assertEqual(encoded, expected)
        self.assertEqual(json.loads(encoded), judge)

    def test_judge_json_binding_sorts_keys(self) -> None:
        judge = {"zeta": "last", "alpha": "first"}
        host = FakeHost()
        self.assertIsNone(record.write_rows(host, RENDERED, run_row(), (result_row("case", judge=judge),)))
        sql = host.calls[0][1]
        assert sql is not None
        line = next(line for line in sql.splitlines() if line.startswith("\\set result_0_judge "))
        self.assertEqual(
            read_psql_set(line, "result_0_judge"),
            json.dumps(judge, sort_keys=True, ensure_ascii=True),
        )

    def test_result_without_latency_binds_sql_null(self) -> None:
        host = FakeHost()
        self.assertIsNone(
            record.write_rows(host, RENDERED, run_row(), (result_row("case", latency_ms=None),))
        )
        sql = host.calls[0][1]
        assert sql is not None
        result_insert = sql[sql.index("INSERT INTO eval_results") :]
        self.assertIn("latency_ms, support) VALUES (", result_insert)
        self.assertTrue(result_insert.rstrip().endswith(", NULL, NULL);"))
        self.assertNotIn("result_0_latency_ms", sql)

    def test_support_binding_sorts_and_escapes_json_or_writes_sql_null(self) -> None:
        reading = span_grounding.Reading((
            span_grounding.ClaimOutcome(1, (1,), ("fictitious's\\chunk-§",), "supported"),
        ), unread=0, citation_only=0)
        support = span_grounding.row_mapping(reading)
        absent = result_row("fictitious-b")
        self.assertIsNone(absent.support)
        host = FakeHost()
        self.assertIsNone(record.write_rows(host, RENDERED, run_row(), (
            result_row("fictitious-a", support=support), absent,
        )))
        (argv, sql), = host.calls
        self.assertEqual(argv, PSQL)
        assert sql is not None
        name = "result_0_support"
        lines = sql.splitlines()
        binding = next(line for line in lines if line.startswith(f"\\set {name} "))
        self.assertEqual(read_psql_set(binding, name), json.dumps(support, sort_keys=True, ensure_ascii=True))
        present_insert, absent_insert = (line for line in lines if line.startswith("INSERT INTO eval_results"))
        self.assertIn("latency_ms, support) VALUES (", present_insert)
        self.assertTrue(present_insert.endswith(f", :'{name}'::jsonb);"))
        self.assertTrue(absent_insert.endswith(", :'result_1_latency_ms'::double precision, NULL);"))
        self.assertNotIn("\\set result_1_support ", sql)

    def test_metrics_and_nested_overrides_round_trip_through_bindings(self) -> None:
        metrics = {"figure": 0.625, "undefined": None}
        overrides = {
            "judgments": {
                "definition": "judgments@fixture",
                "ranked_sha256": "f" * 64,
            }
        }
        host = FakeHost()
        self.assertIsNone(
            record.write_rows(
                host,
                RENDERED,
                run_row(overrides=overrides),
                (result_row("case", metrics=metrics),),
            )
        )
        sql = host.calls[0][1]
        assert sql is not None
        run_value = json.loads(read_psql_set(next(line for line in sql.splitlines() if line.startswith("\\set overrides ")), "overrides"))
        result_value = json.loads(read_psql_set(next(line for line in sql.splitlines() if line.startswith("\\set result_0_metrics ")), "result_0_metrics"))
        self.assertEqual(run_value, overrides)
        self.assertEqual(result_value, metrics)

    def test_failed_write_reports_only_the_exit_status(self) -> None:
        problem = record.write_rows(FakeHost(rc=1), RENDERED, run_row(), ())
        self.assertEqual(problem, "eval writer failed: exit 1")
        self.assertNotIn("diagnostic with row values", problem or "")

    def test_run_decision_json_is_bound_and_none_is_sql_null(self) -> None:
        decision = {"metric": "fixture-rate", "paired": 3, "verdict": "undecided"}
        for value in (decision, None):
            with self.subTest(value=value):
                host = FakeHost()
                self.assertIsNone(
                    record.write_rows(
                        host,
                        RENDERED,
                        run_row(forced=True, partial=True, decision=value),
                        (),
                    )
                )
                sql = host.calls[0][1]
                assert sql is not None
                insert = sql[sql.index("INSERT INTO eval_runs"):]
                if value is None:
                    self.assertNotIn("\\set decision ", sql)
                    self.assertTrue(insert.rstrip().endswith(", NULL, NULL, NULL, NULL, NULL, NULL);"))
                else:
                    line = next(line for line in sql.splitlines() if line.startswith("\\set decision "))
                    self.assertEqual(json.loads(read_psql_set(line, "decision")), decision)
                    self.assertTrue(insert.rstrip().endswith(", :'decision'::jsonb, NULL, NULL, NULL, NULL, NULL);"))

    def test_probe_uses_the_evaluation_role_and_selects_one(self) -> None:
        host = FakeHost()
        self.assertIsNone(record.probe(host, RENDERED))
        self.assertEqual(host.calls[0], (PSQL, "SELECT 1;\n"))


class ReadRows(unittest.TestCase):
    def test_empty_run_refusal_names_a_stack_with_search_only_for_left_out_cases(self) -> None:
        run_id = "11111111-2222-4333-8444-555555555555"
        for overrides, suffix, fix in (
            ({LEFT_OUT_KEY: {"search-01": WEB_SEARCH_OFF}}, " because every case was left out", LEFT_OUT_FIX),
            ({}, "", "Use a completed evaluation run with result rows, then retry."),
        ):
            with self.subTest(overrides=overrides):
                host = FakeHost(stdout=json.dumps({"run": {"run_id": run_id, "overrides": overrides}, "results": []}))
                loaded, problem = record.read_run(host, RENDERED, run_id)
                self.assertIsNone(loaded)
                assert problem is not None
                self.assertEqual(problem.problem, f"evaluation run {run_id} has no results{suffix}")
                self.assertEqual(problem.fix, fix)

    def test_read_uses_the_reader_argv_and_binds_the_run_id(self) -> None:
        run_id = "11111111-2222-4333-8444-555555555555"
        document: dict[str, Any] = {
            "run": {
                "run_id": run_id,
                "product_version": gideon.__version__,
                "corpus_lockfile": None,
                "generation_id": None,
                "eval_set_version": "eval-v-fictitious-test",
                "hardware_profile": "fixture-profile",
                "slice": "extraction",
                "overrides": {},
                "repeats": 1,
                "forced": False,
                "partial": True,
                "decision": {"metric": "fixture-rate", "verdict": "wins"},
                "git_sha": "a" * 40,
                "git_dirty": False,
                "set_digest": "b" * 64,
                "verdict": "pass",
            },
            "results": [{"case_id": "extraction-001", "repeat": 1, "verdict": "pass"}],
        }
        host = FakeHost(stdout=json.dumps(document))

        loaded, problem = record.read_run(host, RENDERED, run_id)

        self.assertIsNone(problem)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded.run_id, run_id)
        self.assertIsNone(loaded.generation_id)
        self.assertFalse(loaded.forced)
        self.assertTrue(loaded.partial)
        self.assertEqual(loaded.decision, {"metric": "fixture-rate", "verdict": "wins"})
        self.assertEqual(loaded.results, (("extraction-001", 1, "pass"),))
        argv, sql = host.calls[0]
        self.assertEqual(argv, READER_PSQL)
        assert sql is not None
        self.assertIn(f"\\set run_id '{run_id}'", sql)
        self.assertIn("WHERE run_id = :'run_id'::uuid", sql)
        self.assertIn("        generation_id,", sql)
        self.assertIn("'generation_id', generation_id", sql)
        self.assertEqual(sql.count(run_id), 1)
        self.assertNotIn("metrics", sql)
        self.assertNotIn("judge", sql)
        self.assertNotIn("engine_in_flight_max", sql)
        self.assertNotIn("engine_preemptions", sql)
        self.assertNotIn("gated_cases", sql)
        generation = "caselaw__corpus-2099-01-03__fictitious-embedding__sample"
        document["run"]["generation_id"] = generation
        loaded, problem = record.read_run(FakeHost(stdout=json.dumps(document)), RENDERED, run_id)
        self.assertIsNone(problem)
        assert loaded is not None
        self.assertEqual(loaded.generation_id, generation)
        invalid: object
        for invalid in (1, False, []):
            with self.subTest(generation=invalid):
                document["run"]["generation_id"] = invalid
                loaded, problem = record.read_run(FakeHost(stdout=json.dumps(document)), RENDERED, run_id)
                self.assertIsNone(loaded)
                assert problem is not None
                self.assertEqual(problem.problem, "recorded run has an invalid generation id")
                self.assertIn("eval reference --run", problem.fix)

    def test_read_run_metrics_uses_metrics_reader_and_decodes_measurements(self) -> None:
        run_id = "11111111-2222-4333-8444-555555555555"
        generation = "caselaw__corpus-2099-01-03__fictitious-embedding__sample"
        overrides = {"judgments": {"ranked_sha256": "d" * 64}}
        run = {
            "run_id": run_id,
            "slice": "judgments",
            "eval_set_version": "eval-v-fictitious-test",
            "set_digest": "c" * 64,
            "repeats": 1,
            "kind": "manual",
            "partial": False,
            "generation_id": generation,
            "overrides": overrides,
            "stack": "ci",
        }
        document: dict[str, object] = {
            "run": run,
            "results": [
                {"case_id": "judgments-fixture-001", "repeat": 1, "metrics": {"hole_at_10": 1.0}}
            ],
        }
        host = FakeHost(stdout=json.dumps(document))

        loaded, problem = record.read_run_metrics(host, RENDERED, run_id)

        self.assertIsNone(problem)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded.run_id, run_id)
        self.assertEqual(loaded.generation_id, generation)
        self.assertEqual(loaded.overrides, overrides)
        self.assertEqual(loaded.stack, "ci")
        self.assertEqual(loaded.results, (("judgments-fixture-001", 1, {"hole_at_10": 1.0}),))
        (argv, sql), = host.calls
        self.assertEqual(argv, READER_PSQL)
        self.assertIn(record.METRICS_ROLE, argv)
        assert sql is not None
        self.assertIn(f"\\set run_id '{run_id}'", sql)
        self.assertIn("WHERE run_id = :'run_id'::uuid", sql)
        projection = sql.split("SELECT", 1)[1].split("FROM eval_runs", 1)[0]
        columns = [column.strip() for column in projection.split(",")]
        for field in ("generation_id", "overrides", "stack"):
            self.assertIn(field, columns)
            self.assertIn(f"'{field}', {field}", sql)
        self.assertEqual(sql.count(run_id), 1)
        self.assertNotIn("judge", sql)
        self.assertNotIn("engine_in_flight_max", sql)
        self.assertNotIn("engine_preemptions", sql)
        self.assertNotIn("gated_cases", sql)

        document["run"] = {**run, "generation_id": None, "overrides": {}, "stack": "production"}
        loaded, problem = record.read_run_metrics(FakeHost(stdout=json.dumps(document)), RENDERED, run_id)
        self.assertIsNone(problem)
        assert loaded is not None
        self.assertIsNone(loaded.generation_id)
        self.assertEqual(loaded.overrides, {})
        self.assertEqual(loaded.stack, "production")

    def test_read_run_metrics_refusals_carry_their_fixes(self) -> None:
        run_id = "11111111-2222-4333-8444-555555555555"
        base_run = {
            "run_id": run_id,
            "slice": "guardrails",
            "eval_set_version": "eval-v-fictitious-test",
            "set_digest": "c" * 64,
            "repeats": 1,
            "kind": "manual",
            "partial": False,
            "generation_id": None,
            "overrides": {},
            "stack": "production",
        }
        logs_fix = stack.logs_fix(RENDERED, record.POSTGRES_SERVICE)
        cases = [
            (
                FakeHost(stdout=json.dumps({"run": None, "results": []})),
                "no evaluation run exists",
                "Use the id of a recorded evaluation run, then retry.",
            ),
            (
                FakeHost(stdout=json.dumps({"run": base_run, "results": []})),
                "has no results",
                "Use a completed evaluation run with result rows, then retry.",
            ),
            (FakeHost(rc=2), "exit 2", logs_fix),
            (
                FakeHost(stdout=json.dumps({"run": base_run, "results": [{"case_id": "x", "repeat": 1}]})),
                "invalid result metrics",
                logs_fix,
            ),
        ]
        for field, value, name in (
            ("generation_id", 12, "generation id"),
            ("overrides", ["fictitious"], "overrides"),
            ("stack", None, "stack"),
        ):
            document = {
                "run": {**base_run, field: value},
                "results": [{"case_id": "x", "repeat": 1, "metrics": {}}],
            }
            cases.append((FakeHost(stdout=json.dumps(document)), f"invalid {name}", logs_fix))
        for host, expected, fix in cases:
            with self.subTest(expected=expected):
                loaded, problem = record.read_run_metrics(host, RENDERED, run_id)
                self.assertIsNone(loaded)
                self.assertIsNotNone(problem)
                assert problem is not None
                self.assertIn(expected, problem.problem)
                self.assertEqual(problem.fix, fix)

    def test_read_run_metrics_refuses_when_reader_cannot_run(self) -> None:
        host = FakeHost()
        run_id = "11111111-2222-4333-8444-555555555555"
        with patch.object(host, "run", side_effect=OSError("psql is unavailable")):
            loaded, problem = record.read_run_metrics(host, RENDERED, run_id)
        self.assertIsNone(loaded)
        self.assertIsNotNone(problem)
        assert problem is not None
        self.assertIn("command could not run", problem.problem)
        self.assertEqual(problem.fix, stack.logs_fix(RENDERED, record.POSTGRES_SERVICE))
        self.assertEqual(host.calls, [])

    def test_read_run_metrics_rejects_invalid_uuid_before_reader_io(self) -> None:
        host = FakeHost()
        loaded, problem = record.read_run_metrics(host, RENDERED, "not-a-uuid")
        self.assertIsNone(loaded)
        self.assertIsNotNone(problem)
        assert problem is not None
        self.assertIn("not a UUID", problem.problem)
        self.assertEqual(host.calls, [])

    def test_non_uuid_is_refused_before_reader_io(self) -> None:
        host = FakeHost()
        loaded, problem = record.read_run(host, RENDERED, "not-a-uuid")
        self.assertIsNone(loaded)
        self.assertIsNotNone(problem)
        assert problem is not None
        self.assertIn("not a UUID", problem.problem)
        self.assertEqual(host.calls, [])


class ReadRunSupport(unittest.TestCase):
    def test_support_read_binds_the_run_and_projects_only_the_support_fields(self) -> None:
        run_id = run_row().run_id
        reading = span_grounding.Reading((
            span_grounding.ClaimOutcome(2, (1,), ("fictitious-chunk",), "unsupported"),
        ), unread=1, citation_only=0)
        support = span_grounding.row_mapping(reading)
        case_id = "fictitious-case"
        documents = (
            {"case_id": case_id, "repeat": 1, "problem": False, "support": support},
            {"case_id": case_id, "repeat": 2, "problem": True, "support": support},
            {"case_id": case_id, "repeat": 3, "problem": False, "support": None},
            {"case_id": case_id, "repeat": 4, "problem": False, "support": {"claims": "fictitious malformed document"}},
        )
        host = FakeHost(stdout="\n".join(map(json.dumps, documents)) + "\n")

        self.assertEqual(record.read_run_support(host, RENDERED, run_id), (
            span_grounding.Row(case_id, 1, False, reading),
            span_grounding.Row(case_id, 2, True, reading),
            span_grounding.Row(case_id, 3, False, None),
            span_grounding.Row(case_id, 4, False, None),
        ))
        (argv, sql), = host.calls
        self.assertEqual(argv, READER_PSQL)
        self.assertNotIn(run_id, argv)
        assert sql is not None
        binding, statement = sql.split("\n", 1)
        self.assertEqual(read_psql_set(binding, "run_id"), run_id)
        self.assertNotIn(run_id, statement)
        self.assertIn("WHERE result.run_id = :'run_id'::uuid", statement)
        self.assertIn("SELECT max(started_at) FROM eval_runs WHERE run_id = :'run_id'::uuid", statement)
        self.assertIn("ORDER BY result.case_id, result.repeat", statement)
        projection = statement.split("\nFROM eval_results", 1)[0]
        self.assertEqual(" ".join(projection.split()), (
            "SELECT json_build_object( 'case_id', result.case_id, 'repeat', result.repeat, "
            "'problem', result.metrics ? 'problem', 'support', result.support )"
        ))
        self.assertNotIn("judge", statement)
        self.assertNotIn("reason", statement)

    def test_support_read_refuses_a_malformed_run_id_before_io(self) -> None:
        host = FakeHost()
        refused = record.read_run_support(host, RENDERED, "not-a-uuid")
        assert isinstance(refused, Problem)
        self.assertIn("not a UUID", refused.problem)
        self.assertEqual(refused.fix, "Supply the id of a recorded evaluation run, then retry.")
        self.assertEqual(host.calls, [])

    def test_support_read_distinguishes_empty_results_from_a_failed_read(self) -> None:
        run_id = run_row().run_id
        self.assertEqual(record.read_run_support(FakeHost(), RENDERED, run_id), ())
        for host, detail in (
            (FakeHost(rc=2), "exit 2"),
            (FakeHost(stdout="fictitious non-JSON"), "row is invalid"),
            (FakeHost(stdout=json.dumps({"case_id": "fictitious-case", "repeat": 1, "problem": 0})), "row is invalid"),
        ):
            with self.subTest(detail=detail):
                refused = record.read_run_support(host, RENDERED, run_id)
                assert isinstance(refused, Problem)
                self.assertIn(detail, refused.problem)
                self.assertEqual(refused.fix, record.reader_logs_fix(RENDERED))
                self.assertNotIn("diagnostic with row values", refused.problem)


class ReadRunGrades(unittest.TestCase):
    def test_reader_uses_metrics_role_and_projects_grade_facts(self) -> None:
        run_id = run_row().run_id
        run = {
            "run_id": run_id,
            "started_at": NOW.isoformat(),
            "git_sha": "a" * 40,
            "git_dirty": True,
            "engine_in_flight_max": None,
            "engine_preemptions": 0,
        }
        results = [
            {
                "case_id": "fictitious-graded-case", "repeat": 1, "has_judge": True,
                "prompt": "fictitious-prompt", "score": 2, "failed": None,
                "provenance_ref": "fictitious-message-id",
            },
            {
                "case_id": "fictitious-graded-case", "repeat": 2, "has_judge": True,
                "prompt": "fictitious-prompt", "score": None, "failed": "fictitious-failure",
                "provenance_ref": None,
            },
            {
                "case_id": "fictitious-ungraded-case", "repeat": 1, "has_judge": False,
                "prompt": None, "score": None, "failed": None, "provenance_ref": None,
            },
        ]
        host = FakeHost(stdout=json.dumps({"run": run, "results": results}))

        loaded, problem = record.read_run_grades(host, RENDERED, run_id)

        self.assertIsNone(problem)
        assert loaded is not None
        self.assertEqual(loaded.run_id, run_id)
        self.assertEqual(loaded.started_at, NOW)
        for field in ("git_sha", "git_dirty", "engine_in_flight_max", "engine_preemptions"):
            self.assertEqual(getattr(loaded, field), run[field])
        self.assertEqual(loaded.results, tuple(tuple(row.values()) for row in results))

        (argv, sql), = host.calls
        self.assertEqual(argv, READER_PSQL)
        assert sql is not None
        self.assertIn(f"\\set run_id '{run_id}'", sql)
        self.assertIn("WHERE run_id = :'run_id'::uuid", sql)
        self.assertEqual(sql.count(run_id), 1)
        self.assertIn("ORDER BY started_at DESC\n    LIMIT 1", sql)
        self.assertIn("AND run.started_at = result.run_started_at", sql)
        self.assertIn("'provenance_ref', result.provenance_ref", sql)
        for expression in (
            "result.judge IS NOT NULL",
            "result.judge ->> 'prompt'",
            "result.judge -> 'score'",
            "result.judge ->> 'failed'",
            "jsonb_typeof(result.judge -> 'failed') NOT IN ('string', 'null')",
        ):
            self.assertIn(expression, sql)
            sql = sql.replace(expression, "")
        self.assertNotRegex(sql, r"\b(?:judge|reason|detail|metrics|verdict)\b")

    def test_decoder_refuses_invalid_grade_facts_with_the_logs_fix(self) -> None:
        run_id = run_row().run_id
        aware_start = NOW.isoformat()
        row = {"case_id": "fictitious-case", "repeat": 1, "has_judge": True}
        for started_at, grade, expected in (
            (NOW.replace(tzinfo=None).isoformat(), {}, "invalid started at"),
            (aware_start, {"score": 1.0}, "invalid judge score"),
            (aware_start, {"score": "1"}, "invalid judge score"),
            (aware_start, {"score": True}, "invalid judge score"),
            (aware_start, {"failed": False}, "invalid judge failure code"),
            (aware_start, {"score": 0, "failed": "fictitious-failure"}, "both a judge score and a failure code"),
        ):
            with self.subTest(started_at=started_at, grade=grade):
                document = {
                    "run": {"run_id": run_id, "started_at": started_at},
                    "results": [{**row, **grade}],
                }
                host = FakeHost(stdout=json.dumps(document))
                loaded, problem = record.read_run_grades(host, RENDERED, run_id)
                self.assertIsNone(loaded)
                assert problem is not None
                self.assertIn(expected, problem.problem)
                self.assertEqual(problem.fix, stack.logs_fix(RENDERED, record.POSTGRES_SERVICE))


class ReadNewestRun(unittest.TestCase):
    def test_reader_uses_metrics_role_and_selects_only_status_fields(self) -> None:
        host = FakeHost(stdout="null")

        loaded, problem = record.read_newest_run(host, RENDERED)

        self.assertIsNone(loaded)
        self.assertIsNone(problem)
        self.assertEqual(len(host.calls), 1)
        argv, sql = host.calls[0]
        self.assertEqual(argv, READER_PSQL)
        assert sql is not None
        self.assertIn("FROM eval_runs", sql)
        self.assertIn("ORDER BY started_at DESC", sql)
        self.assertIn("finished_at AT TIME ZONE 'UTC'", sql)
        self.assertIn("'null'::json", sql)
        for field in ("judge", "metrics", "decision", "overrides", "engine_in_flight_max", "engine_preemptions", "gated_cases"):
            with self.subTest(field=field):
                self.assertIsNone(re.search(rf"\b{field}\b", sql))

    def test_row_decodes_to_newest_run_with_aware_utc_time(self) -> None:
        run_id = "11111111-2222-4333-8444-555555555555"
        row = {
            "run_id": run_id,
            "slice": None,
            "kind": "smoke",
            "stack": "ci",
            "verdict": "fail",
            "partial": True,
            "finished_at": "2026-09-19T07:00:01-05:00",
        }

        loaded, problem = record.read_newest_run(FakeHost(stdout=json.dumps(row)), RENDERED)

        self.assertIsNone(problem)
        self.assertEqual(
            loaded,
            record.NewestRun(
                run_id=run_id,
                slice=None,
                kind="smoke",
                stack="ci",
                verdict="fail",
                partial=True,
                finished_at=datetime(2026, 9, 19, 12, 0, 1, tzinfo=UTC),
            ),
        )
        assert loaded is not None
        self.assertEqual(loaded.finished_at.tzinfo, UTC)

    def test_reader_failures_carry_the_postgres_logs_fix(self) -> None:
        for failure in (OSError("psql unavailable"), subprocess.SubprocessError("psql unavailable")):
            with self.subTest(failure=type(failure).__name__):
                host = FakeHost()
                with patch.object(host, "run", side_effect=failure):
                    loaded, problem = record.read_newest_run(host, RENDERED)
                self.assertIsNone(loaded)
                self.assertIsNotNone(problem)
                assert problem is not None
                self.assertIn("command could not run", problem.problem)
                self.assertEqual(problem.fix, stack.logs_fix(RENDERED, record.POSTGRES_SERVICE))
                self.assertEqual(host.calls, [])

        loaded, problem = record.read_newest_run(FakeHost(rc=2), RENDERED)
        self.assertIsNone(loaded)
        self.assertIsNotNone(problem)
        assert problem is not None
        self.assertIn("exit 2", problem.problem)
        self.assertEqual(problem.fix, stack.logs_fix(RENDERED, record.POSTGRES_SERVICE))

    def test_malformed_documents_name_the_field_and_carry_the_logs_fix(self) -> None:
        row = {
            "run_id": "11111111-2222-4333-8444-555555555555",
            "slice": "fixture-slice",
            "kind": "manual",
            "stack": "production",
            "verdict": "pass",
            "partial": False,
            "finished_at": "2026-09-19T12:00:01Z",
        }
        cases: tuple[tuple[str, str, str], ...] = (
            ("not json", "{", "invalid JSON"),
            ("not a mapping", "[]", "invalid document"),
            ("run id", json.dumps({**row, "run_id": None}), "run id"),
            ("missing slice", json.dumps({key: value for key, value in row.items() if key != "slice"}), "slice"),
            ("slice", json.dumps({**row, "slice": 3}), "slice"),
            ("kind", json.dumps({**row, "kind": False}), "kind"),
            ("stack", json.dumps({**row, "stack": None}), "stack"),
            ("verdict", json.dumps({**row, "verdict": 3}), "verdict"),
            ("partial", json.dumps({**row, "partial": "false"}), "partial"),
            ("timestamp", json.dumps({**row, "finished_at": "not a date"}), "finished at"),
            ("naive timestamp", json.dumps({**row, "finished_at": "2026-09-19T12:00:01"}), "finished at"),
        )
        for name, stdout, expected in cases:
            with self.subTest(name=name):
                loaded, problem = record.read_newest_run(FakeHost(stdout=stdout), RENDERED)
                self.assertIsNone(loaded)
                self.assertIsNotNone(problem)
                assert problem is not None
                self.assertIn(expected, problem.problem)
                self.assertEqual(problem.fix, stack.logs_fix(RENDERED, record.POSTGRES_SERVICE))


class ReadPriorCandidate(unittest.TestCase):
    def test_empty_read_uses_metrics_role_and_binds_all_lookup_values(self) -> None:
        host = FakeHost()
        slice_name = "fictitious-slice"
        generation_id = "fictitious-generation"
        set_digest = "d" * 64

        self.assertIsNone(record.read_prior_candidate(
            host, RENDERED, slice_name=slice_name, stack_name="ci",
            generation_id=generation_id, set_digest=set_digest, before=NOW,
        ))

        (argv, sql), = host.calls
        self.assertEqual(argv, READER_PSQL)
        assert sql is not None
        bindings, statement = sql.split("SELECT ", 1)
        values = {
            "kind": "candidate", "slice": slice_name, "stack": "ci",
            "generation_id": generation_id, "set_digest": set_digest, "before": NOW.isoformat(),
        }
        self.assertEqual(len(bindings.splitlines()), len(values))
        for line in bindings.splitlines():
            name = line.split()[1]
            self.assertEqual(read_psql_set(line, name), values.pop(name))
        self.assertEqual(values, {})
        projection, query = statement.split("\nFROM eval_runs\n", 1)
        self.assertEqual(projection, "json_build_object('run_id', run_id::text, 'started_at', started_at)")
        self.assertEqual(query.splitlines(), [
            "WHERE kind = :'kind'",
            "  AND slice = :'slice'",
            "  AND stack = :'stack'",
            "  AND generation_id = :'generation_id'",
            "  AND set_digest = :'set_digest'",
            "  AND NOT partial",
            "  AND started_at < :'before'::timestamptz",
            "ORDER BY started_at DESC, run_id DESC",
            "LIMIT 1;",
        ])

    def test_found_row_decodes_only_the_id_and_start(self) -> None:
        run_id = run_row().run_id
        row = {"run_id": run_id, "started_at": "2099-01-02T07:00:00-05:00"}
        host = FakeHost(stdout=json.dumps(row) + "\n")

        self.assertEqual(
            record.read_prior_candidate(
                host, RENDERED, slice_name="fictitious-slice", stack_name="ci",
                generation_id="fictitious-generation", set_digest="d" * 64,
                before=datetime(2099, 1, 3, tzinfo=UTC),
            ),
            record.PriorCandidate(run_id, datetime(2099, 1, 2, 12, tzinfo=UTC)),
        )


if __name__ == "__main__":
    unittest.main()
