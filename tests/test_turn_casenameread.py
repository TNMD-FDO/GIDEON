"""The candidate opinions' recorded names, refusals and connection cleanup."""

import asyncio
import tempfile
import unittest
from functools import partial
from hashlib import sha256
from http import HTTPStatus
from pathlib import Path
from unittest.mock import AsyncMock

import anyio
from psycopg import DataError, OperationalError
from test_turn_generation import record_with_rows

from gideon.api.settings import RecordCoordinates
from gideon.host.render.api import TURN_READER_ROLE
from gideon.turn.casenameread import read_case_names
from gideon.turn.provenance import RequestSpan
from gideon.turn.states import State, TurnFailure

_DOC = sha256(b"fictitious opinion one").hexdigest()
_OTHER = sha256(b"fictitious opinion two").hexdigest()
_NAME = "Cloudthistle Guild v. Frostplume"
_ROW = (_DOC, _NAME)
_QUERY = "SELECT doc_id, case_name FROM public.opinions WHERE doc_id = ANY(%s)"


class TurnCaseNames(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        password = Path(self.enterContext(tempfile.TemporaryDirectory())) / "password"
        password.write_text("fictitious-record-password\n", encoding="utf-8")
        self.record = RecordCoordinates("record.example.invalid", 6543, "fictitious-db", TURN_READER_ROLE, password)
        self.connection, self.cursor = record_with_rows(())
        self.connect = AsyncMock(return_value=self.connection)

    async def test_one_keyed_read_binds_distinct_ids_and_returns_names_and_span(self) -> None:
        other_name = "Velquill v. Dusklark"
        self.cursor.fetchall.return_value = [(_OTHER, other_name), _ROW]
        ticks = iter((3.0, 3.25))
        result = await read_case_names(
            self.record, (_DOC, _OTHER, _DOC), connect=self.connect, clock=ticks.__next__,
        )

        self.assertEqual(result.rows, {_DOC: _NAME, _OTHER: other_name})
        self.assertEqual(result.span, RequestSpan(3.0, 3.25))
        for value in (_DOC, _OTHER, _NAME, other_name):
            self.assertNotIn(value, repr(result))
        self.connect.assert_awaited_once_with(
            host=self.record.host, port=self.record.port, dbname=self.record.database_name,
            user=self.record.role, password=self.record.password_file.read_text(encoding="utf-8").strip(),
            autocommit=True,
        )
        self.cursor.execute.assert_awaited_once_with(_QUERY, ([_DOC, _OTHER],))
        self.cursor.fetchall.assert_awaited_once()
        self.connection.close.assert_awaited_once()

    async def test_blank_and_null_names_are_present_as_none(self) -> None:
        for blank in (None, "", " \t\n"):
            with self.subTest(blank=blank):
                self.cursor.fetchall.return_value = [(_DOC, blank)]
                result = await read_case_names(self.record, (_DOC,), connect=self.connect)
                self.assertEqual(result.rows, {_DOC: None})

    def assert_refusal(self, failure: TurnFailure, state: State, status: HTTPStatus) -> None:
        self.assertEqual((failure.state, failure.word, failure.status), (state, "objects", status))
        self.assertEqual(failure.to_body()["error"]["param"], "objects")
        for value in (_DOC, _OTHER, _NAME):
            self.assertNotIn(value, str(failure.to_body()))
            self.assertNotIn(value, repr(failure))

    async def test_missing_extra_duplicate_and_malformed_rows_refuse(self) -> None:
        cases: tuple[tuple[str, object, tuple[str, ...]], ...] = (
            ("missing", [_ROW], (_DOC, _OTHER)),
            ("missing all", [], (_DOC,)),
            ("extra", [_ROW, (_OTHER, _NAME)], (_DOC,)),
            ("duplicate", [_ROW, _ROW], (_DOC,)),
            ("duplicate blank", [(_DOC, None), _ROW], (_DOC,)),
            ("row width", [_ROW[:-1]], (_DOC,)),
            ("row type", [list(_ROW)], (_DOC,)),
            ("reply type", None, (_DOC,)),
            ("id type", [(1, _NAME)], (_DOC,)),
            ("blank id", [("", _NAME)], ("",)),
            ("name type", [(_DOC, 1)], (_DOC,)),
        )
        for case, rows, ids in cases:
            with self.subTest(case=case):
                self.cursor.fetchall.return_value = rows
                self.connection.close.reset_mock()
                with self.assertRaises(TurnFailure) as caught:
                    await read_case_names(self.record, ids, connect=self.connect)
                self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID, HTTPStatus.BAD_GATEWAY)
                self.connection.close.assert_awaited_once()

    async def test_connect_execute_and_fetch_errors_omit_driver_details(self) -> None:
        for operation, connected in ((self.connect, False), (self.cursor.execute, True), (self.cursor.fetchall, True)):
            with self.subTest(connected=connected):
                operation.side_effect = OperationalError(_NAME)
                self.connection.close.reset_mock()
                with self.assertRaises(TurnFailure) as caught:
                    await read_case_names(self.record, (_DOC,), connect=self.connect)
                self.assert_refusal(caught.exception, State.RECORD_UNAVAILABLE, HTTPStatus.SERVICE_UNAVAILABLE)
                self.assertEqual(self.connection.close.await_count, int(connected))
                operation.side_effect = None

    async def test_unreadable_or_empty_password_refuses_before_connect(self) -> None:
        self.record.password_file.write_text(" \n", encoding="utf-8")
        for present in (True, False):
            with self.subTest(present=present):
                if not present:
                    self.record.password_file.unlink()
                with self.assertRaises(TurnFailure) as caught:
                    await read_case_names(self.record, (_DOC,), connect=self.connect)
                self.assert_refusal(caught.exception, State.RECORD_UNAVAILABLE, HTTPStatus.SERVICE_UNAVAILABLE)
        self.connect.assert_not_awaited()

    async def test_undecodable_row_is_an_invalid_reply(self) -> None:
        self.cursor.fetchall.side_effect = DataError(_NAME)
        with self.assertRaises(TurnFailure) as caught:
            await read_case_names(self.record, (_DOC,), connect=self.connect)
        self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID, HTTPStatus.BAD_GATEWAY)
        self.connection.close.assert_awaited_once()

    async def test_deadline_covers_connect_execute_and_fetch(self) -> None:
        closed_before_cancellation: list[bool] = []

        async def stall(*_args: object, **_kwargs: object) -> None:
            try:
                await asyncio.Future()
            finally:
                closed_before_cancellation.append(self.connection.close.await_count == 1)

        for stage, operation, connected in (
            ("connect", self.connect, False),
            ("execute", self.cursor.execute, True),
            ("fetch", self.cursor.fetchall, True),
        ):
            with self.subTest(stage=stage):
                operation.side_effect = stall
                self.connection.close.reset_mock()
                with self.assertRaises(TurnFailure) as caught:
                    await read_case_names(self.record, (_DOC,), connect=self.connect, timeout=0)
                self.assert_refusal(caught.exception, State.RETRIEVAL_TIMEOUT, HTTPStatus.GATEWAY_TIMEOUT)
                self.assertEqual(closed_before_cancellation.pop(), connected)
                self.assertEqual(self.connection.close.await_count, int(connected))
                operation.side_effect = None

    async def test_caller_disconnect_closes_before_waiting_for_driver_cancellation(self) -> None:
        reading, closed, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def stall(*_args: object) -> None:
            reading.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.wait_for(closed.wait(), timeout=1)
                cancelled.set()

        async def close() -> None:
            await asyncio.sleep(0)
            closed.set()

        self.cursor.execute.side_effect = stall
        self.connection.close.side_effect = close
        async with anyio.create_task_group() as group:
            group.start_soon(partial(read_case_names, self.record, (_DOC,), connect=self.connect))
            await reading.wait()
            group.cancel_scope.cancel()

        self.connection.close.assert_awaited_once()
        self.assertTrue(closed.is_set())
        self.assertTrue(cancelled.is_set())
