"""The later-copy record read, its failures, and one-leg substitution."""

import asyncio
import tempfile
import unittest
from dataclasses import replace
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
from gideon.turn.fusion import LegHit
from gideon.turn.latercopy import LaterCopy, Substitution, read_later_copies, substitute
from gideon.turn.provenance import RequestSpan
from gideon.turn.states import State, TurnFailure
from gideon.turn.tier import PRECEDENTIAL_VALUES

_GENERATION = "fictitious-generation"
_EARLIER = sha256(b"fictitious earlier copy").hexdigest()
_LATER = sha256(b"fictitious later copy").hexdigest()
_OTHER = sha256(b"fictitious unrelated copy").hexdigest()
_LATEST = sha256(b"fictitious latest copy").hexdigest()
_ROW = (_EARLIER, _LATER, "published")
_QUERY = (
    "SELECT chunk_id, later_chunk_id, later_precedential "
    "FROM public.dupe_later_copies WHERE gen_id = %s AND chunk_id = ANY(%s)"
)


class TurnLaterCopies(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        password = Path(self.enterContext(tempfile.TemporaryDirectory())) / "password"
        password.write_text("fictitious-record-password\n", encoding="utf-8")
        self.record = RecordCoordinates("record.example.invalid", 6543, "fictitious-db", TURN_READER_ROLE, password)
        self.connection, self.cursor = record_with_rows(())
        self.connect = AsyncMock(return_value=self.connection)

    async def test_one_keyed_read_binds_distinct_ids_and_returns_a_sparse_mapping_and_span(self) -> None:
        self.cursor.fetchall.return_value = [_ROW]
        ticks = iter((3.0, 3.25))
        result = await read_later_copies(
            self.record, _GENERATION, (_EARLIER, _OTHER, _EARLIER),
            connect=self.connect, clock=ticks.__next__,
        )

        self.assertEqual(result.rows, {_EARLIER: LaterCopy(_LATER, _ROW[2])})
        self.assertEqual(result.span, RequestSpan(3.0, 3.25))
        for value in (_EARLIER, _LATER, _OTHER):
            self.assertNotIn(value, repr(result))
            self.assertNotIn(value, repr(result.rows[_EARLIER]))
        self.connect.assert_awaited_once_with(
            host=self.record.host, port=self.record.port, dbname=self.record.database_name,
            user=self.record.role, password=self.record.password_file.read_text(encoding="utf-8").strip(),
            autocommit=True,
        )
        self.cursor.execute.assert_awaited_once_with(_QUERY, (_GENERATION, [_EARLIER, _OTHER]))
        self.cursor.fetchall.assert_awaited_once()
        self.connection.close.assert_awaited_once()

    async def test_empty_reply_and_each_published_status_are_valid(self) -> None:
        self.cursor.fetchall.return_value = []
        result = await read_later_copies(self.record, _GENERATION, (_EARLIER,), connect=self.connect)
        self.assertEqual(result.rows, {})
        for status in PRECEDENTIAL_VALUES:
            with self.subTest(status=status):
                self.cursor.fetchall.return_value = [(_EARLIER, _LATER, status)]
                result = await read_later_copies(self.record, _GENERATION, (_EARLIER,), connect=self.connect)
                self.assertEqual(result.rows, {_EARLIER: LaterCopy(_LATER, status)})

    def assert_refusal(self, failure: TurnFailure, state: State, status: HTTPStatus) -> None:
        self.assertEqual((failure.state, failure.word, failure.status), (state, "later_copies", status))
        self.assertEqual(failure.to_body()["error"]["param"], "later_copies")
        for value in (_GENERATION, _EARLIER, _LATER, _OTHER):
            self.assertNotIn(value, str(failure.to_body()))

    async def test_extra_duplicate_self_link_and_malformed_rows_refuse(self) -> None:
        cases = (
            ("extra", [(_OTHER, _LATER, _ROW[2])], (_EARLIER,)),
            ("duplicate", [_ROW, _ROW], (_EARLIER,)),
            ("self link", [(_EARLIER, _EARLIER, _ROW[2])], (_EARLIER,)),
            ("row width", [_ROW[:-1]], (_EARLIER,)),
            ("row type", [list(_ROW)], (_EARLIER,)),
            ("reply type", None, (_EARLIER,)),
            ("source grammar", [("fictitious-bad-id", _LATER, _ROW[2])], ("fictitious-bad-id",)),
            ("target grammar", [(_EARLIER, _LATER + "\n", _ROW[2])], (_EARLIER,)),
            ("target type", [(_EARLIER, 1, _ROW[2])], (_EARLIER,)),
            ("invalid status", [(_EARLIER, _LATER, "fictitious-status")], (_EARLIER,)),
            ("status type", [(_EARLIER, _LATER, None)], (_EARLIER,)),
        )
        for case, rows, ids in cases:
            with self.subTest(case=case):
                self.cursor.fetchall.return_value = rows
                self.connection.close.reset_mock()
                with self.assertRaises(TurnFailure) as caught:
                    await read_later_copies(self.record, _GENERATION, ids, connect=self.connect)
                self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID, HTTPStatus.BAD_GATEWAY)
                self.connection.close.assert_awaited_once()

    async def test_connect_execute_and_fetch_errors_omit_driver_details(self) -> None:
        for operation, connected in ((self.connect, False), (self.cursor.execute, True), (self.cursor.fetchall, True)):
            with self.subTest(connected=connected):
                operation.side_effect = OperationalError(_EARLIER)
                self.connection.close.reset_mock()
                with self.assertRaises(TurnFailure) as caught:
                    await read_later_copies(self.record, _GENERATION, (_EARLIER,), connect=self.connect)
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
                    await read_later_copies(self.record, _GENERATION, (_EARLIER,), connect=self.connect)
                self.assert_refusal(caught.exception, State.RECORD_UNAVAILABLE, HTTPStatus.SERVICE_UNAVAILABLE)
        self.connect.assert_not_awaited()

    async def test_undecodable_row_is_an_invalid_reply(self) -> None:
        self.cursor.fetchall.side_effect = DataError(_LATER)
        with self.assertRaises(TurnFailure) as caught:
            await read_later_copies(self.record, _GENERATION, (_EARLIER,), connect=self.connect)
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
                    await read_later_copies(self.record, _GENERATION, (_EARLIER,), connect=self.connect, timeout=0)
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
            group.start_soon(partial(read_later_copies, self.record, _GENERATION, (_EARLIER,), connect=self.connect))
            await reading.wait()
            group.cancel_scope.cancel()

        self.connection.close.assert_awaited_once()
        self.assertTrue(closed.is_set())
        self.assertTrue(cancelled.is_set())


class SubstituteLaterCopies(unittest.TestCase):
    def test_substitution_keeps_rank_cluster_boilerplate_and_court_and_reads_only_one_row(self) -> None:
        earlier = LegHit(_EARLIER, 1, "fictitious-cluster", True, "fictitious-court", "unpublished")
        other = replace(earlier, chunk_id=_OTHER, rank=2, dupe_cluster="fictitious-other-cluster", boilerplate=False)
        rows = {_EARLIER: LaterCopy(_LATER, "published"), _LATER: LaterCopy(_LATEST, "unknown")}
        for leg in ("dense", "lexical_2", "controlling"):
            with self.subTest(leg=leg):
                hits, records = substitute(leg, (earlier, other), rows)
                self.assertEqual(hits, (replace(earlier, chunk_id=_LATER, precedential="published"), other))
                (substitution,) = records
                self.assertEqual(substitution, Substitution(leg, earlier.rank, _EARLIER, _LATER))
                self.assertNotIn(_EARLIER, repr(substitution))
                self.assertNotIn(_LATER, repr(substitution))

    def test_collision_keeps_the_best_rank_and_records_every_replacement(self) -> None:
        earlier = LegHit(_EARLIER, 2, "fictitious-cluster", True, "fictitious-court", "unpublished")
        other = replace(earlier, chunk_id=_OTHER, rank=3)
        later = replace(earlier, chunk_id=_LATER, rank=1, precedential="published")
        rows = {_EARLIER: LaterCopy(_LATER, later.precedential), _OTHER: LaterCopy(_LATER, later.precedential)}

        hits, records = substitute("lexical", (other, earlier, later), rows)
        self.assertEqual(hits, (later,))
        self.assertEqual(records, (
            Substitution("lexical", earlier.rank, earlier.chunk_id, later.chunk_id),
            Substitution("lexical", other.rank, other.chunk_id, later.chunk_id),
        ))

        hits, records = substitute("lexical", (other, earlier), rows)
        self.assertEqual(hits, (replace(earlier, chunk_id=_LATER, precedential=later.precedential),))
        self.assertEqual(len(records), len(rows))

    def test_empty_hits_or_rows_leave_no_substitution(self) -> None:
        hit = LegHit(_EARLIER, 1, "fictitious-cluster", False, "fictitious-court", "unknown")
        self.assertEqual(substitute("dense", (), {_EARLIER: LaterCopy(_LATER, "published")}), ((), ()))
        self.assertEqual(substitute("dense", (hit,), {}), ((hit,), ()))
