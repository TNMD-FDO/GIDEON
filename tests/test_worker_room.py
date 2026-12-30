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
        self.counter = 6
        self.figures = (19, 34, 58, 37, -9)
        self.readings: list[tuple[int, int, int, list[str], list[int], int, int]] = []
        self.closed = False

    def release_count(self) -> int:
        return self.counter

    def live_generation(self) -> str | None:
        return self.live

    def write_reading(
        self, ceiling: int, margin: int, matters: int, names: list[str], counts: list[int],
        validity: int, release_count: int,
    ) -> tuple[int, int, int, int, int] | None:
        if release_count != self.counter:
            return None
        self.readings.append((ceiling, margin, matters, names, counts, validity, release_count))
        return self.figures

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

    def test_counts_every_collection_and_logs_the_records_figures(self) -> None:
        with self.assertLogs(room.logger, "INFO") as logs:
            room.take_reading(self.configuration, self.record, self.store)
        self.assertEqual(self.store.counted, list(self.store.points))
        margin = CEILING * room.UPLOAD_MARGIN_PERCENT // 100
        self.assertEqual(self.record.readings, [(
            CEILING, margin, self.store.points[LIVE], [RETIRED, CORPUS, SCRATCH],
            [self.store.points[name] for name in (RETIRED, CORPUS, SCRATCH)],
            room.ROOM_VALID_SECONDS, self.record.counter,
        )])
        matters, other, held, reserved, left = self.record.figures
        self.assertEqual(logs.output, [
            f"INFO:{room.logger.name}:search room ceiling_chunks={CEILING} margin_chunks={margin} "
            f"matters_points={matters} other_points={other} held_chunks={held} reserved_chunks={reserved} "
            f"room_left={left}",
        ])

    def test_building_candidate_counts_as_other_beside_the_live_generation(self) -> None:
        """Only the live generation contributes to the matters count."""
        candidate = f"{matterslayout.COLLECTION_NAME}__m{matterslayout.LAYOUT_NUMBER + 1}__fictitious-space"
        self.store.points = {candidate: 31, LIVE: 19}
        room.take_reading(self.configuration, self.record, self.store)
        self.assertEqual(self.record.readings[-1][2:5], (self.store.points[LIVE], [candidate], [self.store.points[candidate]]))

    def test_unbound_home_moves_to_other_points_with_its_generation_at_switch(self) -> None:
        home = len({"fictional first", "fictional last"})
        old_points = 17 + home
        self.store.points = {RETIRED: old_points, LIVE: 13}
        self.record.live = RETIRED
        room.take_reading(self.configuration, self.record, self.store)
        self.assertEqual(self.record.readings[-1][2:5], (old_points, [LIVE], [13]))

        self.record.live = LIVE
        room.take_reading(self.configuration, self.record, self.store)
        self.assertEqual(self.record.readings[-1][2:5], (13, [RETIRED], [old_points]))

    def test_absent_live_row_and_disappearing_collections(self) -> None:
        for live in (None, LIVE):
            with self.subTest(live=live):
                self.record.live = live
                self.store.points = {RETIRED: 23, CORPUS: 47, LIVE: None}
                room.take_reading(self.configuration, self.record, self.store)
                self.assertEqual(self.record.readings[-1], (
                    CEILING, CEILING * room.UPLOAD_MARGIN_PERCENT // 100, 0, [RETIRED, CORPUS], [23, 47],
                    room.ROOM_VALID_SECONDS, self.record.counter,
                ))
        self.store.points = {}
        room.take_reading(self.configuration, self.record, self.store)
        self.assertEqual(self.record.readings[-1][2:5], (0, [], []))

    def test_release_during_listing_samples_again_with_fresh_counts_and_live_generation(self) -> None:
        first = tuple(self.store.points)
        counter = self.record.counter

        def listing() -> tuple[str, ...]:
            if not self.store.counted:
                self.record.counter += 1
                self.record.live = RETIRED
                return first
            self.store.points = {RETIRED: 17, SCRATCH: 13}
            return tuple(self.store.points)

        with (
            patch.object(self.store, "collection_names", side_effect=listing),
            patch.object(self.record, "write_reading", wraps=self.record.write_reading) as write,
            self.assertLogs(room.logger, "INFO") as logs,
        ):
            room.take_reading(self.configuration, self.record, self.store)
        self.assertEqual(self.store.counted, [*first, RETIRED, SCRATCH])
        self.assertEqual([call.args[-1] for call in write.call_args_list], [counter, self.record.counter])
        self.assertEqual(self.record.readings, [(
            CEILING, CEILING * room.UPLOAD_MARGIN_PERCENT // 100, 17, [SCRATCH], [13],
            room.ROOM_VALID_SECONDS, self.record.counter,
        )])
        self.assertEqual(len(logs.output), 1)

    def test_two_releases_keep_the_previous_reading_and_refuse(self) -> None:
        room.take_reading(self.configuration, self.record, self.store)
        prior = self.record.readings.copy()
        self.store.counted.clear()

        def listing() -> tuple[str, ...]:
            self.record.counter += 1
            return tuple(self.store.points)

        with (
            patch.object(self.store, "collection_names", side_effect=listing),
            self.assertNoLogs(room.logger, "INFO"),
            self.assertRaises(room.RoomFailure) as raised,
        ):
            room.take_reading(self.configuration, self.record, self.store)
        self.assertEqual(raised.exception.reason, "database")
        self.assertEqual(self.store.counted, list(self.store.points) * 2)
        self.assertEqual(self.record.readings, prior)

    def test_missing_ceiling_refuses_before_reading_the_record_or_store(self) -> None:
        with (
            patch.object(self.record, "release_count") as counter,
            patch.object(self.record, "live_generation") as live,
            patch.object(self.store, "collection_names") as listing,
            self.assertRaises(room.RoomFailure) as raised,
        ):
            room.take_reading(replace(self.configuration, serving_ceiling_chunks=None), self.record, self.store)
        self.assertEqual(raised.exception.reason, "local")
        counter.assert_not_called()
        live.assert_not_called()
        listing.assert_not_called()
        self.assertEqual(self.record.readings, [])

    def test_each_failure_keeps_the_previous_reading(self) -> None:
        room.take_reading(self.configuration, self.record, self.store)
        prior = self.record.readings.copy()
        for client, method, failure, reason in (
            (self.record, "release_count", documents.DocumentFailure("database", error="private detail"), "database"),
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
        self.assertIn("AND state = 'live'", binding.LIVE_SQL)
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

    def test_release_count_is_one_nonnegative_integer(self) -> None:
        for counter in (0, 37):
            self.connection.rows = [(counter,)]
            self.assertEqual(self.record.release_count(), counter)
        self.assertEqual(self.connection.statements, [(room.COUNTER_SQL, ())] * 2)
        for rows in ([], [(37,), (37,)], [(37, 38)], [(True,)], [(-1,)], [(None,)]):
            with self.subTest(rows=rows), self.assertRaises(room.RoomFailure) as raised:
                self.connection.rows = list(rows)
                self.record.release_count()
            self.assertEqual(raised.exception.reason, "database")

    def test_one_statement_returns_all_figures_or_no_row_after_release(self) -> None:
        margin = CEILING * room.UPLOAD_MARGIN_PERCENT // 100
        figures = (19, 23, 59, 37, -8)
        for names, counts in (([RETIRED, CORPUS], [23, 47]), ([], [])):
            for answer in (figures, None):
                with self.subTest(names=names, answer=answer):
                    self.connection.rows = [] if answer is None else [answer]
                    self.assertEqual(
                        self.record.write_reading(CEILING, margin, 19, names, counts, room.ROOM_VALID_SECONDS, 7),
                        answer,
                    )
                    self.assertEqual(self.connection.statements[-1], (
                        room.READ_SQL, (CEILING, margin, 19, names, counts, room.ROOM_VALID_SECONDS, 7),
                    ))
        self.assertEqual(len(self.connection.statements), 4)
        self.assertEqual(self.connection.commits, 4)
        self.assertEqual(self.connection.rollbacks, 0)

    def test_bad_figures_and_database_failures_roll_back_the_reading(self) -> None:
        figures = (19, 23, 59, 37, -8)
        for rows, fail_execute, fail_commit in (
            ([figures, figures], False, False), ([figures[:-1]], False, False),
            ([(19, 23, 59, 37, None)], False, False), ([(19, 23, True, 37, 8)], False, False),
            ([(19, -1, 59, 37, 8)], False, False),
            ([figures], True, False), ([figures], False, True),
        ):
            with self.subTest(rows=rows, execute=fail_execute, commit=fail_commit):
                self.connection.rows = list(rows)
                self.connection.fail_execute = fail_execute
                self.connection.fail_commit = fail_commit
                before = self.connection.rollbacks
                with self.assertRaises(room.RoomFailure) as raised:
                    self.record.write_reading(
                        CEILING, CEILING * room.UPLOAD_MARGIN_PERCENT // 100, 19, [CORPUS], [47],
                        room.ROOM_VALID_SECONDS, 7,
                    )
                self.assertEqual(str(raised.exception), "database")
                self.assertEqual(self.connection.commits, 0)
                self.assertEqual(self.connection.rollbacks, before + 1)

    def test_reading_names_match_the_migration(self) -> None:
        text = (ROOT / "migrations/0075_build_holds.sql").read_text()
        sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.assertIn(
            "CREATE OR REPLACE FUNCTION public.room_read( p_ceiling_chunks bigint, "
            "p_margin_chunks bigint, p_matters_points bigint, p_names text[], p_counts bigint[], "
            "p_valid_seconds integer, p_release_count bigint ) RETURNS TABLE ( "
            "matters_points bigint, other_points bigint, held_chunks bigint, reserved_chunks bigint, room_left bigint )",
            sql,
        )
        self.assertEqual(room.READ_SQL, "SELECT * FROM public.room_read(%s, %s, %s, %s::text[], %s::bigint[], %s, %s)")
        self.assertIn("CREATE TABLE IF NOT EXISTS build_holds (", sql)
        self.assertIn("ALTER TABLE search_room", sql)
        self.assertIn("ADD COLUMN IF NOT EXISTS release_count bigint NOT NULL DEFAULT 0", sql)
        self.assertEqual(room.COUNTER_SQL, "SELECT release_count FROM public.search_room WHERE id = 1")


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
