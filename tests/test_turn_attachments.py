"""Session binding over a fake upload record, including deadlines and caller disconnects."""

import asyncio
import tempfile
import unittest
from functools import partial
from itertools import chain, repeat
from pathlib import Path
from unittest.mock import AsyncMock, call, patch

import anyio
from psycopg import DataError, OperationalError
from test_turn_generation import record_with_rows

from gideon.api.settings import RecordCoordinates
from gideon.host.render.api import UPLOAD_ROLE
from gideon.turn import attachments
from gideon.turn.frontend import FileStatus
from gideon.turn.states import State, TurnFailure

_CHAT = "fixture-chat"
_USER = "fixture-adder"
_FILE = "feedface-0000-4000-8000-000000000001"
_DOC = "feedface" * 8
_CONFIRMED: tuple[tuple[str, FileStatus], ...] = ((_FILE, "settled"),)


class SessionBind(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        password = Path(self.enterContext(tempfile.TemporaryDirectory())) / "password"
        password.write_text("fixture-upload-password\n", encoding="utf-8")
        self.record = RecordCoordinates("record.example.invalid", 6543, "fixture-db", UPLOAD_ROLE, password)
        self.connection, self.cursor = record_with_rows([(_DOC, "indexed")])
        self.connect = AsyncMock(return_value=self.connection)
        self.pauses: list[float] = []

    def clock(self) -> float:
        return 12.0 + sum(self.pauses)

    async def step(self, seconds: float) -> None:
        self.pauses.append(seconds)

    async def test_distinct_files_commit_in_id_order_and_shared_documents_count_each_file(self) -> None:
        first, second, third = (f"feedface-0000-4000-8000-{i:012x}" for i in range(3))
        other = "cafefeed" * 8
        self.cursor.fetchall.side_effect = [[(_DOC, "indexed")], [(other, "indexed")], [(_DOC, "indexed")]]
        confirmed: tuple[tuple[str, FileStatus], ...] = tuple(
            (file_id, "settled") for file_id in (third, second, first, third)
        )
        result = await attachments.bind(self.record, _CHAT, confirmed, 2, _USER, connect=self.connect)
        self.assertEqual(result.doc_ids, tuple(sorted((_DOC, other))))
        self.assertEqual(result.counts, attachments.Counts(named=5, searched=3, unconfirmed=2))
        self.connect.assert_awaited_once_with(
            host=self.record.host, port=self.record.port, dbname=self.record.database_name,
            user=UPLOAD_ROLE, password=self.record.password_file.read_text().strip(), autocommit=True,
        )
        sql = "SELECT doc_id, state FROM public.session_bind(%s, %s, %s)"
        self.assertEqual(self.cursor.execute.await_args_list, [
            call(sql, (_CHAT, file_id, _USER)) for file_id in (first, second, third)
        ])
        self.connection.close.assert_awaited_once()
        for secret in (_CHAT, _USER, first, second, third, _DOC, other):
            self.assertNotIn(secret, repr(result))
            self.assertNotIn(secret, repr(result.counts))

    async def test_claimed_upload_leaves_the_other_indexed_document_searchable(self) -> None:
        usable = "feedface-0000-4000-8000-000000000002"
        confirmed: tuple[tuple[str, FileStatus], ...] = ((_FILE, "settled"), (usable, "settled"))
        self.cursor.fetchall.side_effect = [[(None, "unrecorded")], [(_DOC, "indexed")]]

        result = await attachments.bind(self.record, _CHAT, confirmed, 0, _USER, connect=self.connect)

        self.assertEqual(result.doc_ids, (_DOC,))
        self.assertEqual(result.counts, attachments.Counts(named=2, searched=1, unmapped=1))

    async def test_only_unrecorded_files_depend_on_frontend_status(self) -> None:
        cases: tuple[tuple[str, FileStatus, str], ...] = (
            ("unrecorded", "pending", "preparing"),
            ("unrecorded", "failed", "failed"),
            ("unrecorded", "settled", "unmapped"),
            ("processing", "failed", "preparing"),
            ("unread", "settled", "preparing"),
            ("failed", "pending", "failed"),
            ("room", "pending", "no_room"),
            ("indexed", "failed", "searched"),
        )
        for state, status, category in cases:
            with self.subTest(state=state, status=status):
                self.cursor.fetchall.return_value = [(None if state == "unrecorded" else _DOC, state)]
                result = await attachments.bind(self.record, _CHAT, ((_FILE, status),), 0, _USER, connect=self.connect)
                self.assertEqual(result.doc_ids, (_DOC,) if state == "indexed" else ())
                self.assertEqual(result.counts, attachments.Counts(named=1, **{category: 1}))
                self.cursor.execute.assert_awaited_once()
                self.connection.close.assert_awaited_once()
                self.cursor.reset_mock()
                self.connection.close.reset_mock()

    async def test_poll_only_distinct_pending_documents_and_credit_each_file_when_indexed(self) -> None:
        other = "cafefeed" * 8
        confirmed: tuple[tuple[str, FileStatus], ...] = tuple(
            (f"feedface-0000-4000-8000-{index:012x}", "settled") for index in range(3)
        )
        self.cursor.fetchall.side_effect = [
            [(_DOC, "pending")], [(other, "pending")], [(_DOC, "pending")],
            [(_DOC, "indexed"), (other, "pending")], [], [(other, "indexed")],
        ]
        with patch.object(asyncio, "wait", wraps=asyncio.wait) as wait:
            result = await attachments.bind(
                self.record, _CHAT, confirmed, 0, _USER, connect=self.connect, clock=self.clock, sleep=self.step,
            )
        assert wait.await_args is not None
        self.assertEqual(
            wait.await_args.kwargs["timeout"], attachments.RECORD_TIMEOUT_SECONDS + attachments.ATTACHMENT_WAIT_SECONDS,
        )
        self.assertEqual(self.pauses, [attachments.ATTACHMENT_POLL_INTERVAL_SECONDS] * 3)
        sql = "SELECT doc_id, state FROM public.session_binding_states(%s, %s)"
        self.assertEqual(self.cursor.execute.await_args_list, [
            *(call(attachments._BIND_SQL, (_CHAT, file_id, _USER)) for file_id, _ in confirmed),
            call(sql, (_CHAT, sorted((_DOC, other)))), call(sql, (_CHAT, [other])), call(sql, (_CHAT, [other])),
        ])
        self.assertEqual(result.doc_ids, tuple(sorted((_DOC, other))))
        self.assertEqual(result.counts, attachments.Counts(named=3, searched=3))
        self.connection.close.assert_awaited_once()

    async def test_pending_and_missing_rows_at_the_bound_are_preparing_after_the_final_poll(self) -> None:
        for rows in ([], [(_DOC, "pending")]):
            with self.subTest():
                self.cursor.reset_mock()
                self.pauses.clear()
                started = self.clock()
                self.cursor.fetchall.side_effect = chain([[(_DOC, "pending")]], repeat(rows))
                result = await attachments.bind(
                    self.record, _CHAT, _CONFIRMED, 0, _USER, connect=self.connect, clock=self.clock, sleep=self.step,
                )
                self.assertEqual(self.clock() - started, attachments.ATTACHMENT_WAIT_SECONDS)
                self.assertEqual(sum(self.pauses), attachments.ATTACHMENT_WAIT_SECONDS)
                # The bind itself, then one poll after every pause, the last at the bound.
                self.assertEqual(self.cursor.execute.await_count, len(self.pauses) + 1)
                self.assertEqual(result, attachments.BindResult((), attachments.Counts(named=1, preparing=1)))

    async def test_a_binding_indexed_by_the_poll_at_the_bound_is_searched(self) -> None:
        polls = round(attachments.ATTACHMENT_WAIT_SECONDS / attachments.ATTACHMENT_POLL_INTERVAL_SECONDS)
        self.cursor.fetchall.side_effect = chain(
            [[(_DOC, "pending")]], [[(_DOC, "pending")]] * (polls - 1), [[(_DOC, "indexed")]],
        )
        started = self.clock()
        result = await attachments.bind(
            self.record, _CHAT, _CONFIRMED, 0, _USER, connect=self.connect, clock=self.clock, sleep=self.step,
        )
        self.assertEqual(self.clock() - started, attachments.ATTACHMENT_WAIT_SECONDS)
        self.assertEqual(self.cursor.execute.await_count, polls + 1)
        self.assertEqual(result, attachments.BindResult((_DOC,), attachments.Counts(named=1, searched=1)))

    async def test_removing_stops_polling_without_granting_the_document(self) -> None:
        self.cursor.fetchall.side_effect = [[(_DOC, "pending")], [(_DOC, "removing")]]
        pause = AsyncMock()
        result = await attachments.bind(self.record, _CHAT, _CONFIRMED, 0, _USER, connect=self.connect, sleep=pause)
        self.assertEqual(result, attachments.BindResult((), attachments.Counts(named=1, preparing=1)))
        pause.assert_awaited_once()

    async def test_poll_refuses_foreign_duplicate_malformed_and_unknown_rows(self) -> None:
        invalid: tuple[object, ...] = (
            None, {}, [(_DOC,)], [[_DOC, "indexed"]], [(None, "pending")], [([], "indexed")],
            [("cafefeed" * 8, "indexed")], [(_DOC, "pending"), (_DOC, "indexed")],
            [(_DOC, "processing")], [(_DOC, None)], [(_DOC, [])], DataError("Fictitious malformed row"),
        )
        for reply in invalid:
            with self.subTest():
                self.connection.close.reset_mock()
                self.cursor.fetchall.side_effect = [[(_DOC, "pending")], reply]
                with self.assertRaises(TurnFailure) as raised:
                    await attachments.bind(self.record, _CHAT, _CONFIRMED, 0, _USER, connect=self.connect, sleep=AsyncMock())
                self.assertEqual((raised.exception.state, raised.exception.word), (State.RECORD_REPLY_INVALID, "attachments"))
                self.connection.close.assert_awaited_once()

    async def test_a_slow_poll_leaves_only_the_remaining_fraction_of_the_wait(self) -> None:
        async def delayed_rows() -> list[tuple[str, str]]:
            if self.cursor.fetchall.await_count == 2:
                self.pauses.append(attachments.ATTACHMENT_WAIT_SECONDS - 1.5 * attachments.ATTACHMENT_POLL_INTERVAL_SECONDS)
            return [(_DOC, "pending")]

        self.cursor.fetchall.side_effect = delayed_rows
        result = await attachments.bind(
            self.record, _CHAT, _CONFIRMED, 0, _USER, connect=self.connect, clock=self.clock, sleep=self.step,
        )
        self.assertEqual(self.pauses[-1], attachments.ATTACHMENT_POLL_INTERVAL_SECONDS / 2)
        self.assertEqual(sum(self.pauses), attachments.ATTACHMENT_WAIT_SECONDS)
        self.assertEqual(self.cursor.execute.await_count, 3)
        self.assertEqual(result.counts, attachments.Counts(named=1, preparing=1))

    def test_provenance_contains_only_the_seven_file_counts(self) -> None:
        counts = attachments.Counts(named=28, searched=2, preparing=3, unconfirmed=4, failed=5, unmapped=6, no_room=8)
        self.assertEqual(attachments.provenance_entry(counts), {
            "named": 28, "searched": 2, "preparing": 3, "unconfirmed": 4, "failed": 5, "unmapped": 6, "no_room": 8,
        })

    async def test_no_confirmed_file_needs_no_record_or_connection(self) -> None:
        for count in (0, 3):
            result = await attachments.bind(None, _CHAT, (), count, _USER, connect=self.connect)
            self.assertEqual(result, attachments.BindResult((), attachments.Counts(named=count, unconfirmed=count)))
        self.connect.assert_not_awaited()

    async def assert_failure(self, state: State, *, timeout: float = 1) -> None:
        with self.assertRaises(TurnFailure) as raised:
            await attachments.bind(self.record, _CHAT, _CONFIRMED, 0, _USER, connect=self.connect, timeout=timeout)
        failure = raised.exception
        self.assertEqual((failure.state, failure.word), (state, "attachments"))
        for secret in (_USER, _CHAT, _FILE, _DOC):
            self.assertNotIn(secret, repr(failure))
            self.assertNotIn(secret, str(failure.to_body()))

    async def test_bad_rows_refuse_and_close_without_returning_partial_grants(self) -> None:
        invalid: tuple[object, ...] = (
            None, [], [(_DOC, "indexed")] * 2, [[_DOC, "indexed"]], [(_DOC,)], [(_DOC, "indexed", None)],
            [(None, "pending")], [(_DOC, "unrecorded")], [(_DOC, "ready")], [(_DOC, [])], [(_DOC, None)],
            [(True, "indexed")], [(_DOC.upper(), "indexed")], [(_DOC[:-1], "indexed")], [(_DOC + "\n", "indexed")],
        )
        for reply in invalid:
            with self.subTest():
                self.cursor.fetchall.return_value = reply
                await self.assert_failure(State.RECORD_REPLY_INVALID)
                self.connection.close.assert_awaited_once()
                self.connection.close.reset_mock()
        self.cursor.fetchall.side_effect = DataError(_FILE)
        await self.assert_failure(State.RECORD_REPLY_INVALID)
        self.connection.close.assert_awaited_once()

    async def test_a_later_invalid_reply_refuses_the_turn_even_after_an_indexed_file(self) -> None:
        self.cursor.fetchall.side_effect = [[(_DOC, "indexed")], [(None, "indexed")]]
        with self.assertRaises(TurnFailure) as raised:
            await attachments.bind(
                self.record, _CHAT, (*_CONFIRMED, ("feedface-0000-4000-8000-000000000002", "settled")),
                0, _USER, connect=self.connect,
            )
        self.assertEqual((raised.exception.state, raised.exception.word), (State.RECORD_REPLY_INVALID, "attachments"))
        self.connection.close.assert_awaited_once()

    async def test_close_failure_keeps_the_driver_message_out_of_the_refusal(self) -> None:
        self.connection.close.side_effect = OperationalError(_FILE)
        await self.assert_failure(State.RECORD_UNAVAILABLE)
        self.connection.close.assert_awaited_once()

    async def test_missing_coordinates_or_unreadable_password_refuse_before_connect(self) -> None:
        with self.assertRaises(TurnFailure) as raised:
            await attachments.bind(None, _CHAT, _CONFIRMED, 0, _USER, connect=self.connect)
        self.assertEqual((raised.exception.state, raised.exception.word), (State.RECORD_UNAVAILABLE, "attachments"))
        self.record.password_file.write_text("  \n", encoding="utf-8")
        await self.assert_failure(State.RECORD_UNAVAILABLE)
        self.record.password_file.unlink()
        await self.assert_failure(State.RECORD_UNAVAILABLE)
        self.connect.assert_not_awaited()

    async def test_driver_failures_and_deadlines_close_every_open_connection_without_retry(self) -> None:
        async def stall(*args: object, **kwargs: object) -> None:
            await asyncio.Future()

        for operation in (self.connect, self.cursor.execute, self.cursor.fetchall):
            for error, expected in ((OperationalError(_FILE), State.RECORD_UNAVAILABLE), (stall, State.RETRIEVAL_TIMEOUT)):
                with self.subTest(state=expected):
                    operation.reset_mock()
                    self.connection.close.reset_mock()
                    operation.side_effect = error
                    with patch.object(attachments, "ATTACHMENT_WAIT_SECONDS", 0.0):
                        await self.assert_failure(expected, timeout=0 if error is stall else 1)
                    operation.assert_awaited_once()
                    self.assertEqual(self.connection.close.await_count, int(operation is not self.connect))
                    operation.side_effect = None

    async def test_disconnect_shields_close_before_joining_the_blocked_driver(self) -> None:
        started, closed, joined = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def stall(*args: object) -> None:
            started.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.wait_for(closed.wait(), timeout=1)
                joined.set()

        async def close() -> None:
            await asyncio.sleep(0)
            closed.set()

        self.cursor.execute.side_effect = stall
        self.connection.close.side_effect = close
        async with anyio.create_task_group() as group:
            group.start_soon(partial(attachments.bind, self.record, _CHAT, _CONFIRMED, 0, _USER, connect=self.connect))
            await started.wait()
            group.cancel_scope.cancel()
        self.connection.close.assert_awaited_once()
        self.assertTrue(joined.is_set())
