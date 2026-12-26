"""Keeping changes and the current notice's first eligible second."""

import subprocess
import unittest
from unittest.mock import patch

from test_index_record import FakeHost

from gideon.host import keepingrecord, keptturns, stack
from gideon.host.report import Problem

RENDERED = "/fictitious-rendered"


class KeepingRecord(unittest.TestCase):
    def test_on_reports_the_first_switch_even_for_a_duplicate(self) -> None:
        for outcome in ("written", "unchanged"):
            host = FakeHost(stdout=f"{outcome}\n1234\n")
            with patch.object(host, "run", wraps=host.run) as run:
                result = keepingrecord.record(host, RENDERED, "on", timeout=2)
                self.assertEqual(run.call_args.kwargs["timeout"], 2)
            self.assertEqual(result, keepingrecord.Recording(outcome, 1234))
            [(argv, sql)] = host.calls
            self.assertEqual(argv, keptturns.psql_argv(
                RENDERED, keptturns.KEEPER_ROLE, keptturns.KEEPER_DATABASE, "--single-transaction",
            ))
            assert sql is not None
            self.assertLess(sql.index("to_regclass"), sql.index("pg_advisory_xact_lock"))
            self.assertLess(sql.index("pg_advisory_xact_lock"), sql.index("INSERT INTO"))
            self.assertIn("ORDER BY id DESC LIMIT 1)\n      IS DISTINCT FROM 'on'", sql)
            self.assertTrue(sql.endswith(keepingrecord._READ + "\\else\n\\echo absent\n\\endif\n"))

    def test_off_can_be_recorded_unchanged_or_absent_before_apply(self) -> None:
        for outcome in ("written", "unchanged", "absent"):
            host = FakeHost(stdout=outcome + "\n")
            self.assertEqual(keepingrecord.record(host, RENDERED, "off"), keepingrecord.Recording(outcome))
            [(_, sql)] = host.calls
            assert sql is not None
            self.assertIn("IS DISTINCT FROM 'off'", sql)
            self.assertNotIn(keepingrecord._READ, sql)

    def test_on_before_the_table_exists_is_absent(self) -> None:
        host = FakeHost(stdout="absent\n")
        self.assertEqual(keepingrecord.record(host, RENDERED, "on"), keepingrecord.Recording("absent"))

    def test_read_rounds_up_the_oldest_on_after_the_last_off(self) -> None:
        host = FakeHost(stdout="1234\n")
        with patch.object(host, "run", wraps=host.run) as run:
            self.assertEqual(keepingrecord.read(host, RENDERED, timeout=3), 1234)
            self.assertEqual(run.call_args.kwargs["timeout"], 3)
        [(argv, sql)] = host.calls
        self.assertEqual(argv, keptturns.psql_argv(
            RENDERED, keptturns.KEEPER_ROLE, keptturns.KEEPER_DATABASE, "--single-transaction",
        ))
        assert sql is not None
        self.assertIn("ceil(extract(epoch FROM switched_at))", sql)
        self.assertIn("state = 'on' AND id > COALESCE", sql)
        self.assertIn("state = 'off' ORDER BY id DESC LIMIT 1", sql)
        self.assertIn("ORDER BY id LIMIT 1", sql)
        self.assertIsNone(keepingrecord.read(FakeHost(stdout="none\n"), RENDERED))

    def test_refuses_missing_or_unexpected_lines(self) -> None:
        for reply in ("", "written", "unchanged\nnone", "written\n1.5", "written\n123\nextra"):
            self.assertIsInstance(keepingrecord.record(FakeHost(stdout=reply), RENDERED, "on"), Problem)
        for reply in ("", "written\n123", "unexpected", "absent\n\n"):
            self.assertIsInstance(keepingrecord.record(FakeHost(stdout=reply), RENDERED, "off"), Problem)
        for reply in ("", "absent", "none\nextra", "123\n456", "1.5", "-1", " 123"):
            self.assertIsInstance(keepingrecord.read(FakeHost(stdout=reply), RENDERED), Problem)

    def test_failures_refuse_with_logs_and_no_command_output(self) -> None:
        for host in (
            FakeHost(code=1, stdout="written\n123\n", stderr="42P01 private"),
            FakeHost(error=OSError("private")),
            FakeHost(error=subprocess.TimeoutExpired("private", 2)),
            FakeHost(stdout="private"),
        ):
            for result in (
                keepingrecord.read(host, RENDERED),
                keepingrecord.record(host, RENDERED, "on"),
                keepingrecord.record(host, RENDERED, "off"),
            ):
                assert isinstance(result, Problem)
                self.assertIn(stack.logs_fix(RENDERED, keptturns.POSTGRES_SERVICE), result.fix)
                self.assertNotIn("private", repr(result))
