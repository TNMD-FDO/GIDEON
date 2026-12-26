"""Both container upload passes over a fake record and store."""

import hashlib
import sqlite3
import tempfile
import unittest
from collections.abc import Iterable
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from test_worker_upload import JOB_ID, FakeRecord

from gideon.host import cas
from gideon.host.report import Problem
from gideon.host.sysio import RealHost
from gideon.parse import limits
from gideon.parse.members import MemberWriter
from gideon.worker import documents, members, room, upload

# The paths, container bytes and member data are invented.
_PATH = "Invented café/PRIVATE_SENTINEL.txt"
_TEXT = b"Invented member content.\n" * 8000
_INNER = b"Invented container."
_SHA256 = hashlib.sha256(b"Invented outer archive.").hexdigest()
_DOC_ID = upload.document_id(_SHA256)


def _wire() -> bytes:
    output = BytesIO()
    writer = MemberWriter(output, 1_000_000)
    writer.carry(_PATH, "text", BytesIO(_TEXT))
    writer.refuse("empty.txt", "empty")
    writer.refuse(None, "path")
    writer.carry("inside.zip", "zip", BytesIO(_INNER))
    writer.finish(3)
    return output.getvalue()


class MemberRecord(FakeRecord):
    def __init__(self) -> None:
        super().__init__()
        self.replies: list[tuple[Any, ...]] = []
        self.seal: list[tuple[Any, ...]] = [("sealed",)]

    def _run(
        self, statements: tuple[tuple[str, tuple[object, ...]], ...], *, read: bool = False,
    ) -> list[tuple[Any, ...]]:
        statement, args = statements[0]
        if statement in {members.MEMBER_PUT_SQL, members.MEMBER_SEAL_SQL}:
            self.transactions.append(statements)
            if not read:
                raise AssertionError
            if statement == members.MEMBER_SEAL_SQL:
                return self.seal
            if self.replies:
                return [self.replies.pop(0)]
            if args[4] is not None:
                return [(None, "failed", args[4], None, None)]
            return [(upload.document_id(str(args[3])), "opened", None, None, None)]
        return super()._run(statements, read=read)

    def calls(self, sql: str) -> list[tuple[object, ...]]:
        return [args for transaction in self.transactions for query, args in transaction if query == sql]


class FirstPass(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.objects: dict[str, bytes] = {}
        self.record = MemberRecord()
        self.wire = _wire()
        self.blocks: list[int] = []

    def put(self, host: RealHost, data: bytes, *, root: Path) -> str:
        self.assertEqual(root, self.root)
        digest = hashlib.sha256(data).hexdigest()
        self.objects[digest] = data
        return digest

    def stream(self, host: RealHost, pieces: Iterable[bytes], limit: int, *, root: Path) -> str:
        self.assertEqual(limit, limits.MEMBER_SIZE_BYTES)
        self.assertIs(iter(pieces), pieces)
        data = bytearray()
        for block in pieces:
            self.blocks.append(len(block))
            data.extend(block)
        return self.put(host, bytes(data), root=root)

    def run_upload(self, depth: int = 1) -> str:
        def parse(sockets: tuple[Path, ...], client: Path, reader: str, source: object,
                  destination: Path, **kwargs: Any) -> None:
            destination.write_bytes({"filetype": b"zip", "zip": self.wire}[reader])

        with (
            patch.object(cas, "get", return_value=b"Invented outer archive."),
            patch.object(cas, "make_staging_directory", return_value=self.root),
            patch.object(cas, "put_stream", side_effect=self.stream),
            patch.object(cas, "put", side_effect=self.put),
            self.assertLogs("gideon.worker", level="INFO") as logs,
        ):
            upload.ingest(
                self.root, (), self.root, _DOC_ID, _SHA256, JOB_ID, self.record,
                depth=depth, parse_call=Mock(side_effect=parse),
            )
        self.assertTrue(self.record.closed)
        self.assertEqual(list(self.root.iterdir()), [])
        for line in logs.output:
            self.assertNotIn(_PATH, line)
            self.assertNotIn("Invented member content", line)
        return logs.output[0]

    def test_stream_links_and_manifest_in_order(self) -> None:
        text = hashlib.sha256(_TEXT).hexdigest()
        inner = hashlib.sha256(_INNER).hexdigest()
        self.record.replies = [(upload.document_id(text), "processing", None, None, None)]
        log = self.run_upload()
        self.assertIn("members=4 carried=2 joined=1", log)
        self.assertIn("directories=3", log)
        self.assertIn("'empty': 1", log)
        self.assertIn("'path': 1", log)
        self.assertGreater(len(self.blocks), 2)
        self.assertEqual(self.objects[text], _TEXT)
        self.assertEqual(self.objects[inner], _INNER)
        self.assertEqual(self.record.calls(members.MEMBER_PUT_SQL), [
            (_DOC_ID, JOB_ID, 0, text, None, 2),
            (_DOC_ID, JOB_ID, 1, None, "empty", 2),
            (_DOC_ID, JOB_ID, 2, None, "path", 2),
            (_DOC_ID, JOB_ID, 3, inner, None, 2),
        ])
        manifest = f"{_PATH}\nempty.txt\n\ninside.zip\n".encode()
        name = hashlib.sha256(manifest).hexdigest()
        self.assertEqual(self.objects[name], manifest)
        self.assertEqual(self.record.calls(members.MEMBER_SEAL_SQL), [(_DOC_ID, JOB_ID, 4, name, _SHA256)])
        self.assertFalse(self.record.calls(upload.FINISH_READY_SQL))
        self.assertFalse(self.record.calls(upload.RESERVE_SQL))

    def test_only_nested_containers_stop_at_the_bound(self) -> None:
        for depth in range(1, limits.NESTING_DEPTH + 1):
            with self.subTest(depth=depth):
                self.record = MemberRecord()
                self.objects.clear()
                self.run_upload(depth)
                calls = self.record.calls(members.MEMBER_PUT_SQL)
                self.assertEqual(calls[0][3:], (hashlib.sha256(_TEXT).hexdigest(), None, depth + 1))
                self.assertIn(_TEXT, self.objects.values())
                if depth + 1 >= limits.NESTING_DEPTH:
                    self.assertEqual(calls[3][3:], (None, "nesting", depth + 1))
                    self.assertNotIn(_INNER, self.objects.values())
                else:
                    self.assertEqual(calls[3][3:], (hashlib.sha256(_INNER).hexdigest(), None, depth + 1))
                    self.assertIn(_INNER, self.objects.values())

    def test_skip_stops_before_the_manifest(self) -> None:
        self.record.replies = [(None, "skip", None, None, None)]
        self.run_upload()
        self.assertEqual(len(self.record.calls(members.MEMBER_PUT_SQL)), 1)
        self.assertFalse(self.record.calls(members.MEMBER_SEAL_SQL))
        self.assertFalse(self.record.calls(upload.FINISH_FAILED_SQL))
        self.assertEqual(list(self.objects.values()), [_TEXT])

    def test_rerun_replaces_the_same_links(self) -> None:
        self.run_upload()
        original = self.record.transactions
        self.record = MemberRecord()
        self.run_upload()
        self.assertEqual(self.record.transactions, original)

    def test_bad_wire_and_bad_record_interrupt_without_sealing(self) -> None:
        for wire, replies in ((_wire()[:-1], []), (_wire(), [("invented",)]),
                              (_wire(), [(None, "invented", None, None, None)])):
            self.record = MemberRecord()
            self.record.replies = replies
            self.wire = wire
            self.run_upload()
            self.assertEqual(self.record.calls(upload.FINISH_FAILED_SQL), [(_DOC_ID, JOB_ID, "interrupted", _SHA256)])
            self.assertFalse(self.record.calls(members.MEMBER_SEAL_SQL))

    def test_store_problem_interrupts(self) -> None:
        for method in ("stream", "put"):
            with self.subTest(method=method), patch.object(self, method, return_value=Problem(_PATH, "invented")):
                self.record = MemberRecord()
                self.run_upload()
                self.assertEqual(self.record.calls(upload.FINISH_FAILED_SQL), [(_DOC_ID, JOB_ID, "interrupted", _SHA256)])
                self.assertFalse(self.record.calls(members.MEMBER_SEAL_SQL))

    def test_bad_seal_reply_is_a_database_failure(self) -> None:
        cases: tuple[list[tuple[Any, ...]], ...] = ([], [(True,)], [("sealed", 1)], [("invented",)])
        for reply in cases:
            self.record.seal = reply
            with self.assertRaises(documents.DocumentFailure) as raised:
                self.record.member_seal(_DOC_ID, JOB_ID, 1, _SHA256, _SHA256)
            self.assertEqual(raised.exception.reason, "database")


# The job and attempt belong to an invented run of the queue.
_ATTEMPT = JOB_ID + 1
_MANIFEST = (_PATH + "\n").encode()
_NAME = hashlib.sha256(_MANIFEST).hexdigest()


class ClosingRecord(MemberRecord):
    def __init__(self, answer: str) -> None:
        super().__init__()
        self.answer = answer
        self.rows: list[tuple[Any, ...]] = [(0, None, "ready", None, _NAME, None, None)]

    def _run(
        self, statements: tuple[tuple[str, tuple[object, ...]], ...], *, read: bool = False,
    ) -> list[tuple[Any, ...]]:
        query = statements[0][0]
        if query in {members.MEMBER_CLOSE_START_SQL, members.MEMBER_READ_SQL}:
            self.transactions.append(statements)
            if not read:
                raise AssertionError
            return [(self.answer,)] if query == members.MEMBER_CLOSE_START_SQL else self.rows
        return super()._run(statements, read=read)


class ClosingPass(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.reading = Mock()
        self.parse = Mock(side_effect=AssertionError)
        self.record = ClosingRecord("run")

    def close_container(self, manifest: bytes | Problem = _MANIFEST) -> str:
        with (
            patch.object(cas, "get", return_value=manifest) as get,
            self.assertLogs("gideon.worker", level="INFO") as logs,
        ):
            upload.ingest(
                self.root, (), self.root, _DOC_ID, _SHA256, JOB_ID, self.record, attempt=_ATTEMPT,
                parse_call=self.parse, counter_loader=Mock(return_value=len), reading=self.reading,
            )
        self.assertEqual(self.record.calls(members.MEMBER_CLOSE_START_SQL), [
            (_DOC_ID, _ATTEMPT, _SHA256, members.CLOSE_WAIT_SECONDS),
        ])
        self.assertTrue(self.record.closed)
        self.assertFalse(self.record.calls(upload.START_SQL))
        self.assertFalse(self.record.calls(upload.SECONDS_LEFT_SQL))
        self.parse.assert_not_called()
        if get.called:
            name = hashlib.sha256(manifest).hexdigest() if isinstance(manifest, bytes) else _NAME
            get.assert_called_once_with(unittest.mock.ANY, name, root=self.root)
        if self.record.answer != "run":
            get.assert_not_called()
        for line in logs.output:
            self.assertNotIn(_PATH, line)
        return logs.output[-1]

    def test_skip_wait_and_closed_rows_stop_at_the_guard(self) -> None:
        for answer in ("skip", "deadline", "wait", room.ROOM_REASON, "interrupted"):
            with self.subTest(answer=answer):
                self.record = ClosingRecord(answer)
                self.assertIn(f"state={answer}", self.close_container())
                self.assertEqual(len(self.record.transactions), 1)

    def test_run_reserves_again_after_reading_and_finishes_under_the_attempt(self) -> None:
        self.record.reserve_replies = [[("unread",)], [("reserved",)]]
        self.assertIn("state=ready", self.close_container())
        self.reading.assert_called_once_with()
        self.assertEqual(self.record.calls(members.MEMBER_READ_SQL), [(_DOC_ID, _ATTEMPT)])
        first, second = self.record.calls(upload.RESERVE_SQL)
        self.assertEqual(first, second)
        self.assertEqual(first[:2], (_DOC_ID, _ATTEMPT))
        finished = self.record.transactions[-1]
        self.assertEqual(finished[0][0], upload.FINISH_READY_SQL)
        self.assertEqual(finished[0][1][:3], (_DOC_ID, _ATTEMPT, _SHA256))
        self.assertEqual(finished[1][0], documents.SECTION_SQL)
        self.assertEqual(finished[1][1][4:6], ("unknown", "none"))
        self.assertFalse(self.record.calls(documents.ANCHOR_SQL))
        self.assertEqual(finished[-2], (upload.SETTLE_SQL, (_DOC_ID, _ATTEMPT)))
        self.assertEqual(finished[-1][0], members.MEMBER_CLOSE_FINISH_SQL)
        self.assertEqual(finished[-1][1][:2], (_DOC_ID, _ATTEMPT))
        self.assertFalse(self.record.calls(upload.FINISH_FAILED_SQL))

    def test_transient_close_precedence_stops_before_the_manifest(self) -> None:
        # The guard chooses one reason for the worker. MAX over booleans gives bool_or in SQLite.
        migration = Path(__file__).resolve().parents[1] / "migrations/0077_document_members.sql"
        guard = migration.read_text().split("FUNCTION public.member_close_start(", 1)[1]
        choice = guard.split("CASE", 1)[1].split("END", 1)[0].replace("bool_or(", "max(")
        database = sqlite3.connect(":memory:")
        self.addCleanup(database.close)
        database.execute("CREATE TABLE links(reason, status, failure_reason)")
        query = f"SELECT CASE {choice} END FROM links AS m JOIN links AS d ON m.rowid = d.rowid"
        database.executemany("INSERT INTO links VALUES (?, ?, ?)", [
            (None, "failed", "interrupted"), (None, "failed", "deadline"), (room.ROOM_REASON, None, None),
        ])
        for expected in (room.ROOM_REASON, "deadline", "interrupted"):
            (answer,) = database.execute(query).fetchone()
            self.record = ClosingRecord(answer)
            self.assertIn(f"state={expected}", self.close_container())
            self.assertEqual(len(self.record.transactions), 1)
            database.execute("DELETE FROM links WHERE reason = ? OR failure_reason = ?", (expected, expected))

    def test_refused_paths_failed_rows_and_open_archives_close_together(self) -> None:
        manifest = b"inner.zip\n\nleaf.txt\nlocked\n"
        name = hashlib.sha256(manifest).hexdigest()
        # The same inner archive occurs twice, and a refused path has no document row.
        database = sqlite3.connect(":memory:")
        self.addCleanup(database.close)
        database.execute("ATTACH ':memory:' AS public")
        database.execute("CREATE TABLE public.documents(doc_id, status, failure_reason, manifest_sha256, job_id)")
        database.execute("CREATE TABLE public.document_members(container, position, member, reason)")
        database.executemany("INSERT INTO public.documents VALUES (?, ?, ?, ?, ?)", [
            (_DOC_ID, "processing", None, name, _ATTEMPT),
            ("inner", "ready", None, None, None),
            ("nested", "ready", None, None, None),
            ("leaf", "ready", None, None, None),
            ("broken", "failed", "damaged", None, None),
        ])
        database.executemany("INSERT INTO public.document_members VALUES (?, ?, ?, ?)", [
            (_DOC_ID, 0, "inner", None), (_DOC_ID, 1, None, "path"),
            (_DOC_ID, 2, "broken", None), (_DOC_ID, 3, None, "encrypted"),
            ("inner", 0, "nested", None), ("inner", 1, "leaf", None), ("inner", 2, "nested", None),
            ("nested", 0, "leaf", None), ("nested", 1, None, "path"), ("nested", 2, "broken", None),
        ])
        query = members.MEMBER_READ_SQL.replace("%s", "?")
        self.record.rows = database.execute(query, (_DOC_ID, _ATTEMPT)).fetchall()
        self.assertIn("state=ready", self.close_container(manifest))
        digest = self.record.calls(upload.FINISH_READY_SQL)[0][3]
        assert isinstance(digest, str)
        data = cas.get(RealHost(), digest, root=self.root)
        assert isinstance(data, bytes)
        text = data.decode()
        self.assertIn("inner.zip (a zip archive of 7 files, 4 not read)", text)
        self.assertIn("leaf.txt (not read: damaged)", text)
        self.assertIn("locked (not read: encrypted)", text)
        _, _, starts, ends = self.record.calls(members.MEMBER_CLOSE_FINISH_SQL)[0]
        assert isinstance(starts, list) and isinstance(ends, list)
        self.assertEqual((starts[1], ends[1]), (None, None))
        for i in (0, 2, 3):
            self.assertEqual(text[starts[i]:ends[i]], manifest.decode().splitlines()[i])

    def test_room_and_skip_never_apply_offsets(self) -> None:
        for answer in (room.ROOM_REASON, "skip", "unread"):
            with self.subTest(answer=answer):
                self.record = ClosingRecord("run")
                self.record.reserve_replies = [[("unread",)], [(answer,)]]
                self.close_container()
                self.assertFalse(self.record.calls(members.MEMBER_CLOSE_FINISH_SQL))
                self.assertFalse(self.record.calls(upload.FINISH_READY_SQL))
                if answer == "skip":
                    self.assertFalse(self.record.calls(upload.FINISH_FAILED_SQL))
                else:
                    reason = "interrupted" if answer == "unread" else answer
                    self.assertEqual(self.record.calls(upload.FINISH_FAILED_SQL), [
                        (_DOC_ID, _ATTEMPT, reason, _SHA256),
                    ])

    def test_malformed_answers_and_unreadable_manifests_interrupt_the_attempt(self) -> None:
        cases: tuple[tuple[str, list[tuple[Any, ...]], bytes | Problem], ...] = (
            ("invented", [], _MANIFEST),
            ("run", [], _MANIFEST),
            ("run", [(0, None, "ready", None, "invalid", None, None)], _MANIFEST),
            ("run", [(1, None, "ready", None, _NAME, None, None)], _MANIFEST),
            ("run", [(0, "path", None, None, _NAME, None, None)], _MANIFEST),
            ("run", [(0, None, "ready", None, hashlib.sha256(b"\xff").hexdigest(), None, None)], b"\xff"),
            ("run", [(0, None, "ready", None, _NAME, None, None)], Problem(_PATH, "invented")),
        )
        for answer, rows, manifest in cases:
            with self.subTest(answer=answer, rows=rows):
                self.record = ClosingRecord(answer)
                self.record.rows = rows
                self.close_container(manifest)
                self.assertEqual(self.record.calls(upload.FINISH_FAILED_SQL), [
                    (_DOC_ID, _ATTEMPT, "interrupted", _SHA256),
                ])
                self.assertFalse(self.record.calls(upload.RESERVE_SQL))
