"""Matter document figures and whole bindings as of one read."""

import ast
import asyncio
import sys
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import psycopg
from test_host_import_boundary import (
    absolute_targets,
    iter_imports,
    resolve_internal,
    runtime_imports,
)
from test_turn_generation import record_with_rows

from gideon.api.settings import RecordCoordinates
from gideon.turn import readycount
from gideon.turn.states import State, TurnFailure

KB = "fixture-meadow"
DOC = "ac" * 32
NAME = "Invented orchard.zip"
BEGIN = "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"


class ReadyRecord:
    """Serve complete bindings except for the pairs still processing at BEGIN."""

    def __init__(self) -> None:
        self.counts: list[tuple[object, ...]] | None = None
        self.failed: list[tuple[object, ...]] = []
        self.processing: set[tuple[str, str]] = set()
        self.asked: list[set[tuple[str, str]]] = []
        self.grants: list[str] = []
        self.connections: list[MagicMock] = []
        self.error: Exception | None = None

    def snapshot(self) -> tuple[MagicMock, AsyncMock]:
        connection, cursor = record_with_rows(())
        self.connections.append(connection)
        pending: set[tuple[str, str]] = set()

        async def execute(sql: str, params: tuple[Any, ...] = ()) -> None:
            if sql == BEGIN:
                pending.update(self.processing)
                return
            if self.error:
                raise self.error
            if "matter_document_counts" in sql:
                self.grants = params[0]
                cursor.fetchall.return_value = self.counts if self.counts is not None else [
                    (key, 1, 0, 0) for key in [*self.grants, None]
                ]
            elif "matter_failed_documents" in sql:
                cursor.fetchall.return_value = self.failed
            elif "matter_whole_documents" in sql:
                pairs = set(zip(*params, strict=True))
                self.asked.append(pairs)
                cursor.fetchall.return_value = list(pairs - pending)
            else:
                raise AssertionError(sql)

        cursor.execute.side_effect = execute
        return connection, cursor


class ReadyCount(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        secret = Path(self.enterContext(tempfile.TemporaryDirectory())) / "secret"
        secret.write_text("fixture-secret", encoding="utf-8")
        self.record = RecordCoordinates("record.example.invalid", 5432, "fixture-db", "fixture-reader", secret)
        self.data = ReadyRecord()
        self.connection, self.cursor = self.data.snapshot()
        self.connect = AsyncMock(return_value=self.connection)

    async def test_one_snapshot_across_counts_names_and_repeated_checks(self) -> None:
        other = "fixture-copse"
        self.data.counts = [(KB, 1, 2, 3), (other, 1, 0, 0), (None, 1, 2, 4)]
        self.data.failed = [
            (kb, DOC, NAME, True, {"encrypted": 2}) for kb in (KB, None)
        ] + [(KB, "b" * 64, None, False, {"damaged": 1}), (None, "b" * 64, None, False, {"damaged": 1}),
             (None, None, None, None, {"damaged": 1})]
        async with readycount.opened(self.record, [other, KB, KB, "session:invented"], 2,
                                     connect=self.connect) as read:
            self.assertEqual(self.cursor.execute.await_args_list[0].args, (BEGIN,))
            self.assertEqual(self.data.grants, sorted([KB, other]))
            self.assertEqual(read.facts.by_kb[KB].counts, readycount.Counts(1, 2, 3))
            self.assertEqual(read.facts.by_kb[other].counts, readycount.Counts(1, 0, 0))
            self.assertEqual(read.facts.all.counts.total, 7)
            self.assertEqual(read.facts.provenance(), {
                KB: {"ready": 1, "processing": 2, "failed": 3, "total": 6},
                other: {"ready": 1, "processing": 0, "failed": 0, "total": 1},
            })
            self.assertEqual(read.facts.by_kb[KB].failed[1].name, "Matter document")
            self.assertEqual(read.facts.all.failed, (readycount.FailedEntry(NAME, True, {"encrypted": 2}),
                                                        readycount.FailedEntry("Matter document", False, {"damaged": 1})))
            self.assertEqual(read.facts.all.failed_more, {"damaged": 1})
            self.assertNotIn(NAME, repr(read))
            self.assertNotIn(KB, repr(read))
            for pair in ((KB, DOC), (other, DOC)):
                self.assertEqual(await read.whole([pair, pair]), {pair})
                self.connection.close.assert_not_awaited()
            self.assertEqual(await read.whole([]), set())
            self.assertEqual(self.data.asked, [{(KB, DOC)}, {(other, DOC)}])
        self.connect.assert_awaited_once()
        self.connection.close.assert_awaited_once()
        self.assertEqual(sum(call.args == (BEGIN,) for call in self.cursor.execute.await_args_list), 1)
        self.assertEqual(len(self.data.connections), 1)

    def test_the_driver_is_deferred_and_imports_stay_within_the_turn_service(self) -> None:
        assert readycount.__file__ is not None
        path = Path(readycount.__file__)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        allowed = {
            "gideon.api.settings", "gideon.turn", "gideon.turn.citation", "gideon.turn.notice",
            "gideon.turn.generation", "gideon.turn.states",
        }
        for node in iter_imports(tree, module_level_only=False):
            for target in absolute_targets(node, path):
                with self.subTest(target=target):
                    root = target.partition(".")[0]
                    if root == "gideon":
                        if resolve_internal(target) is not None:
                            self.assertIn(target, allowed)
                    else:
                        self.assertIn(root, sys.stdlib_module_names | {"anyio", "psycopg"})
        eager = {target.partition(".")[0] for node in runtime_imports(tree) for target in absolute_targets(node, path)}
        self.assertNotIn("psycopg", eager)

    async def test_a_failure_at_close_is_a_record_refusal(self) -> None:
        self.connection.close.side_effect = psycopg.OperationalError(NAME)
        with self.assertRaises(TurnFailure) as raised:
            async with readycount.opened(self.record, [KB], 1, connect=self.connect) as read:
                self.assertEqual(read.facts.all.counts, readycount.Counts(1, 0, 0))
        self.assertEqual((raised.exception.state, raised.exception.word), (State.RECORD_UNAVAILABLE, "ready_count"))
        self.assertNotIn(NAME, repr(raised.exception.to_body()))
        self.connection.close.assert_awaited_once()

    async def test_a_stalled_whole_read_closes_and_reports_the_stage(self) -> None:
        async with readycount.opened(self.record, [KB], 1, connect=self.connect, timeout=0.2) as read:
            self.cursor.fetchall.side_effect = asyncio.Event().wait
            with self.assertRaises(TurnFailure) as raised:
                await read.whole([(KB, DOC)])
            self.assertEqual((raised.exception.state, raised.exception.word), (State.RETRIEVAL_TIMEOUT, "ready_count"))
            self.connection.close.assert_awaited_once()
        self.connection.close.assert_awaited_once()

    async def test_name_is_display_safe_and_private(self) -> None:
        self.data.counts = [(key, 0, 0, 1) for key in (KB, None)]
        self.data.failed = [(key, DOC, "Orchard [3] |  Notes", False, {"empty": 1}) for key in (KB, None)]
        async with readycount.opened(self.record, [KB], 1, connect=self.connect) as read:
            group = read.facts.all
            self.assertEqual(group.failed[0].name, "Orchard (3) / Notes")
            self.assertEqual(group.failed_more, {})
            self.assertEqual(group, read.facts.by_kb[KB])
            self.assertNotIn("Orchard", repr(group))

    async def test_invalid_rows_refuse_and_release_the_snapshot(self) -> None:
        valid = (KB, 0, 0, 1)
        union = (None, 0, 0, 0)
        entry = (KB, DOC, NAME, False, {"empty": 1})
        await self.invalid([valid], [entry])
        await self.invalid([valid, valid, union], [entry])
        await self.invalid([(KB, 0, 0, 0), union], [entry])
        for row in ((KB,), ("other", 0, 0, 0), (KB, -1, 0, 0), (KB, 0, False, 0), (KB, 0, 0, "1"), union):
            await self.invalid([row, union], [])
        await self.invalid([union], [])
        for failures in (
            [], [entry[:4]], [entry, entry], [("foreign", *entry[1:])], [(KB, "bad", *entry[2:])],
            [(KB, DOC, " ", False, {"empty": 1})], [(KB, DOC, NAME, 0, {"empty": 1})],
            [(KB, None, None, None, {"empty": 1})], [entry, (KB, None, NAME, None, {"empty": 1})],
            [(KB, DOC, NAME, False, reasons) for reasons in ({"empty": 1}, {"damaged": 1})],
        ):
            await self.invalid([valid, union], failures)
        await self.invalid([(KB, 0, 0, 2), union], [entry, entry])
        await self.invalid([(KB, 0, 0, 2), union], [entry, (KB, "d" * 64, NAME, False, {"empty": 1})])
        reasons: object
        for reasons in ({}, [], {"empty": 0}, {"empty": True}, {"empty": 2}, {"no-text": 1},
                        {"illegible": 1}, {"invented": 1}, {"encrypted": -2}):
            await self.invalid([valid, union], [(*entry[:4], reasons)])

    async def invalid(self, counts: list[tuple[object, ...]], failed: Sequence[tuple[object, ...]]) -> None:
        self.data.counts, self.data.failed = counts, list(failed)
        connection, _ = self.data.snapshot()
        with self.subTest(counts=counts, failed=failed), self.assertRaises(TurnFailure) as raised:
            async with readycount.opened(self.record, [KB], 1, connect=AsyncMock(return_value=connection)):
                self.fail("accepted invalid figures")
        self.assertEqual((raised.exception.state, raised.exception.word), (State.RECORD_REPLY_INVALID, "ready_count"))
        self.assertNotIn(NAME, str(raised.exception))
        connection.close.assert_awaited_once()

    async def test_whole_refuses_a_foreign_grant_or_an_unasked_duplicate_or_malformed_reply(self) -> None:
        async with readycount.opened(self.record, [KB], 1, connect=self.connect) as read:
            with self.assertRaises(TurnFailure) as denied:
                await read.whole([("other", DOC)])
            self.assertEqual((denied.exception.state, denied.exception.word), (State.RECORD_REPLY_INVALID, "ready_count"))
            self.assertEqual(self.data.asked, [])
            for rows in ([(KB, "b" * 64)], [(KB, DOC)] * 2, [(KB,)], [("other", DOC)], [([KB], DOC)]):
                self.cursor.fetchall.side_effect = [rows]
                with self.subTest(rows=rows), self.assertRaises(TurnFailure) as failure:
                    await read.whole([(KB, DOC)])
                self.assertEqual((failure.exception.state, failure.exception.word), (State.RECORD_REPLY_INVALID, "ready_count"))
        self.connection.close.assert_awaited_once()

    async def test_deadline_cancels_a_connect_that_never_returns(self) -> None:
        stopped = asyncio.Event()

        async def stall(**_: object) -> None:
            try:
                await asyncio.Future[None]()
            finally:
                stopped.set()

        with self.assertRaises(TurnFailure) as raised:
            async with readycount.opened(self.record, [KB], 1, connect=AsyncMock(side_effect=stall), timeout=0):
                self.fail("opened a stalled connection")
        self.assertEqual((raised.exception.state, raised.exception.word), (State.RETRIEVAL_TIMEOUT, "ready_count"))
        self.assertTrue(stopped.is_set())

    async def test_invalid_limit_and_missing_credentials_do_not_connect(self) -> None:
        with self.assertRaises(ValueError):
            async with readycount.opened(self.record, [KB], 0, connect=self.connect):
                self.fail("accepted a zero limit")
        self.record.password_file.write_text(" ", encoding="utf-8")
        for record in (None, self.record):
            with self.assertRaises(TurnFailure) as raised:
                async with readycount.opened(record, [KB], 1, connect=self.connect):
                    self.fail("opened without credentials")
            self.assertEqual((raised.exception.state, raised.exception.word), (State.RECORD_UNAVAILABLE, "ready_count"))
        self.connect.assert_not_called()

    async def test_record_failures_keep_only_the_stage_and_state(self) -> None:
        for error, state in ((psycopg.DataError(NAME), State.RECORD_REPLY_INVALID),
                             (psycopg.OperationalError(NAME), State.RECORD_UNAVAILABLE),
                             (OSError(NAME), State.RECORD_UNAVAILABLE)):
            self.data.error = error
            connection, _ = self.data.snapshot()
            with self.subTest(error=error), self.assertRaises(TurnFailure) as raised:
                async with readycount.opened(self.record, [KB], 2, connect=AsyncMock(return_value=connection)):
                    self.fail("accepted a failed read")
            self.assertEqual((raised.exception.state, raised.exception.word), (state, "ready_count"))
            self.assertNotIn(NAME, repr(raised.exception.to_body()))
            connection.close.assert_awaited_once()

    async def test_hangup_releases_the_record(self) -> None:
        async def search() -> None:
            async with readycount.opened(self.record, [KB], 1, connect=self.connect):
                raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await search()
        self.connect.assert_awaited_once()
        self.connection.close.assert_awaited_once()
