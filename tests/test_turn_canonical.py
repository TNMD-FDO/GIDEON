"""Canonical span reads, refusal states, and connection cleanup."""

import asyncio
import tempfile
import unittest
from dataclasses import replace
from functools import partial
from hashlib import sha256
from pathlib import Path
from threading import Event, get_ident
from unittest.mock import AsyncMock

import anyio
from psycopg import DataError, OperationalError
from test_turn_citation import fictitious_hit
from test_turn_generation import record_with_rows

from gideon.api.settings import RecordCoordinates
from gideon.host.cas import get, object_path
from gideon.host.report import Problem
from gideon.host.sysio import PathLike, ReadBytesHost, RealHost
from gideon.turn.canonical import read_canonical
from gideon.turn.citation import CanonicalSpan, render_citation
from gideon.turn.states import State, TurnFailure

_FIRST_TEXT = "Fictitious café excerpt"
_SECOND_TEXT = "Fictitious résumé excerpt"
_OTHER_TEXT = "Fictitious harbor excerpt"
_DOCUMENT_TEXT = f"⚖ Préface. {_FIRST_TEXT}.\n{_SECOND_TEXT}"
_DIAGNOSTIC = "Fictitious private record diagnostics"
_CHUNKS_QUERY = (
    "SELECT c.chunk_id, c.doc_id, c.char_start, c.char_end, c.content_hash, d.canonical_text_sha256 "
    "FROM public.chunks AS c JOIN public.documents AS d ON d.doc_id = c.doc_id "
    "WHERE c.chunk_id = ANY(%s)"
)


class TurnCanonical(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        password = root / "password"
        password.write_text("fixture-record-password\n", encoding="utf-8")
        self.record = RecordCoordinates("record.example.invalid", 6543, "fixture-db", "fixture-reader", password)
        self.cas_root = root / "cas"
        self.cas_root.mkdir()
        self.connection, self.cursor = record_with_rows(())
        self.connect = AsyncMock(return_value=self.connection)
        self.hit = fictitious_hit()
        self.request = ((self.hit.chunk_id, self.hit.doc_id),)
        self.doc_hash = self.store(_DOCUMENT_TEXT.encode("utf-8"))
        self.row = self.chunk_row(self.hit.chunk_id, self.hit.doc_id, _DOCUMENT_TEXT, _FIRST_TEXT, self.doc_hash)
        self.cursor.fetchall.return_value = [self.row]

    def store(self, data: bytes) -> str:
        name = sha256(data).hexdigest()
        path = object_path(name, self.cas_root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return name

    @staticmethod
    def chunk_row(chunk_id: str, doc_id: str, document: str, text: str, doc_hash: str) -> tuple[str, str, int, int, str, str]:
        start = document.index(text)
        return chunk_id, doc_id, start, start + len(text), sha256(text.encode("utf-8")).hexdigest(), doc_hash

    def assert_refusal(self, failure: TurnFailure, state: State) -> None:
        error = failure.to_body()["error"]
        self.assertEqual((failure.state, failure.word, error["code"], error["param"]),
                         (state, "canonical", state.value, "canonical"))
        for diagnostic in (repr(failure), str(failure), repr(error)):
            for value in (_DIAGNOSTIC, _FIRST_TEXT, self.row[4], self.doc_hash):
                self.assertNotIn(value, diagnostic)
        self.assertIsNone(failure.__cause__)

    async def test_one_statement_returns_code_point_spans_and_reads_each_document_off_loop(self) -> None:
        second = self.chunk_row("fixture-footnote", self.hit.doc_id, _DOCUMENT_TEXT, _SECOND_TEXT, self.doc_hash)
        other_hash = self.store(_OTHER_TEXT.encode("utf-8"))
        other = self.chunk_row("fixture-harbor-chunk", "fixture-harbor-opinion", _OTHER_TEXT, _OTHER_TEXT, other_hash)
        self.cursor.fetchall.return_value = [second, other, self.row]
        requested = (*self.request, second[:2], other[:2])
        loop_thread = get_ident()
        reads: list[tuple[str, PathLike, int, ReadBytesHost]] = []

        def read_object(host: ReadBytesHost, name: str, *, root: PathLike) -> bytes | Problem:
            reads.append((name, root, get_ident(), host))
            return get(host, name, root=root)

        spans = await read_canonical(self.record, iter(requested), self.cas_root, connect=self.connect, read_object=read_object)

        self.assertEqual(spans, {
            row[0]: CanonicalSpan(*row[:4], text)
            for row, text in ((self.row, _FIRST_TEXT), (second, _SECOND_TEXT), (other, _OTHER_TEXT))
        })
        self.assertCountEqual([name for name, _, _, _ in reads], [self.doc_hash, other_hash])
        for _, root, thread, host in reads:
            self.assertEqual(root, self.cas_root)
            self.assertNotEqual(thread, loop_thread)
            self.assertIsInstance(host, RealHost)
        self.connect.assert_awaited_once_with(
            host=self.record.host, port=self.record.port, dbname=self.record.database_name,
            user=self.record.role, password=self.record.password_file.read_text(encoding="utf-8").strip(), autocommit=True,
        )
        self.cursor.execute.assert_awaited_once_with(_CHUNKS_QUERY, ([chunk for chunk, _ in requested],))
        self.cursor.fetchall.assert_awaited_once()
        self.connection.close.assert_awaited_once()

    async def test_span_and_hit_reprs_keep_only_public_facts(self) -> None:
        spans = await read_canonical(self.record, self.request, self.cas_root, connect=self.connect)
        span = spans[self.hit.chunk_id]
        hit = replace(self.hit, span=span)
        self.assertIsNone(self.hit.span)
        self.assertEqual(render_citation(hit), render_citation(self.hit))
        self.assertEqual(repr(hit), repr(self.hit))
        for value in (_FIRST_TEXT, self.doc_hash, self.row[4], "char_start=", "char_end="):
            self.assertNotIn(value, repr(span))

    async def test_missing_duplicate_extra_and_malformed_rows_are_invalid(self) -> None:
        row = self.row
        for rows in (
            [], [row, row], [row, ("fixture-extra-chunk", *row[1:])], [row[:-1]],
            [(row[0], "fixture-other-document", *row[2:])], [(123, *row[1:])],
            [(row[0], None, *row[2:])], [(*row[:2], True, *row[3:])], [(*row[:3], None, *row[4:])],
            [(*row[:4], None, row[5])], [(*row[:5], None)],
        ):
            with self.subTest(rows=rows):
                self.cursor.fetchall.return_value = rows
                self.connection.close.reset_mock()
                with self.assertRaises(TurnFailure) as caught:
                    await read_canonical(self.record, self.request, self.cas_root, connect=self.connect)
                self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID)
                self.connection.close.assert_awaited_once()

    async def test_bad_offsets_slice_hash_and_utf8_are_invalid(self) -> None:
        chunk, doc, start, end, content_hash, canonical_hash = self.row
        invalid_utf8 = self.store(b"Fictitious invalid text: \xff")
        wrong_slice_hash = sha256(_SECOND_TEXT.encode("utf-8")).hexdigest()
        for row in (
            (chunk, doc, -1, end, content_hash, canonical_hash),
            (chunk, doc, start, start, content_hash, canonical_hash),
            (chunk, doc, start, len(_DOCUMENT_TEXT) + 1, content_hash, canonical_hash),
            (chunk, doc, start, end, wrong_slice_hash, canonical_hash),
            (chunk, doc, start, end, content_hash, invalid_utf8),
        ):
            with self.subTest(row=row):
                self.cursor.fetchall.return_value = [row]
                self.connection.close.reset_mock()
                with self.assertRaises(TurnFailure) as caught:
                    await read_canonical(self.record, self.request, self.cas_root, connect=self.connect)
                self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID)
                self.connection.close.assert_awaited_once()

    async def test_store_refusals_are_unavailable_without_object_diagnostics(self) -> None:
        path = object_path(self.doc_hash, self.cas_root)
        path.unlink()
        for condition in ("absent", "corrupt", "unreadable"):
            with self.subTest(condition=condition):
                if condition == "corrupt":
                    path.write_text(_DIAGNOSTIC, encoding="utf-8")
                if condition == "unreadable":
                    path.unlink()
                    path.mkdir()
                self.connection.close.reset_mock()
                with self.assertNoLogs("gideon.turn.canonical", level="DEBUG"), self.assertRaises(TurnFailure) as caught:
                    await read_canonical(self.record, self.request, self.cas_root, connect=self.connect)
                self.assert_refusal(caught.exception, State.RECORD_UNAVAILABLE)
                self.connection.close.assert_awaited_once()

    async def test_driver_errors_map_to_content_free_refusals(self) -> None:
        for operation, error, state in (
            (self.connect, OperationalError, State.RECORD_UNAVAILABLE),
            (self.cursor.execute, OperationalError, State.RECORD_UNAVAILABLE),
            (self.cursor.fetchall, OperationalError, State.RECORD_UNAVAILABLE),
            (self.cursor.fetchall, DataError, State.RECORD_REPLY_INVALID),
        ):
            with self.subTest(operation=operation, error=error):
                self.connection.close.reset_mock()
                operation.side_effect = error(_DIAGNOSTIC)
                with self.assertRaises(TurnFailure) as caught:
                    await read_canonical(self.record, self.request, self.cas_root, connect=self.connect)
                self.assert_refusal(caught.exception, state)
                self.assertEqual(self.connection.close.await_count, int(operation is not self.connect))
                operation.side_effect = None

    async def test_unavailable_password_refuses_before_connect(self) -> None:
        self.record.password_file.write_text(" \n", encoding="utf-8")
        for condition in ("empty", "absent"):
            with self.subTest(condition=condition):
                if condition == "absent":
                    self.record.password_file.unlink()
                with self.assertRaises(TurnFailure) as caught:
                    await read_canonical(self.record, self.request, self.cas_root, connect=self.connect)
                self.assert_refusal(caught.exception, State.RECORD_UNAVAILABLE)
        self.connect.assert_not_awaited()

    async def test_deadline_covers_connection_and_query(self) -> None:
        cancelled: list[bool] = []

        async def stall(*args: object, **kwargs: object) -> None:
            try:
                await asyncio.Future()
            finally:
                cancelled.append(self.connection.close.await_count == 1)

        for operation in (self.connect, self.cursor.execute):
            with self.subTest(operation=operation):
                self.connection.close.reset_mock()
                operation.side_effect = stall
                with self.assertRaises(TurnFailure) as caught:
                    await read_canonical(self.record, self.request, self.cas_root, connect=self.connect, timeout=0)
                self.assert_refusal(caught.exception, State.RETRIEVAL_TIMEOUT)
                connected = operation is self.cursor.execute
                self.assertEqual(cancelled.pop(), connected)
                self.assertEqual(self.connection.close.await_count, int(connected))
                operation.side_effect = None

    async def test_deadline_covers_a_running_store_read(self) -> None:
        loop = asyncio.get_running_loop()
        reading, finished = asyncio.Event(), asyncio.Event()
        release = Event()

        def stall(host: ReadBytesHost, name: str, *, root: PathLike) -> bytes | Problem:
            loop.call_soon_threadsafe(reading.set)
            try:
                release.wait(3)
                return get(host, name, root=root)
            finally:
                loop.call_soon_threadsafe(finished.set)

        try:
            with self.assertRaises(TurnFailure) as caught:
                await read_canonical(self.record, self.request, self.cas_root, connect=self.connect, read_object=stall, timeout=0.25)
            self.assert_refusal(caught.exception, State.RETRIEVAL_TIMEOUT)
            self.connection.close.assert_awaited_once()
            self.assertTrue(reading.is_set())
            self.assertFalse(finished.is_set())
        finally:
            release.set()
            if reading.is_set():
                await asyncio.wait_for(finished.wait(), timeout=2)

    async def test_disconnect_closes_before_waiting_for_the_driver(self) -> None:
        reading, closed, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def stall(*args: object) -> None:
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
            group.start_soon(partial(read_canonical, self.record, self.request, self.cas_root, connect=self.connect))
            await asyncio.wait_for(reading.wait(), timeout=1)
            group.cancel_scope.cancel()

        self.connection.close.assert_awaited_once()
        self.assertTrue(cancelled.is_set())
