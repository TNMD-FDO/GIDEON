"""Search room readings over fake records, stores, and task clients."""

import re
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from test_worker_caselaw import _CapturedConnection
from test_worker_lexical import configuration

from gideon.host.index import matterslayout
from gideon.worker import binding, dense, documents, room, settings, tasks

ROOT = Path(__file__).resolve().parents[1]
LIVE = "matters__m1__fictitious-space"
RETIRED = "matters__m1__fictitious-retired-space"
CORPUS = "fictitious-corpus"
SCRATCH = "fictitious-scratch"
CEILING = 12345


class FakeRecord:
    def __init__(self) -> None:
        self.live: str | None = LIVE
        self.reserved = 37
        self.readings: list[tuple[int, int, int, int, int]] = []
        self.closed = False

    def live_generation(self) -> str | None:
        return self.live

    def write_reading(self, ceiling: int, margin: int, matters: int, other: int, validity: int) -> int:
        self.readings.append((ceiling, margin, matters, other, validity))
        return self.reserved

    def close(self) -> None:
        self.closed = True


class FakeStore:
    def __init__(self) -> None:
        self.points: dict[str, int | None] = {LIVE: 19, RETIRED: 23, CORPUS: 47, SCRATCH: 11}
        self.counted: list[str] = []
        self.closed = False

    def collection_names(self) -> tuple[str, ...]:
        return tuple(self.points)

    def point_count(self, name: str) -> int | None:
        self.counted.append(name)
        return self.points[name]

    def close(self) -> None:
        self.closed = True


class Reading(unittest.TestCase):
    def setUp(self) -> None:
        self.configuration = replace(configuration(Path("/fictitious/password")), serving_ceiling_chunks=CEILING)
        self.record = FakeRecord()
        self.store = FakeStore()

    def test_counts_every_collection_and_logs_the_larger_matter_holding(self) -> None:
        for reserved in (0, self.record.reserved):
            self.record.reserved = reserved
            self.store.counted.clear()
            with self.subTest(reserved=reserved), self.assertLogs(room.logger, "INFO") as logs:
                room.take_reading(self.configuration, self.record, self.store)
            self.assertEqual(self.store.counted, list(self.store.points))
            matters = self.store.points[LIVE]
            assert matters is not None
            other = sum(count for name, count in self.store.points.items() if name != LIVE and count is not None)
            margin = CEILING * room.UPLOAD_MARGIN_PERCENT // 100
            self.assertEqual(self.record.readings[-1], (CEILING, margin, matters, other, room.ROOM_VALID_SECONDS))
            self.assertEqual(logs.output, [
                f"INFO:{room.logger.name}:search room ceiling_chunks={CEILING} margin_chunks={margin} "
                f"matters_points={matters} other_points={other} reserved_chunks={reserved} "
                f"room_left={CEILING - margin - other - max(reserved, matters)}",
            ])
            self.assertEqual(self.record.reserved, reserved)

    def test_absent_live_row_and_disappearing_collections(self) -> None:
        for live in (None, LIVE):
            with self.subTest(live=live):
                self.record.live = live
                self.store.points = {RETIRED: 23, CORPUS: 47, LIVE: None}
                room.take_reading(self.configuration, self.record, self.store)
                self.assertEqual(self.record.readings[-1], (
                    CEILING, CEILING * room.UPLOAD_MARGIN_PERCENT // 100, 0, 23 + 47, room.ROOM_VALID_SECONDS,
                ))
        self.store.points = {}
        room.take_reading(self.configuration, self.record, self.store)
        self.assertEqual(self.record.readings[-1][2:4], (0, 0))

    def test_missing_ceiling_refuses_before_reading_the_record_or_store(self) -> None:
        with (
            patch.object(self.record, "live_generation") as live,
            patch.object(self.store, "collection_names") as listing,
            self.assertRaises(room.RoomFailure) as raised,
        ):
            room.take_reading(replace(self.configuration, serving_ceiling_chunks=None), self.record, self.store)
        self.assertEqual(raised.exception.reason, "local")
        live.assert_not_called()
        listing.assert_not_called()
        self.assertEqual(self.record.readings, [])

    def test_each_failure_keeps_the_previous_reading(self) -> None:
        room.take_reading(self.configuration, self.record, self.store)
        prior = self.record.readings.copy()
        for client, method, failure, reason in (
            (self.record, "live_generation", documents.DocumentFailure("database", error="private detail"), "database"),
            (self.record, "live_generation", documents.DocumentFailure("local", error="private detail"), "local"),
            (self.store, "collection_names", dense.DenseFailure("store", error="private detail"), "store"),
            (self.store, "point_count", dense.DenseFailure("store", error="private detail"), "store"),
            (self.record, "write_reading", room.RoomFailure("database"), "database"),
        ):
            with (
                self.subTest(method=method, reason=reason),
                patch.object(client, method, side_effect=failure),
                self.assertNoLogs(room.logger, "INFO"),
                self.assertRaises(room.RoomFailure) as raised,
            ):
                room.take_reading(self.configuration, self.record, self.store)
            self.assertEqual(raised.exception.reason, reason)
            self.assertEqual(str(raised.exception), reason)
            self.assertEqual(self.record.readings, prior)

    def test_failure_vocabulary_is_closed(self) -> None:
        self.assertEqual(room.ROOM_FAILURE_REASONS, {"local", "store", "database"})
        for reason in room.ROOM_FAILURE_REASONS:
            self.assertEqual(room.RoomFailure(reason).reason, reason)
        with self.assertRaises(ValueError):
            room.RoomFailure("fictitious")


class RecordAdapter(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        password = Path(temporary.name) / "password"
        password.write_text("fictitious-password")
        self.connection = _CapturedConnection()
        self.record = room.PsycopgRoomRecord(
            connect=lambda **kwargs: self.connection, worker_settings=configuration(password),
        )
        self.addCleanup(self.record.close)

    def test_live_read_uses_the_binding_predicate_and_accepts_no_row(self) -> None:
        self.connection.rows = [(LIVE, "fictitious-space")]
        self.assertEqual(self.record.live_generation(), LIVE)
        self.connection.rows = []
        self.assertIsNone(self.record.live_generation())
        self.assertEqual(self.connection.statements, [
            (binding.LIVE_SQL, (matterslayout.COLLECTION_NAME,)),
        ] * 2)
        self.assertEqual(self.connection.commits, 2)
        for rows in ([(LIVE, "fictitious-space")] * 2, [(LIVE,)], [(None, "fictitious-space")]):
            with self.subTest(rows=rows), self.assertRaises(room.RoomFailure) as raised:
                self.connection.rows = list(rows)
                self.record.live_generation()
            self.assertEqual(raised.exception.reason, "database")

    def test_reading_and_counter_read_commit_together(self) -> None:
        self.connection.rows = [(37,)]
        figures = (CEILING, CEILING * room.UPLOAD_MARGIN_PERCENT // 100, 19, 81, room.ROOM_VALID_SECONDS)
        self.assertEqual(self.record.write_reading(*figures), 37)
        self.assertEqual(self.connection.statements, [
            (room.READ_SQL, figures),
            (room.COUNTER_SQL, ()),
        ])
        self.assertEqual(self.connection.commits, 1)
        self.assertEqual(self.connection.rollbacks, 0)

    def test_bad_counter_and_database_failures_roll_back_the_reading(self) -> None:
        figures = (CEILING, CEILING * room.UPLOAD_MARGIN_PERCENT // 100, 19, 81, room.ROOM_VALID_SECONDS)
        for rows, fail_execute, fail_commit in (
            ([], False, False), ([(37,), (37,)], False, False),
            ([(True,)], False, False), ([(-1,)], False, False),
            ([(37,)], True, False), ([(37,)], False, True),
        ):
            with self.subTest(rows=rows, execute=fail_execute, commit=fail_commit):
                self.connection.rows = list(rows)
                self.connection.fail_execute = fail_execute
                self.connection.fail_commit = fail_commit
                before = self.connection.rollbacks
                with self.assertRaises(room.RoomFailure) as raised:
                    self.record.write_reading(*figures)
                self.assertEqual(str(raised.exception), "database")
                self.assertEqual(self.connection.commits, 0)
                self.assertEqual(self.connection.rollbacks, before + 1)

    def test_reading_names_match_the_migration(self) -> None:
        text = (ROOT / "migrations/0067_search_room.sql").read_text()
        sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.assertIn(
            "CREATE OR REPLACE FUNCTION public.room_read( p_ceiling_chunks bigint, "
            "p_margin_chunks bigint, p_matters_points bigint, p_other_points bigint, p_valid_seconds integer )",
            sql,
        )
        self.assertEqual(room.READ_SQL, "SELECT public.room_read(%s, %s, %s, %s, %s)")
        self.assertIn("CREATE TABLE IF NOT EXISTS search_room (", sql)
        self.assertIn("id smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1)", sql)
        self.assertIn("reserved_chunks bigint NOT NULL DEFAULT 0", sql)
        self.assertEqual(room.COUNTER_SQL, "SELECT reserved_chunks FROM public.search_room WHERE id = 1")


class RoomTask(unittest.TestCase):
    def setUp(self) -> None:
        self.configuration = replace(configuration(Path("/fictitious/password")), serving_ceiling_chunks=CEILING)

    def test_task_builds_clients_from_settings_and_closes_them_on_exit(self) -> None:
        for failure in (None, room.RoomFailure("store")):
            record, store = FakeRecord(), FakeStore()
            with (
                self.subTest(failure=failure),
                patch.object(settings, "load_settings", return_value=self.configuration),
                patch.object(room, "PsycopgRoomRecord", return_value=record) as make_record,
                patch.object(dense, "HttpxVectorStore", return_value=store) as make_store,
                patch.object(room, "take_reading", side_effect=failure) as read,
            ):
                if failure is None:
                    tasks.read_room(0)
                else:
                    with self.assertRaises(room.RoomFailure) as raised:
                        tasks.read_room(0)
                    self.assertIs(raised.exception, failure)
                make_record.assert_called_once_with(worker_settings=self.configuration)
                make_store.assert_called_once_with(self.configuration)
                read.assert_called_once_with(self.configuration, record, store)
            self.assertTrue(record.closed)
            self.assertTrue(store.closed)

    def test_settings_failure_is_local_and_opens_no_clients(self) -> None:
        with (
            patch.object(settings, "load_settings", side_effect=settings.WorkerSettingsError("private detail")),
            patch.object(room, "PsycopgRoomRecord") as record,
            patch.object(dense, "HttpxVectorStore") as store,
            self.assertRaises(room.RoomFailure) as raised,
            self.assertLogs("gideon.worker.tasks", "INFO") as logs,
        ):
            tasks.read_room(0)
        self.assertEqual(str(raised.exception), "local")
        self.assertEqual(logs.output, ["INFO:gideon.worker.tasks:search room reading failed reason=local"])
        record.assert_not_called()
        store.assert_not_called()

    def test_store_constructor_failure_closes_the_record(self) -> None:
        record = Mock()
        with (
            patch.object(settings, "load_settings", return_value=self.configuration),
            patch.object(room, "PsycopgRoomRecord", return_value=record),
            patch.object(dense, "HttpxVectorStore", side_effect=dense.DenseFailure("local", error="private detail")),
            patch.object(room, "take_reading") as read,
            self.assertRaises(room.RoomFailure) as raised,
        ):
            tasks.read_room(0)
        self.assertEqual(str(raised.exception), "local")
        record.close.assert_called_once_with()
        read.assert_not_called()
