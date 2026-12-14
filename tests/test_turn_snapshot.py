"""Snapshot verdicts and the shared read of the newest reporter volumes."""

import ast
import asyncio
import re
import sys
import tempfile
import unittest
from collections.abc import Iterable, Mapping
from dataclasses import fields, replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock

from psycopg import OperationalError
from test_turn_generation import record_with_rows
from test_turn_legs import FIXTURES, turn_fixture

from gideon.api.settings import RecordCoordinates
from gideon.casecite.found import CaseCiteFacts
from gideon.host.render.api import TURN_READER_ROLE
from gideon.turn import snapshot, snapshotvolumes
from gideon.turn.risk import OPINION_SCOPE
from gideon.turn.scope import read_court_file

# [FICTIONAL TEST ONLY] Reporter names, volumes, and record diagnostics.
REPORTER = "Fict. Multiword Rep."
PRIVATE = "[FICTIONAL TEST ONLY] private citation diagnostic"
RECORD_ROWS = ((REPORTER, Decimal(789)), ("Fict. Other Rep.", Decimal(900)))


class Verdict(unittest.TestCase):
    def setUp(self) -> None:
        self.lockfiles = turn_fixture("courts.json")["lockfiles"]
        self.court_file = read_court_file(FIXTURES / "courts.json")
        label = min(self.lockfiles, key=lambda label: self.lockfiles[label]["case_law_date"])
        _, dates = self.court_file.pinned_corpus((label,))
        self.dates = snapshot.pinned_dates(dates)
        self.day = date.fromisoformat(self.lockfiles[label]["case_law_date"])
        self.volumes = {reporter: int(volume) for reporter, volume in RECORD_ROWS}
        self.cite = CaseCiteFacts(year=self.day.year, volume=str(self.volumes[REPORTER]), reporter=REPORTER)

    def test_pinned_dates_span_the_court_files_case_law_dates(self) -> None:
        labels = tuple(self.lockfiles)
        for wanted in (labels[:1], tuple(reversed(labels))):
            with self.subTest(labels=wanted):
                expected = [date.fromisoformat(self.lockfiles[label]["case_law_date"]) for label in wanted]
                _, dates = self.court_file.pinned_corpus(iter(wanted))
                actual = snapshot.pinned_dates(iter(dates))
                self.assertEqual((actual.earliest, actual.latest), (min(expected), max(expected)))
                self.assertTrue(all(not item.repr for item in fields(actual)))

    def test_full_date_takes_precedence_over_year_and_volume(self) -> None:
        for full_date, expected in (
            (self.day + timedelta(days=1), "after"),
            (self.day, "before"),
            (self.day - timedelta(days=1), "before"),
        ):
            with self.subTest(full_date=full_date):
                cite = replace(self.cite, full_date=full_date, year=full_date.year)
                self.assertFalse(snapshot.needs_volumes(cite, self.dates))
                verdict = snapshot.snapshot_verdict(cite, self.dates)
                self.assertEqual(verdict, expected)
                self.assertIn(verdict, snapshot.SNAPSHOT_VERDICTS)

    def test_a_date_between_pinned_dates_is_undecided(self) -> None:
        _, dates = self.court_file.pinned_corpus(self.lockfiles)
        pinned = snapshot.pinned_dates(dates)
        for full_date, expected in (
            (pinned.earliest, "before"),
            (pinned.earliest + timedelta(days=1), "undecided"),
            (pinned.latest, "undecided"),
            (pinned.latest + timedelta(days=1), "after"),
        ):
            with self.subTest(full_date=full_date):
                cite = replace(self.cite, full_date=full_date, year=full_date.year)
                self.assertFalse(snapshot.needs_volumes(cite, pinned))
                self.assertEqual(snapshot.snapshot_verdict(cite, pinned, self.volumes), expected)

    def test_a_year_outside_the_pinned_years_needs_no_volume(self) -> None:
        for year, expected in ((self.day.year + 1, "after"), (self.day.year - 1, "before")):
            with self.subTest(year=year):
                cite = CaseCiteFacts(year=year)
                self.assertFalse(snapshot.needs_volumes(cite, self.dates))
                self.assertEqual(snapshot.snapshot_verdict(cite, self.dates), expected)

    def test_a_same_year_integer_volume_uses_the_held_reporter_maximum(self) -> None:
        newest = self.volumes[REPORTER]
        for volume, expected in ((newest + 1, "after"), (newest, "before"), (newest - 1, "before")):
            with self.subTest(volume=volume):
                cite = replace(self.cite, volume=str(volume))
                self.assertTrue(snapshot.needs_volumes(cite, self.dates))
                self.assertEqual(snapshot.snapshot_verdict(cite, self.dates, self.volumes), expected)
        unheld = replace(self.cite, reporter="Fict. Unheld Rep.")
        self.assertTrue(snapshot.needs_volumes(unheld, self.dates))
        self.assertEqual(snapshot.snapshot_verdict(unheld, self.dates, self.volumes), "undecided")
        self.assertEqual(snapshot.snapshot_verdict(self.cite, self.dates, {}), "undecided")
        self.assertIsNone(snapshot.snapshot_verdict(self.cite, self.dates))

    def test_unstated_or_year_numbered_volumes_need_no_read(self) -> None:
        volumes = {**self.volumes, "WL": self.day.year + 1}
        for cite in (
            None,
            replace(self.cite, year=None),
            replace(self.cite, volume=None),
            replace(self.cite, reporter=None),
            replace(self.cite, volume="12A"),
            replace(self.cite, volume="12.0"),
            replace(self.cite, reporter="WL", volume=str(self.day.year)),
        ):
            with self.subTest(cite=cite):
                self.assertFalse(snapshot.needs_volumes(cite, self.dates))
                self.assertEqual(snapshot.snapshot_verdict(cite, self.dates), "undecided")
                self.assertEqual(snapshot.snapshot_verdict(cite, self.dates, volumes), "undecided")

    def test_imports_allow_only_the_standard_library_and_the_cite_record(self) -> None:
        path = Path(__file__).resolve().parents[1] / "gideon" / "turn" / "snapshot.py"
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                for item in node.names:
                    self.assertIn(item.name.partition(".")[0], sys.stdlib_module_names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                module = node.module or ""
                if module == "gideon.casecite.found":
                    self.assertEqual([item.name for item in node.names], ["CaseCiteFacts"])
                else:
                    self.assertIn(module.partition(".")[0], sys.stdlib_module_names)


class VolumeRead(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        password = Path(self.enterContext(tempfile.TemporaryDirectory())) / "fixture-password"
        password.write_text(f"{PRIVATE}\n", encoding="utf-8")
        self.record = RecordCoordinates("corpus.example.invalid", 6543, "fixture-corpus", TURN_READER_ROLE, password)
        self.connection, self.cursor = record_with_rows(())
        self.cursor.fetchall.return_value = RECORD_ROWS
        self.connect = AsyncMock(return_value=self.connection)
        self.cache = snapshotvolumes.SnapshotVolumeCache(self.record, connect=self.connect)
        self.labels = tuple(turn_fixture("courts.json")["lockfiles"])
        self.court_file = read_court_file(FIXTURES / "courts.json")
        self.volumes = {reporter: int(volume) for reporter, volume in RECORD_ROWS}

    def start(self, labels: Iterable[str]) -> None:
        labels = tuple(labels)
        courts, dates = self.court_file.pinned_corpus(labels)
        self.cache.start(labels, snapshot_dates=dates, court_ids=courts)

    async def turn(self, labels: Iterable[str]) -> Mapping[str, int] | None:
        labels = tuple(labels)
        self.start(labels)
        return await self.cache.wait(labels)

    def stall_query(self) -> tuple[asyncio.Event, asyncio.Event]:
        started, release = asyncio.Event(), asyncio.Event()

        async def execute(*_: object) -> None:
            started.set()
            await release.wait()

        self.cursor.execute.side_effect = execute
        return started, release

    async def test_one_statement_keeps_the_opinion_scope_and_groups_integer_volumes(self) -> None:
        courts, dates = self.court_file.pinned_corpus(self.labels)
        with self.assertLogs(snapshotvolumes.__name__, level="INFO") as logged:
            volumes = await self.turn(self.labels)
        self.assertEqual(volumes, self.volumes)
        self.assertTrue(all(type(volume) is int for volume in (volumes or {}).values()))
        self.connect.assert_awaited_once_with(
            host=self.record.host, port=self.record.port, dbname=self.record.database_name,
            user=TURN_READER_ROLE, password=self.record.password_file.read_text(encoding="utf-8").strip(),
            autocommit=True,
        )
        self.cursor.execute.assert_awaited_once()
        assert self.cursor.execute.await_args is not None
        sql, params = self.cursor.execute.await_args.args
        self.assertEqual(params, (sorted(dates), sorted(courts)))
        self.assertIn("public.opinions AS o JOIN public.documents AS d ON d.doc_id = o.doc_id", sql)
        self.assertIn("unnest(o.reporter_cites)", sql)
        self.assertIn(f"WHERE {OPINION_SCOPE}", sql)
        self.assertIn("max(matched.parts[1]::numeric)", sql)
        self.assertTrue(sql.endswith("GROUP BY matched.parts[2]"))
        split = re.search(r"regexp_matches\(cite\.spelling, '([^']+)'\)", sql)
        assert split is not None
        pattern = re.compile(split[1])
        valid = pattern.fullmatch(f"15 {REPORTER} *8")
        assert valid is not None
        self.assertEqual(valid.groups(), ("15", REPORTER))
        for volume in ("15A", "15.5", ""):
            self.assertIsNone(pattern.fullmatch(f"{volume} {REPORTER} *8"))
        self.connection.close.assert_awaited_once()
        self.assertEqual(len(logged.records), 1)
        self.assertRegex(logged.records[0].getMessage(), rf"^snapshot volumes read reporters={len(volumes or {})} seconds=\d+\.\d{{3}}$")
        for private in (PRIVATE, REPORTER, *self.labels, *courts):
            self.assertNotIn(private, repr(logged.output))
            self.assertNotIn(private, repr(self.cache))

    async def test_two_concurrent_turns_and_a_later_turn_share_one_read(self) -> None:
        started, release = self.stall_query()
        reordered = (*reversed(self.labels), self.labels[0])
        first = asyncio.create_task(self.turn(self.labels))
        second = asyncio.create_task(self.turn(reordered))
        await asyncio.wait_for(started.wait(), timeout=1)
        self.connect.assert_awaited_once()
        release.set()
        self.assertEqual(await asyncio.gather(first, second), [self.volumes, self.volumes])
        self.assertEqual(await self.turn(self.labels), self.volumes)
        self.cursor.execute.assert_awaited_once()
        self.connection.close.assert_awaited_once()

    async def test_a_different_label_set_has_its_own_read(self) -> None:
        self.assertIsNone(await self.cache.wait(self.labels))
        self.assertEqual(await self.turn(self.labels), self.volumes)
        self.cursor.fetchall.return_value = ()
        self.assertEqual(await self.turn(self.labels[:1]), {})
        self.assertEqual(await self.turn(self.labels[:1]), {})
        self.assertEqual(await self.cache.wait(self.labels), self.volumes)
        self.assertEqual(self.connect.await_count, 2)

    async def test_failed_read_logs_only_the_class_and_the_next_start_retries(self) -> None:
        self.cursor.execute.side_effect = (OperationalError(PRIVATE), None)
        with self.assertLogs(snapshotvolumes.__name__, level="WARNING") as logged:
            self.assertIsNone(await self.turn(self.labels))
        self.assertEqual(
            [record.getMessage() for record in logged.records],
            ["snapshot volumes read failed error=OperationalError"],
        )
        self.assertIsNone(await self.cache.wait(self.labels))
        self.connect.assert_awaited_once()
        self.assertEqual(await self.turn(self.labels), self.volumes)
        self.assertEqual(self.connection.close.await_count, 2)

    async def test_a_cancelled_waiter_leaves_the_read_running(self) -> None:
        started, release = self.stall_query()
        self.start(self.labels)
        await asyncio.wait_for(started.wait(), timeout=1)
        waiting = asyncio.Event()

        async def wait() -> Mapping[str, int] | None:
            waiting.set()
            return await self.cache.wait(self.labels)

        waiter = asyncio.create_task(wait())
        await asyncio.wait_for(waiting.wait(), timeout=1)
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        self.connection.close.assert_not_awaited()
        release.set()
        self.assertEqual(await self.cache.wait(self.labels), self.volumes)
        self.connect.assert_awaited_once()

    async def test_running_is_true_only_while_the_read_is_under_way(self) -> None:
        self.assertFalse(self.cache.running(self.labels))
        started, release = self.stall_query()
        self.start(self.labels)
        await asyncio.wait_for(started.wait(), timeout=1)
        self.assertTrue(self.cache.running(reversed(self.labels)))
        release.set()
        self.assertEqual(await self.cache.wait(self.labels), self.volumes)
        self.assertFalse(self.cache.running(self.labels))

        self.cursor.execute.side_effect = OperationalError(PRIVATE)
        with self.assertLogs(snapshotvolumes.__name__, level="WARNING"):
            self.assertIsNone(await self.turn(self.labels[:1]))
        self.assertFalse(self.cache.running(self.labels[:1]))

    async def test_a_passed_wait_bound_leaves_the_read_running(self) -> None:
        started, release = self.stall_query()
        self.start(self.labels)
        await asyncio.wait_for(started.wait(), timeout=1)
        self.assertIsNone(await self.cache.wait(self.labels, timeout=0))
        self.connection.close.assert_not_awaited()
        release.set()
        self.assertEqual(await self.cache.wait(self.labels), self.volumes)
        self.connect.assert_awaited_once()

    async def test_one_read_deadline_covers_connect_and_query(self) -> None:
        async def stall(*_: object, **__: object) -> None:
            await asyncio.Future()

        for operation, closes in ((self.connect, 0), (self.cursor.execute, 1)):
            with self.subTest(closes=closes):
                self.cache = snapshotvolumes.SnapshotVolumeCache(self.record, connect=self.connect, read_timeout=0)
                operation.side_effect = stall
                self.connection.close.reset_mock()
                try:
                    with self.assertLogs(snapshotvolumes.__name__, level="WARNING") as logged:
                        self.assertIsNone(await self.turn(self.labels))
                    self.assertEqual(
                        [record.getMessage() for record in logged.records],
                        ["snapshot volumes read failed error=TimeoutError"],
                    )
                    self.assertEqual(self.connection.close.await_count, closes)
                finally:
                    operation.side_effect = None
