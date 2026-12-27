"""Worker queue and parse metrics, bounded reads, and HTTP scrape responses."""

import logging
import re
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from decimal import Decimal
from http.server import HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn

import psycopg

from gideon.parse import limits
from gideon.parse.protocol import Usage
from gideon.parse.readers import READERS
from gideon.worker import (
    binding,
    caselaw,
    fetch,
    health,
    lexical,
    metrics,
    parsing,
    reconcile,
    staging,
    tasks,
    upload,
)
from gideon.worker.settings import Settings, connection_kwargs


class FakeCursor:
    def __init__(
        self,
        rows: list[tuple[str, str, int]],
        heartbeat: tuple[Decimal] | None,
        failure: Exception | None = None,
    ) -> None:
        self.rows = rows
        self.heartbeat = heartbeat
        self.failure = failure
        self.statements: list[str] = []
        self.exited = False

    def __enter__(self) -> "FakeCursor":
        return self

    def __exit__(self, *_args: object) -> None:
        self.exited = True

    def execute(self, statement: str) -> None:
        self.statements.append(statement)
        if len(self.statements) == 2 and self.failure is not None:
            raise self.failure

    def fetchall(self) -> list[tuple[str, str, int]]:
        return self.rows

    def fetchone(self) -> tuple[Decimal] | None:
        return self.heartbeat


class FakeConnection:
    def __init__(self, cursor: FakeCursor) -> None:
        self._cursor = cursor
        self.exited = False

    def __enter__(self) -> "FakeConnection":
        return self

    def __exit__(self, *_args: object) -> None:
        self.exited = True

    def cursor(self) -> FakeCursor:
        return self._cursor


class WorkerMetrics(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        password_file = Path(directory.name) / "password"
        password_file.write_text("fictitious-password\n", encoding="utf-8")
        self.settings = Settings(
            database_host="example.invalid",
            database_port=6543,
            database_name="example",
            database_role="example_worker",
            password_file=password_file,
            concurrency=7,
            opensearch_url="http://store.example.test:9200",
            opensearch_user="example-user",
            opensearch_password_file=password_file,
            qdrant_url="http://vectors.example.test:6333",
            qdrant_key_file=password_file,
            embed_url="http://embed.example.test:8000",
            embed_key_file=password_file,
            corpus_database_host="corpus.example.test",
            corpus_database_port=6543,
            corpus_database_name="example-corpus",
            corpus_database_role="example-reader",
            corpus_password_file=password_file,
        )
        self.measures = parsing.ParseMeasures()
        self.reconciles = reconcile.ReconcileMeasures()

    def test_formatter_emits_known_zeros_and_optional_heartbeat(self) -> None:
        body = metrics.format_metrics([], None, self.settings.concurrency, self.measures.snapshot(), self.reconciles.snapshot())
        self.assertEqual(metrics.KNOWN_QUEUES, (
            tasks.VERIFY_QUEUE, tasks.RECOVERY_QUEUE, fetch.FETCH_QUEUE,
            staging.STAGE_QUEUE, caselaw.CASELAW_QUEUE, lexical.LEXICAL_QUEUE,
            upload.UPLOAD_QUEUE, binding.BINDING_QUEUE,
        ))
        self.assertEqual(
            [line for line in body.splitlines() if line.startswith(f"{metrics.QUEUE_JOBS_METRIC}{{")],
            [
                f'{metrics.QUEUE_JOBS_METRIC}{{queue="{queue}",status="{status}"}} 0'
                for queue in metrics.KNOWN_QUEUES for status in ("todo", "doing")
            ],
        )
        self.assertIn(f"# HELP {metrics.QUEUE_JOBS_METRIC} M15 ", body)
        self.assertIn(f"# TYPE {metrics.QUEUE_JOBS_METRIC} gauge\n", body)
        self.assertIn(f"# TYPE {metrics.HEARTBEAT_AGE_METRIC} gauge\n", body)
        self.assertFalse(
            any(line.startswith(f"{metrics.HEARTBEAT_AGE_METRIC} ") for line in body.splitlines())
        )
        self.assertIn(f"{metrics.CONCURRENCY_METRIC} {self.settings.concurrency}\n", body)
        self.assertTrue(body.endswith("\n"))

    def test_formatter_passes_through_extra_queue_and_escapes_its_label(self) -> None:
        extra = 'extra\\path"\nqueue'
        rows = [
            (extra, "doing", 3),
            (tasks.VERIFY_QUEUE, "todo", 2),
        ]
        snapshot = self.measures.snapshot()
        body = metrics.format_metrics(rows, 12.5, self.settings.concurrency, snapshot, self.reconciles.snapshot())
        self.assertEqual(body, metrics.format_metrics(reversed(rows), 12.5, self.settings.concurrency, snapshot, self.reconciles.snapshot()))
        queues = [line for line in body.splitlines() if line.startswith(f"{metrics.QUEUE_JOBS_METRIC}{{")]
        self.assertEqual(len(queues), 2 * (len(metrics.KNOWN_QUEUES) + 1))
        self.assertEqual(queues[-2:], [
            f'{metrics.QUEUE_JOBS_METRIC}{{queue="extra\\\\path\\\"\\nqueue",status="todo"}} 0',
            f'{metrics.QUEUE_JOBS_METRIC}{{queue="extra\\\\path\\\"\\nqueue",status="doing"}} 3',
        ])
        self.assertIn(
            f'{metrics.QUEUE_JOBS_METRIC}{{queue="{tasks.VERIFY_QUEUE}",status="todo"}} 2\n',
            body,
        )
        self.assertIn(f"{metrics.HEARTBEAT_AGE_METRIC} 12.5\n", body)

    def test_stable_body_includes_the_index_queue_and_all_parse_zeros(self) -> None:
        expected = (
            "# HELP gideon_worker_queue_jobs M15 worker queue depth by queue and status.\n"
            "# TYPE gideon_worker_queue_jobs gauge\n"
            'gideon_worker_queue_jobs{queue="verify",status="todo"} 0\n'
            'gideon_worker_queue_jobs{queue="verify",status="doing"} 0\n'
            'gideon_worker_queue_jobs{queue="maintenance",status="todo"} 0\n'
            'gideon_worker_queue_jobs{queue="maintenance",status="doing"} 0\n'
            'gideon_worker_queue_jobs{queue="fetch",status="todo"} 0\n'
            'gideon_worker_queue_jobs{queue="fetch",status="doing"} 0\n'
            'gideon_worker_queue_jobs{queue="stage",status="todo"} 0\n'
            'gideon_worker_queue_jobs{queue="stage",status="doing"} 0\n'
            'gideon_worker_queue_jobs{queue="caselaw",status="todo"} 0\n'
            'gideon_worker_queue_jobs{queue="caselaw",status="doing"} 0\n'
            'gideon_worker_queue_jobs{queue="index",status="todo"} 0\n'
            'gideon_worker_queue_jobs{queue="index",status="doing"} 0\n'
            'gideon_worker_queue_jobs{queue="upload",status="todo"} 0\n'
            'gideon_worker_queue_jobs{queue="upload",status="doing"} 0\n'
            'gideon_worker_queue_jobs{queue="binding",status="todo"} 0\n'
            'gideon_worker_queue_jobs{queue="binding",status="doing"} 0\n'
            "# HELP gideon_worker_heartbeat_age_seconds Age of the newest worker heartbeat in seconds.\n"
            "# TYPE gideon_worker_heartbeat_age_seconds gauge\n"
            "# HELP gideon_worker_concurrency Number of worker job slots.\n"
            "# TYPE gideon_worker_concurrency gauge\n"
            f"gideon_worker_concurrency {self.settings.concurrency}\n"
        )
        lines = [
            "# HELP gideon_worker_parse_total M37 Ended parses by reader and outcome.",
            "# TYPE gideon_worker_parse_total counter",
        ]
        for reader in sorted(READERS):
            for outcome in ("success", *limits.REASON_CODES):
                lines.append(f'gideon_worker_parse_total{{reader="{reader}",outcome="{outcome}"}} 0')
        for figure in (
            "wall_seconds", "cpu_seconds", "peak_resident_bytes", "written_bytes",
            "peak_scratch_bytes", "peak_processes", "peak_threads",
        ):
            name = f"gideon_worker_parse_{figure}"
            lines.extend((f"# HELP {name} M37 Parse {figure.replace('_', ' ')}.", f"# TYPE {name} histogram"))
            for reader in sorted(READERS):
                for edge in (*parsing.FIGURES[figure].edges, "+Inf"):
                    lines.append(f'{name}_bucket{{reader="{reader}",le="{edge}"}} 0')
                lines.extend((f'{name}_sum{{reader="{reader}"}} 0', f'{name}_count{{reader="{reader}"}} 0'))
        lines.extend((
            "# HELP gideon_worker_reconcile_last_corrections M14 Binding corrections in the last reconcile run by kind.",
            "# TYPE gideon_worker_reconcile_last_corrections gauge",
        ))
        for kind in reconcile.CORRECTION_KINDS:
            lines.append(f'gideon_worker_reconcile_last_corrections{{kind="{kind}"}} 0')
        lines.extend((
            "# HELP gideon_worker_reconcile_corrections_total M14 Binding corrections since worker start by kind.",
            "# TYPE gideon_worker_reconcile_corrections_total counter",
        ))
        for kind in reconcile.CORRECTION_KINDS:
            lines.append(f'gideon_worker_reconcile_corrections_total{{kind="{kind}"}} 0')
        lines.extend((
            "# HELP gideon_worker_reconcile_unmatched_memberships M14 Memberships without a recorded file id in the last read.",
            "# TYPE gideon_worker_reconcile_unmatched_memberships gauge",
        ))
        lines.append("gideon_worker_reconcile_unmatched_memberships 0")
        lines.extend((
            "# HELP gideon_worker_reconcile_room_total M14 Binding opens refused for lack of room.",
            "# TYPE gideon_worker_reconcile_room_total counter",
        ))
        lines.append("gideon_worker_reconcile_room_total 0")
        lines.extend((
            "# HELP gideon_worker_reconcile_stuck_bindings M14 Outstanding bindings with at least one retry attempt.",
            "# TYPE gideon_worker_reconcile_stuck_bindings gauge",
        ))
        lines.append("gideon_worker_reconcile_stuck_bindings 0")
        lines.extend((
            "# HELP gideon_worker_reconcile_dropped_rows_total M14 Frontend rows dropped during validation by table.",
            "# TYPE gideon_worker_reconcile_dropped_rows_total counter",
        ))
        for table in reconcile.READ_TABLES:
            lines.append(f'gideon_worker_reconcile_dropped_rows_total{{table="{table}"}} 0')
        lines.extend((
            "# HELP gideon_worker_reconcile_runs_total M14 Reconcile runs by outcome and failure reason.",
            "# TYPE gideon_worker_reconcile_runs_total counter",
        ))
        for outcome, reason in reconcile.RUN_OUTCOMES:
            lines.append(f'gideon_worker_reconcile_runs_total{{outcome="{outcome}",reason="{reason}"}} 0')
        lines.extend((
            "# HELP gideon_worker_reconcile_deletion_lag_seconds M16 Seconds from the last complete read showing membership or tenant to row removal.",
            "# TYPE gideon_worker_reconcile_deletion_lag_seconds histogram",
        ))
        for edge in (*reconcile.LAG_BUCKETS, "+Inf"):
            lines.append(f'gideon_worker_reconcile_deletion_lag_seconds_bucket{{le="{edge}"}} 0')
        lines.extend((
            "gideon_worker_reconcile_deletion_lag_seconds_sum 0.0",
            "gideon_worker_reconcile_deletion_lag_seconds_count 0",
        ))
        lines.extend((
            "# HELP gideon_worker_reconcile_unobserved_total M16 Removed bindings without an observed start, excluded from the lag histogram.",
            "# TYPE gideon_worker_reconcile_unobserved_total counter",
        ))
        lines.append("gideon_worker_reconcile_unobserved_total 0")
        lines.extend((
            "# HELP gideon_worker_reconcile_unobserved_seconds_total M16 Seconds from the finding read to removal for bindings without an observed start.",
            "# TYPE gideon_worker_reconcile_unobserved_seconds_total counter",
            "gideon_worker_reconcile_unobserved_seconds_total 0.0",
        ))
        self.assertEqual(
            metrics.format_metrics([], None, self.settings.concurrency, self.measures.snapshot(), self.reconciles.snapshot()),
            expected + "\n".join(lines) + "\n",
        )

    def test_reconcile_histogram_is_cumulative_and_excludes_unobserved_removals(self) -> None:
        edges = reconcile.LAG_BUCKETS
        pair = ("fictional-tenant", "fictional-document")
        wanted = reconcile.Plan("complete", tenants=frozenset({pair[0]}), wanted=frozenset({pair}))
        lost = reconcile.Plan("complete", tenants=frozenset({pair[0]}), removals=(pair,))
        before = self.reconciles.snapshot()
        delays = (edges[0], edges[0] + 0.5, edges[-1] + 1)
        for delay in delays:
            self.reconciles.begin(wanted, 0)
            self.reconciles.begin(lost, 1)
            self.reconciles.removed(*pair, delay)
        self.reconciles.begin(lost, 2)
        self.reconciles.removed(*pair, 3)
        self.reconciles.failed("database")
        body = metrics.format_metrics([], None, self.settings.concurrency, self.measures.snapshot(), self.reconciles.snapshot())
        name = metrics.RECONCILE_LAG_METRIC
        self.assertIn(f"# HELP {name} M16 ", body)
        self.assertIn(f"# HELP {metrics.RECONCILE_CORRECTIONS_METRIC} M14 ", body)
        for edge in edges:
            count = sum(delay <= edge for delay in delays)
            self.assertIn(f'{name}_bucket{{le="{edge}"}} {count}\n', body)
        self.assertIn(f'{name}_bucket{{le="+Inf"}} {len(delays)}\n', body)
        self.assertIn(f"{name}_sum {sum(delays)}\n", body)
        self.assertIn(f"{name}_count {len(delays)}\n", body)
        self.assertIn(f"{metrics.RECONCILE_UNOBSERVED_METRIC} 1\n", body)
        self.assertIn(f"{metrics.RECONCILE_UNOBSERVED_SECONDS_METRIC} 1.0\n", body)
        self.assertIn(f'{metrics.RECONCILE_RUNS_METRIC}{{outcome="failed",reason="database"}} 1\n', body)
        self.assertEqual(sum(before.lag_buckets), 0)
        self.assertNotIn(pair[0], body)
        self.assertNotIn(pair[1], body)

    def test_parse_histograms_are_cumulative_and_include_sum_and_count(self) -> None:
        reader = next(iter(READERS))
        edges = parsing.FIGURES["wall_seconds"].edges
        edge_ms = round(edges[0] * 1000)
        over_ms = limits.WALL_SECONDS * 1000 + 1
        zero_body = metrics.format_metrics([], None, self.settings.concurrency, self.measures.snapshot(), self.reconciles.snapshot())
        for outcome, value in (("success", edge_ms), ("local", edge_ms + 1), ("written", over_ms)):
            self.measures.observe(reader, outcome, Usage(wall_ms=value))
        for outcome in ("busy", "split", "damaged", "members"):
            self.measures.observe(reader, outcome, None)
        body = metrics.format_metrics([], None, self.settings.concurrency, self.measures.snapshot(), self.reconciles.snapshot())
        for outcome in ("success", "local", "written", "busy", "split", "damaged", "members"):
            self.assertIn(f'gideon_worker_parse_total{{reader="{reader}",outcome="{outcome}"}} 1\n', body)
        name = "gideon_worker_parse_wall_seconds"
        counts = (1, *(2,) * (len(edges) - 1), 3)
        for edge, count in zip((*edges, "+Inf"), counts, strict=True):
            self.assertIn(f'{name}_bucket{{reader="{reader}",le="{edge}"}} {count}\n', body)
        total_line = next(line for line in body.splitlines() if line.startswith(f'{name}_sum{{reader="{reader}"}} '))
        self.assertAlmostEqual(float(total_line.rsplit(" ", 1)[1]), (2 * edge_ms + 1 + over_ms) / 1000)
        self.assertIn(f'{name}_count{{reader="{reader}"}} 3\n', body)
        # Every series has the same place before and after the first observations.
        def series(text: str) -> list[str]:
            return [line if line.startswith("#") else line.rsplit(" ", 1)[0] for line in text.splitlines()]

        self.assertEqual(series(body), series(zero_body))

    def test_parse_reader_labels_are_escaped_in_every_family(self) -> None:
        reader = 'extra\\path"\nreader'
        escaped = 'extra\\\\path\\"\\nreader'
        self.measures.observe(reader, "success", Usage())
        body = metrics.format_metrics([], None, self.settings.concurrency, self.measures.snapshot(), self.reconciles.snapshot())
        self.assertIn(f'gideon_worker_parse_total{{reader="{escaped}",outcome="success"}} 1\n', body)
        for figure in parsing.FIGURES:
            name = f"gideon_worker_parse_{figure}"
            self.assertIn(f'{name}_bucket{{reader="{escaped}",le="+Inf"}} 1\n', body)
            self.assertIn(f'{name}_count{{reader="{escaped}"}} 1\n', body)
            self.assertIn(f'{name}_sum{{reader="{escaped}"}} ', body)

    def test_read_uses_two_bounded_statements_on_one_connection(self) -> None:
        rows = [(tasks.VERIFY_QUEUE, "todo", 2)]
        cursor = FakeCursor(rows, (Decimal("12.5"),))
        connection = FakeConnection(cursor)
        calls: list[dict[str, object]] = []

        def connect(**kwargs: object) -> FakeConnection:
            calls.append(kwargs)
            return connection

        self.assertEqual(metrics.read_metrics(self.settings, connect), (rows, 12.5))
        self.assertEqual(len(calls), 1)
        self.assertTrue(connection.exited)
        self.assertTrue(cursor.exited)
        self.assertEqual(calls[0]["connect_timeout"], health.CONNECT_TIMEOUT)
        self.assertEqual(
            {key: calls[0][key] for key in connection_kwargs(self.settings)},
            connection_kwargs(self.settings),
        )
        options = calls[0]["options"]
        self.assertIsInstance(options, str)
        assert isinstance(options, str)
        match = re.fullmatch(r"-c statement_timeout=([0-9]+)", options)
        self.assertIsNotNone(match)
        assert match is not None
        statement_seconds = int(match.group(1)) / 1000
        self.assertLess(health.CONNECT_TIMEOUT + 2 * statement_seconds, 10)
        self.assertEqual(len(cursor.statements), 2)
        depth, heartbeat = cursor.statements
        self.assertIn("procrastinate_jobs", depth)
        self.assertRegex(depth, r"status IN \('todo', 'doing'\)")
        self.assertRegex(depth, r"GROUP BY queue_name, status")
        self.assertIn("procrastinate_workers", heartbeat)
        self.assertIn("last_heartbeat", heartbeat)

    def test_cancelled_statement_exits_the_connection_context(self) -> None:
        failure = psycopg.errors.QueryCanceled("private database detail")
        cursor = FakeCursor([], None, failure)
        connection = FakeConnection(cursor)

        def connect(**_kwargs: object) -> FakeConnection:
            return connection

        with self.assertRaises(psycopg.errors.QueryCanceled):
            metrics.read_metrics(self.settings, connect)
        self.assertEqual(len(cursor.statements), 2)
        self.assertTrue(cursor.exited)
        self.assertTrue(connection.exited)

    def test_server_answers_scrapes_and_logs_only_a_read_failure(self) -> None:
        self.reconciles.failed("local")
        reads = 0

        def read_reconcile() -> reconcile.ReconcileSnapshot:
            nonlocal reads
            reads += 1
            return self.reconciles.snapshot()

        rows = [(tasks.VERIFY_QUEUE, "todo", 2)]
        failing = False
        snapshots = 0
        self.measures.observe(next(iter(READERS)), "success", Usage(wall_ms=250))

        def read(_settings: Settings) -> metrics.MetricsRead:
            if failing:
                raise ValueError("private database detail")
            return rows, 12.5

        def read_parse() -> parsing.ParseSnapshot:
            nonlocal snapshots
            snapshots += 1
            return self.measures.snapshot()

        before = set(threading.enumerate())
        server = metrics.start_metrics_server(
            self.settings,
            host="127.0.0.1",
            port=0,
            read=read,
            read_parse=read_parse,
            read_reconcile=read_reconcile,
        )
        serve_threads = set(threading.enumerate()) - before
        try:
            self.assertIs(type(server), HTTPServer)
            self.assertNotIsInstance(server, ThreadingMixIn)
            self.assertEqual(len(serve_threads), 1)
            self.assertTrue(next(iter(serve_threads)).daemon)
            address = f"http://127.0.0.1:{server.server_port}"
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with self.assertNoLogs(metrics.logger, level=logging.INFO):
                with opener.open(address + metrics.METRICS_PATH, timeout=2) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.headers["Content-Type"], metrics.CONTENT_TYPE)
                    self.assertEqual(
                        response.read().decode("utf-8"),
                        metrics.format_metrics(rows, 12.5, self.settings.concurrency, self.measures.snapshot(), self.reconciles.snapshot()),
                    )
                with self.assertRaises(urllib.error.HTTPError) as missing:
                    opener.open(address + "/missing", timeout=2)
                self.assertEqual(missing.exception.code, 404)
                missing.exception.close()

            failing = True
            with self.assertLogs(metrics.logger, level=logging.ERROR) as captured:
                with self.assertRaises(urllib.error.HTTPError) as unavailable:
                    opener.open(address + metrics.METRICS_PATH, timeout=2)
                self.assertEqual(unavailable.exception.code, 503)
                self.assertEqual(unavailable.exception.read(), b"")
                unavailable.exception.close()
            self.assertEqual(
                [record.getMessage() for record in captured.records],
                ["Metrics read failed: ValueError"],
            )
            self.assertEqual(snapshots, 1)
            self.assertEqual(reads, 1)
        finally:
            server.shutdown()
            server.server_close()
        for thread in serve_threads:
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
