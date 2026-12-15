"""Scheduled drill retry decisions over a fake audit reader and host."""

import unittest
from collections.abc import Mapping
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, date, datetime
from io import StringIO
from subprocess import TimeoutExpired
from unittest.mock import patch
from zoneinfo import ZoneInfo

from forms_harness import command_form
from test_apply import lock_stat, lock_table
from test_drill import SITE, completed
from test_host_steps import FakeHost

from gideon.host import backuplock, drill, drillretry, report, stack
from gideon.host.render.systemd import (
    DRILL_RETRY_TIME,
    DRILL_SERVICE_UNIT,
    NIGHTLY_SERVICE_UNIT,
)
from gideon.host.render.worker import (
    METRICS_ROLE,
    WORKER_DATABASE_HOST,
    WORKER_DATABASE_NAME,
)

SITE_PATH = "/tmp/fictitious-site.yaml"
RENDERED = "/tmp/fictitious-rendered"
ZONE = ZoneInfo("America/Chicago")
NOW = datetime.combine(date(2099, 3, 7), DRILL_RETRY_TIME, tzinfo=ZONE)
AUDIT = tuple(stack.exec_argv(
    RENDERED, WORKER_DATABASE_HOST, "psql", "-U", METRICS_ROLE,
    "-d", WORKER_DATABASE_NAME, "-X", "-v", "ON_ERROR_STOP=1",
    "-v", "VERBOSITY=sqlstate", "-tA", "-f", "-",
))
NIGHTLY = ("systemctl", "show", "--property=ActiveState", "--value", NIGHTLY_SERVICE_UNIT)
START = ("systemctl", "start", "--no-block", DRILL_SERVICE_UNIT)
REFUSED = {"result": "failed", drill.REFUSED_LOCK_KEY: drill.ENGINE_LOCK_CODE}


def retry_host(records: Mapping[int, Mapping[str, object]]) -> FakeHost:
    latest = records[max(records)] if records else None
    answer = "" if latest is None else (
        "t\n" if latest.get(drill.REFUSED_LOCK_KEY) == drill.ENGINE_LOCK_CODE else "f\n"
    )
    return FakeHost(
        files={SITE_PATH: SITE.replace("Etc/UTC", ZONE.key)},
        commands={
            AUDIT: completed(AUDIT, stdout=answer),
            NIGHTLY: completed(NIGHTLY, stdout="inactive\n"),
            START: completed(START),
        },
    )


def invoke(host: FakeHost, now: datetime = NOW) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = drillretry.run_backup_drill_retry(None, host=host, rendered_dir=RENDERED, site_path=SITE_PATH, now=now)
    return code, out.getvalue(), err.getvalue()


def commands(host: FakeHost) -> list[tuple[str, ...]]:
    return [argv for argv, _, _ in host.runs]


class DrillRetry(unittest.TestCase):
    def assert_rows(self, output: str, *expected: str) -> None:
        self.assertEqual([line.partition(" — ")[0] for line in output.splitlines()], list(expected))

    def test_non_root_uses_the_command_forms_and_does_no_work(self) -> None:
        for installed in (False, True):
            host = retry_host({1: REFUSED})
            with self.subTest(installed=installed), command_form(installed), patch.object(host, "geteuid", return_value=1234):
                code, out, err = invoke(host)
                self.assertEqual((code, out), (1, ""))
                self.assertIn(f"Fix: {report.root_fix('backup drill --retry')}", err)
                self.assertEqual(host.calls, [])

    def test_invalid_site_fails_preconditions_before_reading_the_record(self) -> None:
        host = retry_host({1: REFUSED})
        host.files[SITE_PATH] = SITE.replace("Etc/UTC", "Fictitious/Timezone")
        code, out, err = invoke(host)
        self.assertEqual((code, err), (1, ""))
        self.assert_rows(out, "preconditions: refuse")
        self.assertIn("office.timezone", out)
        self.assertIn(f"Fix: Correct {SITE_PATH}", out)
        self.assertEqual(commands(host), [])

    def test_only_the_newest_engine_refusal_queues_the_scheduled_drill(self) -> None:
        host = retry_host({12: REFUSED, 10: {"result": "pass"}})
        with patch.object(host, "run", wraps=host.run) as run:
            code, out, err = invoke(host)
        self.assertEqual((code, err), (0, ""))
        self.assert_rows(out, "preconditions: ok", "last-drill: ok", "nightly: ok", "drill: ok", "start: ok")
        self.assertIn(f"systemd start request for {DRILL_SERVICE_UNIT}", out)
        self.assertEqual(commands(host), [AUDIT, NIGHTLY, START])
        query = run.call_args_list[0]
        self.assertEqual(query.args[0], list(AUDIT))
        self.assertEqual(query.kwargs["input"].splitlines(), [
            f"SELECT (detail->>'{drill.REFUSED_LOCK_KEY}') IS NOT DISTINCT FROM '{drill.ENGINE_LOCK_CODE}'",
            "FROM public.audit_log",
            f"WHERE kind = '{drill.AUDIT_KIND}'",
            "ORDER BY id DESC LIMIT 1;",
        ])
        self.assertGreater(query.kwargs["timeout"], 0)
        self.assertEqual([operation for operation, _ in host.calls], ["read_text", "run", "run", "stat", "run"])

    def test_no_row_pass_stage_failure_legacy_row_and_other_lock_leave_nothing_to_retry(self) -> None:
        for records in (
            {}, {1: {"result": "pass"}},
            {1: {"result": "failed", "checks": {"put_back": "failed"}}},
            {1: {"result": "failed"}},
            {1: {"result": "failed", drill.REFUSED_LOCK_KEY: "fictitious-lock"}},
        ):
            with self.subTest(records=records):
                host = retry_host(records)
                code, out, err = invoke(host)
                self.assertEqual((code, err), (0, ""))
                self.assert_rows(out, "preconditions: ok", "last-drill: ok")
                self.assertIn("nothing to retry", out)
                self.assertEqual(commands(host), [AUDIT])

    def test_newer_teardown_before_failure_supersedes_an_engine_refusal(self) -> None:
        host = retry_host({2: {"result": "failed", "checks": {"put_back": "skipped"}}, 1: REFUSED})
        code, out, err = invoke(host)
        self.assertEqual((code, err), (0, ""))
        self.assert_rows(out, "preconditions: ok", "last-drill: ok")
        self.assertIn("nothing to retry", out)
        self.assertEqual(commands(host), [AUDIT])

    def test_unreadable_record_fails_without_echoing_either_stream(self) -> None:
        for returncode, stdout, stderr, problem, fix in (
            (1, "t\n", "42P01\nfictitious audit diagnostic", "audit log table is missing", report.apply_fix()),
            (6, "t\n", "fictitious audit diagnostic", "failed with exit 6", report.command("status")),
            (0, "t\nfictitious audit diagnostic", "", "unreadable result", report.command("status")),
        ):
            with self.subTest(returncode=returncode, problem=problem):
                host = retry_host({1: REFUSED})
                host.commands[AUDIT] = completed(AUDIT, returncode=returncode, stdout=stdout, stderr=stderr)
                code, out, err = invoke(host)
                self.assertEqual((code, err), (1, ""))
                self.assert_rows(out, "preconditions: ok", "last-drill: refuse")
                self.assertIn(problem, out)
                self.assertIn(fix, out)
                self.assertNotIn("fictitious audit diagnostic", out)
                self.assertEqual(commands(host), [AUDIT])

    def test_audit_timeout_fails_the_record_read(self) -> None:
        host = retry_host({1: REFUSED})
        with patch.object(host, "run", side_effect=TimeoutExpired(AUDIT, 1, stderr="fictitious audit diagnostic")) as run:
            code, out, err = invoke(host)
        self.assertEqual((code, err), (1, ""))
        self.assert_rows(out, "preconditions: ok", "last-drill: refuse")
        self.assertIn("audit log read timed out", out)
        self.assertIn("Fix:", out)
        self.assertNotIn("fictitious audit diagnostic", out)
        run.assert_called_once()

    def test_active_nightly_reports_the_next_office_time_across_clock_changes(self) -> None:
        for prior, next_day, elapsed in ((date(2026, 3, 7), date(2026, 3, 8), 23), (date(2026, 10, 31), date(2026, 11, 1), 25)):
            with self.subTest(day=prior):
                host = retry_host({1: REFUSED})
                host.commands[NIGHTLY] = completed(NIGHTLY, stdout="activating\n")
                now = datetime.combine(prior, DRILL_RETRY_TIME, tzinfo=ZONE)
                expected = datetime.combine(next_day, DRILL_RETRY_TIME, tzinfo=ZONE)
                self.assertEqual((expected.astimezone(UTC) - now.astimezone(UTC)).total_seconds(), elapsed * 3600)
                code, out, err = invoke(host, now)
                self.assertEqual((code, err), (0, ""))
                self.assert_rows(out, "preconditions: ok", "last-drill: ok", "nightly: ok")
                self.assertIn(f"The retry looks again at {expected:%Y-%m-%d %H:%M %Z}", out)
                self.assertEqual(commands(host), [AUDIT, NIGHTLY])
                self.assertFalse(any(operation == "stat" for operation, _ in host.calls))

    def test_unreadable_nightly_fails_with_its_status_fix(self) -> None:
        host = retry_host({1: REFUSED})
        host.commands[NIGHTLY] = completed(NIGHTLY, returncode=1, stdout="inactive\n")
        code, out, err = invoke(host)
        self.assertEqual((code, err), (1, ""))
        self.assert_rows(out, "preconditions: ok", "last-drill: ok", "nightly: refuse")
        self.assertIn(f"Fix: Run systemctl status {NIGHTLY_SERVICE_UNIT}", out)
        self.assertEqual(commands(host), [AUDIT, NIGHTLY])

    def test_held_drill_lock_skips_with_a_single_line_for_the_holder(self) -> None:
        lock = backuplock.DRILL_LOCK.path
        holder = backuplock.Record("fictitious backup\ndrill", 1234, NOW)
        for record, description in ((holder.to_json(), "fictitious backup drill (pid 1234)"), ("", "another drill")):
            with self.subTest(description=description):
                locks = {lock: record}
                host = retry_host({1: REFUSED})
                host.files.update({lock: record, backuplock.LOCK_TABLE: lock_table(locks)})
                host.stats[lock] = lock_stat(locks, lock)
                code, out, err = invoke(host)
                self.assertEqual((code, err), (0, ""))
                self.assert_rows(out, "preconditions: ok", "last-drill: ok", "nightly: ok", "drill: ok")
                self.assertIn(f"the drill lock is held by {description}\n", out)
                self.assertEqual(commands(host), [AUDIT, NIGHTLY])
                self.assertEqual(host.files[lock], record)

    def test_unreadable_lock_table_fails_the_drill_stage(self) -> None:
        lock = backuplock.DRILL_LOCK.path
        host = retry_host({1: REFUSED})
        host.stats[lock] = lock_stat({lock: ""}, lock)
        code, out, err = invoke(host)
        self.assertEqual((code, err), (1, ""))
        self.assert_rows(out, "preconditions: ok", "last-drill: ok", "nightly: ok", "drill: refuse")
        self.assertIn(f"Fix: Check access to {lock} and {backuplock.LOCK_TABLE}", out)
        self.assertEqual(commands(host), [AUDIT, NIGHTLY])

    def test_failed_start_refuses_by_return_code(self) -> None:
        host = retry_host({1: REFUSED})
        host.commands[START] = completed(START, returncode=1, stdout="fictitious successful message")
        code, out, err = invoke(host)
        self.assertEqual((code, err), (1, ""))
        self.assert_rows(out, "preconditions: ok", "last-drill: ok", "nightly: ok", "drill: ok", "start: refuse")
        self.assertIn(f"Fix: Run systemctl status {DRILL_SERVICE_UNIT}", out)
        self.assertEqual(commands(host), [AUDIT, NIGHTLY, START])
