"""Extraction hook ASGI contracts over an invented upload, record, and store."""

import asyncio
import hashlib
import logging
import re
import tempfile
import threading
import unittest
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Generator,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from unittest.mock import patch
from urllib.parse import quote

import httpx
import psycopg
import test_api_service
from starlette.applications import Starlette
from starlette.types import Message
from test_api_completions import ASGISession, capture_logs

from gideon.api import process
from gideon.api.app import create_app
from gideon.api.settings import RecordCoordinates
from gideon.casecite.found import CaseCiteExtraction
from gideon.host import cas
from gideon.host.render.api import (
    API_USER_EMAIL_HEADER,
    API_USER_ID_HEADER,
    API_USER_NAME_HEADER,
    API_USER_ROLE_HEADER,
)
from gideon.host.report import Problem
from gideon.host.sysio import RealHost, StreamingBytesHost, StreamingReadBytesHost
from gideon.parse import allowlist
from gideon.parse.limits import BOUND_REASONS, MEMBER_SIZE_BYTES, PAGES
from gideon.turn.generation import Connect
from gideon.worker import room
from gideon.worker.upload import ROW_FAILURE_REASONS, document_id

NOW = datetime(2099, 1, 2, 12, 34, tzinfo=UTC)
TEXT_MARKER = "FICTITIOUS_UPLOAD_TEXT_MARKER"
NAME_MARKER = "FICTITIOUS_UPLOAD_NAME_MARKER.txt"
FILE_ID = "abcdef01-2345-4678-9abc-def012345678"
ID_MARKER = "FICTITIOUS_UPLOAD_IDENTITY_MARKER"
EXTRACTION_KEY = "FICTITIOUS_UPLOAD_EXTRACTION_KEY"
SERVICE_KEY = "FICTITIOUS_UPLOAD_SERVICE_KEY"
UPLOAD_PASSWORD = "FICTITIOUS_UPLOAD_PASSWORD"
ORIGINAL = f"{TEXT_MARKER}\r\nCaf\u00e9".encode()
CANONICAL = f'{TEXT_MARKER}\nCaf\u00e9 \U0001f600 "quoted" \\ end\t.'
SHA256 = hashlib.sha256(ORIGINAL).hexdigest()
DOC_ID = document_id(SHA256)
MARKERS = (TEXT_MARKER, NAME_MARKER, ID_MARKER, EXTRACTION_KEY, SERVICE_KEY, UPLOAD_PASSWORD)
HEADERS = {
    "Authorization": f"Bearer {EXTRACTION_KEY}",
    "X-Filename": NAME_MARKER,
    API_USER_ID_HEADER: ID_MARKER,
    API_USER_NAME_HEADER: ID_MARKER,
    API_USER_EMAIL_HEADER: ID_MARKER,
    API_USER_ROLE_HEADER: ID_MARKER,
}

type Reply = tuple[object, ...] | None
type RecordedReply = Reply | Exception | Callable[[], Reply]
type Step = tuple[str, RecordedReply]


class Clock:
    def __init__(self) -> None:
        self.now = NOW
        self.sleeps: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += timedelta(seconds=seconds)
        await asyncio.sleep(0)

    def state(self, status: str, reason: str | None = None, canonical: str | None = None) -> Callable[[], Reply]:
        return lambda: (status, reason, canonical, self.now)


class Record:
    """One async connection, answering guarded statements in the scripted order."""

    def __init__(self, steps: Sequence[Step] = ()) -> None:
        self.steps = list(steps)
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self.connects: list[dict[str, object]] = []
        self.closed = 0
        self.reply: Reply = None
        self.connect_error: Exception | None = None

    async def connect(self, **kwargs: object) -> "Record":
        self.connects.append(kwargs)
        if self.connect_error is not None:
            raise self.connect_error
        return self

    def cursor(self) -> "Record":
        return self

    async def __aenter__(self) -> "Record":
        return self

    async def __aexit__(self, *_args: object) -> None:
        pass

    async def execute(self, sql: str, params: tuple[object, ...]) -> None:
        self.calls.append((sql, params))
        expected, reply = self.steps.pop(0)
        if expected != sql:
            raise AssertionError("unexpected upload statement")
        if isinstance(reply, Exception):
            raise reply
        self.reply = reply() if callable(reply) else reply

    async def fetchone(self) -> Reply:
        return self.reply

    async def close(self) -> None:
        self.closed += 1


class FileId(unittest.TestCase):
    def test_accepts_the_frontend_boundaries(self) -> None:
        for suffix, expected in (
            (b"_name.txt", "name.txt"), (b".txt", None), (b"", None),
            (b"_%20Cafe%CC%81%20%2B+_page.txt%20", "Caf\u00e9 ++_page.txt"),
            ("_part\u2028two".encode(), "part\u2028two"),
        ):
            with self.subTest(suffix=suffix):
                self.assertEqual(process._file_id([(b"X-Filename", FILE_ID.encode() + suffix)]), (FILE_ID, expected))

    def test_unusable_names_keep_the_id(self) -> None:
        for suffix in (b"", b"\xff", b"%FF", b"%20%C2%A0", b"a%00b", b"a%1Fb", b"a%7Fb", b"a%C2%9Fb",
                       b"%09trimmed", b"x" * (process.FILE_NAME_LIMIT + 1)):
            with self.subTest(suffix=suffix):
                header = FILE_ID.encode() + b"_" + suffix
                self.assertEqual(process._file_id([(b"x-filename", header)]), (FILE_ID, None))

    def test_byte_bound_allows_a_fully_escaped_name_but_never_truncates(self) -> None:
        name = "\U0001f600" * process.FILE_NAME_LIMIT
        header = f"{FILE_ID}_{quote(name)}".encode()
        self.assertEqual(process._file_id([(b"x-filename", header)]), (FILE_ID, name))
        # Trimming would otherwise make the longer header a valid name.
        self.assertEqual(process._file_id([(b"x-filename", header + b" ")]), (FILE_ID, None))

    def test_missing_duplicate_and_malformed_ids_are_ignored(self) -> None:
        header = b"x-filename"
        valid = FILE_ID.encode()
        self.assertEqual(process._file_id([]), (None, None))
        self.assertEqual(process._file_id([(header, valid), (b"X-Filename", valid)]), (None, None))
        for value in (
            b"tmp12345678.txt", valid.upper(), valid.replace(b"a", b"%61", 1),
            valid.replace(b"-4", b"-5"), valid.replace(b"-9", b"-7"),
            valid[:-1], valid + b"-name", valid + b"\n", b" " + valid,
        ):
            with self.subTest(value=value):
                self.assertEqual(process._file_id([(header, value)]), (None, None))


class Process(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.root = base / "uploads"
        self.root.mkdir()
        self.password_file = base / "password"
        self.password_file.write_text(UPLOAD_PASSWORD, encoding="utf-8")
        self.settings = replace(
            test_api_service.ApiService().settings(), api_key=SERVICE_KEY, extraction_key=EXTRACTION_KEY,
            upload_record=RecordCoordinates("fixture-upload-postgres", 5434, "fixture-upload-db",
                                            "fixture-upload-role", self.password_file),
            upload_store_root=self.root,
        )
        self.clock = Clock()
        self.canonical = self.store(CANONICAL.encode())

    def store(self, data: bytes) -> str:
        name = cas.put(RealHost(), data, root=self.root)
        assert isinstance(name, str)
        return name

    def open_row(
        self, state: str, *, reason: str | None = None, canonical: str | None = None,
        deadline: datetime | None = None,
    ) -> Step:
        return process.OPEN_SQL, (DOC_ID, state, reason, canonical, deadline)

    def ready_record(self, canonical: str | None = None) -> Record:
        return Record([self.open_row("ready", canonical=self.canonical if canonical is None else canonical)])

    def app(self, record: Record, *, sleep: Callable[[float], Awaitable[None]] | None = None) -> Starlette:
        return create_app(
            self.settings, upload_connect=cast(Connect, record.connect),
            upload_sleep=self.clock.sleep if sleep is None else sleep,
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json={
                "data": [{"id": self.settings.engine_model}], "object": "list",
            })),
            case_extractor=lambda _: CaseCiteExtraction((), ()), citation_finder=lambda _: (),
        )

    def request(
        self, record: Record, *, content: bytes | AsyncIterator[bytes] = ORIGINAL,
        method: str = "PUT", path: str = process.PROCESS_PATH,
        headers: Mapping[str, str] | Sequence[tuple[bytes, bytes]] = HEADERS,
    ) -> httpx.Response:
        app = self.app(record)

        async def run() -> httpx.Response:
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://api",
            ) as client:
                return await asyncio.wait_for(client.request(method, path, headers=headers, content=content), 5)

        return asyncio.run(run())

    def assert_reply(self, response: httpx.Response, status: int, text: str) -> None:
        self.assertEqual(response.status_code, status)
        self.assertEqual(response.text, text)
        self.assertTrue(response.headers["content-type"].startswith("text/plain"))

    def assert_ready(self, response: httpx.Response) -> None:
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "application/json")
        self.assertEqual(response.json(), {"page_content": CANONICAL, "metadata": {}})

    def assert_staging_empty(self) -> None:
        staging = self.root / cas.STAGING_DIRECTORY
        self.assertTrue(not staging.exists() or not list(staging.iterdir()))

    def test_route_keys_are_compared_and_admitted_only_on_their_paths(self) -> None:
        record = Record()
        refusal = self.request(record, headers={})
        self.assertEqual(refusal.status_code, 401)
        self.assertEqual(refusal.headers["www-authenticate"], "Bearer")
        self.assertEqual(refusal.json()["error"]["code"], "invalid_api_key")
        for key in (SERVICE_KEY, "wrong-key"):
            with self.subTest(key=key):
                reply = self.request(record, headers={"Authorization": f"Bearer {key}"})
                self.assertEqual((reply.status_code, reply.content), (401, refusal.content))
        non_ascii = self.request(record, headers=[(b"authorization", "Bearer clé-non-ascii".encode())])
        self.assertEqual((non_ascii.status_code, non_ascii.content), (401, refusal.content))
        for method, path in (("GET", "/v1/models"), ("POST", "/v1/chat/completions"), ("POST", "/turn")):
            with self.subTest(path=path):
                reply = self.request(record, method=method, path=path, content=b"{}")
                self.assertEqual((reply.status_code, reply.content), (401, refusal.content))
                correct = self.request(record, method=method, path=path, content=b"{}",
                                       headers={"Authorization": f"Bearer {SERVICE_KEY}"})
                self.assertNotEqual(correct.status_code, 401)
        self.assertEqual(self.request(record, method="GET").status_code, 405)
        self.assertEqual(record.connects, [])
        self.assertFalse((self.root / cas.STAGING_DIRECTORY).exists())
        ready = self.ready_record()
        self.assert_ready(self.request(ready))

    def test_ready_reuses_one_connection_and_reads_the_password_per_request(self) -> None:
        record = Record([self.open_row("ready", canonical=self.canonical)] * 2)
        app = self.app(record)
        rotated = "fictitious-rotated-upload-password"

        async def run() -> None:
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://api",
            ) as client:
                for password in (UPLOAD_PASSWORD, rotated):
                    self.password_file.write_text(password, encoding="utf-8")
                    self.assert_ready(await asyncio.wait_for(
                        client.put(process.PROCESS_PATH, headers=HEADERS, content=ORIGINAL), 5,
                    ))

        asyncio.run(run())
        coordinates = self.settings.upload_record
        assert coordinates is not None
        self.assertEqual(record.connects, [
            {"host": coordinates.host, "port": coordinates.port, "dbname": coordinates.database_name,
             "user": coordinates.role, "password": password, "autocommit": True}
            for password in (UPLOAD_PASSWORD, rotated)
        ])
        self.assertEqual(record.calls, [(process.OPEN_SQL, (SHA256, process.DEADLINE_SECONDS))] * 2)
        self.assertEqual(record.closed, 2)
        self.assertEqual(self.clock.sleeps, [])
        self.assertEqual(cas.get(RealHost(), SHA256, root=self.root), ORIGINAL)
        self.assert_staging_empty()

    def test_body_and_json_are_streamed_off_the_loop_with_multibyte_and_escaping(self) -> None:
        put = cas.put_stream
        get = cas.get_stream

        def write(host: StreamingBytesHost, pieces: Iterable[bytes], limit: int, *, root: Path) -> str | Problem:
            self.assertIsNot(threading.current_thread(), threading.main_thread())
            return put(host, pieces, limit, root=root)

        def read(host: StreamingReadBytesHost, name: str, *, root: Path) -> Generator[bytes | Problem, None, None]:
            self.assertIsNot(threading.current_thread(), threading.main_thread())
            yield from get(host, name, root=root)

        async def body() -> AsyncIterator[bytes]:
            self.assertIs(threading.current_thread(), threading.main_thread())
            yield ORIGINAL[:3]
            self.assertEqual(len(list((self.root / cas.STAGING_DIRECTORY).iterdir())), 1)
            yield ORIGINAL[3:]

        with (
            patch.object(cas, "put_stream", side_effect=write) as writer,
            patch.object(cas, "get_stream", side_effect=read) as reader,
            patch.object(cas, "READ_PIECE_BYTES", 3),
            patch.object(process, "SIZE_LIMIT_BYTES", len(ORIGINAL)),
        ):
            self.assert_ready(self.request(self.ready_record(), content=body()))
        writer.assert_called_once()
        reader.assert_called_once()
        self.assert_staging_empty()

    def test_member_and_upload_size_limits_agree(self) -> None:
        self.assertEqual(MEMBER_SIZE_BYTES, process.SIZE_LIMIT_BYTES)

    def test_byte_limit_refuses_even_with_no_or_understated_length(self) -> None:
        expected_text = f"This file is larger than GIDEON accepts ({process.SIZE_LIMIT_BYTES // (1024 * 1024)} MB)."
        for length in (None, "1"):
            record = Record()
            headers = HEADERS if length is None else {**HEADERS, "Content-Length": length}

            async def body() -> AsyncIterator[bytes]:
                yield ORIGINAL[:1]
                yield ORIGINAL[1:]
                self.fail("read past the oversized piece")

            with self.subTest(length=length), patch.object(process, "SIZE_LIMIT_BYTES", len(ORIGINAL) - 1):
                self.assert_reply(self.request(record, content=body(), headers=headers), 413, expected_text)
            self.assertEqual(record.connects, [])
            self.assertFalse(cas.object_path(SHA256, self.root).exists())
            self.assert_staging_empty()

    def test_open_statement_and_parameters_across_states_with_and_without_a_file_id(self) -> None:
        self.assertEqual(process.OPEN_FILE_SQL, "SELECT * FROM public.upload_open_file(%s, %s, %s, %s)")
        for name, statement, parameters in (
            (NAME_MARKER, process.OPEN_SQL, (SHA256, process.DEADLINE_SECONDS)),
            (f"{FILE_ID}_Cafe%CC%81.txt", process.OPEN_FILE_SQL, (SHA256, process.DEADLINE_SECONDS, FILE_ID, "Café.txt")),
            (f"{FILE_ID}.txt", process.OPEN_FILE_SQL, (SHA256, process.DEADLINE_SECONDS, FILE_ID, None)),
            (f"{FILE_ID}_%FF", process.OPEN_FILE_SQL, (SHA256, process.DEADLINE_SECONDS, FILE_ID, None)),
        ):
            for state, reason, status in (
                ("opened", None, 200), ("processing", None, 200), ("ready", None, 200),
                ("failed", "empty", 422), ("failed", room.ROOM_REASON, 507),
            ):
                with self.subTest(name=name, state=state, reason=reason):
                    waiting = state in ("opened", "processing")
                    deadline = NOW + timedelta(seconds=process.DEADLINE_SECONDS) if waiting else None
                    canonical = self.canonical if state == "ready" else None
                    steps: list[Step] = [(statement, (DOC_ID, state, reason, canonical, deadline))]
                    calls: list[tuple[str, tuple[object, ...]]] = [(statement, parameters)]
                    if waiting:
                        steps.append((process.STATE_SQL, self.clock.state("ready", canonical=self.canonical)))
                        calls.append((process.STATE_SQL, (DOC_ID,)))
                    record = Record(steps)
                    response = self.request(record, headers={**HEADERS, "X-Filename": name})
                    self.assertEqual(response.status_code, status)
                    self.assertEqual(record.calls, calls)

    def test_file_id_refusal_logs_only_the_exception_class(self) -> None:
        error = psycopg.errors.RaiseException(" ".join(MARKERS))
        record = Record([(process.OPEN_FILE_SQL, error)])
        with self.assertLogs(process.__name__, level="WARNING") as logs:
            response = self.request(record, headers={**HEADERS, "X-Filename": f"{FILE_ID}.txt"})
        self.assert_reply(response, 503, process.UNAVAILABLE_TEXT)
        self.assertEqual(record.calls, [(process.OPEN_FILE_SQL, (SHA256, process.DEADLINE_SECONDS, FILE_ID, None))])
        self.assertEqual(record.closed, 1)
        self.assertEqual([row.getMessage() for row in logs.records], [type(error).__name__])

    def test_opened_and_processing_attempts_poll_until_ready(self) -> None:
        for opened in ("opened", "processing"):
            with self.subTest(opened=opened):
                self.clock = Clock()
                record = Record([
                    self.open_row(opened, deadline=NOW + timedelta(seconds=3 * process.POLL_SECONDS)),
                    (process.STATE_SQL, self.clock.state("processing")),
                    (process.STATE_SQL, self.clock.state("processing")),
                    (process.STATE_SQL, self.clock.state("ready", canonical=self.canonical)),
                ])
                self.assert_ready(self.request(record))
                self.assertEqual(self.clock.sleeps, [process.POLL_SECONDS] * 2)
                self.assertEqual(record.calls, [(process.OPEN_SQL, (SHA256, process.DEADLINE_SECONDS)),
                                                *[(process.STATE_SQL, (DOC_ID,))] * 3])
                self.assertEqual((len(record.connects), record.closed), (1, 1))

    def test_joined_deadline_is_kept_and_expire_returns_the_state_after(self) -> None:
        expected_text = f"GIDEON did not finish reading this file in {process.DEADLINE_SECONDS // 60} minutes. Upload it again to retry."
        for status, reason, canonical in (("failed", "deadline", None), ("processing", None, None),
                                           ("ready", None, self.canonical)):
            with self.subTest(status=status):
                self.clock = Clock()
                remaining = process.POLL_SECONDS / 2
                record = Record([
                    self.open_row("processing", deadline=NOW + timedelta(seconds=remaining)),
                    (process.STATE_SQL, self.clock.state("processing")),
                    (process.STATE_SQL, self.clock.state("processing")),
                    (process.EXPIRE_SQL, self.clock.state(status, reason, canonical)),
                ])
                response = self.request(record)
                if status == "ready":
                    self.assert_ready(response)  # A finish holding the row lock committed while expire waited.
                else:
                    self.assert_reply(response, 504, expected_text)
                self.assertEqual(self.clock.sleeps, [remaining])
                self.assertEqual(record.calls, [
                    (process.OPEN_SQL, (SHA256, process.DEADLINE_SECONDS)),
                    (process.STATE_SQL, (DOC_ID,)), (process.STATE_SQL, (DOC_ID,)), (process.EXPIRE_SQL, (DOC_ID,)),
                ])
                self.assertEqual(record.closed, 1)
                self.assertEqual(record.steps, [])

    def test_reopened_attempt_can_be_ready_inside_the_first_requests_deadline(self) -> None:
        record = Record([
            self.open_row("processing", deadline=NOW + timedelta(seconds=3 * process.POLL_SECONDS)),
            (process.STATE_SQL, self.clock.state("processing")),
            (process.STATE_SQL, self.clock.state("ready", canonical=self.canonical)),
        ])
        self.assert_ready(self.request(record))
        self.assertEqual(self.clock.sleeps, [process.POLL_SECONDS])
        self.assertNotIn((process.EXPIRE_SQL, (DOC_ID,)), record.calls)

    def test_failed_states_return_fixed_texts_without_reading_canonical_bytes(self) -> None:
        sentence = allowlist.accepted_sentence()
        cases = (
            ("undecodable", 422, "GIDEON could not read this file as text."),
            ("empty", 422, "This file holds no text."),
            ("unparseable", 422, "GIDEON could not read this file."),
            ("pages", 422, f"This file has more pages than GIDEON reads in one file ({PAGES:,}). "
             "Split it into smaller files and upload them."),
            ("damaged", 422, "This file is damaged, so GIDEON cannot read it. "
             "It may be an incomplete copy of the original."),
            ("split", 422, "This is one part of a zip archive that was split into parts. "
             "Join the parts with the program that made them, then upload the whole archive."),
            ("members", 422, "This zip archive holds more files than GIDEON reads from one archive."),
            *((reason, 422, "This file is too large or too complex for GIDEON to read.")
              for reason in sorted(BOUND_REASONS - {"pages", "members"})),
            ("media", 422, "This is an audio or video file, which GIDEON does not read. "
             f"Its transcript can be uploaded instead, as a Word, text, or captions (.srt) file. {sentence}"),
            ("case-file", 422, f"This is a phone extraction report, which GIDEON does not read in this release. {sentence}"),
            ("database", 422, f"This is a database file, which GIDEON does not read. {sentence}"),
            ("disk-image", 422, f"This is a disk image, which GIDEON does not read. {sentence}"),
            ("program", 422, f"This is a program or a system file, which GIDEON does not read. {sentence}"),
            ("unlisted", 422, f"GIDEON does not read this type of file in this release. {sentence}"),
            ("encrypted", 422, f"This file is encrypted, so GIDEON cannot read it. {sentence}"),
            ("zeros", 422, "This file holds only zero bytes, so there is nothing in it to read. "
             "It may be an incomplete copy of the original."),
            ("deadline", 504, f"GIDEON did not finish reading this file in {process.DEADLINE_SECONDS // 60} minutes. Upload it again to retry."),
            (room.ROOM_REASON, 507, "GIDEON has no room for more files right now. The files already in GIDEON can still be searched. Ask your CSA to free room."),
            ("no-text", 500, "GIDEON could not finish reading this file. Upload it again to retry."),
            ("illegible", 500, "GIDEON could not finish reading this file. Upload it again to retry."),
            ("interrupted", 500, "GIDEON could not finish reading this file. Upload it again to retry."),
            ("fictitious-reason", 500, "GIDEON could not finish reading this file. Upload it again to retry."),
        )
        self.assertEqual(process.PAGES, PAGES)
        self.assertEqual(process.BOUND_REASONS, BOUND_REASONS)
        self.assertEqual(process.TYPE_REFUSAL_TEXTS.keys(), allowlist.REFUSAL_REASONS - {"empty"})
        self.assertLessEqual(ROW_FAILURE_REASONS, {reason for reason, _, _ in cases})
        migration = (Path(__file__).resolve().parents[1] / "migrations/0077_document_members.sql").read_text()
        check = re.search(r"ADD CONSTRAINT documents_failure_reason_check CHECK \(failure_reason IN \(([^)]+)\)", migration)
        assert check is not None
        # The generic server error also handles unknown words, so only named refusals pin the constraint.
        self.assertLessEqual({reason for reason, status, _ in cases if status != 500}, set(re.findall(r"'([^']+)'", check[1])))
        for reason, status, text in cases:
            with self.subTest(reason=reason), patch.object(cas, "get_stream") as get:
                steps = [self.open_row("failed", reason=reason)] if reason not in {"interrupted", "media", "damaged"} else [
                    self.open_row("opened", deadline=NOW + timedelta(seconds=process.DEADLINE_SECONDS)),
                    (process.STATE_SQL, self.clock.state("failed", reason=reason)),
                ]
                record = Record(steps)
                self.assert_reply(self.request(record), status, text)
                get.assert_not_called()
                self.assertEqual(record.closed, 1)

    def test_room_refusal_after_wait_uses_the_reason_shared_by_the_record_and_worker(self) -> None:
        migration = (Path(__file__).resolve().parents[1] / "migrations/0076_pdf_pages.sql").read_text()
        reasons = re.search(r"ADD CONSTRAINT documents_failure_reason_check CHECK \(failure_reason IN \(([^)]+)\)", migration)
        assert reasons is not None
        self.assertIn(room.ROOM_REASON, re.findall(r"'([^']+)'", reasons[1]))
        self.assertIn(room.ROOM_REASON, ROW_FAILURE_REASONS)
        record = Record([
            self.open_row("opened", deadline=NOW + timedelta(seconds=process.DEADLINE_SECONDS)),
            (process.STATE_SQL, self.clock.state("processing")),
            (process.STATE_SQL, self.clock.state("failed", reason=room.ROOM_REASON)),
        ])
        with patch.object(cas, "get_stream") as get:
            self.assert_reply(self.request(record), 507, process.ROOM_TEXT)
        get.assert_not_called()
        self.assertEqual(self.clock.sleeps, [process.POLL_SECONDS])
        self.assertEqual(record.calls, [
            (process.OPEN_SQL, (SHA256, process.DEADLINE_SECONDS)),
            (process.STATE_SQL, (DOC_ID,)), (process.STATE_SQL, (DOC_ID,)),
        ])
        self.assertEqual(record.steps, [])
        self.assertEqual(record.closed, 1)

    def test_empty_missing_or_invalid_canonical_objects_never_complete_a_success(self) -> None:
        for name in (self.store(b""), hashlib.sha256(b"missing invented bytes").hexdigest(), self.store(b"\xff")):
            with self.subTest(name=name):
                self.assert_reply(self.request(self.ready_record(name)), 503, "GIDEON could not store this file.")

    def test_corrupt_stream_cuts_json_and_raises_only_a_reason(self) -> None:
        path = cas.object_path(self.canonical, self.root)
        path.chmod(0o600)
        path.write_bytes(CANONICAL.encode() + b"corruption")
        record = self.ready_record()

        async def run() -> tuple[list[Message], process.ProcessFailure]:
            session = ASGISession(self.app(record), "PUT", process.PROCESS_PATH, ORIGINAL, HEADERS, "2.4")
            with self.assertRaises(process.ProcessFailure) as raised:
                async with session:
                    start = await session.next_message()
                    self.assertEqual(start["status"], 200)
            messages = [start]
            while not session.outgoing.empty():
                messages.append(session.outgoing.get_nowait())
            return messages, raised.exception

        messages, failure = asyncio.run(run())
        self.assertTrue(any(message["type"] == "http.response.body" for message in messages))
        self.assertFalse(any(message["type"] == "http.response.body" and not message.get("more_body") for message in messages))
        self.assertEqual(str(failure), "response")
        for marker in MARKERS:
            self.assertNotIn(marker, repr(failure))
        self.assertEqual(record.closed, 1)

    def test_disconnect_during_body_removes_staged_bytes_without_opening_a_document(self) -> None:
        record = Record()

        async def run() -> None:
            session = ASGISession(self.app(record), "PUT", process.PROCESS_PATH, ORIGINAL, HEADERS, "2.4")
            session.incoming.get_nowait()
            session.incoming.put_nowait({"type": "http.request", "body": ORIGINAL[:1], "more_body": True})
            session.disconnect()
            async with session:
                await session.wait_for_application()
            self.assertTrue(session.outgoing.empty())

        asyncio.run(run())
        self.assertEqual(record.connects, [])
        self.assert_staging_empty()
        self.assertFalse(cas.object_path(SHA256, self.root).exists())

    def test_disconnect_during_poll_wait_closes_the_connection_without_expiring(self) -> None:
        record = Record([
            self.open_row("opened", deadline=NOW + timedelta(seconds=process.DEADLINE_SECONDS)),
            (process.STATE_SQL, self.clock.state("processing")),
        ])

        async def run() -> None:
            waiting = asyncio.Event()

            async def sleep(_: float) -> None:
                waiting.set()
                await asyncio.Event().wait()

            session = ASGISession(self.app(record, sleep=sleep), "PUT", process.PROCESS_PATH, ORIGINAL, HEADERS, "2.4")
            async with session:
                await asyncio.wait_for(waiting.wait(), 1)
                session.disconnect()
            self.assertTrue(session.outgoing.empty())

        asyncio.run(run())
        self.assertEqual(record.calls, [(process.OPEN_SQL, (SHA256, process.DEADLINE_SECONDS)), (process.STATE_SQL, (DOC_ID,))])
        self.assertEqual(record.closed, 1)
        self.assertEqual(cas.get(RealHost(), SHA256, root=self.root), ORIGINAL)

    def test_store_and_record_refusals_and_the_real_handler_sentinel(self) -> None:
        with capture_logs() as logs:
            logging.getLogger(__name__).warning(" ".join(MARKERS))
            control = "\n".join(row.getMessage() for row in logs.records)
            for marker in MARKERS:
                self.assertIn(marker, control)
            logs.records.clear()

            marked_headers = {**HEADERS, "X-Filename": f"{FILE_ID}_{NAME_MARKER}"}
            ready = Record([(process.OPEN_FILE_SQL, (DOC_ID, "ready", None, self.canonical, None))])
            answer = self.request(ready, headers=marked_headers)
            self.assertEqual(ready.calls, [(process.OPEN_FILE_SQL, (SHA256, process.DEADLINE_SECONDS, FILE_ID, NAME_MARKER))])
            self.assert_ready(answer)
            self.assertIn(TEXT_MARKER, answer.json()["page_content"])
            marked_upload = b"7z\xbc\xaf\x27\x1c" + TEXT_MARKER.encode()
            marked_sha256 = hashlib.sha256(marked_upload).hexdigest()
            marked_doc_id = document_id(marked_sha256)
            reason = allowlist.FORMAT_VERDICTS["7z"]
            assert isinstance(reason, str)
            type_refused = Record([
                (process.OPEN_FILE_SQL, (marked_doc_id, "opened", None, None,
                                         NOW + timedelta(seconds=process.DEADLINE_SECONDS))),
                (process.STATE_SQL, self.clock.state("failed", reason=reason)),
            ])
            type_answer = self.request(type_refused, content=marked_upload, headers=marked_headers)
            self.assert_reply(type_answer, 422, process.TYPE_REFUSAL_TEXTS[reason])
            self.assertEqual(type_refused.calls, [
                (process.OPEN_FILE_SQL, (marked_sha256, process.DEADLINE_SECONDS, FILE_ID, NAME_MARKER)),
                (process.STATE_SQL, (marked_doc_id,)),
            ])
            self.assertEqual(type_refused.closed, 1)
            self.assertEqual(cas.get(RealHost(), marked_sha256, root=self.root), marked_upload)
            for marker in MARKERS:
                for surface in (type_answer.text, reason):
                    self.assertNotIn(marker, surface)
            other = Record()
            with patch.object(cas, "put_stream", return_value=Problem(TEXT_MARKER, NAME_MARKER)):
                refused = self.request(other, headers=marked_headers)
            self.assert_reply(refused, 503, "GIDEON could not store this file.")
            self.assertEqual(other.connects, [])
            for method, path, headers in (
                ("PUT", process.PROCESS_PATH, {**marked_headers, "Authorization": f"Bearer {SERVICE_KEY}"}),
                ("POST", "/turn", marked_headers),
            ):
                unauthorized = self.request(other, method=method, path=path, headers=headers)
                self.assertEqual(unauthorized.status_code, 401)
                for marker in MARKERS:
                    self.assertNotIn(marker, unauthorized.text)
            self.assertEqual(other.connects, [])

            failed_connect = Record()
            failed_connect.connect_error = psycopg.OperationalError(" ".join(MARKERS))
            failed_open = Record([(process.OPEN_FILE_SQL, psycopg.OperationalError(" ".join(MARKERS)))])
            failed_poll = Record([
                (process.OPEN_FILE_SQL, (DOC_ID, "processing", None, None, NOW)),
                (process.STATE_SQL, psycopg.OperationalError(" ".join(MARKERS))),
            ])
            failed_expire = Record([
                (process.OPEN_FILE_SQL, (DOC_ID, "processing", None, None, NOW)),
                (process.STATE_SQL, self.clock.state("processing")),
                (process.EXPIRE_SQL, psycopg.OperationalError(" ".join(MARKERS))),
            ])
            malformed = Record([(process.OPEN_FILE_SQL, (ID_MARKER, "ready", None, self.canonical, None))])
            for record in (failed_connect, failed_open, failed_poll, failed_expire, malformed):
                with self.subTest(record=record.steps):
                    failed = self.request(record, headers=marked_headers)
                    self.assert_reply(failed, 503, "GIDEON could not store this file.")
                    self.assertEqual(record.closed, int(record.connect_error is None))
                    for marker in MARKERS:
                        self.assertNotIn(marker, failed.text)
            for marker in MARKERS:
                self.assertNotIn(marker, refused.text)
                if marker != TEXT_MARKER:
                    self.assertNotIn(marker, answer.text)
            # Only the fourth bound value may carry the name, never the SQL or any other parameter.
            for record in (ready, type_refused, failed_connect, failed_open, failed_poll, failed_expire, malformed):
                for sql, params in record.calls:
                    if sql == process.OPEN_FILE_SQL:
                        self.assertEqual(params[3:], (NAME_MARKER,))
                        params = params[:3]
                    for marker in MARKERS:
                        self.assertNotIn(marker, repr((sql, params)))
            formatter = logging.Formatter()
            messages = "\n".join(formatter.format(row) for row in logs.records)
            self.assertIn("OperationalError", messages)
            for marker in MARKERS:
                self.assertNotIn(marker, messages)
