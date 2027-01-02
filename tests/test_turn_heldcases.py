"""Reporter matches against fictitious courts, snapshots and opinion clusters."""

import asyncio
import tempfile
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock

import anyio
from psycopg import DataError, OperationalError
from test_turn_generation import record_with_rows

from gideon.api.settings import RecordCoordinates
from gideon.turn import risk
from gideon.turn.heldcases import read_held_cases
from gideon.turn.states import State, TurnFailure


class TurnHeldCases(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        password = Path(self.enterContext(tempfile.TemporaryDirectory())) / "password"
        password.write_text("fixture-reader-secret\n", encoding="utf-8")
        self.record = RecordCoordinates("fixture.invalid", 6543, "fixture-corpus", "fixture-reader", password)
        self.binding = risk.TreatmentBinding(
            "fixture-generation", frozenset({"fixture-east", "fixture-west"}), frozenset({"2099-03-01", "2099-04-01"}),
        )
        self.connection, self.cursor = record_with_rows(())
        self.connect = AsyncMock(return_value=self.connection)
        self.read = partial(read_held_cases, self.record, self.binding, connect=self.connect)
        self.coordinate = "9 Test 1"

    async def test_one_read_picks_the_first_writing_per_cluster_in_scope(self) -> None:
        shared, missing = "7 Test 2", "3 Test 4"
        self.cursor.fetchall.return_value = [
            (shared, 17, "fixture-combined"), (shared, 22, "fixture-other"), (self.coordinate, 17, "fixture-lead"),
        ]
        result = await self.read([self.coordinate, shared, missing, shared])
        self.assertEqual(result.matches, {
            self.coordinate: ((17, "fixture-lead"),), missing: (),
            shared: ((17, "fixture-combined"), (22, "fixture-other")),
        })
        self.assertNotIn(shared, repr(result))
        self.connect.assert_awaited_once_with(
            host=self.record.host, port=self.record.port, dbname=self.record.database_name,
            user=self.record.role, password=self.record.password_file.read_text(encoding="utf-8").strip(), autocommit=True,
        )
        self.cursor.execute.assert_awaited_once_with(
            "SELECT DISTINCT ON (asked.coordinate, o.cluster_id) asked.coordinate, o.cluster_id, o.doc_id "
            "FROM unnest(%s::text[]) AS asked(coordinate) "
            "JOIN public.opinions AS o ON o.reporter_cites && ARRAY[asked.coordinate] "
            "JOIN public.documents AS d ON d.doc_id = o.doc_id "
            f"WHERE {risk.OPINION_SCOPE} "
            "ORDER BY asked.coordinate, o.cluster_id, o.opinion_type, o.doc_id",
            ([self.coordinate, shared, missing], sorted(self.binding.snapshot_dates), sorted(self.binding.court_ids)),
        )
        self.connection.close.assert_awaited_once()

    async def test_only_the_pinned_courts_and_dates_can_match(self) -> None:
        court = min(self.binding.court_ids)
        snapshot = min(self.binding.snapshot_dates)
        opinions = (
            ("fixture-elsewhere", snapshot, "fixture-other-court"),
            (court, "2098-01-01", "fixture-other-date"),
        )

        async def scoped_reply(query: str, params: tuple[list[str], list[str], list[str]]) -> None:
            self.assertIn(f"WHERE {risk.OPINION_SCOPE} ", query)
            coordinates, dates, courts = params
            self.cursor.fetchall.return_value = [
                (coordinates[0], 17, doc) for venue, day, doc in opinions if day in dates and venue in courts
            ]

        self.cursor.execute.side_effect = scoped_reply
        self.assertEqual((await self.read([self.coordinate])).matches[self.coordinate], ())

    async def test_no_coordinates_need_no_socket(self) -> None:
        self.assertEqual((await self.read([])).matches, {})
        self.connect.assert_not_called()

    def assert_failure(self, failure: TurnFailure, state: State) -> None:
        self.assertEqual((failure.state, failure.word), (state, "asserted"))
        self.assertEqual(failure.to_body()["error"]["param"], "asserted")
        self.assertNotIn(self.coordinate, str(failure.to_body()))

    async def test_bad_replies_are_invalid(self) -> None:
        good = (self.coordinate, 17, "fixture-opinion")
        for bad in (
            good[:-1], (*good, None), (None, *good[1:]), ("8 Test 7", *good[1:]),
            (self.coordinate, True, good[2]), (self.coordinate, "17", good[2]),
            (*good[:2], None), (*good[:2], ""), (*good[:2], 3), good,
        ):
            with self.subTest(row=bad):
                self.cursor.fetchall.return_value = [good, bad]
                self.connection.close.reset_mock()
                with self.assertRaises(TurnFailure) as caught:
                    await self.read([self.coordinate])
                self.assert_failure(caught.exception, State.RECORD_REPLY_INVALID)
                self.connection.close.assert_awaited_once()

    async def test_missing_or_blank_password_refuses_before_connect(self) -> None:
        self.record.password_file.write_text(" \n", encoding="utf-8")
        for missing in (False, True):
            with self.subTest(missing=missing):
                if missing:
                    self.record.password_file.unlink()
                with self.assertRaises(TurnFailure) as caught:
                    await self.read([self.coordinate])
                self.assert_failure(caught.exception, State.RECORD_UNAVAILABLE)
                self.connect.assert_not_called()

    async def test_connection_statement_and_decoding_failures(self) -> None:
        for operation, failure, state in (
            (self.connect, OperationalError(self.coordinate), State.RECORD_UNAVAILABLE),
            (self.cursor.execute, OperationalError(self.coordinate), State.RECORD_UNAVAILABLE),
            (self.cursor.fetchall, DataError(self.coordinate), State.RECORD_REPLY_INVALID),
        ):
            with self.subTest(operation=operation):
                self.connection.close.reset_mock()
                operation.side_effect = failure
                with self.assertRaises(TurnFailure) as caught:
                    await self.read([self.coordinate])
                self.assert_failure(caught.exception, state)
                self.assertEqual(self.connection.close.await_count, int(operation is not self.connect))
                operation.side_effect = None

    async def test_deadline_covers_connect_and_read(self) -> None:
        for operation in (self.connect, self.cursor.execute, self.cursor.fetchall):
            with self.subTest(operation=operation):
                self.connection.close.reset_mock()
                cancelled = asyncio.Event()

                async def stall(*args: object, signal: asyncio.Event = cancelled, **kwargs: object) -> None:
                    try:
                        await asyncio.Future()
                    finally:
                        signal.set()

                operation.side_effect = stall
                with self.assertRaises(TurnFailure) as caught:
                    await self.read([self.coordinate], timeout=0)
                self.assert_failure(caught.exception, State.RETRIEVAL_TIMEOUT)
                self.assertTrue(cancelled.is_set())
                self.assertEqual(self.connection.close.await_count, int(operation is not self.connect))
                operation.side_effect = None

    async def test_disconnect_closes_before_waiting_for_the_driver(self) -> None:
        reading, closed, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def stall() -> None:
            reading.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.wait_for(closed.wait(), timeout=1)
                cancelled.set()

        async def close() -> None:
            await asyncio.sleep(0)
            closed.set()

        self.cursor.fetchall.side_effect = stall
        self.connection.close.side_effect = close
        async with anyio.create_task_group() as group:
            group.start_soon(self.read, [self.coordinate])
            await asyncio.wait_for(reading.wait(), timeout=1)
            group.cancel_scope.cancel()
        self.connection.close.assert_awaited_once()
        self.assertTrue(cancelled.is_set())
