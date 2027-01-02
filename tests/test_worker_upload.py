"""The upload job over a fake record and a temporary content-addressed store.

The cases hold the identity to the migration's, each start word, every parse reason's row reason, the
deadline, overlapping runs, each writer refusal, and the guarded finishes. Then the builders' totality,
the calls, a real parse server's text, sheets, bound, and type refusals, a refused table or layout wire,
a formatted sheet's count, the layout's deadline, the layout and OCR passes' fallbacks, the OCR call's
held ends, and no logged content. With a finder: the asserted rows in the finish, a planted overruling
kept off the graph, and a defect before the reserve. Each stored type, and `detect`'s fallback.
"""

import codecs
import hashlib
import io
import json
import logging
import re
import sys
import tempfile
import unittest
import zipfile
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, astuple, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from threading import Event
from typing import Any, BinaryIO, Final
from unittest.mock import Mock, patch

import openpyxl
import psycopg
from parse_type_cases import TYPE_CASES, zip_bytes
from test_parse_presentation import PresentationSentinel, _shape
from test_parse_presentation import _parts as deck_parts
from test_parse_service import TEST_LIMITS, running_server
from test_parse_word import WordSentinel, _paragraph, _parts
from test_worker_binding import NAME, SPACE, FakeEmbedder, FakeVectorStore
from test_worker_binding import FakeRecord as BindingFakeRecord
from test_worker_citations import found_at
from test_worker_lexical import configuration

from gideon.casecite.found import FoundCitation
from gideon.host import cas
from gideon.host.report import Problem
from gideon.host.sysio import RealHost
from gideon.parse import (
    allowlist,
    blockwire,
    docwire,
    encoding,
    layoutwire,
    limits,
    pagewire,
    propertywire,
    server,
    table,
    textwire,
    transcript,
    word,
)
from gideon.parse.client import ParseFailure
from gideon.parse.limits import BOUND_REASONS, READER_REFUSAL_REASONS, REASON_CODES
from gideon.parse.protocol import Usage
from gideon.parse.readers import READERS
from gideon.parse.watch import Watch
from gideon.worker import (
    assertions,
    chunker,
    dense,
    documents,
    homes,
    listing,
    logs,
    members,
    parsing,
    pipeline,
    room,
    settings,
    staging,
    tokens,
    upload,
    worddocs,
)

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2099, 1, 2, 12, 34, tzinfo=UTC)
JOB_ID = 17
OVERLAP_LIMIT_SECONDS: Final = 5  # exempt: mechanics, a bound on the fake sessions' rendezvous.
MARKER = "FICTITIOUS_UPLOAD_BODY_SENTINEL"
ORIGINAL = codecs.BOM_UTF8 + f"Cafe\u0301\r\n{MARKER}\fEnd.".encode()
CANONICAL = f"Caf\u00e9\n{MARKER}\nEnd."


def _text_wire(text: str) -> bytes:
    return textwire.write_text(encoding.settle(text.encode()))


def _ocr_wire(*pages: pagewire.Page) -> bytes:
    stream = io.BytesIO()
    writer = pagewire.PageWriter(stream, limits.PDF_OUTPUT_BYTES)
    writer.write(pagewire.Header(len(pages), False, False, version=pagewire.OCR_WIRE_VERSION))
    for page in pages:
        writer.write(page)
    states = [page.ocr.state for page in pages if page.ocr is not None]
    writer.write(pagewire.Closing(
        len(pages), sum(page.cause is not None for page in pages),
        sum(len(page.text or "") + 1 for page in pages),
        states.count("read"), states.count("no-text"), states.count("unread"),
    ))
    return stream.getvalue()


def find_nothing(text: str) -> tuple[()]:
    return ()


class FakeRecord(upload.PsycopgContainerRecord):
    """Capture the real writer's grouped statements and simulate its replies."""

    def __init__(self, start: str = "run", failed: bool = True) -> None:
        super().__init__()
        self.start_state = start
        self.failed_result = failed
        self.seconds_result: list[tuple[Any, ...]] = [(30.0,)]
        self.begun_result: list[tuple[Any, ...]] = [(NOW,)]
        self.time_reads: list[tuple[object, ...]] = []
        self.locks: list[bool] = []
        self.expire_result: list[tuple[Any, ...]] = []
        self.reserve_replies: list[list[tuple[Any, ...]]] = []
        self.transactions: list[tuple[tuple[str, tuple[object, ...]], ...]] = []
        self.refusals: dict[str, documents.DocumentFailure] = {}
        self.closed = False

    def _run(
        self, statements: tuple[tuple[str, tuple[object, ...]], ...], *, read: bool = False,
    ) -> list[tuple[Any, ...]]:
        # Track clock probes separately from the guarded writes and session transitions.
        first, parameters = statements[0]
        if first == upload.SECONDS_LEFT_SQL:
            self.time_reads.append(parameters)
        else:
            self.transactions.append(statements)
        for statement, _ in statements:
            if statement in self.refusals:
                raise self.refusals[statement]
        if first == upload.LOCK_SQL:
            return [(self.locks.pop(0) if self.locks else True,)]
        if first == upload.START_SQL:
            return [(self.start_state,)]
        if first == upload.SECONDS_LEFT_SQL:
            return self.seconds_result
        if first == upload.BEGUN_AT_SQL:
            return self.begun_result
        if first == upload.RESERVE_SQL:
            return self.reserve_replies.pop(0) if self.reserve_replies else [("reserved",)]
        if first == upload.FINISH_FAILED_SQL:
            return [(self.failed_result,)]
        if first == upload.EXPIRE_SQL:
            return self.expire_result
        return []

    def close(self) -> None:
        self.closed = True


# All archive paths, payloads and job identities are invented.
def _archive(files: dict[str, bytes], *, encrypted: str | None = None) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path, data in files.items():
            archive.writestr(path, data)
    wire = bytearray(stream.getvalue())
    if encrypted is not None:
        # The reader refuses the flag before it opens the member.
        directory = wire.index(b"PK\x01\x02")
        name = wire.index(encrypted.encode(), directory)
        # The fixed directory header puts the flag byte at offset 8 and the name at 46.
        wire[name - 46 + 8] |= 1
    return bytes(wire)


def _word_table(*rows: tuple[str, str]) -> str:
    parts = []
    for row in rows:
        cells = "".join(f"<w:tc>{_paragraph(cell)}</w:tc>" for cell in row)
        parts.append(f"<w:tr>{cells}</w:tr>")
    return "<w:tbl>" + "".join(parts) + "</w:tbl>"


class ContainerRecord(FakeRecord):
    """An invented upload queue and document rows shared across separate job calls."""

    def __init__(self) -> None:
        super().__init__()
        self.statuses: dict[str, str] = {}
        self.links: dict[str, dict[int, tuple[str | None, str | None]]] = {}
        self.jobs: list[tuple[str, str, int]] = []
        self.sealed: dict[str, tuple[str, int]] = {}
        self.manifests: dict[str, str] = {}
        self.canonical: dict[str, str] = {}
        self.offsets: dict[tuple[str, int], tuple[int | None, int | None]] = {}
        self.ready: list[str] = []

    def _run(
        self, statements: tuple[tuple[str, tuple[object, ...]], ...], *, read: bool = False,
    ) -> list[tuple[Any, ...]]:
        rows = super()._run(statements, read=read)
        query, args = statements[0]
        container = str(args[0])
        if query == members.MEMBER_PUT_SQL:
            _, _, position, digest, reason, depth = args
            assert isinstance(position, int) and isinstance(depth, int)
            assert reason is None or isinstance(reason, str)
            child = None
            state = "failed"
            if isinstance(digest, str):
                child = upload.document_id(digest)
                if child in self.statuses:
                    state = self.statuses[child]
                else:
                    self.jobs.append((child, digest, depth))
                    self.statuses[child] = "processing"
                    state = "opened"
            self.links.setdefault(container, {})[position] = (child, reason)
            return [(child, state, reason, None, None)]
        if query == members.MEMBER_SEAL_SQL:
            _, attempt, count, manifest, original = args
            assert isinstance(attempt, int) and isinstance(count, int)
            assert isinstance(manifest, str) and isinstance(original, str)
            assert set(self.links[container]) == set(range(count))
            self.manifests[container] = manifest
            self.sealed[container] = (original, attempt)
            return [("sealed",)]
        if query == members.MEMBER_CLOSE_START_SQL:
            assert self.sealed[container] == (args[2], args[1])
            if any(self.statuses[child] == "processing" for child, _ in self.links[container].values() if child):
                return [("wait",)]
            return [("run",)]
        if query == members.MEMBER_READ_SQL:
            return [
                (i, reason, self.statuses[child] if child else None, None, self.manifests[container], None, None)
                for i, (child, reason) in sorted(self.links[container].items())
            ]
        if query == upload.FINISH_READY_SQL:
            self.statuses[container] = "ready"
            self.ready.append(container)
            self.canonical[container] = str(args[3])
            if container in self.manifests:
                assert statements[-2] == (upload.SETTLE_SQL, args[:2])
                close, values = statements[-1]
                assert close == members.MEMBER_CLOSE_FINISH_SQL and values[:2] == args[:2]
                starts, ends = values[2:]
                assert isinstance(starts, list) and isinstance(ends, list)
                for position, pair in enumerate(zip(starts, ends, strict=True)):
                    self.offsets[container, position] = pair
                del self.manifests[container]
        return rows


class UploadIdentity(unittest.TestCase):
    def test_session_lock_takes_the_two_integer_form_and_refuses_ambiguous_replies(self) -> None:
        doc_id = upload.document_id(hashlib.sha256(ORIGINAL).hexdigest())
        self.assertEqual(upload.LOCK_SQL, "SELECT pg_try_advisory_lock(%s, hashtext(%s))")
        record = FakeRecord()
        with patch.object(record, "_run") as query:
            for reply in ([], [()], [(None,)], [(1,)], [(MARKER,)], [(True, False)], [(False,), (True,)]):
                query.return_value = reply
                with self.subTest(reply=reply), self.assertRaises(documents.DocumentFailure) as raised:
                    record.try_lock(doc_id)
                self.assertEqual(raised.exception.reason, "database")
                self.assertNotIn(MARKER, repr(raised.exception))

    def test_layout_reserve_matches_the_remainder_of_the_parse_wall_bound(self) -> None:
        self.assertEqual(upload.LAYOUT_RESERVE_SECONDS, limits.WALL_SECONDS - limits.LAYOUT_SECONDS)

    def test_output_builders_cover_the_accepted_reader_keys(self) -> None:
        entries = allowlist.ACCEPTED_TYPES.values()
        containers = {entry.reader_key for entry in entries if entry.container}
        self.assertTrue(containers.isdisjoint(upload.OUTPUT_BUILDERS))
        self.assertEqual(containers | upload.OUTPUT_BUILDERS.keys(), {entry.reader_key for entry in entries})

    def test_depth_is_a_bounded_integer(self) -> None:
        digest = hashlib.sha256(ORIGINAL).hexdigest()
        doc_id = upload.document_id(digest)
        upload.validate_arguments(doc_id, digest, JOB_ID)
        for depth in range(1, limits.NESTING_DEPTH + 1):
            upload.validate_arguments(doc_id, digest, JOB_ID, depth)
        invalid_depths: tuple[Any, ...] = (True, False, 0, -1, limits.NESTING_DEPTH + 1, 1.0, "1", None)
        for invalid in invalid_depths:
            with self.subTest(depth=invalid), self.assertRaises(upload.UploadFailure) as raised:
                upload.validate_arguments(doc_id, digest, JOB_ID, invalid)
            self.assertEqual(raised.exception.reason, "invalid")

    def test_optional_attempt_is_a_positive_integer(self) -> None:
        digest = hashlib.sha256(ORIGINAL).hexdigest()
        doc_id = upload.document_id(digest)
        for valid in (None, 1, JOB_ID):
            upload.validate_arguments(doc_id, digest, JOB_ID, attempt=valid)
        invalid_attempts: tuple[Any, ...] = (True, False, 0, -1, 1.0, "1")
        for invalid in invalid_attempts:
            with self.subTest(attempt=invalid), self.assertRaises(upload.UploadFailure) as failure:
                upload.validate_arguments(doc_id, digest, JOB_ID, attempt=invalid)
            self.assertEqual(failure.exception.reason, "invalid")

    def test_job_identity_matches_the_migration(self) -> None:
        sql = (ROOT / "migrations/0076_pdf_pages.sql").read_text()
        defer = re.search(r"ROW\('([^']+)', '([^']+)', (\d+), v_doc_id, NULL,", sql)
        prefix = re.search(r"sha256\(convert_to\(E'([^']+)' \|\| p_sha256, 'UTF8'\)\)", sql)
        grammar = re.search(r"p_sha256 !~ '([^']+)'", sql)
        assert defer is not None and prefix is not None and grammar is not None
        self.assertEqual((upload.UPLOAD_QUEUE, upload.UPLOAD_TASK, upload.UPLOAD_PRIORITY),
                         (defer[1], defer[2], int(defer[3])))
        expected_prefix = prefix[1].encode("ascii").decode("unicode_escape").encode("utf-8")
        self.assertEqual(upload.DOC_ID_PREFIX, expected_prefix)
        self.assertEqual(upload.HASH_PATTERN.pattern, grammar[1].removeprefix("^").removesuffix("$"))
        digest = hashlib.sha256(ORIGINAL).hexdigest()
        self.assertEqual(upload.document_id(digest), hashlib.sha256(expected_prefix + digest.encode()).hexdigest())

    def test_each_file_type_chooses_a_properties_reader_or_opts_out(self) -> None:
        self.assertTrue(upload.NO_PROPERTIES.isdisjoint(upload.PROPERTY_READERS))
        self.assertEqual(upload.NO_PROPERTIES | upload.PROPERTY_READERS.keys(), allowlist.FILE_TYPES)
        self.assertEqual(set(upload.PROPERTY_READERS.values()), {propertywire.PACKAGE_KIND, propertywire.PDF_KIND})

    def test_properties_statements_match_the_migration_and_processing_guard(self) -> None:
        sql = (ROOT / "migrations/0108_document_properties.sql").read_text()
        function = re.search(r"CREATE OR REPLACE FUNCTION public\.(\w+)\(([^)]+)\)", sql)
        assert function is not None
        placeholders = ", ".join("%s" for _ in function[2].split(","))
        self.assertEqual(upload.FILE_PROPERTIES_SQL, f"SELECT public.{function[1]}({placeholders})")
        self.assertEqual(upload.BEGUN_AT_SQL, "SELECT begun_at FROM " + upload.SECONDS_LEFT_SQL.rpartition("FROM ")[2])

    def test_encoding_call_matches_the_migration(self) -> None:
        sql = (ROOT / "migrations/0099_text_encodings.sql").read_text()
        function = re.search(r"CREATE OR REPLACE FUNCTION public\.(\w+)\(([^)]+)\)", sql)
        assert function is not None
        placeholders = ", ".join("%s" for _ in function[2].split(","))
        self.assertEqual(upload.TEXT_ENCODING_SQL, f"SELECT public.{function[1]}({placeholders})")

    def test_reserve_answers_and_statements_match_the_migration(self) -> None:
        sql = (ROOT / "migrations/0067_search_room.sql").read_text()
        reserve = re.search(r"CREATE OR REPLACE FUNCTION public\.(upload_reserve)\(([^)]+)\).*?\$function\$;", sql, re.DOTALL)
        settle = re.search(r"CREATE OR REPLACE FUNCTION public\.(upload_settle)\(([^)]+)\).*?\$function\$;", sql, re.DOTALL)
        assert reserve is not None and settle is not None
        self.assertEqual(upload.RESERVE_STATES, set(re.findall(r"RETURN '([^']+)';", reserve[0])))
        for function, statement in ((reserve, upload.RESERVE_SQL), (settle, upload.SETTLE_SQL)):
            placeholders = ", ".join("%s" for _ in function[2].split(","))
            self.assertEqual(statement, f"SELECT public.{function[1]}({placeholders})")

    def test_ready_statement_matches_the_typed_finish_function(self) -> None:
        sql = (ROOT / "migrations/0101_document_file_types.sql").read_text()
        finish = re.search(r"CREATE OR REPLACE FUNCTION public\.(\w+)\(([^)]+p_file_type text)\s*\)", sql)
        assert finish is not None
        placeholders = ", ".join("%s" for _ in finish[2].split(","))
        self.assertEqual(upload.FINISH_READY_SQL, f"SELECT public.{finish[1]}({placeholders})")


class UploadJob(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "cas"
        self.root.mkdir()
        self.work = Path(directory.name) / "work"
        self.work.mkdir()
        work_root = patch.object(staging, "WORK_ROOT", self.work)
        work_root.start()
        self.addCleanup(work_root.stop)
        self.sha256, self.doc_id = self.store(ORIGINAL)
        self.counter = Mock(return_value=len)
        self.sockets = (Path(directory.name) / "first.sock", Path(directory.name) / "second.sock")
        self.client_directory = Path(directory.name) / "client"
        self.staging = self.root / cas.STAGING_DIRECTORY
        accepted = allowlist.ACCEPTED_TYPES["text"]
        self.parse_outputs = {
            "detect": allowlist.typed_wire("text"), accepted.reader_key: _text_wire(CANONICAL),
        }
        self.parse_exceptions: list[ParseFailure] = []
        self.parse_failures: dict[str, ParseFailure] = {}
        self.original = ORIGINAL
        self.parse_call = Mock(side_effect=self.fake_parse)
        self.monotonic = Mock(return_value=100.0)
        self.measures = parsing.ParseMeasures()
        self.reading = Mock()
        self.writer = Mock(side_effect=lambda *args: nullcontext(homes.Handle(homes.Counts())))
        self.home: upload.HomeFactory | None = self.writer
        self.sleep = Mock(side_effect=AssertionError("unexpected lock wait"))

    def fake_parse(
        self, sockets: tuple[Path, ...], client_directory: Path, reader: str,
        source: BinaryIO, destination: Path, *, deadline: float, clock: Callable[[], float],
    ) -> Usage:
        self.assertEqual(sockets, self.sockets)
        self.assertEqual(client_directory, self.client_directory)
        self.assertIs(clock, self.monotonic)
        self.assertEqual(source.read(), self.original)
        digest = hashlib.sha256(self.original).hexdigest()
        self.assertEqual(destination.parent, self.staging)
        self.assertRegex(destination.name, rf"\A{upload.document_id(digest)}-{JOB_ID}-[0-9a-f]+\Z")
        self.assertEqual(destination.parent.stat().st_mode & 0o7777, cas.DIRECTORY_MODE)
        destination.write_bytes(self.parse_outputs[reader])
        if reader in self.parse_failures:
            raise self.parse_failures[reader]
        return Usage(wall_ms=17)

    def store(self, data: bytes) -> tuple[str, str]:
        digest = cas.put(RealHost(), data, root=self.root)
        assert isinstance(digest, str)
        return digest, upload.document_id(digest)

    def run_job(
        self, record: FakeRecord, *, original: bytes = ORIGINAL, finder: assertions.Finder | None = find_nothing,
        attempt: int | None = None,
    ) -> None:
        sha256, doc_id = self.store(original)
        self.original = original
        try:
            upload.ingest(
                self.root, self.sockets, self.client_directory, doc_id, sha256, JOB_ID, record,
                parse_call=self.parse_call, counter_loader=self.counter, clock=lambda: NOW,
                monotonic=self.monotonic, reading=self.reading,
                finder=finder, home=self.home, sleep=self.sleep, attempt=attempt,
            )
        finally:
            self.assertTrue(record.closed)
            self.assertEqual(list(self.work.iterdir()), [])
            if self.staging.is_dir():
                self.assertEqual(list(self.staging.iterdir()), [])

    def assert_failed(self, record: FakeRecord, doc_id: str, sha256: str | None, reason: str) -> None:
        self.assertEqual(record.transactions[-1], ((upload.FINISH_FAILED_SQL, (doc_id, JOB_ID, reason, sha256)),))

    def assert_before_reservation(self, record: FakeRecord) -> None:
        self.assertEqual(len(record.time_reads), 1)
        self.assertEqual([group[0][0] for group in record.transactions], [
            upload.START_SQL, upload.LOCK_SQL, upload.FINISH_FAILED_SQL,
        ])

    def assert_delimited_anchors(
        self, text: str, anchors: list[tuple[object, ...]], expected_rows: tuple[tuple[int, str], ...],
    ) -> None:
        for row, (number, row_text) in zip(anchors, expected_rows, strict=True):
            self.assertEqual(row[3:5], ("sheet_row", str(number)))
            start, end = row[5:7]
            assert isinstance(start, int) and isinstance(end, int)
            self.assertEqual(text[start:end], row_text)
            self.assertEqual(start, text.index(row_text))
            payload = row[7]
            assert isinstance(payload, str)
            attrs = json.loads(payload)
            self.assertEqual(set(attrs), {"scheme", "cells"})
            self.assertEqual(attrs["scheme"], "1")
            for column, (cell, value) in enumerate(zip(attrs["cells"], row_text.split("\t"), strict=True), 1):
                self.assertEqual(cell["column"], column)
                self.assertEqual(cell["type"], "text")
                self.assertEqual(text[cell["start"]:cell["end"]], value)

    def assert_chunk_ids(
        self, record: FakeRecord, spans: tuple[tuple[int, int], ...], *, doc_id: str | None = None,
    ) -> None:
        """These short fixtures each fit one chunk per original section."""
        if doc_id is None:
            doc_id = self.doc_id
        actual = [args[0] for sql, args in record.transactions[-1] if sql == documents.CHUNK_SQL]
        expected = [
            hashlib.sha256(f"{doc_id}\n{pipeline.PIPELINE_VERSION}\n{left}\n{right}".encode()).hexdigest()
            for left, right in spans
        ]
        self.assertEqual(actual, expected)

    def test_reserved_home_wraps_the_settled_finish_and_reports_only_counts(self) -> None:
        record = FakeRecord()
        record.seconds_result = [(121.5,)]
        closed: list[bool] = []

        @contextmanager
        def write(
            doc_id: str, job_id: int, chunks: Sequence[chunker.NewChunk], text: str,
            deadline: float, monotonic: Callable[[], float],
        ) -> Iterator[homes.Handle]:
            self.assertEqual((doc_id, job_id, text), (self.doc_id, JOB_ID, CANONICAL))
            self.assertEqual(deadline, self.monotonic.return_value + record.seconds_result[0][0])
            self.assertIs(monotonic, self.monotonic)
            self.assertEqual(record.transactions[-1], ((upload.RESERVE_SQL, (doc_id, job_id, len(chunks))),))
            yield homes.Handle(homes.Counts(embedded=len(chunks), seconds=2.375))
            self.assertEqual(record.transactions[-1][-1], (upload.SETTLE_SQL, (doc_id, job_id)))
            self.assertEqual(
                documents.chunk_statements(doc_id, tuple(chunks)), record.transactions[-1][-1 - len(chunks):-1],
            )
            closed.append(record.closed)

        self.home = write
        with self.assertLogs(upload.__name__, level="INFO") as logged:
            self.run_job(record)
        self.assertEqual(closed, [False])
        chunks = record.transactions[2][0][1][2]
        self.assertIn(f"embedded={chunks} home_seconds=2.375 seconds=", logged.output[-1])
        self.assertNotIn(MARKER, repr(logged.output))

    def test_failed_finish_closes_the_attempt_before_the_writer_exits(self) -> None:
        def drop() -> bool:
            self.assertFalse(record.closed)
            self.assertEqual(record.transactions[-1][0][0], upload.FINISH_FAILED_SQL)
            exited.append("drop")
            return True

        @contextmanager
        def write(*args: object) -> Iterator[homes.Handle]:
            yield homes.Handle(homes.Counts(), drop)
            exited.append("exit")

        self.home = write
        for attempt in (None, JOB_ID):
            record = FakeRecord()
            record.refusals[upload.SETTLE_SQL] = documents.DocumentFailure("database")
            exited: list[str] = []
            with self.subTest(attempt=attempt), patch.object(members, "closing_pass", return_value=("run", listing.Listing(CANONICAL, [], []))):
                self.run_job(record, attempt=attempt)
            self.assertEqual(exited, ["drop", "exit"])
            self.assert_failed(record, self.doc_id, self.sha256, "interrupted")

    def test_every_early_home_reason_still_settles_and_finishes_ready(self) -> None:
        for reason in sorted(homes.REASONS):
            record = FakeRecord()
            drop = Mock(return_value=True)
            self.writer.side_effect = None
            self.writer.return_value = nullcontext(homes.Handle(homes.Counts(reason=reason), drop))
            with self.subTest(reason=reason), self.assertLogs(upload.__name__, "INFO") as logs:
                self.run_job(record)
            self.assertEqual(len(logs.output), 2)
            self.assertIn("citations=0", logs.output[0])
            self.assertIn("state=ready", logs.output[1])
            self.assertIn("embedded=0 home_seconds=0.000", logs.output[1])
            self.assertEqual(record.transactions[-1][-1], (upload.SETTLE_SQL, (self.doc_id, JOB_ID)))
            self.assertNotIn(MARKER, repr(logs.output))
            drop.assert_not_called()

    def test_failed_close_observes_the_winners_status_before_dropping_inside_the_context(self) -> None:
        built = listing.Listing(CANONICAL, [], [])
        for attempt in (None, JOB_ID + 1):
            for status in ("failed", "ready", "processing", None):
                record = FakeRecord(failed=False)
                record.refusals[upload.SETTLE_SQL] = documents.DocumentFailure("database")
                if status is not None:
                    record.expire_result = [(status, None, None, NOW)]
                drop = Mock(return_value=True)
                self.writer.side_effect = None
                self.writer.return_value = nullcontext(homes.Handle(homes.Counts(reason="deadline"), drop))
                with (
                    self.subTest(attempt=attempt, status=status),
                    patch.object(members, "closing_pass", return_value=("run", built)),
                    self.assertLogs(upload.__name__, "INFO") as logs,
                ):
                    self.run_job(record, attempt=attempt)
                self.assertEqual(record.transactions[-2:], [
                    ((upload.FINISH_FAILED_SQL, (self.doc_id, attempt or JOB_ID, "interrupted", self.sha256)),),
                    ((upload.EXPIRE_SQL, (self.doc_id,)),),
                ])
                self.assertEqual(drop.call_count, int(status == "failed"))
                self.assertNotIn(MARKER, repr(logs.output))

    def test_failed_status_read_keeps_the_home_and_logs_only_the_reason(self) -> None:
        record = FakeRecord(failed=False)
        record.refusals[upload.SETTLE_SQL] = documents.DocumentFailure("database")
        record.refusals[upload.EXPIRE_SQL] = documents.DocumentFailure("database", error=MARKER)
        drop = Mock(return_value=True)
        self.writer.side_effect = None
        self.writer.return_value = nullcontext(homes.Handle(homes.Counts(points=1), drop))
        with self.assertLogs(homes.logger, "INFO") as logs:
            self.run_job(record)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("reason=database", logs.output[0])
        self.assertNotIn(MARKER, repr(logs.output))
        drop.assert_not_called()

    def test_failed_close_joins_a_late_upsert_and_drops_what_the_store_acknowledged(self) -> None:
        events: list[str] = []
        vectors = FakeVectorStore(events)
        unrelated = "fictitious-unrelated"
        vectors.rows[NAME, unrelated] = dense.Point(unrelated, (0.1, 0.2, 0.3), {"doc_id": "another"})
        ledger = BindingFakeRecord(vectors, events)
        record = FakeRecord()
        record.refusals[upload.SETTLE_SQL] = documents.DocumentFailure("database")
        record.seconds_result = [(homes.FINISH_SHARE_SECONDS + 4.0,)]
        cutoff = self.monotonic.return_value + record.seconds_result[0][0] - homes.FINISH_SHARE_SECONDS
        in_flight, release = Event(), Event()
        upsert = vectors.upsert
        finish = record.finish_upload_failed

        def delayed(name: str, points: Sequence[dense.Point]) -> None:
            in_flight.set()
            if not release.wait(OVERLAP_LIMIT_SECONDS):
                raise RuntimeError
            upsert(name, points)

        def wait(done: Event, seconds: float) -> bool:
            if not in_flight.wait(OVERLAP_LIMIT_SECONDS):
                raise RuntimeError
            self.monotonic.return_value = cutoff
            return False

        def failed(*args: Any) -> bool:
            wrote = finish(*args)
            events.append("failed close")
            release.set()
            return wrote

        configuration_for_job = replace(configuration(self.root.parent / "fictional"), embed_model="fictional-embed",
                                        embed_dimensions=3, embed_space=SPACE)
        build_store = Mock(return_value=vectors)
        self.home = homes.Homes(configuration_for_job, record=Mock(return_value=ledger), store=build_store,
                                embedder=Mock(return_value=FakeEmbedder(events)), wait=wait)
        with (
            patch.object(vectors, "upsert", side_effect=delayed),
            patch.object(record, "finish_upload_failed", side_effect=failed),
            self.assertLogs("gideon.worker", "INFO") as logs,
        ):
            self.run_job(record)
        self.assert_failed(record, self.doc_id, self.sha256, "interrupted")
        self.assertIn("citations=0", logs.output[0])
        self.assertIn("reason=deadline", logs.output[1])
        self.assertIn("points=0", logs.output[1])
        self.assertNotIn(MARKER, repr(logs.output))
        self.assertFalse(ledger.commits)
        self.assertEqual(events[events.index("failed close"):], [
            "failed close", "upsert", "generations", "list homes", "settle homes", "delete homes",
        ])
        self.assertEqual(build_store.call_count, 2)
        build_store.assert_called_with(configuration_for_job)
        self.assertEqual(set(vectors.rows), {(NAME, unrelated)})

    def test_default_writer_settings_refusal_still_finishes_ready(self) -> None:
        self.home = None
        record = FakeRecord()
        with (
            patch.object(settings, "load_settings", side_effect=settings.WorkerSettingsError(MARKER)),
            self.assertLogs("gideon.worker", "INFO") as logs,
        ):
            self.run_job(record)
        self.assertEqual([row.name for row in logs.records], [upload.__name__, homes.__name__, upload.__name__])
        self.assertIn("citations=0", logs.output[0])
        self.assertIn("reason=local", logs.output[1])
        self.assertIn("state=ready", logs.output[2])
        self.assertIn("embedded=0 home_seconds=0.000", logs.output[2])
        self.assertNotIn(MARKER, repr(logs.output))
        self.assertEqual(record.transactions[-1][-1][0], upload.SETTLE_SQL)

    def test_refused_home_connection_leaves_the_upload_connection_healthy(self) -> None:
        password = self.root.parent / "fictional-password"
        password.write_text("fictitious-secret")
        configuration_for_job = replace(configuration(password), embed_model="fictitious-model",
                                        embed_dimensions=3, embed_space="fictitious-space")
        self.home = None
        record = FakeRecord()
        record.seconds_result = [(homes.FINISH_SHARE_SECONDS + 10.0,)]
        with (
            patch.object(settings, "load_settings", return_value=configuration_for_job),
            patch.object(psycopg, "connect", side_effect=psycopg.OperationalError(MARKER)) as connect,
            self.assertLogs("gideon.worker", "INFO") as logs,
        ):
            self.run_job(record)
        connect.assert_called_once()
        self.assertEqual(len(logs.output), 3)
        self.assertIn("citations=0", logs.output[0])
        self.assertIn("reason=database", logs.output[1])
        self.assertIn("state=ready", logs.output[2])
        self.assertNotIn(MARKER, repr(logs.output))
        self.assertEqual(record.transactions[-1][-1][0], upload.SETTLE_SQL)

    def test_ready_uses_the_shared_writer_with_one_section_and_no_anchors_or_citations(self) -> None:
        record = FakeRecord()
        self.assertFalse(self.staging.exists())
        with self.assertLogs(upload.__name__, level="INFO") as output:
            self.run_job(record)
        log = "\n".join(output.output)
        self.assertIn(f"state=ready type={allowlist.ACCEPTED_TYPES['text'].key}", log)
        self.assertIn(
            "anchors=0 sheets=0 rows=0 formulas_without_cache=0 sheets_not_read=0 "
            "drawings_not_read=0 formats_not_rendered=0",
            log,
        )
        self.assertTrue(self.staging.is_dir())
        canonical = hashlib.sha256(CANONICAL.encode()).hexdigest()
        self.assert_chunk_ids(record, ((0, len(CANONICAL)),))
        self.assertEqual(cas.get(RealHost(), self.sha256, root=self.root), ORIGINAL)
        self.assertEqual(cas.get(RealHost(), canonical, root=self.root), CANONICAL.encode())
        version = pipeline.PIPELINE_VERSION
        self.counter.assert_called_once_with(pipeline.PIPELINES[version].tokenizer, upload.MODELS_ROOT)
        started, locked, reserved, finished = record.transactions
        self.assertEqual(started, ((upload.START_SQL, (self.doc_id, JOB_ID)),))
        self.assertEqual(record.time_reads, [(self.doc_id, JOB_ID)])
        self.assertEqual(locked, ((upload.LOCK_SQL, (upload.LOCK_CLASS, self.doc_id)),))
        self.assertEqual(finished[0], (
            upload.FINISH_READY_SQL, (self.doc_id, JOB_ID, self.sha256, canonical, NOW, allowlist.FORMAT_FILE_TYPES["text"]),
        ))
        section_id = documents.section_id(self.doc_id, version, 0, len(CANONICAL))
        self.assertEqual(finished[1], (documents.SECTION_SQL, (
            section_id, self.doc_id, version, 0, "unknown", "none", 0, len(CANONICAL), None, None, None,
        )))
        body = finished[2:-1]
        self.assertEqual(body[0], (assertions.MARK_CITED_SQL, (NOW, self.doc_id)))
        self.assertEqual(body[1], (upload.TEXT_ENCODING_SQL, (self.doc_id, JOB_ID, "utf-8", False, 0)))
        chunks = [row for statement, row in body[2:] if statement == documents.CHUNK_SQL]
        self.assertTrue(chunks)
        self.assertEqual(len(body), len(chunks) + 2)
        self.assertEqual(reserved, ((upload.RESERVE_SQL, (self.doc_id, JOB_ID, len(chunks))),))
        self.assertEqual(finished[-1], (upload.SETTLE_SQL, (self.doc_id, JOB_ID)))
        self.assertIn(f"reserve=reserved chars={len(CANONICAL)} sections=1 chunks={len(chunks)}", log)
        self.reading.assert_not_called()
        for ordinal, row in enumerate(chunks):
            self.assertEqual(row[1:6], (self.doc_id, version, ordinal, section_id, "unknown"))
            start, end = row[6:8]
            assert isinstance(start, int) and isinstance(end, int)
            span = CANONICAL[start:end]
            self.assertEqual(row[8:], (hashlib.sha256(span.encode()).hexdigest(), len(span)))
        self.assertNotIn(MARKER, repr(record.transactions))

    def test_ready_records_the_assumption_and_replacement_without_logging_the_note(self) -> None:
        note = MARKER.encode() + b"\x81"
        reading = encoding.settle(note)
        self.parse_outputs[allowlist.ACCEPTED_TYPES["text"].reader_key] = textwire.write_text(reading)
        record = FakeRecord()
        with self.assertLogs(upload.__name__, level="INFO") as logged:
            self.run_job(record, original=note)
        finished = record.transactions[-1]
        self.assertEqual(finished[0][0], upload.FINISH_READY_SQL)
        self.assertEqual([args for sql, args in finished if sql == upload.TEXT_ENCODING_SQL], [
            (finished[0][1][0], JOB_ID, "windows-1252", True, 1),
        ])
        ready, = [line for line in logged.output if "state=ready" in line]
        self.assertIn("encoding=windows-1252 assumed=True replaced=1", ready)
        self.assertNotIn(MARKER, repr(logged.output))

    def test_asserted_rows_and_parse_time_follow_anchors_and_precede_chunks_in_the_guarded_finish(self) -> None:
        self.pdf_wire()
        record = FakeRecord()
        record.seconds_result = [(limits.WALL_SECONDS,)]
        self.run_job(record, finder=lambda text: (found_at(text, "Plum", "reference", "case"),))
        finished = record.transactions[-1]
        sql = [statement for statement, _ in finished]
        self.assertEqual(sql[0], upload.FINISH_READY_SQL)
        self.assertEqual(sql[-1], upload.SETTLE_SQL)
        first = sql.index(assertions.INSERT_SQL)
        self.assertEqual(sql[first - 1], documents.ANCHOR_SQL)
        self.assertEqual(finished[first + 1], (assertions.MARK_CITED_SQL, (finished[0][1][-2], self.doc_id)))
        self.assertEqual(sql[first + 2], documents.CHUNK_SQL)
        self.assertNotIn(upload.TEXT_ENCODING_SQL, sql)
        self.assertEqual(finished[first][1][:3], (self.doc_id, pipeline.PIPELINE_VERSION, 0))

    def test_an_overruling_in_a_brief_writes_only_the_uploads_assertions(self) -> None:
        text = f"{MARKER}. We overruled 1 Example 2 in 7 Other 8."
        self.parse_outputs[allowlist.ACCEPTED_TYPES["text"].reader_key] = _text_wire(text)

        def find(copy: str) -> tuple[FoundCitation, ...]:
            return (
                found_at(copy, "1 Example 2", "full", "case", 1, first_page="2", reporter_cite="1 Example 2"),
                found_at(copy, "7 Other 8", "full", "case", 2, first_page="8", reporter_cite="7 Other 8"),
            )

        record = FakeRecord()
        self.run_job(record, finder=find)
        statements = [item for transaction in record.transactions for item in transaction]
        self.assertEqual([args[7] for sql, args in statements if sql == assertions.INSERT_SQL],
                         ["1 Example 2", "7 Other 8"])
        for sql, _ in statements:
            self.assertNotRegex(sql, r"(?i)\b(?:citations|citation_signals)\b")
        self.assertNotIn(MARKER, repr(record.transactions))

    def assert_citations_interrupted(self, finder: assertions.Finder | None) -> None:
        record = FakeRecord()
        with self.assertLogs(upload.__name__, level="INFO") as logged:
            self.run_job(record, finder=finder)
        self.assert_failed(record, self.doc_id, self.sha256, "interrupted")
        self.assertNotIn(upload.RESERVE_SQL, [sql for tx in record.transactions for sql, _ in tx])
        self.assertIn(f"upload job_id={JOB_ID} doc_id={self.doc_id} reason=citations",
                      [entry.getMessage() for entry in logged.records])
        self.assertNotIn(MARKER, repr(logged.output))

    def test_a_finder_defect_interrupts_before_reserving_room(self) -> None:
        def broken(text: str) -> tuple[FoundCitation, ...]:
            raise RuntimeError(text)

        self.assert_citations_interrupted(broken)

    def test_an_unavailable_adapter_interrupts_before_reserving_room(self) -> None:
        with patch.dict(sys.modules, {"gideon.casecite.adapter": None}):
            self.assert_citations_interrupted(None)

    def test_closing_a_container_leaves_even_a_citation_in_a_filename_unparsed(self) -> None:
        record = ContainerRecord()
        record.sealed[self.doc_id] = (self.sha256, JOB_ID)
        _, child = self.store(b"Fictitious member.")
        record.links[self.doc_id] = {0: (child, None)}
        record.statuses[child] = "ready"
        record.manifests[self.doc_id], _ = self.store("18 U.S.C. § 3553(a).txt\n".encode())

        def unexpected(text: str) -> tuple[()]:
            self.fail("the container listing reached the finder")

        upload.ingest(
            self.root, self.sockets, self.client_directory, self.doc_id, self.sha256, JOB_ID + 1, record,
            attempt=JOB_ID, counter_loader=self.counter, clock=lambda: NOW, finder=unexpected,
        )
        self.assertEqual(record.ready, [self.doc_id])
        self.assertIsNone(record.transactions[-1][0][1][-1])
        self.assertEqual(record.transactions[-1][-1][0], members.MEMBER_CLOSE_FINISH_SQL)
        for transaction in record.transactions:
            for sql, _ in transaction:
                self.assertNotIn(sql, (assertions.INSERT_SQL, assertions.MARK_CITED_SQL, upload.TEXT_ENCODING_SQL,
                                       upload.FILE_PROPERTIES_SQL))

    def test_a_citation_across_a_chunk_boundary_keeps_the_same_chunks(self) -> None:
        maximum = pipeline.PIPELINES[pipeline.PIPELINE_VERSION].chunk_maximum
        cite = "1 Example 2"
        text = "x" * (maximum - len(" 1 ")) + " " + cite + " ends here."
        self.parse_outputs[allowlist.ACCEPTED_TYPES["text"].reader_key] = _text_wire(text)
        plain, cited = FakeRecord(), FakeRecord()
        self.run_job(plain)
        self.run_job(cited, finder=lambda copy: (found_at(copy, cite, "full", "case"),))
        baseline = [args for sql, args in plain.transactions[-1] if sql == documents.CHUNK_SQL]
        chunks = [args for sql, args in cited.transactions[-1] if sql == documents.CHUNK_SQL]
        self.assertEqual(chunks, baseline)
        row, = [args for sql, args in cited.transactions[-1] if sql == assertions.INSERT_SQL]
        start, end = row[3:5]
        boundary = chunks[0][7]
        assert isinstance(start, int) and isinstance(end, int) and isinstance(boundary, int)
        self.assertEqual(text[start:end], cite)
        self.assertLess(start, boundary)
        self.assertLess(boundary, end)

    def test_a_room_refusal_follows_the_content_free_citation_counts_and_elapsed_seconds(self) -> None:
        text = f"{MARKER} 1 Example 2. Id. 18 U.S.C. § 3553(a)."
        self.parse_outputs[allowlist.ACCEPTED_TYPES["text"].reader_key] = _text_wire(text)

        def find(copy: str) -> tuple[FoundCitation, ...]:
            return (found_at(copy, "1 Example 2", "full", "case"), found_at(copy, "Id.", "id", "case"))

        before_reserve: list[str] = []

        class RefusingRecord(FakeRecord):
            def reserve(self, doc_id: str, job_id: int, chunks: int) -> str:
                before_reserve.extend(entry.getMessage() for entry in logged.records)
                return super().reserve(doc_id, job_id, chunks)

        record = RefusingRecord()
        record.reserve_replies = [[(room.ROOM_REASON,)]]
        with self.assertLogs(upload.__name__, level="INFO") as logged:
            self.run_job(record, finder=find)
        self.assert_failed(record, self.doc_id, self.sha256, room.ROOM_REASON)
        line, = [entry for entry in before_reserve if "citations=" in entry]
        self.assertRegex(line, rf"^upload job_id={JOB_ID} doc_id={self.doc_id} chars={len(text)} "
                               r"citations=3 case_cite=2 statute=1 seconds=\d+\.\d+$")
        self.assertNotIn(MARKER, repr(logged.output))

    def test_reserve_skip_and_room_do_not_store_canonical_text_or_finish_ready(self) -> None:
        canonical = cas.object_path(hashlib.sha256(CANONICAL.encode()).hexdigest(), self.root)
        for answer in ("skip", room.ROOM_REASON):
            record = FakeRecord()
            record.reserve_replies = [[(answer,)]]
            with self.subTest(answer=answer), self.assertLogs(upload.__name__, level="INFO") as logged:
                self.run_job(record)
            reserve, = record.transactions[2]
            self.assertEqual(reserve[0], upload.RESERVE_SQL)
            self.assertEqual(reserve[1][:2], (self.doc_id, JOB_ID))
            self.assertIn(f"reserve={answer} chunks={reserve[1][2]}", logged.output[-1])
            self.assertFalse(canonical.exists())
            if answer == "skip":
                self.assertEqual(len(record.transactions), 3)
                self.assertIn("state=skip", logged.output[-1])
            else:
                self.assertEqual(len(record.transactions), 4)
                self.assert_failed(record, self.doc_id, self.sha256, room.ROOM_REASON)
        self.reading.assert_not_called()
        self.writer.assert_not_called()

    def test_unread_takes_one_reading_and_retries_the_same_count(self) -> None:
        canonical = cas.object_path(hashlib.sha256(CANONICAL.encode()).hexdigest(), self.root)
        for answer in ("unread", "skip", room.ROOM_REASON, "reserved"):
            self.writer.reset_mock()
            record = FakeRecord()
            record.reserve_replies = [[("unread",)], [(answer,)]]

            def read(record: FakeRecord = record) -> None:
                self.assertEqual(len(record.transactions), 3)
                self.assertEqual(record.transactions[-1][0][0], upload.RESERVE_SQL)
                self.assertFalse(canonical.exists())

            self.reading = Mock(side_effect=read)
            with self.subTest(answer=answer), self.assertLogs(upload.__name__, level="INFO") as logged:
                self.run_job(record)
            self.reading.assert_called_once_with()
            self.assertEqual(record.transactions[2], record.transactions[3])
            self.assertEqual(record.reserve_replies, [])
            self.assertIn(f"reserve={answer}", logged.output[-1])
            self.assertIn(f"chunks={record.transactions[2][0][1][2]}", logged.output[-1])
            self.assertEqual(self.writer.call_count, int(answer == "reserved"))
            if answer == "reserved":
                self.assertTrue(canonical.exists())
                self.assertEqual(record.transactions[-1][-1], (upload.SETTLE_SQL, (self.doc_id, JOB_ID)))
            elif answer == "skip":
                self.assertFalse(canonical.exists())
                self.assertEqual(len(record.transactions), 4)
            else:
                self.assertFalse(canonical.exists())
                self.assert_failed(record, self.doc_id, self.sha256,
                                   room.ROOM_REASON if answer == room.ROOM_REASON else "interrupted")
                self.assertEqual(len(record.transactions), 5)

    def test_failed_reading_closes_the_row_interrupted_without_retry_or_canonical_text(self) -> None:
        for reason in room.ROOM_FAILURE_REASONS:
            self.reading = Mock(side_effect=room.RoomFailure(reason))
            record = FakeRecord()
            record.reserve_replies = [[("unread",)]]
            with self.subTest(reason=reason), self.assertLogs(upload.__name__, level="INFO") as logged:
                self.run_job(record)
            self.reading.assert_called_once_with()
            self.assertEqual(len(record.transactions), 4)
            self.assert_failed(record, self.doc_id, self.sha256, "interrupted")
            self.assertIn(f"reserve=unread chunks={record.transactions[2][0][1][2]}", logged.output[-1])
            self.assertEqual([path for path in self.root.rglob("*") if path.is_file()], [
                cas.object_path(self.sha256, self.root),
            ])

    def test_default_reading_uses_the_attempt_record_and_closes_the_store(self) -> None:
        record = FakeRecord()
        record.reserve_replies = [[("unread",)], [("reserved",)]]
        configuration = Mock(spec=settings.Settings)
        with (
            patch.object(settings, "load_settings", return_value=configuration),
            patch.object(dense, "HttpxVectorStore") as store,
            patch.object(room, "take_reading") as read,
        ):
            upload.ingest(
                self.root, self.sockets, self.client_directory, self.doc_id, self.sha256, JOB_ID, record,
                parse_call=self.parse_call, counter_loader=self.counter, clock=lambda: NOW,
                monotonic=self.monotonic,
                finder=find_nothing, home=self.home,
            )
        store.assert_called_once_with(configuration)
        read.assert_called_once_with(configuration, record, store.return_value)
        store.return_value.close.assert_called_once_with()
        self.assertTrue(record.closed)
        self.assertEqual(record.transactions[2], record.transactions[3])
        self.assertEqual(record.transactions[-1][-1], (upload.SETTLE_SQL, (self.doc_id, JOB_ID)))

    def test_rerun_reserves_the_same_chunk_count(self) -> None:
        first, second = FakeRecord(), FakeRecord()
        for record in (first, second):
            self.run_job(record)
            chunks = sum(statement == documents.CHUNK_SQL for statement, _ in record.transactions[-1])
            self.assertEqual(record.transactions[2], ((upload.RESERVE_SQL, (self.doc_id, JOB_ID, chunks)),))
            self.assertEqual(record.transactions[-1][-1], (upload.SETTLE_SQL, (self.doc_id, JOB_ID)))
        self.assertEqual(first.transactions[2], second.transactions[2])
        self.reading.assert_not_called()

    def test_malformed_reserve_replies_refuse_as_database_failures(self) -> None:
        for rows in ([], [()], [("reserved", None)], [("reserved",), ("skip",)], [(None,)], [(True,)], [(MARKER,)]):
            record = FakeRecord()
            record.reserve_replies = [list(rows)]
            with self.subTest(rows=rows), self.assertRaises(documents.DocumentFailure) as raised:
                record.reserve(self.doc_id, JOB_ID, 17)
            self.assertEqual(raised.exception.reason, "database")
            self.assertNotIn(MARKER, repr(raised.exception))

    def test_deadline_uses_the_database_clock_and_is_anchored_before_the_read(self) -> None:
        record = FakeRecord()
        record.seconds_result = [(12.5,)]
        original_read = record.seconds_left

        def read(doc_id: str, job_id: int) -> float | None:
            self.monotonic.return_value = 103.0
            return original_read(doc_id, job_id)

        def parse(
            sockets: tuple[Path, ...], client_directory: Path, reader: str,
            source: BinaryIO, destination: Path, *, deadline: float, clock: Callable[[], float],
        ) -> Usage:
            usage = self.fake_parse(
                sockets, client_directory, reader, source, destination, deadline=deadline, clock=clock,
            )
            self.monotonic.return_value = 106.0
            return usage

        self.parse_call = Mock(side_effect=parse)
        with patch.object(record, "seconds_left", side_effect=read) as seconds_left:
            self.run_job(record)
        seconds_left.assert_called_once_with(self.doc_id, JOB_ID)
        self.assertEqual((upload.SECONDS_LEFT_SQL, record.time_reads), (
            "SELECT EXTRACT(EPOCH FROM (deadline_at - clock_timestamp()))::double precision "
            "FROM public.documents WHERE doc_id = %s AND profile = 'matter' "
            "AND status = 'processing' AND job_id = %s", [(self.doc_id, JOB_ID)],
        ))
        first, second = self.parse_call.call_args_list
        self.assertEqual(
            [first.args[2], second.args[2]], ["detect", allowlist.ACCEPTED_TYPES["text"].reader_key],
        )
        self.assertEqual([first.kwargs["deadline"], second.kwargs["deadline"]], [112.5, 112.5])
        self.assertEqual(self.writer.call_args.args[4], first.kwargs["deadline"])
        self.assertNotEqual(first.args[4], second.args[4])
        self.assertFalse(first.args[4].exists())
        self.assertFalse(second.args[4].exists())

    def test_properties_call_follows_each_eligible_type_and_precedes_chunks(self) -> None:
        for format_key in allowlist.FORMAT_FILE_TYPES:
            with self.subTest(format_key=format_key), self.assertLogs(upload.__name__, "INFO") as logged:
                self.parse_call.reset_mock()
                entry, file_type = allowlist.read_typed_wire(allowlist.typed_wire(format_key))
                self.parse_outputs = {"detect": allowlist.typed_wire(format_key), entry.reader_key: _text_wire(CANONICAL)}
                expected = ["detect", entry.reader_key]
                if format_key == "pdf":
                    self.parse_outputs["layout"] = b"layout"
                    expected.append("layout")
                if format_key in {"ooxml-word", "ooxml-sheet", "ooxml-presentation", "pdf"}:
                    key = propertywire.PDF_KIND if format_key == "pdf" else propertywire.PACKAGE_KIND
                    expected.append(key)
                    self.parse_outputs[key] = propertywire.write_wire(key, propertywire.Properties(None, None, MARKER))
                record = FakeRecord()
                record.seconds_result = [(limits.WALL_SECONDS,)]
                record.refusals[upload.BEGUN_AT_SQL] = documents.DocumentFailure("database")
                # Supply encoding facts alongside properties to exercise the finish order. The PDF's
                # stand-in text wire is no page wire, so the OCR routing is told no page owes a read.
                with (
                    patch.object(upload, "OUTPUT_BUILDERS", {entry.reader_key: upload.OUTPUT_BUILDERS["text"]}),
                    patch.object(upload.pdfpages, "ocr_owed", return_value=False),
                ):
                    self.run_job(record)
                self.assertEqual([call.args[2] for call in self.parse_call.call_args_list], expected)
                finished = record.transactions[-1]
                self.assertEqual(finished[0][0], upload.FINISH_READY_SQL)
                self.assertEqual(finished[0][1][-1], file_type)
                sql = [query for query, _ in finished]
                if file_type in upload.NO_PROPERTIES:
                    self.assertNotIn(upload.FILE_PROPERTIES_SQL, sql)
                    self.assertNotIn("properties=", str(logged.output))
                else:
                    index = sql.index(upload.TEXT_ENCODING_SQL) + 1
                    self.assertEqual(finished[index], (upload.FILE_PROPERTIES_SQL, (self.doc_id, JOB_ID, None, MARKER)))
                    self.assertEqual(sql[index + 1], documents.CHUNK_SQL)
                    self.assertIn(f"properties={expected[-1]} day=0 author=1", logged.output[0])
                self.assertNotIn(MARKER, repr(logged.output))

    def test_properties_use_the_upload_start_and_keep_the_author_across_the_cutoff(self) -> None:
        self.word_wire()
        key = propertywire.PACKAGE_KIND
        start = NOW - timedelta(days=6)
        for day, instant, keep in (
            (start.date(), start, True),
            (start.date(), start + timedelta(seconds=1), False),
            (start.date() + timedelta(days=1), None, True),
            (start.date() + timedelta(days=2), None, False),
        ):
            with self.subTest(day=day, instant=instant), self.assertLogs(upload.__name__, "INFO") as logged:
                self.parse_outputs[key] = propertywire.write_wire(key, propertywire.Properties(day, instant, MARKER))
                record = FakeRecord()
                record.seconds_result = [(limits.WALL_SECONDS,)]
                record.begun_result = [(start,)]
                self.run_job(record)
                self.assertEqual(record.transactions[1], ((upload.BEGUN_AT_SQL, (self.doc_id, JOB_ID)),))
                self.assertEqual(record.transactions[2][0][0], upload.LOCK_SQL)
                finished = record.transactions[-1]
                self.assertEqual(finished[0][0], upload.FINISH_READY_SQL)
                self.assertEqual([args for sql, args in finished if sql == upload.FILE_PROPERTIES_SQL],
                                 [(self.doc_id, JOB_ID, day if keep else None, MARKER)])
                self.assertIn(f"properties={key} day={int(keep)} author=1", logged.output[0])
                self.assertNotIn(MARKER, repr(logged.output))

    def test_missing_start_drops_both_and_a_bad_start_interrupts_before_reservation(self) -> None:
        self.word_wire()
        key = propertywire.PACKAGE_KIND
        self.parse_outputs[key] = propertywire.write_wire(key, propertywire.Properties(NOW.date(), None, MARKER))
        for rows in ([], [()], [(NOW, NOW)], [(NOW,), (NOW,)], [(None,)], [(MARKER,)], [(NOW.replace(tzinfo=None),)], None):
            with self.subTest(rows=rows), self.assertLogs(upload.__name__, "INFO") as logged:
                record = FakeRecord()
                record.seconds_result = [(limits.WALL_SECONDS,)]
                if rows is None:
                    record.refusals[upload.BEGUN_AT_SQL] = documents.DocumentFailure("database")
                else:
                    record.begun_result = rows
                self.run_job(record)
                self.assertNotIn(MARKER, repr(logged.output))
                if rows == []:
                    self.assertIn(f"properties={key} day=0 author=0", logged.output[0])
                    self.assertEqual(record.transactions[-1][0][0], upload.FINISH_READY_SQL)
                    self.assertNotIn(upload.FILE_PROPERTIES_SQL, [sql for sql, _ in record.transactions[-1]])
                else:
                    self.assert_failed(record, self.doc_id, self.sha256, "interrupted")
                    self.assertNotIn(upload.RESERVE_SQL, [group[0][0] for group in record.transactions])
                    self.assertIn("reason=database", logged.output[0])

    def test_property_fallbacks_keep_the_file_without_a_properties_statement(self) -> None:
        self.word_wire()
        key = propertywire.PACKAGE_KIND
        self.parse_outputs[key] = MARKER.encode()
        for reason in (*sorted(REASON_CODES), "wire", "deadline"):
            with self.subTest(reason=reason), self.assertLogs(upload.__name__, "INFO") as logged:
                self.parse_call.reset_mock()
                self.parse_failures = {key: ParseFailure(reason)} if reason in REASON_CODES else {}
                record = FakeRecord()
                seconds = upload.LAYOUT_RESERVE_SECONDS if reason == "deadline" else limits.WALL_SECONDS
                record.seconds_result = [(seconds,)]
                self.run_job(record)
                self.assertEqual(record.transactions[-1][0][0], upload.FINISH_READY_SQL)
                self.assertNotIn(upload.FILE_PROPERTIES_SQL, [sql for sql, _ in record.transactions[-1]])
                self.assertNotIn(upload.BEGUN_AT_SQL, [group[0][0] for group in record.transactions])
                self.assertEqual(self.parse_call.call_count, 2 if reason == "deadline" else 3)
                self.assertEqual([line.getMessage() for line in logged.records if "properties=" in line.getMessage()], [
                    f"upload job_id={JOB_ID} doc_id={self.doc_id} properties={key} properties_fallback={reason}",
                ])
                self.assertNotIn(MARKER, repr(logged.output))

    def test_properties_reply_fault_and_oversize_fall_back_from_a_bounded_read(self) -> None:
        self.word_wire()
        key = propertywire.PACKAGE_KIND
        opened = Path.open
        sizes: list[int] = []
        fault = False

        class Reply:
            def __init__(self, handle: BinaryIO) -> None:
                self.handle = handle

            def __enter__(self) -> "Reply":
                return self

            def __exit__(self, *exc: object) -> None:
                self.handle.close()

            def read(self, size: int = -1) -> bytes:
                sizes.append(size)
                return self.handle.read(size)

        def open_reply(path: Path, *args: Any, **kwargs: Any) -> Any:
            mode = args[0] if args else kwargs.get("mode", "r")
            if mode != "rb" or path.parent != self.staging or self.parse_call.call_args.args[2] != key:
                return opened(path, *args, **kwargs)
            if fault:
                raise OSError(MARKER)
            return Reply(opened(path, "rb"))

        wire = propertywire.write_wire(key, propertywire.Properties(None, None, MARKER))
        for fault, output, reason in ((True, wire, "local"), (False, wire * 1000, "wire")):
            with self.subTest(reason=reason), self.assertLogs(upload.__name__, "INFO") as logged, \
                    patch.object(Path, "open", open_reply):
                sizes.clear()
                self.parse_outputs[key] = output
                record = FakeRecord()
                record.seconds_result = [(limits.WALL_SECONDS,)]
                self.run_job(record)
                self.assertEqual(record.transactions[-1][0][0], upload.FINISH_READY_SQL)
                self.assertNotIn(upload.FILE_PROPERTIES_SQL, [sql for sql, _ in record.transactions[-1]])
                self.assertEqual([line.getMessage() for line in logged.records if "properties=" in line.getMessage()], [
                    f"upload job_id={JOB_ID} doc_id={self.doc_id} properties={key} properties_fallback={reason}",
                ])
                self.assertEqual(sizes, [] if fault else [propertywire.MAX_WIRE_BYTES + 1])
                self.assertNotIn(MARKER, repr(logged.output))

    def test_properties_wait_uses_the_row_deadline_for_busy_and_cancelled(self) -> None:
        self.word_wire()
        start = self.monotonic.return_value
        deadline = start + limits.WALL_SECONDS
        key = propertywire.PACKAGE_KIND
        self.parse_outputs[key] = b""
        for reason in ("busy", "cancelled"):
            for now in (deadline - 1, deadline, deadline + 1):
                with self.subTest(reason=reason, now=now), self.assertLogs(upload.__name__, "INFO") as logged:
                    record = FakeRecord()
                    record.seconds_result = [(limits.WALL_SECONDS,)]
                    self.monotonic.side_effect = [start, start, start, now, now]
                    self.parse_failures = {key: ParseFailure(reason)}
                    self.run_job(record)
                    self.assertEqual(self.parse_call.call_args.kwargs["deadline"], deadline - upload.LAYOUT_RESERVE_SECONDS)
                    if now < deadline:
                        self.assertIn(f"properties_fallback={reason}", logged.output[0])
                        self.assertEqual(record.transactions[-1][0][0], upload.FINISH_READY_SQL)
                    else:
                        self.assert_failed(record, self.doc_id, self.sha256, "deadline")
                        self.assertNotIn("properties_fallback", repr(logged.output))

    def test_old_server_and_failed_properties_reader_both_leave_the_upload_ready(self) -> None:
        parts = _parts(_paragraph("Fictitious exhibit"))
        parts["_rels/.rels"] = parts["_rels/.rels"].replace(
            "</Relationships>",
            '<Relationship Id="facts" Type="http://schemas.openxmlformats.org/package/2006/'
            'relationships/metadata/core-properties" Target="missing.xml"/></Relationships>',
        )
        original = zip_bytes(parts)
        digest, doc_id = self.store(original)
        old = {key: target for key, target in READERS.items() if key not in upload.PROPERTY_READERS.values()}
        for registry, reason in ((old, "invalid"), (READERS, "reader")):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory(dir="/tmp") as directory:
                root = Path(directory)
                for name in ("spool", "scratch", "private"):
                    (root / name).mkdir()
                path = root / "spool" / "parse.sock"
                service = server.ParseServer(
                    root / "scratch", readers=registry, limits=TEST_LIMITS,
                    watch_factory=partial(Watch, TEST_LIMITS),
                )
                record = FakeRecord()
                record.seconds_result = [(limits.WALL_SECONDS,)]
                self.parse_exceptions.clear()
                stop = Event()
                with server.bind_listener(path, 0o660) as listener, ThreadPoolExecutor(max_workers=1) as pool:
                    serving = pool.submit(service.serve, listener, stop)
                    try:
                        with self.assertLogs(upload.__name__, "INFO") as logged:
                            upload.ingest(
                                self.root, (path,), root / "private", doc_id, digest, JOB_ID, record,
                                parse_call=self.observe_parse, counter_loader=self.counter, clock=lambda: NOW,
                                finder=find_nothing, home=self.home,
                            )
                    finally:
                        stop.set()
                        serving.result(timeout=OVERLAP_LIMIT_SECONDS)
                self.assertEqual([exc.reason for exc in self.parse_exceptions], [reason])
                self.assertEqual(record.transactions[-1][0][0], upload.FINISH_READY_SQL)
                self.assertNotIn(upload.FILE_PROPERTIES_SQL, [sql for sql, _ in record.transactions[-1]])
                self.assertIn(f"properties={propertywire.PACKAGE_KIND} properties_fallback={reason}", repr(logged.output))

    def test_reader_key_and_ready_type_come_from_the_accepted_entry(self) -> None:
        accepted = allowlist.AcceptedType("fictitious-type", "fictitious-reader", "fictitious files")
        self.parse_outputs = {
            "detect": b"fictitious-type moon", accepted.reader_key: _text_wire(CANONICAL),
        }
        record = FakeRecord()
        build = Mock(wraps=upload.OUTPUT_BUILDERS[allowlist.ACCEPTED_TYPES["text"].reader_key])
        with (
            patch.object(allowlist, "read_typed_wire", return_value=(accepted, "moon")) as read,
            patch.object(upload, "OUTPUT_BUILDERS", {accepted.reader_key: build}),
            self.assertLogs(upload.__name__, level="INFO") as output,
        ):
            self.run_job(record)
        self.assertEqual(record.transactions[-1][0][0], upload.FINISH_READY_SQL)
        read.assert_called_once_with(self.parse_outputs["detect"])
        self.assertEqual(record.transactions[-1][0][1][-1], "moon")
        self.assertEqual([call.args[2] for call in self.parse_call.call_args_list], ["detect", accepted.reader_key])
        self.assertNotIn("properties=", repr(output.output))
        build.assert_called_once_with(
            self.parse_call.call_args.args[4], None, pipeline.PIPELINES[pipeline.PIPELINE_VERSION], len,
        )
        self.assertIn(f"state=ready type={accepted.key}", "\n".join(output.output))

    def test_server_refusing_detect_as_invalid_supplies_only_the_accepted_key(self) -> None:
        accepted = allowlist.ACCEPTED_TYPES["text"]
        self.parse_failures = {"detect": ParseFailure("invalid")}
        self.parse_outputs["filetype"] = accepted.key.encode("ascii")
        record = FakeRecord()
        with self.assertLogs(upload.__name__, "INFO") as logged:
            self.run_job(record)
        self.assertNotIn("properties=", repr(logged.output))
        calls = self.parse_call.call_args_list
        self.assertEqual([call.args[2] for call in calls], ["detect", "filetype", accepted.reader_key])
        self.assertEqual(calls[0].kwargs["deadline"], calls[1].kwargs["deadline"])
        canonical = hashlib.sha256(CANONICAL.encode()).hexdigest()
        self.assertEqual(record.transactions[-1][0], (
            upload.FINISH_READY_SQL, (self.doc_id, JOB_ID, self.sha256, canonical, NOW, None),
        ))

    def test_detect_failing_by_any_other_reason_makes_no_second_type_call(self) -> None:
        for reason in sorted(set(upload.PARSE_ROW_REASONS) - {"invalid"}):
            with self.subTest(reason=reason):
                self.parse_call.reset_mock()
                self.parse_failures = {"detect": ParseFailure(reason, admitted=True)}
                self.run_job(FakeRecord())
                self.assertEqual([call.args[2] for call in self.parse_call.call_args_list], ["detect"])

    def test_invalid_type_check_output_ends_the_attempt_as_interrupted(self) -> None:
        accepted = allowlist.ACCEPTED_TYPES["text"].key.encode("ascii")
        for data in (
            b"", MARKER.encode(), b"filetype", accepted, b"sheet pdf", accepted + b"\n", b"\xff", accepted + b"\x00",
        ):
            with self.subTest(data=data), self.assertLogs(upload.__name__, level="INFO") as output:
                self.parse_call.reset_mock()
                self.parse_outputs["detect"] = data
                record = FakeRecord()
                self.run_job(record)
                self.assert_failed(record, self.doc_id, self.sha256, "interrupted")
                self.parse_call.assert_called_once()
                self.assertEqual(self.parse_call.call_args.args[2], "detect")
                self.assertFalse(self.parse_call.call_args.args[4].exists())
                self.assertIn(f"doc_id={self.doc_id} reason=local", "\n".join(output.output))
                self.assertNotIn(MARKER, "\n".join(output.output))
        self.counter.assert_not_called()

    def test_parse_destinations_are_removed_when_either_call_fails(self) -> None:
        reader_keys = ("detect", allowlist.ACCEPTED_TYPES["text"].reader_key)
        for index, reader in enumerate(reader_keys):
            with self.subTest(reader=reader):
                self.parse_call.reset_mock()
                self.parse_failures = {reader: ParseFailure("reader", admitted=True)}
                record = FakeRecord()
                self.run_job(record)
                self.assert_failed(record, self.doc_id, self.sha256, "unparseable")
                calls = self.parse_call.call_args_list
                self.assertEqual([call.args[2] for call in calls], list(reader_keys[:index + 1]))
                destinations = {call.args[4] for call in calls}
                self.assertEqual(len(destinations), len(calls))
                for destination in destinations:
                    self.assertFalse(destination.exists())
        self.counter.assert_not_called()

    def test_no_row_or_no_time_left_ends_at_the_deadline(self) -> None:
        for rows in ([], [(0.0,)], [(-1.0,)]):
            with self.subTest(rows=rows), patch.object(cas, "get") as get:
                record = FakeRecord()
                record.seconds_result = rows
                self.run_job(record)
                self.assert_failed(record, self.doc_id, None, "deadline")
                get.assert_not_called()
        self.parse_call.assert_not_called()
        self.counter.assert_not_called()
        self.assertFalse(self.staging.exists())

    def test_two_layouts_cannot_change_the_holders_reservation_before_settlement(self) -> None:
        holder, waiter = FakeRecord(), FakeRecord()
        waiting, released = Event(), Event()
        waiter.locks = [False]
        reservation: list[int] = []
        sizes: list[int] = []
        reserve = holder.reserve
        settle = holder.finish_document_ready
        close = holder.close

        def reserve_layout(doc_id: str, job_id: int, size: int) -> str:
            reservation.append(size)
            return reserve(doc_id, job_id, size)

        def finish(*args: Any, **kwargs: Any) -> None:
            self.assertTrue(waiting.wait(OVERLAP_LIMIT_SECONDS))
            self.assertEqual(reservation, [len(args[7])])
            settle(*args, **kwargs)
            self.assertEqual(holder.transactions[-1][-1], (upload.SETTLE_SQL, (self.doc_id, JOB_ID)))

        def unlock() -> None:
            close()
            waiter.seconds_result = []
            released.set()

        def wait(seconds: float) -> None:
            self.assertEqual(seconds, upload.LOCK_RETRY_SECONDS)
            self.assertEqual(waiter.transactions[-1][0][0], upload.LOCK_SQL)
            self.assertFalse(waiter.closed)
            waiting.set()
            self.assertTrue(released.wait(OVERLAP_LIMIT_SECONDS))

        original_rows = upload._rows

        def rows(*args: Any) -> upload._Rows:
            result = original_rows(*args)
            sizes.append(len(result[2]))
            return result

        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            patch.object(holder, "reserve", side_effect=reserve_layout),
            patch.object(waiter, "reserve", side_effect=reserve_layout),
            patch.object(holder, "finish_document_ready", side_effect=finish),
            patch.object(holder, "close", side_effect=unlock),
            patch.object(upload, "_rows", side_effect=rows),
            self.assertLogs(upload.__name__, "INFO") as logged,
        ):
            def overlap(*args: object) -> nullcontext[homes.Handle]:
                maximum = pipeline.PIPELINES[pipeline.PIPELINE_VERSION].chunk_maximum
                self.parse_outputs[allowlist.ACCEPTED_TYPES["text"].reader_key] = _text_wire(CANONICAL * maximum)
                self.sleep = Mock(side_effect=wait)
                pending.append(pool.submit(self.run_job, waiter))
                return nullcontext(homes.Handle(homes.Counts()))

            pending: list[Future[None]] = []
            self.writer.side_effect = overlap
            self.run_job(holder)
            pending[0].result(timeout=OVERLAP_LIMIT_SECONDS)
        self.assertGreater(sizes[1], sizes[0])
        self.assertEqual(reservation, sizes[:1])
        self.assertEqual([transaction[0][0] for transaction in waiter.transactions], [upload.START_SQL, upload.LOCK_SQL])
        self.assertEqual(waiter.time_reads, [(self.doc_id, JOB_ID)] * 2)
        self.assertIn(f"state=busy chunks={sizes[1]}", logged.output[-1])
        self.assertNotIn(MARKER, repr(logged.output))
        self.writer.assert_called_once()

    def test_duplicate_parse_failure_waits_for_the_embedding_holder_to_finish_ready(self) -> None:
        holder, duplicate = FakeRecord(), FakeRecord()
        duplicate.locks = [False]
        waiting, released = Event(), Event()
        close = holder.close

        def wait(seconds: float) -> None:
            self.assertEqual(seconds, upload.LOCK_RETRY_SECONDS)
            waiting.set()
            self.assertTrue(released.wait(OVERLAP_LIMIT_SECONDS))

        def unlock() -> None:
            close()
            duplicate.seconds_result = []
            released.set()

        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            patch.object(holder, "close", side_effect=unlock),
            self.assertLogs(upload.__name__, "INFO") as logged,
        ):
            def overlap(*args: object) -> nullcontext[homes.Handle]:
                self.parse_call.side_effect = ParseFailure("reader", admitted=True)
                self.sleep.side_effect = wait
                pending.append(pool.submit(self.run_job, duplicate))
                self.assertTrue(waiting.wait(OVERLAP_LIMIT_SECONDS))
                return nullcontext(homes.Handle(homes.Counts()))

            pending: list[Future[None]] = []
            self.writer.side_effect = overlap
            self.run_job(holder)
            pending[0].result(timeout=OVERLAP_LIMIT_SECONDS)
        self.assertEqual(holder.transactions[-1][-1], (upload.SETTLE_SQL, (self.doc_id, JOB_ID)))
        self.assertEqual([group[0][0] for group in duplicate.transactions], [upload.START_SQL, upload.LOCK_SQL])
        self.assertIn("state=busy", logged.output[-1])
        self.writer.assert_called_once()

    def test_failure_before_reservation_locks_before_closing_a_file_or_zip(self) -> None:
        record = FakeRecord()
        self.parse_call.side_effect = ParseFailure("reader", admitted=True)
        self.run_job(record)
        self.assertEqual(record.transactions[-2], ((upload.LOCK_SQL, (upload.LOCK_CLASS, self.doc_id)),))
        self.assert_failed(record, self.doc_id, self.sha256, "unparseable")

        for left in (None, [], [(0.0,)]):
            with self.subTest(left=left):
                record = FakeRecord()
                if left is not None:
                    record.locks = [False]
                    record.seconds_result = left
                    self.sleep.side_effect = None
                with patch.object(members, "closing_pass", side_effect=OSError(MARKER)):
                    self.run_job(record, attempt=JOB_ID + 1)
                self.assertEqual(record.transactions[0], ((upload.LOCK_SQL, (upload.LOCK_CLASS, self.doc_id)),))
                if left is None:
                    self.assertEqual(record.transactions[-1][0][0], upload.FINISH_FAILED_SQL)
                    self.assertEqual(record.transactions[-1][0][1][:2], (self.doc_id, JOB_ID + 1))
                else:
                    self.assertEqual([group[0][0] for group in record.transactions],
                                     [upload.LOCK_SQL, upload.EXPIRE_SQL] if left else [upload.LOCK_SQL])
        self.writer.assert_not_called()

    def test_waiter_takes_the_lock_after_the_holder_dies(self) -> None:
        record = FakeRecord()
        record.locks = [False, True]

        def release(seconds: float) -> None:
            self.assertEqual(seconds, upload.LOCK_RETRY_SECONDS)
            self.assertEqual([transaction[0][0] for transaction in record.transactions], [upload.START_SQL, upload.LOCK_SQL])
            self.writer.assert_not_called()

        self.sleep.side_effect = release
        self.run_job(record)
        self.sleep.assert_called_once_with(upload.LOCK_RETRY_SECONDS)
        self.assertEqual(record.time_reads, [(self.doc_id, JOB_ID)] * 2)
        self.assertEqual([transaction[0][0] for transaction in record.transactions], [
            upload.START_SQL, upload.LOCK_SQL, upload.LOCK_SQL, upload.RESERVE_SQL, upload.FINISH_READY_SQL,
        ])
        self.assertEqual(record.transactions[-1][-1][0], upload.SETTLE_SQL)
        self.writer.assert_called_once()

    def test_waiter_expires_the_document_without_a_reserve_or_an_upload_failure(self) -> None:
        def expire(seconds: float) -> None:
            record.seconds_result = [(left,)]

        self.sleep.side_effect = expire
        for left in (0.0, -0.5):
            record = FakeRecord()
            record.locks = [False]
            record.expire_result = [("failed", "deadline", None, NOW)]

            with self.subTest(left=left), self.assertLogs(upload.__name__, "INFO") as logs:
                self.run_job(record)
            self.assertEqual([transaction[0][0] for transaction in record.transactions], [
                upload.START_SQL, upload.LOCK_SQL, upload.EXPIRE_SQL,
            ])
            self.assertEqual(record.transactions[-1][0][1], (self.doc_id,))
            self.assertIn("state=deadline", logs.output[-1])
            self.assertNotIn(MARKER, repr(logs.output))
        self.writer.assert_not_called()

    def test_lock_acquired_after_the_row_finished_leaves_the_guarded_skip_alone(self) -> None:
        record = FakeRecord()
        record.reserve_replies = [[("skip",)]]
        self.run_job(record)
        self.assertEqual([transaction[0][0] for transaction in record.transactions], [
            upload.START_SQL, upload.LOCK_SQL, upload.RESERVE_SQL,
        ])
        self.writer.assert_not_called()

    def test_zip_close_anchors_one_read_to_the_attempt_and_writes_the_listing_inside_the_home(self) -> None:
        attempt = JOB_ID + 1
        record = FakeRecord()
        built = listing.Listing(CANONICAL, [0], [len(CANONICAL)])
        started = self.monotonic.return_value
        record.seconds_result = [(101.25,)]
        read = record.time_left

        def elapsed(doc_id: str, job_id: int) -> float | None:
            self.monotonic.return_value += 3
            return read(doc_id, job_id)

        @contextmanager
        def write(
            doc_id: str, job_id: int, chunks: Sequence[chunker.NewChunk], text: str,
            deadline: float, monotonic: Callable[[], float],
        ) -> Iterator[homes.Handle]:
            self.assertEqual((doc_id, job_id, text), (self.doc_id, attempt, built.text))
            self.assertEqual(deadline, started + record.seconds_result[0][0])
            self.assertIs(monotonic, self.monotonic)
            self.assertEqual(record.transactions[-1][0], (upload.RESERVE_SQL, (doc_id, attempt, len(chunks))))
            yield homes.Handle(homes.Counts(embedded=1, seconds=0.125))
            self.assertEqual(record.transactions[-1][-2:], (
                (upload.SETTLE_SQL, (doc_id, attempt)),
                (members.MEMBER_CLOSE_FINISH_SQL, (doc_id, attempt, built.starts, built.ends)),
            ))

        self.home = write
        with (
            patch.object(members, "closing_pass", return_value=("run", built)),
            patch.object(record, "time_left", side_effect=elapsed),
            self.assertLogs(upload.__name__, "INFO") as logged,
        ):
            self.run_job(record, attempt=attempt)
        self.assertEqual(record.time_reads, [(self.doc_id, attempt)])
        self.assertEqual(record.transactions[0], ((upload.LOCK_SQL, (upload.LOCK_CLASS, self.doc_id)),))
        self.assertIn("state=ready type=zip", logged.output[-1])
        self.assertIn("embedded=1 home_seconds=0.125 seconds=", logged.output[-1])
        self.assertNotIn(MARKER, repr(logged.output))

    def test_waiting_zip_close_uses_the_first_pass_identity_and_stops_after_the_row_closes(self) -> None:
        record = FakeRecord()
        record.locks = [False]
        record.seconds_result = []
        self.sleep.side_effect = None
        with (
            patch.object(members, "closing_pass", return_value=("run", listing.Listing(CANONICAL, [], []))),
            self.assertLogs(upload.__name__, "INFO") as logged,
        ):
            self.run_job(record, attempt=JOB_ID + 1)
        self.assertEqual(record.time_reads, [(self.doc_id, JOB_ID + 1)])
        self.assertEqual(record.transactions, [((upload.LOCK_SQL, (upload.LOCK_CLASS, self.doc_id)),)])
        self.assertIn("state=busy", logged.output[-1])
        self.writer.assert_not_called()

    def test_overlapping_executions_of_one_job_keep_their_own_outputs(self) -> None:
        def overlapped(
            sockets: tuple[Path, ...], client_directory: Path, reader: str,
            source: BinaryIO, destination: Path, *, deadline: float, clock: Callable[[], float],
        ) -> Usage:
            usage = self.fake_parse(
                sockets, client_directory, reader, source, destination, deadline=deadline, clock=clock,
            )
            if reader == overlap_reader:
                # The second execution runs whole while the first holds its unread output.
                upload.ingest(
                    self.root, self.sockets, self.client_directory, self.doc_id, self.sha256, JOB_ID, second,
                    parse_call=self.fake_parse, counter_loader=self.counter, clock=lambda: NOW,
                    monotonic=self.monotonic,
                    finder=find_nothing, home=self.home,
                )
                self.assertEqual(destination.read_bytes(), self.parse_outputs[reader])
            return usage

        for overlap_reader in ("detect", allowlist.ACCEPTED_TYPES["text"].reader_key):
            with self.subTest(reader=overlap_reader):
                first, second = FakeRecord(), FakeRecord()
                self.parse_call = Mock(side_effect=overlapped)
                self.run_job(first)
                for record in (first, second):
                    self.assertEqual(len(record.transactions), 4)
                    self.assertEqual(record.transactions[-1][0][0], upload.FINISH_READY_SQL)

    def test_malformed_seconds_reply_ends_the_attempt_as_interrupted(self) -> None:
        for rows in (
            [()], [(1.0, 2.0)], [(1.0,), (2.0,)], [(None,)], [("fictitious",)],
            [(True,)], [(float("nan"),)], [(float("inf"),)],
        ):
            with self.subTest(rows=rows), patch.object(cas, "get") as get:
                record = FakeRecord()
                record.seconds_result = rows
                self.run_job(record)
                self.assert_failed(record, self.doc_id, None, "interrupted")
                get.assert_not_called()
        self.parse_call.assert_not_called()
        self.counter.assert_not_called()

    def observe_parse(
        self, sockets: tuple[Path, ...], client_directory: Path, reader: str,
        source: BinaryIO, destination: Path, *, deadline: float, clock: Callable[[], float],
    ) -> Usage:
        try:
            return parsing.parse_file(
                sockets, client_directory, reader, source, destination,
                deadline=deadline, clock=clock, measures=self.measures,
            )
        except ParseFailure as failure:
            self.parse_exceptions.append(failure)
            raise

    def server_job(
        self, spool: Path, record: ContainerRecord,
        doc_id: str, sha256: str, job_id: int, *, depth: int = 1, attempt: int | None = None,
    ) -> None:
        upload.ingest(
            self.root, (spool / "spool" / "parse.sock",), spool / "private",
            doc_id, sha256, job_id, record,
            parse_call=self.observe_parse,
            counter_loader=self.counter, clock=lambda: NOW, depth=depth, attempt=attempt,
            finder=find_nothing, home=self.home,
        )

    def read_archive(self, spool: Path, data: bytes) -> tuple[ContainerRecord, str]:
        digest, container = self.store(data)
        record = ContainerRecord()
        record.statuses[container] = "processing"
        run = partial(self.server_job, spool, record)
        run(container, digest, JOB_ID)
        self.assertEqual(record.statuses[container], "processing")
        # Each pass can enqueue another level. Its close follows all of those jobs.
        for index, (child, name, depth) in enumerate(record.jobs, 1):
            run(child, name, JOB_ID + index, depth=depth)
            self.assertEqual(record.statuses[container], "processing")
            self.assertIn(record.statuses[child], {"processing", "ready"})
        for index, (parent, (name, attempt)) in enumerate(reversed(record.sealed.items()), len(record.jobs) + 1):
            run(parent, name, JOB_ID + index, attempt=attempt)
            self.assertEqual(record.statuses[parent], "ready")
        self.assertEqual(record.ready[-1], container)
        self.assertFalse(record.manifests)
        return record, container

    def test_real_server_depth_refuses_the_last_archive_without_storing_it(self) -> None:
        inner = _archive({"fictitious.txt": b"An invented note."})
        data = inner
        for depth in range(limits.NESTING_DEPTH - 1, 0, -1):
            data = _archive({f"level-{depth}.zip": data})
        with running_server() as spool:
            record, container = self.read_archive(spool, data)
        parent = container
        self.assertEqual([depth for _, _, depth in record.jobs], list(range(2, limits.NESTING_DEPTH)))
        for child, _, _ in record.jobs:
            self.assertEqual(record.links[parent], {0: (child, None)})
            parent = child
        self.assertEqual(record.links[parent], {0: (None, "nesting")})
        self.assertEqual(record.ready, [child for child, _, _ in reversed(record.jobs)] + [container])
        self.assertFalse(cas.object_path(hashlib.sha256(inner).hexdigest(), root=self.root).exists())

    def test_real_server_member_refusals_leave_only_the_container_ready(self) -> None:
        # A small ratio floor lets the invented repetitive member fit the server's scratch space.
        bounds = replace(TEST_LIMITS, member_ratio_floor_bytes=1)
        with running_server(bounds) as spool:
            for reason, data in (
                ("ratio", _archive({"long.txt": b"A" * (bounds.member_ratio * 64)})),
                ("encrypted", _archive({"locked": b"Invented secret."}, encrypted="locked")),
                ("path", _archive({"../outside": b"Invented path."})),
                ("zeros", _archive({"blank": bytes(64)})),
            ):
                with self.subTest(reason=reason):
                    record, container = self.read_archive(spool, data)
                    self.assertEqual(record.links[container], {0: (None, reason)})
                    self.assertEqual(record.jobs, [])
                    self.assertEqual(record.ready, [container])

    def test_real_server_mixed_archive_finishes_after_the_accepted_files(self) -> None:
        files = {
            "invented/first.txt": b"A leaf from an invented tree.",
            "other/second.txt": b"Another invented leaf.",
            "counts.csv": next(case.data for case in TYPE_CASES if case.format_key == "delimited"),
            "nothing": b"", "blank": bytes(64),
            "audio": next(case.data for case in TYPE_CASES if case.format_key == "wav"),
            "locked": b"An invented secret.", "../outside": b"Invented path.",
        }
        with running_server() as spool:
            record, container = self.read_archive(spool, _archive(files, encrypted="locked"))
        accepted = [upload.document_id(hashlib.sha256(files[path]).hexdigest()) for path in list(files)[:3]]
        self.assertEqual(record.ready, [*accepted, container])
        self.assertEqual(set(record.statuses), {*accepted, container})
        links = record.links[container]
        self.assertEqual([links[i] for i in range(len(accepted))], [(child, None) for child in accepted])
        reasons = ["empty", "zeros", "media", "encrypted", "path"]
        self.assertEqual([links[i] for i in range(len(accepted), len(files))], [(None, reason) for reason in reasons])
        self.assertEqual(Counter(reason for _, reason in links.values() if reason), Counter(reasons))

    def test_real_server_presentation_named_as_text_and_carried_in_an_archive(self) -> None:
        blocks = ("Invented beacon", "Invented harbor", "Invented island")
        source = self.root.parent / "invented-slides.txt"
        parts = deck_parts(*map(_shape, reversed(blocks)), first="5")
        # The reader fixture uses a custom main part. The byte check needs the conventional name.
        source.write_bytes(zip_bytes({
            name.replace("show/", "ppt/").replace("main.xml", "presentation.xml"):
                xml.replace("show/main.xml", "ppt/presentation.xml")
            for name, xml in parts.items()
        }))
        data = source.read_bytes()
        digest, doc_id = self.store(data)
        with running_server() as spool:
            single = ContainerRecord()
            with self.assertLogs(upload.__name__, level="INFO") as logged:
                self.server_job(spool, single, doc_id, digest, JOB_ID)
            self.assertEqual(single.ready, [doc_id])
            self.assertFalse(single.links)
            finished = single.transactions[-1]
            text = "\n\n".join(blocks)
            self.assertEqual(cas.get(RealHost(), single.canonical[doc_id], root=self.root), text.encode())
            anchors = [params for sql, params in finished if sql == documents.ANCHOR_SQL]
            for number, (anchor, block) in enumerate(zip(anchors, blocks, strict=True), 5):
                self.assertEqual(anchor[3:5], ("slide", str(number)))
                self.assertEqual(anchor[5:7], (text.index(block), text.index(block) + len(block)))
            self.assertEqual({anchor[3] for anchor in anchors}, {"slide"})
            self.assert_chunk_ids(single, tuple(
                (text.index(block), text.index(blocks[i + 1]) if i + 1 < len(blocks) else len(text))
                for i, block in enumerate(blocks)
            ), doc_id=doc_id)
            ready, = [line for line in logged.output if "state=ready" in line]
            self.assertIn(f"type={allowlist.ACCEPTED_TYPES['presentation'].key}", ready)
            self.assertIn(f"anchors={len(blocks)} slides={len(blocks)} ", ready)
            self.assertIn(f" paragraphs={len(blocks)} ", ready)
            self.assertNotIn(blocks[0], ready)
            record, container = self.read_archive(spool, _archive({"invented.pptx": data}))
        self.assertEqual(record.links, {container: {0: (doc_id, None)}})
        self.assertEqual(record.jobs, [(doc_id, digest, 2)])
        self.assertEqual(record.ready, [doc_id, container])
        self.assertEqual(record.canonical[doc_id], single.canonical[doc_id])

    def test_real_parse_server_three_text_members_finish_before_their_container(self) -> None:
        # The names, text and job numbers belong to an invented upload.
        files = {
            "zeta.txt": "A note about an invented harbor.",
            "invented/café.txt": "A second note about the fictional pier.",
            "alpha.txt": "The invented boat came home.",
        }
        digest, container = self.store(_archive({path: body.encode() for path, body in files.items()}))
        record = ContainerRecord()
        record.statuses[container] = "processing"
        with running_server() as spool:
            run = partial(self.server_job, spool, record)

            run(container, digest, JOB_ID)
            self.assertEqual(record.statuses[container], "processing")
            self.assertEqual(record.ready, [])
            self.assertEqual(len(record.jobs), len(files))
            expected = []
            for body in files.values():
                name = hashlib.sha256(body.encode()).hexdigest()
                expected.append((upload.document_id(name), name, 2))
            self.assertEqual(record.jobs, expected)
            self.assertEqual(record.links[container], {i: (item[0], None) for i, item in enumerate(expected)})
            self.assertEqual(record.sealed[container], (digest, JOB_ID))
            for index, (child, name, depth) in enumerate(record.jobs, 1):
                run(child, name, JOB_ID + index, depth=depth)
                self.assertEqual(record.statuses[child], "ready")
                self.assertEqual(record.statuses[container], "processing")
                if index == len(files) - 1:
                    run(container, digest, JOB_ID + len(files) + 1, attempt=JOB_ID)
                    self.assertEqual(record.statuses[container], "processing")
                    self.assertIn(container, record.manifests)
                    self.assertNotIn(container, record.canonical)
            run(container, digest, JOB_ID + len(files) + 2, attempt=JOB_ID)
        self.assertEqual(record.ready, [child for child, _, _ in expected] + [container])
        self.assertNotIn(upload.TEXT_ENCODING_SQL, [sql for sql, _ in record.transactions[-1]])
        self.assertNotIn(upload.FILE_PROPERTIES_SQL, [sql for sql, _ in record.transactions[-1]])
        self.assertEqual(record.statuses[container], "ready")
        self.assertNotIn(container, record.manifests)
        text = cas.get(RealHost(), record.canonical[container], root=self.root)
        assert isinstance(text, bytes)
        listing = text.decode()
        self.assertEqual(listing, "\n".join((
            "This zip archive holds 3 files. GIDEON read 3 and did not read 0.", *files,
        )))
        for position, path in enumerate(files):
            start, end = record.offsets[container, position]
            self.assertEqual(listing[start:end], path)
        self.assertEqual(list(self.staging.iterdir()), [])

    def test_real_server_word_transcript_keeps_paragraphs_and_adds_times(self) -> None:
        facts = (("Recording", "Kite"), ("SHA-256", "Invented digest"))
        notice = ("Draft for review", "Legend for corrections")
        appearances = ("Speaker", "Jo")
        note = "[00:00:02] Check wind"
        first = "[00:00:07]* Jo: Café\nupstairs"
        under = "Original words"
        second = "[00:00:07]  Land"
        camera = ("What the camera showed", "[00:00:09]  Sky")
        record_label = "Processing record"
        record_row = ("Engine", "Wind")
        body = (
            _paragraph("Invented flight") + _word_table(*facts) + "".join(map(_paragraph, notice))
            + _paragraph("Appearances") + _word_table(appearances) + _paragraph(note)
            + _paragraph(first.replace("\n", "</w:t><w:br/><w:t>"))
            + _paragraph(under) + _paragraph(second) + "".join(map(_paragraph, camera))
            + _paragraph(record_label) + _word_table(record_row)
        )
        blocks = (
            "Invented flight", *("\t".join(row) for row in facts), *notice, "Appearances",
            "\t".join(appearances), note, first, under, second, *camera, record_label, "\t".join(record_row),
        )
        text = "\n\n".join(blocks)
        canonical = hashlib.sha256(text.encode()).hexdigest()
        digest, doc_id = self.store(zip_bytes(_parts(body)))
        record = ContainerRecord()
        with running_server() as spool, self.assertLogs(upload.__name__, level="INFO") as logged:
            self.server_job(spool, record, doc_id, digest, JOB_ID)
        self.assertEqual(record.ready, [doc_id])
        self.assertEqual(record.canonical[doc_id], canonical)
        self.assertEqual(cas.get(RealHost(), canonical, root=self.root), text.encode())
        finished = record.transactions[-1]
        self.assertEqual(finished[0], (
            upload.FINISH_READY_SQL,
            (doc_id, JOB_ID, digest, canonical, NOW, allowlist.FORMAT_FILE_TYPES["ooxml-word"]),
        ))
        rows = [args for sql, args in finished if sql == documents.ANCHOR_SQL]
        for number, (row, block) in enumerate(zip(rows[:len(blocks)], blocks, strict=True), 1):
            start = text.index(block)
            self.assertEqual(row[3:7], ("paragraph", str(number), start, start + len(block)))
        for row, part, label, start_ms, words in zip(
            rows[len(blocks):], (note, first + "\n\n" + under, second),
            ("00:00:02", "00:00:07", "00:00:07"), (2000, 7000, 7000),
            ("Check wind", "Jo: Café\nupstairs", "Land"), strict=True,
        ):
            left = text.index(part)
            self.assertEqual(row[3:7], ("tr_time", label, left, left + len(part)))
            payload = row[7]
            assert isinstance(payload, str)
            spoken = text.index(words, left)
            attrs: dict[str, object] = {
                "scheme": "word", "rule": transcript.TRANSCRIPT_RULE, "start_ms": start_ms,
                "text": [spoken, spoken + len(words)],
                "notice": [text.index(notice[0]), text.index(notice[-1]) + len(notice[-1])],
            }
            if part == note:
                attrs["note"] = True
            elif under in part:
                attrs["under"] = [[text.index(under), text.index(under) + len(under)]]
            self.assertEqual(json.loads(payload), attrs)
        ready, = [line for line in logged.output if "state=ready" in line]
        self.assertIn(f"type={allowlist.ACCEPTED_TYPES['word'].key} ", ready)
        self.assertIn(f"anchors={len(blocks) + 3} ", ready)
        self.assertIn(" tr_times=3 ", ready)

    def test_real_parse_server_word_named_as_text_finishes_with_paragraph_anchors(self) -> None:
        title = "Invented harbor"
        body = "An invented pier."
        cells = ("West", "East")
        styles = '<w:style w:type="paragraph" w:styleId="local"><w:name w:val="heading 1"/></w:style>'
        row = "<w:tr>" + "".join(f"<w:tc>{_paragraph(cell)}</w:tc>" for cell in cells) + "</w:tr>"
        source = self.root.parent / "invented-letter.txt"
        source.write_bytes(zip_bytes(_parts(
            _paragraph(title, '<w:pStyle w:val="local"/>') + _paragraph(body) + f"<w:tbl>{row}</w:tbl>",
            styles=styles,
        )))
        digest, doc_id = self.store(source.read_bytes())
        record = FakeRecord()
        with running_server() as spool, self.assertLogs(upload.__name__, level="INFO") as logged:
            upload.ingest(
                self.root, (spool / "spool" / "parse.sock",), spool / "private",
                doc_id, digest, JOB_ID, record, parse_call=self.observe_parse,
                counter_loader=self.counter, clock=lambda: NOW, finder=find_nothing,
            )
            self.assertEqual(list((spool / "scratch").iterdir()), [])
        blocks = (title, body, "\t".join(cells))
        text = "\n\n".join(blocks)
        canonical = hashlib.sha256(text.encode()).hexdigest()
        finished = record.transactions[-1]
        self.assertEqual(finished[0], (
            upload.FINISH_READY_SQL, (doc_id, JOB_ID, digest, canonical, NOW, allowlist.FORMAT_FILE_TYPES["ooxml-word"]),
        ))
        self.assertEqual(cas.get(RealHost(), canonical, root=self.root), text.encode())
        anchors = [params for sql, params in finished if sql == documents.ANCHOR_SQL]
        for number, (anchor, block) in enumerate(zip(anchors, blocks, strict=True), 1):
            self.assertEqual(anchor[3:5], ("paragraph", str(number)))
            self.assertEqual(anchor[5:7], (text.index(block), text.index(block) + len(block)))
        ready, = [line for line in logged.output if "state=ready" in line]
        self.assertIn(f"type={allowlist.ACCEPTED_TYPES['word'].key}", ready)
        self.assertIn(f"anchors={len(blocks)} ", ready)
        counts = docwire.Closing(paragraphs=1, headings=1, tables=1, rows=1)
        first_row = text.index(blocks[-1])
        self.assert_chunk_ids(record, ((0, first_row), (first_row, len(text))), doc_id=doc_id)
        for name in worddocs.COUNT_NAMES:
            self.assertIn(f" {name}={getattr(counts, name)} ", ready)
        self.assertNotIn(" slides=", ready)
        self.assertNotIn(" tr_times=", ready)
        self.assertNotIn(upload.TEXT_ENCODING_SQL, [sql for sql, _ in finished])
        self.assertNotIn(title, ready)
        self.assertNotIn(body, ready)
        self.assertEqual(list(self.staging.iterdir()), [])
        self.assertTrue(record.closed)

    def test_real_parse_server_produces_the_canonical_object(self) -> None:
        record = FakeRecord()
        with running_server() as spool:
            upload.ingest(
                self.root, (spool / "spool" / "parse.sock",), spool / "private",
                self.doc_id, self.sha256, JOB_ID, record,
                parse_call=partial(parsing.parse_file, measures=self.measures),
                counter_loader=self.counter, clock=lambda: NOW,
                finder=find_nothing, home=self.home,
            )
            self.assertEqual(list((spool / "scratch").iterdir()), [])
        canonical = hashlib.sha256(CANONICAL.encode()).hexdigest()
        self.assertEqual(record.transactions[-1][0], (
            upload.FINISH_READY_SQL,
            (self.doc_id, JOB_ID, self.sha256, canonical, NOW, allowlist.FORMAT_FILE_TYPES["text"]),
        ))
        self.assertEqual(cas.get(RealHost(), canonical, root=self.root), CANONICAL.encode())
        self.assertEqual(cas.get(RealHost(), self.sha256, root=self.root), ORIGINAL)
        self.assertEqual(list(self.staging.iterdir()), [])
        self.assertTrue(record.closed)

    def test_real_server_text_exports_point_to_the_supplied_notice(self) -> None:
        head = "Kite\nKite, uploaded Tuesday. Processed Wednesday\nSpeakers: Jo\n"
        note = "[00:00:02] Check wind"
        segment = "[00:01:03] Jo: Fly\nhigher\n    Original"
        with running_server() as spool:
            for notice in ("Draft", "Replacement\nRead with care", ""):
                with self.subTest(notice=notice), self.assertLogs(upload.__name__, level="INFO") as logged:
                    text = head + (notice + "\n" if notice else "") + f"\n    {note}\n{segment}\n"
                    digest, doc_id = self.store(text.replace("\n", "\r\n").encode())
                    record = ContainerRecord()
                    self.server_job(spool, record, doc_id, digest, JOB_ID)
                    self.assertEqual(record.ready, [doc_id])
                    self.assertEqual(cas.get(RealHost(), record.canonical[doc_id], root=self.root), text.encode())
                    rows = [args for sql, args in record.transactions[-1] if sql == documents.ANCHOR_SQL]
                    common = {"scheme": "text", "rule": transcript.TRANSCRIPT_RULE}
                    if notice:
                        common["notice"] = [len(head), len(head) + len(notice)]
                    else:
                        common["no_notice"] = True
                    for row, block, label, start_ms, words in zip(
                        rows, (note, segment), ("00:00:02", "00:01:03"), (2000, 63000),
                        ("Check wind", "Jo: Fly\nhigher"), strict=True,
                    ):
                        start = text.index(block)
                        self.assertEqual(row[3:7], ("tr_time", label, start, start + len(block)))
                        payload = row[7]
                        assert isinstance(payload, str)
                        left = text.index(words)
                        attrs = {**common, "start_ms": start_ms, "text": [left, left + len(words)]}
                        if block == note:
                            attrs["note"] = True
                        else:
                            attrs["under"] = [[text.index("    Original"), start + len(block)]]
                        self.assertEqual(json.loads(payload), attrs)
                    ready, = [line for line in logged.output if "state=ready" in line]
                    self.assertIn("anchors=2 ", ready)
                    self.assertIn("tr_times=2 tr_notes=1", ready)

    def test_real_server_captions_share_canonical_text_and_cue_ranges_across_encodings(self) -> None:
        first = "1\n00:00:03,456 --> 00:00:04,500\nCafé\nupstairs"
        second = "2\n00:00:07,111 --> 00:00:08,222\nNorth"
        text = first + "\n\nInvalid block\n\n" + second + "\n"
        canonical = hashlib.sha256(text.encode()).hexdigest()
        with running_server() as spool:
            for codec in ("utf-8", "windows-1252"):
                with self.subTest(codec=codec), self.assertLogs(upload.__name__, level="INFO") as logged:
                    digest, doc_id = self.store(text.replace("\n", "\r\n").encode(codec))
                    record = ContainerRecord()
                    self.server_job(spool, record, doc_id, digest, JOB_ID)
                    self.assertEqual(record.ready, [doc_id])
                    self.assertEqual(record.canonical[doc_id], canonical)
                    self.assertEqual(cas.get(RealHost(), canonical, root=self.root), text.encode())
                    finished = record.transactions[-1]
                    self.assertEqual(finished[0], (
                        upload.FINISH_READY_SQL,
                        (doc_id, JOB_ID, digest, canonical, NOW, allowlist.FORMAT_FILE_TYPES["text"]),
                    ))
                    rows = [args for sql, args in finished if sql == documents.ANCHOR_SQL]
                    for row, block, words, label, start_ms, end_ms in zip(
                        rows, (first, second), ("Café\nupstairs", "North"),
                        ("00:00:03", "00:00:07"), (3456, 7111), (4500, 8222), strict=True,
                    ):
                        start = text.index(block)
                        self.assertEqual(row[3:7], ("tr_time", label, start, start + len(block)))
                        payload = row[7]
                        assert isinstance(payload, str)
                        left = text.index(words)
                        self.assertEqual(json.loads(payload), {
                            "scheme": "captions", "rule": transcript.TRANSCRIPT_RULE,
                            "start_ms": start_ms, "end_ms": end_ms,
                            "text": [left, left + len(words)], "no_notice": True,
                        })
                    ready, = [line for line in logged.output if "state=ready" in line]
                    self.assertIn(f"type={allowlist.ACCEPTED_TYPES['captions'].key} ", ready)
                    self.assertIn("anchors=2 ", ready)
                    self.assertIn("tr_times=2 tr_notes=0 tr_skipped=1", ready)

    def test_real_server_finishes_the_same_note_in_five_encodings(self) -> None:
        note = "Invented café — “North” § 7.\r\n"
        canonical = hashlib.sha256(note.replace("\r\n", "\n").encode()).hexdigest()
        with running_server() as spool:
            for mark, codec, word, assumed in (
                (b"", "utf-8", "utf-8", False),
                (codecs.BOM_UTF8, "utf-8", "utf-8", False),
                (codecs.BOM_UTF16_LE, "utf-16-le", "utf-16", False),
                (codecs.BOM_UTF16_BE, "utf-16-be", "utf-16", False),
                (b"", "windows-1252", "windows-1252", True),
            ):
                with self.subTest(codec=codec, mark=mark), self.assertLogs(upload.__name__, level="INFO") as logged:
                    digest, doc_id = self.store(mark + note.encode(codec))
                    record = ContainerRecord()
                    self.server_job(spool, record, doc_id, digest, JOB_ID)
                    self.assertEqual(record.ready, [doc_id])
                    finished = record.transactions[-1]
                    self.assertFalse(any(sql == documents.ANCHOR_SQL for sql, _ in finished))
                    self.assertEqual(finished[0], (
                        upload.FINISH_READY_SQL,
                        (doc_id, JOB_ID, digest, canonical, NOW, allowlist.FORMAT_FILE_TYPES["text"]),
                    ))
                    self.assertEqual([args for sql, args in finished if sql == upload.TEXT_ENCODING_SQL], [
                        (doc_id, JOB_ID, word, assumed, 0),
                    ])
                    ready, = [line for line in logged.output if "state=ready" in line]
                    self.assertIn(f"encoding={word} assumed={assumed} replaced=0", ready)
                    self.assertNotIn("North", ready)

    def test_real_server_finishes_web_pages_with_typed_sections_and_no_anchors(self) -> None:
        title, heading, note, chart = "Invented harbour", "Docks", "Café north.", "Depths"
        cells = ("Pier", "7")
        page = (
            f'<!doctype html><html><head><meta charset="windows-1252"><title>{title}</title>'
            f'<script>{MARKER}</script></head><body><h1>{heading}</h1><p>{note}</p>'
            f'<h2>{chart}</h2><table><tr><td>{cells[0]}</td><td>{cells[1]}</td></tr></table>'
            "</body></html>"
        ).encode("windows-1252")
        body = f"{title}\n\n{heading}\n\n{note}\n\n"
        text = body + chart + "\n\n" + "\t".join(cells)
        canonical = hashlib.sha256(text.encode()).hexdigest()
        accepted = allowlist.ACCEPTED_TYPES["html"]
        with running_server() as spool:
            for prefix in (b"", b"<!-- invented saved copy -->\r\n"):
                with self.subTest(prefix=prefix), self.assertLogs(upload.__name__, level="INFO") as logged:
                    digest, doc_id = self.store(prefix + page)
                    record = ContainerRecord()
                    self.server_job(spool, record, doc_id, digest, JOB_ID)
                    self.assertEqual(record.ready, [doc_id])
                    finished = record.transactions[-1]
                    self.assertEqual(finished[0], (
                        upload.FINISH_READY_SQL,
                        (doc_id, JOB_ID, digest, canonical, NOW, allowlist.FORMAT_FILE_TYPES["html"]),
                    ))
                    self.assertEqual([args for sql, args in finished if sql == upload.TEXT_ENCODING_SQL], [
                        (doc_id, JOB_ID, "windows-1252", False, 0),
                    ])
                    stored = cas.get(RealHost(), canonical, root=self.root)
                    assert isinstance(stored, bytes)
                    self.assertEqual(stored, text.encode())
                    self.assertNotIn(MARKER.encode(), stored)
                    self.assertEqual([args[4:] for sql, args in finished if sql == documents.SECTION_SQL], [
                        ("body", "element", 0, len(body), None, None, None),
                        ("table", "element", len(body), len(text), None, None, None),
                    ])
                    self.assertNotIn(documents.ANCHOR_SQL, [sql for sql, _ in finished])
                    ready, = [line for line in logged.output if "state=ready" in line]
                    self.assertIn(f"type={accepted.key}", ready)
                    self.assertIn("anchors=0 ", ready)
                    self.assertIn("encoding=windows-1252 assumed=False replaced=0", ready)
                    self.assertNotIn(MARKER, repr(logged.output))
                    self.assertNotIn(title, ready)

    def test_real_server_routes_and_refuses_files_with_lying_names(self) -> None:
        records: list[FakeRecord] = []
        with running_server() as spool:
            for case in TYPE_CASES:
                with self.subTest(name=case.name), self.assertLogs(upload.__name__, level="INFO") as logged:
                    source = self.root.parent / case.name
                    source.write_bytes(case.data)
                    sha256, doc_id = self.store(source.read_bytes())
                    record = FakeRecord()
                    records.append(record)
                    upload.ingest(
                        self.root, (spool / "spool" / "parse.sock",), spool / "private",
                        doc_id, sha256, JOB_ID, record,
                        parse_call=partial(parsing.parse_file, measures=self.measures),
                        counter_loader=self.counter, clock=lambda: NOW,
                        finder=find_nothing, home=self.home,
                    )
                    self.assertTrue(record.closed)
                    self.assertEqual(list((spool / "scratch").iterdir()), [])
                    self.assertEqual(list(self.staging.iterdir()), [])
                    # The invented PDF has only a signature. The dev child has no PDF libraries.
                    if case.format_key == "pdf":
                        self.assert_before_reservation(record)
                        self.assert_failed(record, doc_id, sha256, upload.PARSE_ROW_REASONS["reader"])
                        continue
                    document = isinstance(case.verdict, allowlist.AcceptedType) and not case.verdict.container
                    if document:
                        self.assertEqual(len(record.transactions), 4)
                    else:
                        self.assert_before_reservation(record)
                    if isinstance(case.verdict, str):
                        self.assert_failed(record, doc_id, sha256, case.verdict)
                    elif case.verdict.container:
                        # The fixture has a zip signature alone, so the reader cannot open it.
                        self.assert_failed(record, doc_id, sha256, upload.PARSE_ROW_REASONS["damaged"])
                    else:
                        reading = encoding.settle(case.data)
                        expected_rows: tuple[tuple[int, str], ...] = ()
                        if case.format_key == "delimited":
                            if "FICTITIOUS_SHEET_CELL_SENTINEL" in reading.text:
                                expected_rows = ((1, "Invented\tCount"), (3, "FICTITIOUS_SHEET_CELL_SENTINEL\nnote\t007"))
                            else:
                                expected_rows = ((1, "Item\tCount"), (2, "Café\t7"))
                        if expected_rows:
                            expected_text = "\n\n".join(row for _, row in expected_rows)
                        elif case.format_key == "html":
                            expected_text = "Invented café"
                        else:
                            expected_text = reading.text
                        canonical = hashlib.sha256(expected_text.encode()).hexdigest()
                        finished = record.transactions[-1]
                        facts = reading.facts
                        self.assertEqual([args for sql, args in finished if sql == upload.TEXT_ENCODING_SQL], [
                            (doc_id, JOB_ID, facts.word, facts.assumed, facts.replaced),
                        ])
                        self.assertEqual(finished[0], (
                            upload.FINISH_READY_SQL,
                            (doc_id, JOB_ID, sha256, canonical, NOW, allowlist.FORMAT_FILE_TYPES[case.format_key]),
                        ))
                        self.assertEqual(cas.get(RealHost(), sha256, root=self.root), case.data)
                        self.assertEqual(cas.get(RealHost(), canonical, root=self.root), expected_text.encode())
                        section_rows = [params for statement, params in finished if statement == documents.SECTION_SQL]
                        anchor_rows = [params for statement, params in finished if statement == documents.ANCHOR_SQL]
                        expected_anchors = 1 if case.format_key == "subrip" else len(expected_rows)
                        self.assertEqual(len(anchor_rows), expected_anchors)
                        if case.format_key == "subrip":
                            self.assertEqual(anchor_rows[0][3:7], (
                                "tr_time", "00:00:01", 0, len(expected_text.rstrip()),
                            ))
                        if expected_rows:
                            self.assert_delimited_anchors(expected_text, anchor_rows, expected_rows)
                        else:
                            self.assertEqual(len(section_rows), 1)
                            kind, typed_by = ("body", "element") if case.format_key == "html" else ("unknown", "none")
                            self.assertEqual(section_rows[0][4:], (
                                kind, typed_by, 0, len(expected_text), None, None, None,
                            ))
                        log = "\n".join(logged.output)
                        self.assertIn(f"state=ready type={case.verdict.key}", log)
                        if case.format_key == "html":
                            for name, value in asdict(blockwire.Closing(paragraphs=1)).items():
                                self.assertIn(f" {name}={value} ", log)
                        else:
                            self.assertIn(
                                f"anchors={expected_anchors} sheets={int(bool(expected_rows))} rows={len(expected_rows)} "
                                "formulas_without_cache=0 sheets_not_read=0 drawings_not_read=0 formats_not_rendered=0", log,
                            )
                        self.assertNotIn("FICTITIOUS_SHEET_CELL_SENTINEL", log)
                        self.assertNotIn("FICTITIOUS_SHEET_CELL_SENTINEL", repr(finished))
                        self.assertNotIn(case.name, log)
        finished_ids = [
            parameters[0]
            for record in records for transaction in record.transactions
            for statement, parameters in transaction
            if statement in {upload.FINISH_READY_SQL, upload.FINISH_FAILED_SQL}
        ]
        self.assertCountEqual(finished_ids, [
            upload.document_id(hashlib.sha256(case.data).hexdigest()) for case in TYPE_CASES
        ])
        expected_counts = Counter(
            ("detect", case.verdict if isinstance(case.verdict, str) else "success") for case in TYPE_CASES
        )
        ready = 0
        for case in TYPE_CASES:
            if isinstance(case.verdict, allowlist.AcceptedType):
                if case.format_key == "pdf":
                    outcome = "reader"
                elif case.verdict.container:
                    outcome = "damaged"
                else:
                    outcome = "success"
                expected_counts[case.verdict.reader_key, outcome] += 1
                ready += int(outcome == "success")
        self.assertEqual(self.counter.call_count, ready)
        counts = self.measures.snapshot().counts
        self.assertEqual({key: count for key, count in counts.items() if count}, dict(expected_counts))

    def test_real_server_refused_sheet_wire_ends_attempt_as_interrupted(self) -> None:
        case = next(case for case in TYPE_CASES if case.format_key == "delimited")
        assert isinstance(case.verdict, allowlist.AcceptedType)
        accepted = case.verdict
        sha256, doc_id = self.store(case.data)
        record = FakeRecord()

        def corrupt_wire(
            sockets: tuple[Path, ...], client_directory: Path, reader: str,
            source: BinaryIO, destination: Path, *, deadline: float, clock: Callable[[], float],
        ) -> Usage:
            usage = parsing.parse_file(
                sockets, client_directory, reader, source, destination,
                deadline=deadline, clock=clock, measures=self.measures,
            )
            if reader == accepted.reader_key:
                # A successful parse whose output has lost the closing line's terminator.
                destination.write_bytes(destination.read_bytes()[:-1])
            return usage

        with running_server() as spool, self.assertLogs(upload.__name__, level="INFO") as logged:
            upload.ingest(
                self.root, (spool / "spool" / "parse.sock",), spool / "private",
                doc_id, sha256, JOB_ID, record, parse_call=corrupt_wire,
                counter_loader=self.counter, clock=lambda: NOW,
                finder=find_nothing, home=self.home,
            )
            self.assertEqual(list((spool / "scratch").iterdir()), [])
        self.assert_failed(record, doc_id, sha256, "interrupted")
        self.assert_before_reservation(record)
        self.assertTrue(record.closed)
        self.assertEqual(list(self.staging.iterdir()), [])
        self.assertEqual({path for path in self.root.rglob("*") if path.is_file()}, {
            cas.object_path(self.sha256, self.root), cas.object_path(sha256, self.root),
        })
        self.assertEqual({key: count for key, count in self.measures.snapshot().counts.items() if count}, {
            ("detect", "success"): 1, (accepted.reader_key, "success"): 1,
        })
        self.assertNotIn("FICTITIOUS_SHEET_CELL_SENTINEL", "\n".join(logged.output))

    def test_real_server_written_bound_leaves_only_the_original(self) -> None:
        record = FakeRecord()
        limits = replace(TEST_LIMITS, written_bytes=len(ORIGINAL) - 1)
        with running_server(limits) as spool:
            upload.ingest(
                self.root, (spool / "spool" / "parse.sock",), spool / "private",
                self.doc_id, self.sha256, JOB_ID, record,
                parse_call=partial(parsing.parse_file, measures=self.measures), counter_loader=self.counter,
                finder=find_nothing, home=self.home,
            )
            self.assertEqual(list((spool / "scratch").iterdir()), [])
        self.assert_before_reservation(record)
        self.assert_failed(record, self.doc_id, self.sha256, "written")
        self.assertEqual(list(self.staging.iterdir()), [])
        self.assertEqual([path for path in self.root.rglob("*") if path.is_file()],
                         [cas.object_path(self.sha256, self.root)])
        self.assertEqual(cas.get(RealHost(), self.sha256, root=self.root), ORIGINAL)
        self.counter.assert_not_called()
        self.assertTrue(record.closed)

    def test_archive_paths_and_text_stay_out_of_logs_failures_and_record_arguments(self) -> None:
        path_marker = "FICTITIOUS_MEMBER_PATH_SENTINEL"
        path = f"folder/{path_marker}.txt"
        data = _archive({path: MARKER.encode()})
        # A joined copy reaches the same reader and gives the client an exception to report.
        digest, damaged_id = self.store(data + data)
        damaged = ContainerRecord()
        worker_output = io.StringIO()
        server_logs: list[str] = []
        root_logger = logging.getLogger()
        handlers, level = root_logger.handlers[:], root_logger.level
        try:
            logs.install_handler(worker_output)
            with running_server(logs=server_logs) as spool:
                record, container = self.read_archive(spool, data)
                self.server_job(spool, damaged, damaged_id, digest, JOB_ID)
        finally:
            root_logger.handlers[:] = handlers
            root_logger.setLevel(level)

        self.assert_failed(damaged, damaged_id, digest, upload.PARSE_ROW_REASONS["damaged"])
        self.assertEqual([error.reason for error in self.parse_exceptions], ["damaged"])
        self.assertIn("reader=zip", "\n".join(server_logs))
        self.assertIn(f"doc_id={container}", worker_output.getvalue())
        self.assertEqual(len(record.jobs), 1)
        child = record.jobs[0][0]
        self.assertEqual(cas.get(RealHost(), record.canonical[child], root=self.root), MARKER.encode())
        listing = cas.get(RealHost(), record.canonical[container], root=self.root)
        assert isinstance(listing, bytes)
        self.assertIn(path, listing.decode().splitlines())
        self.assertNotIn(MARKER.encode(), listing)
        for query in (members.MEMBER_PUT_SQL, members.MEMBER_SEAL_SQL):
            self.assertEqual(sum(sql == query for transaction in record.transactions for sql, _ in transaction), 1)
        for surface in (
            worker_output.getvalue(), *server_logs, repr(record.jobs), repr(record.sealed),
            repr(record.transactions), repr(damaged.transactions),
            *(value for error in self.parse_exceptions for value in (error.reason, str(error), repr(error))),
        ):
            self.assertNotIn(path_marker, surface)
            self.assertNotIn(MARKER, surface)

    def test_real_server_transcript_content_stays_in_canonical_text_on_success_and_out_of_refusals(self) -> None:
        speaker = "FICTITIOUS_SPEAKER_SENTINEL"
        words = "FICTITIOUS_SEGMENT_SENTINEL"
        note = "FICTITIOUS_NOTE_SENTINEL"
        notice = "FICTITIOUS_NOTICE_SENTINEL"
        markers = (speaker, words, note, notice)
        moment = f"[00:00:02] Note: {note}"
        spoken = f"{speaker}: {words}"
        text = (
            f"Kite\nKite, uploaded Tuesday. Processed Wednesday\nSpeakers: {speaker}\n"
            f"{notice}\n\n    {moment}\n[00:00:07] {spoken}\n"
        )
        body = (
            _word_table(("Recording", "Kite"), ("SHA-256", "Invented digest"))
            + _paragraph(notice) + _paragraph("Appearances") + _word_table(("Speaker", speaker))
            + _paragraph(moment) + _paragraph(f"[00:00:07]  {spoken}")
            + _paragraph("Processing record") + _word_table(("Engine", "Wind"))
        )
        # Captions have no notice field. Put the marked notice in the cue's words.
        captions = (
            f"1\n00:00:02,000 --> 00:00:03,000\n{notice}\nNote: {note}\n\n"
            f"2\n00:00:07,000 --> 00:00:08,000\n{spoken}\n"
        )
        files = (
            ("text", text.encode()), ("word", zip_bytes(_parts(body))), ("captions", captions.encode()),
        )
        # Leave the final paragraph open after the marked body to exercise a reader failure.
        digest, damaged_id = self.store(zip_bytes(_parts(body + "<w:p>")))
        damaged = ContainerRecord()
        raw_output = io.StringIO()
        worker_output = io.StringIO()
        server_logs: list[str] = []
        root_logger = logging.getLogger()
        handlers, level = root_logger.handlers[:], root_logger.level
        surfaces: list[str] = []
        try:
            logs.install_handler(worker_output)
            root_logger.handlers.insert(0, logging.StreamHandler(raw_output))
            root_logger.setLevel(logging.DEBUG)
            with running_server(logs=server_logs) as spool:
                for scheme, data in files:
                    with self.subTest(scheme=scheme):
                        sha256, doc_id = self.store(data)
                        record = ContainerRecord()
                        self.server_job(spool, record, doc_id, sha256, JOB_ID)
                        self.assertEqual(record.ready, [doc_id])
                        stored = cas.get(RealHost(), record.canonical[doc_id], root=self.root)
                        assert isinstance(stored, bytes)
                        for marker in markers:
                            self.assertIn(marker.encode(), stored)
                        rows = [args for sql, args in record.transactions[-1] if sql == documents.ANCHOR_SQL]
                        times = []
                        for row in rows:
                            payload = row[7]
                            assert isinstance(payload, str)
                            attrs = json.loads(payload)
                            surfaces.append(json.dumps(attrs, ensure_ascii=False))
                            if row[3] == "tr_time":
                                times.append(attrs["scheme"])
                        self.assertEqual(times, [scheme, scheme])
                        self.assertIn(f"doc_id={doc_id} state=ready", worker_output.getvalue())
                        surfaces.append(repr(vars(record)))
                self.server_job(spool, damaged, damaged_id, digest, JOB_ID)
        finally:
            root_logger.handlers[:] = handlers
            root_logger.setLevel(level)

        self.assert_failed(damaged, damaged_id, digest, "unparseable")
        self.assertEqual([failure.reason for failure in self.parse_exceptions], ["reader"])
        worker_log = worker_output.getvalue()
        server_log = "\n".join(server_logs)
        self.assertIn(f"doc_id={damaged_id} state=failed requested_reason=unparseable", worker_log)
        for scheme, _ in files:
            reader = allowlist.ACCEPTED_TYPES[scheme].reader_key
            self.assertIn(f"reader={reader} reason=success", server_log)
        self.assertIn(f"reader={allowlist.ACCEPTED_TYPES['word'].reader_key} reason=reader", server_log)
        for surface in (
            raw_output.getvalue(), worker_log, server_log, *surfaces, repr(vars(damaged)),
            *(value for failure in self.parse_exceptions for value in (failure.reason, str(failure), repr(failure))),
        ):
            for marker in markers:
                self.assertNotIn(marker, surface)

    def test_content_is_absent_from_both_services_on_success_and_refusal(self) -> None:
        """The job receives no file name by construction."""

        refused_sha256, refused_doc_id = self.store(f"<invented>{MARKER}</invented>".encode())
        legacy = f"Café {MARKER}"
        legacy_sha256, legacy_id = self.store(legacy.encode("windows-1252"))
        legacy_ready = FakeRecord()
        address = f"https://fiction.invalid/{MARKER}"
        page = (
            f"<html><head><title>Title {MARKER}</title></head><body>"
            f'<p><a href="{address}">Link</a> <img alt="Image {MARKER}"></p>'
            f"<table><tr><td>Cell {MARKER}</td></tr></table></body></html>"
        )
        page_sha256, page_id = self.store(page.encode())
        page_ready = FakeRecord()
        name_marker = "FICTITIOUS_REFUSED_UPLOAD_NAME_SENTINEL.txt"
        marked = self.root.parent / name_marker
        media = next(case for case in TYPE_CASES if case.format_key == "wav")
        assert isinstance(media.verdict, str)
        marked.write_bytes(media.data + MARKER.encode())
        marked_sha256, marked_doc_id = self.store(marked.read_bytes())
        ready, refused, marked_refused = FakeRecord(), FakeRecord(), FakeRecord()
        letter = WordSentinel()
        word_sha256, word_id = self.store(letter.payload())
        damaged_sha256, damaged_id = self.store(letter.payload(damaged=True))
        word_ready, damaged = FakeRecord(), FakeRecord()
        deck = PresentationSentinel()
        deck_sha256, deck_id = self.store(deck.payload())
        broken_sha256, broken_id = self.store(deck.payload(broken=True))
        deck_ready, broken = FakeRecord(), FakeRecord()
        raw_output = io.StringIO()
        worker_output = io.StringIO()
        server_logs: list[str] = []
        root_logger = logging.getLogger()
        handlers, level = root_logger.handlers[:], root_logger.level
        try:
            logs.install_handler(worker_output)
            # Capture messages and tracebacks before the production handler filters them.
            root_logger.handlers.insert(0, logging.StreamHandler(raw_output))
            root_logger.setLevel(logging.DEBUG)
            with running_server(logs=server_logs) as spool:
                for doc_id, sha256, record in (
                    (self.doc_id, self.sha256, ready),
                    (legacy_id, legacy_sha256, legacy_ready),
                    (page_id, page_sha256, page_ready),
                    (refused_doc_id, refused_sha256, refused),
                    (marked_doc_id, marked_sha256, marked_refused),
                    (word_id, word_sha256, word_ready),
                    (damaged_id, damaged_sha256, damaged),
                    (deck_id, deck_sha256, deck_ready),
                    (broken_id, broken_sha256, broken),
                ):
                    upload.ingest(
                        self.root, (spool / "spool" / "parse.sock",), spool / "private",
                        doc_id, sha256, JOB_ID, record, parse_call=self.observe_parse,
                        counter_loader=self.counter, clock=lambda: NOW,
                        finder=find_nothing, home=self.home,
                    )
                    self.assertTrue(record.closed)
                    self.assertEqual(list((spool / "scratch").iterdir()), [])
                    self.assertEqual(list(self.staging.iterdir()), [])
        finally:
            root_logger.handlers[:] = handlers
            root_logger.setLevel(level)

        canonical = hashlib.sha256(CANONICAL.encode()).hexdigest()
        self.assertEqual(ready.transactions[-1][0], (
            upload.FINISH_READY_SQL,
            (self.doc_id, JOB_ID, self.sha256, canonical, NOW, allowlist.FORMAT_FILE_TYPES["text"]),
        ))
        self.assertEqual(cas.get(RealHost(), canonical, root=self.root), CANONICAL.encode())
        legacy_digest = hashlib.sha256(legacy.encode()).hexdigest()
        self.assertEqual(legacy_ready.transactions[-1][0], (
            upload.FINISH_READY_SQL,
            (legacy_id, JOB_ID, legacy_sha256, legacy_digest, NOW, allowlist.FORMAT_FILE_TYPES["text"]),
        ))
        self.assertEqual(cas.get(RealHost(), legacy_digest, root=self.root), legacy.encode())
        page_text = f"Title {MARKER}\n\nLink <{address}> Image {MARKER}\n\nCell {MARKER}".encode()
        page_digest = hashlib.sha256(page_text).hexdigest()
        self.assertEqual(page_ready.transactions[-1][0], (
            upload.FINISH_READY_SQL,
            (page_id, JOB_ID, page_sha256, page_digest, NOW, allowlist.FORMAT_FILE_TYPES["html"]),
        ))
        self.assertEqual(cas.get(RealHost(), page_digest, root=self.root), page_text)
        word_text = letter.canonical().encode()
        word_digest = hashlib.sha256(word_text).hexdigest()
        finished = word_ready.transactions[-1]
        self.assertEqual(finished[0], (
            upload.FINISH_READY_SQL,
            (word_id, JOB_ID, word_sha256, word_digest, NOW, allowlist.FORMAT_FILE_TYPES["ooxml-word"]),
        ))
        self.assertEqual(cas.get(RealHost(), word_digest, root=self.root), word_text)
        anchors = [params for sql, params in finished if sql == documents.ANCHOR_SQL]
        self.assertEqual([params[3] for params in anchors], ["paragraph", "paragraph"])
        attrs = []
        for params in anchors:
            encoded = params[7]
            assert isinstance(encoded, str)
            attrs.append(json.loads(encoded))
        self.assertEqual(attrs[0]["level"], 1)
        self.assertEqual([mark["kind"] for mark in attrs[1]["marks"]], ["deleted", "comment"])
        self.assert_failed(damaged, damaged_id, damaged_sha256, "unparseable")
        deck_text = deck.canonical().encode()
        deck_digest = hashlib.sha256(deck_text).hexdigest()
        finished = deck_ready.transactions[-1]
        self.assertEqual(finished[0], (
            upload.FINISH_READY_SQL,
            (deck_id, JOB_ID, deck_sha256, deck_digest, NOW, allowlist.FORMAT_FILE_TYPES["ooxml-presentation"]),
        ))
        stored = cas.get(RealHost(), deck_digest, root=self.root)
        self.assertEqual(stored, deck_text)
        self.assertNotIn(deck.alternative.encode(), deck_text)
        slide, = [params for sql, params in finished if sql == documents.ANCHOR_SQL]
        self.assertEqual(slide[3:5], ("slide", "1"))
        encoded = slide[7]
        assert isinstance(encoded, str)
        slide_attrs = json.loads(encoded)
        self.assertEqual(slide_attrs["pictures"], 1)
        self.assertEqual([mark["kind"] for mark in slide_attrs["marks"]], ["comment"])
        self.assert_failed(broken, broken_id, broken_sha256, "unparseable")

        reason = allowlist.FORMAT_VERDICTS["xml"]
        assert isinstance(reason, str)
        self.assert_failed(refused, refused_doc_id, refused_sha256, reason)
        self.assert_failed(marked_refused, marked_doc_id, marked_sha256, media.verdict)
        self.assert_before_reservation(refused)
        self.assert_before_reservation(marked_refused)
        self.assertEqual([failure.reason for failure in self.parse_exceptions], [reason, media.verdict, "reader", "reader"])
        worker_log = worker_output.getvalue()
        server_log = "\n".join(server_logs)
        self.assertIn(f"doc_id={self.doc_id} state=ready", worker_log)
        self.assertIn(f"doc_id={legacy_id} state=ready", worker_log)
        self.assertIn(f"doc_id={page_id} state=ready", worker_log)
        self.assertIn(f"reader={allowlist.ACCEPTED_TYPES['html'].reader_key} reason=success", server_log)
        self.assertIn(f"doc_id={refused_doc_id} state=failed requested_reason={reason}", worker_log)
        self.assertIn(f"doc_id={marked_doc_id} state=failed requested_reason={media.verdict}", worker_log)
        self.assertIn("reader=detect reason=success", server_log)
        self.assertIn("reader=text reason=success", server_log)
        self.assertIn(f"reader=detect reason={reason}", server_log)
        self.assertIn(f"reader=detect reason={media.verdict}", server_log)
        self.assertIn(f"doc_id={word_id} state=ready", worker_log)
        self.assertIn(f"doc_id={damaged_id} state=failed requested_reason=unparseable", worker_log)
        reader = allowlist.ACCEPTED_TYPES["word"].reader_key
        self.assertIn(f"reader={reader} reason=success", server_log)
        self.assertIn(f"reader={reader} reason=reader", server_log)
        self.assertIn(f"doc_id={deck_id} state=ready", worker_log)
        self.assertIn(f"doc_id={broken_id} state=failed requested_reason=unparseable", worker_log)
        deck_reader = allowlist.ACCEPTED_TYPES["presentation"].reader_key
        self.assertIn(f"reader={deck_reader} reason=success", server_log)
        self.assertIn(f"reader={deck_reader} reason=reader", server_log)
        for surface in (
            raw_output.getvalue(), worker_log, server_log, json.dumps(attrs),
            repr(vars(page_ready)), repr(legacy_ready.transactions),
            repr(word_ready.transactions), repr(damaged.transactions),
            json.dumps(slide_attrs), repr(deck_ready.transactions), repr(broken.transactions),
            *(surface for failure in self.parse_exceptions for surface in (failure.reason, str(failure), repr(failure))),
            repr(ready.transactions), repr(refused.transactions), repr(marked_refused.transactions),
        ):
            for marker in (MARKER, name_marker, *astuple(letter), *astuple(deck)):
                self.assertNotIn(marker, surface)

    def test_real_parse_server_uploads_shown_numbers_and_counts_unsupported_formats(self) -> None:
        workbook = openpyxl.Workbook()
        workbook.active.title = "Invented amounts"
        workbook.active.append([-1234.5067, 42])
        workbook.active["A1"].number_format = "#,##0.00#"
        workbook.active["B1"].number_format = "0.000E+00"
        original = io.BytesIO()
        workbook.save(original)
        workbook.close()
        sha256, doc_id = self.store(original.getvalue())
        record = FakeRecord()
        with running_server() as spool, self.assertLogs(upload.__name__, level="INFO") as logged:
            upload.ingest(
                self.root, (spool / "spool" / "parse.sock",), spool / "private",
                doc_id, sha256, JOB_ID, record, parse_call=self.observe_parse,
                counter_loader=self.counter, clock=lambda: NOW,
                finder=find_nothing, home=self.home,
            )
        expected = b"Invented amounts\n\n-1,234.507\t42"
        digest = hashlib.sha256(expected).hexdigest()
        self.assertEqual(record.transactions[-1][0], (
            upload.FINISH_READY_SQL,
            (doc_id, JOB_ID, sha256, digest, NOW, allowlist.FORMAT_FILE_TYPES["ooxml-sheet"]),
        ))
        self.assertEqual(cas.get(RealHost(), digest, root=self.root), expected)
        row, = [params for statement, params in record.transactions[-1] if statement == documents.ANCHOR_SQL]
        self.assertEqual(row[3], "sheet_row")
        payload = row[7]
        assert isinstance(payload, str)
        shown, plain = json.loads(payload)["cells"]
        self.assertIs(shown["formatted"], True)
        self.assertEqual(expected[shown["start"]:shown["end"]], b"-1,234.507")
        self.assertNotIn("formatted", plain)
        self.assertNotIn("-1234.5067", payload)
        ready, = [line for line in logged.output if f"doc_id={doc_id} state=ready" in line]
        self.assertIn("formats_not_rendered=1", ready)
        self.assertNotIn(" encoding=", ready)
        self.assertNotIn(upload.TEXT_ENCODING_SQL, [sql for sql, _ in record.transactions[-1]])

    def test_workbook_content_is_absent_from_both_services_on_success_and_refusal(self) -> None:
        author = "FICTITIOUS_WORKBOOK_AUTHOR_SENTINEL"
        sheet_marker = "FICTITIOUS_SHEET_NAME_SENTINEL"
        cell_marker = "FICTITIOUS_CELL_VALUE_SENTINEL"
        formula_marker = "FICTITIOUS_FORMULA_SENTINEL"
        stored_marker = "837461.234567"
        literal_marker = "FICTITIOUS_FORMAT_SENTINEL"
        workbook = openpyxl.Workbook()
        workbook.properties.creator = author
        workbook.properties.created = NOW.replace(tzinfo=None)
        workbook.active.title = sheet_marker
        workbook.active.append([cell_marker, f'="{formula_marker}"'])
        workbook.active["C1"] = float(stored_marker)
        workbook.active["C1"].number_format = "#,##0.00#"
        workbook.active["D1"] = 19
        workbook.active["D1"].number_format = f'0.00E+00"{literal_marker}"'
        second = workbook.create_sheet("Invented second sheet")
        second.append(["Invented second value"])
        original = io.BytesIO()
        workbook.save(original)
        workbook.close()
        corrupt = io.BytesIO()
        with zipfile.ZipFile(original) as archive, zipfile.ZipFile(corrupt, "w") as damaged:
            for member in archive.infolist():
                data = archive.read(member)
                if member.filename == "xl/worksheets/sheet2.xml":
                    # Refuse the second sheet after the marked first sheet has been read.
                    changed = data.replace(b"<worksheet", b"<!DOCTYPE worksheet><worksheet", 1)
                    self.assertNotEqual(changed, data)
                    data = changed
                damaged.writestr(member, data)
        sha256, doc_id = self.store(original.getvalue())
        refused_sha256, refused_doc_id = self.store(corrupt.getvalue())
        ready, refused = FakeRecord(), FakeRecord()
        ready.seconds_result = [(limits.WALL_SECONDS,)]
        worker_output = io.StringIO()
        server_logs: list[str] = []
        root_logger = logging.getLogger()
        handlers, level = root_logger.handlers[:], root_logger.level
        try:
            logs.install_handler(worker_output)
            with running_server(logs=server_logs) as spool:
                for identifier, digest, record in (
                    (doc_id, sha256, ready), (refused_doc_id, refused_sha256, refused),
                ):
                    upload.ingest(
                        self.root, (spool / "spool" / "parse.sock",), spool / "private",
                        identifier, digest, JOB_ID, record, parse_call=self.observe_parse,
                        counter_loader=self.counter, clock=lambda: NOW,
                        finder=find_nothing, home=self.home,
                    )
                    self.assertTrue(record.closed)
                    self.assertEqual(list((spool / "scratch").iterdir()), [])
                    self.assertEqual(list(self.staging.iterdir()), [])
        finally:
            root_logger.handlers[:] = handlers
            root_logger.setLevel(level)

        canonical_text = f"{sheet_marker}\n\n{cell_marker}\t\t837,461.235\t19\n\nInvented second sheet\n\nInvented second value"
        canonical = hashlib.sha256(canonical_text.encode()).hexdigest()
        self.assertEqual(ready.transactions[-1][0], (
            upload.FINISH_READY_SQL,
            (doc_id, JOB_ID, sha256, canonical, NOW, allowlist.FORMAT_FILE_TYPES["ooxml-sheet"]),
        ))
        self.assertEqual(cas.get(RealHost(), canonical, root=self.root), canonical_text.encode())
        self.assertIn((upload.FILE_PROPERTIES_SQL, (doc_id, JOB_ID, NOW.date(), author)), ready.transactions[-1])
        anchor_rows = [params for statement, params in ready.transactions[-1] if statement == documents.ANCHOR_SQL]
        self.assertEqual(len(anchor_rows), 2)
        self.assertEqual([row[3] for row in anchor_rows], ["sheet_row", "sheet_row"])
        attrs = [json.loads(row[7]) for row in anchor_rows if isinstance(row[7], str)]
        self.assertEqual(len(attrs), len(anchor_rows))
        name_start, name_end = attrs[0]["name"]
        self.assertEqual(canonical_text[name_start:name_end], sheet_marker)
        cell, amount, fallback = attrs[0]["cells"]
        self.assertIs(amount["formatted"], True)
        self.assertNotIn("formatted", fallback)
        self.assertEqual(canonical_text[amount["start"]:amount["end"]], "837,461.235")
        self.assertEqual(canonical_text[cell["start"]:cell["end"]], cell_marker)

        self.assert_failed(refused, refused_doc_id, refused_sha256, "unparseable")
        self.assert_before_reservation(refused)
        self.assertEqual([failure.reason for failure in self.parse_exceptions], ["reader"])
        worker_log = worker_output.getvalue()
        server_log = "\n".join(server_logs)
        accepted = allowlist.ACCEPTED_TYPES["sheet"]
        ready_line, = [line for line in worker_log.splitlines() if f"doc_id={doc_id} state=ready" in line]
        self.assertIn(f"state=ready type={accepted.key}", ready_line)
        self.assertIn("formulas_without_cache=1 sheets_not_read=0 drawings_not_read=0 formats_not_rendered=1", ready_line)
        self.assertIn(f"doc_id={refused_doc_id} state=failed requested_reason=unparseable", worker_log)
        self.assertEqual(server_log.count("reader=detect reason=success"), 2)
        self.assertIn(f"reader={accepted.reader_key} reason=success", server_log)
        self.assertIn(f"reader={accepted.reader_key} reason=reader", server_log)
        self.assertNotIn(author, worker_log)
        self.assertNotIn(author, server_log)
        for failure in self.parse_exceptions:
            self.assertNotIn(author, repr(failure))
            self.assertNotIn(author, str(failure))
        for surface in (
            worker_log, server_log,
            *(surface for failure in self.parse_exceptions for surface in (failure.reason, str(failure), repr(failure))),
            repr(ready.transactions), repr(refused.transactions), json.dumps(attrs),
        ):
            for mark in (sheet_marker, cell_marker, formula_marker, stored_marker, literal_marker):
                self.assertNotIn(mark, surface)

    def test_non_running_attempts_never_read_or_write_the_store(self) -> None:
        for state in ("skip", "closed"):
            with self.subTest(state=state), patch.object(cas, "get") as get, patch.object(documents, "put") as put:
                record = FakeRecord(start=state)
                self.run_job(record)
                self.assertEqual(record.transactions, [((upload.START_SQL, (self.doc_id, JOB_ID)),)])
                get.assert_not_called()
                put.assert_not_called()
        self.counter.assert_not_called()
        self.parse_call.assert_not_called()

    def test_invalid_or_mismatched_arguments_refuse_before_io(self) -> None:
        for doc_id, sha256, job_id in (
            (MARKER, self.sha256, JOB_ID), (self.doc_id, MARKER, JOB_ID),
            (self.doc_id.upper(), self.sha256, JOB_ID), (self.doc_id, self.sha256.upper(), JOB_ID),
            (self.doc_id, self.sha256 + "\n", JOB_ID), (self.sha256, self.sha256, JOB_ID),
            (self.doc_id, self.sha256, 0),
        ):
            with self.subTest(doc_id=doc_id, sha256=sha256, job_id=job_id), patch.object(cas, "get") as get:
                record = FakeRecord()
                with self.assertRaises(upload.UploadFailure) as raised:
                    upload.ingest(
                        self.root, self.sockets, self.client_directory, doc_id, sha256, job_id,
                        record, parse_call=self.parse_call, counter_loader=self.counter,
                        finder=find_nothing,
                    )
                self.assertEqual(str(raised.exception), "invalid")
                self.assertNotIn(MARKER, repr(raised.exception))
                self.assertEqual(record.transactions, [])
                get.assert_not_called()
        self.counter.assert_not_called()

    def test_reader_refusals_are_terminal_and_do_not_load_a_tokenizer(self) -> None:
        for original, reason in (
            (b" \n\t", "empty"), (codecs.BOM_UTF8 + b"\xff", "undecodable"), (b"\x00", "undecodable"),
        ):
            with self.subTest(reason=reason):
                sha256, doc_id = self.store(original)
                record = FakeRecord()
                self.parse_failures = {
                    allowlist.ACCEPTED_TYPES["text"].reader_key: ParseFailure(reason, Usage(wall_ms=17), admitted=True),
                }
                self.run_job(record, original=original)
                self.assert_before_reservation(record)
                self.assert_failed(record, doc_id, sha256, reason)
        self.counter.assert_not_called()

    def test_every_parse_reason_ends_the_row_by_its_mapped_reason(self) -> None:
        expected = {
            **{reason: reason for reason in BOUND_REASONS | READER_REFUSAL_REASONS},
            "models": "interrupted",
            "reader": "unparseable", "busy": "deadline",
            "cancelled": "interrupted", "invalid": "interrupted", "local": "interrupted",
        }
        self.assertEqual(expected.keys(), REASON_CODES.keys())
        self.assertEqual(upload.PARSE_ROW_REASONS, expected)
        for reason, row_reason in expected.items():
            with self.subTest(reason=reason), self.assertLogs(upload.__name__, level="INFO") as output:
                self.parse_call.reset_mock()
                self.parse_failures = {"detect": ParseFailure(reason)}
                readers = ["detect"]
                if reason == "invalid":
                    self.parse_outputs["filetype"] = b""
                    self.parse_failures["filetype"] = ParseFailure(reason)
                    readers.append("filetype")
                record = FakeRecord()
                self.run_job(record)
                self.assertEqual([call.args[2] for call in self.parse_call.call_args_list], readers)
                self.assert_failed(record, self.doc_id, self.sha256, row_reason)
                self.assertIn(f"requested_reason={row_reason} parse_reason={reason}", "\n".join(output.output))
                # The original is the store's one object: no canonical text was put.
                self.assertEqual([path for path in self.root.rglob("*") if path.is_file()],
                                 [cas.object_path(self.sha256, self.root)])
        self.counter.assert_not_called()

    def test_cancelled_once_the_deadline_passed_is_the_deadline(self) -> None:
        self.parse_failures = {"detect": ParseFailure("cancelled", admitted=True)}
        for now, reason in ((129.9, "interrupted"), (130.0, "deadline")):
            with self.subTest(now=now):
                self.monotonic.side_effect = [100.0, 100.0, now]
                record = FakeRecord()
                self.run_job(record)
                self.assert_failed(record, self.doc_id, self.sha256, reason)

    def test_staging_directory_that_cannot_be_made_ends_the_attempt(self) -> None:
        self.staging.write_bytes(b"fictitious obstruction")
        record = FakeRecord()
        self.run_job(record)
        self.assert_failed(record, self.doc_id, self.sha256, "interrupted")
        self.assertEqual(self.staging.read_bytes(), b"fictitious obstruction")
        self.parse_call.assert_not_called()
        self.counter.assert_not_called()

    def test_bad_text_wire_ends_the_attempt_and_is_removed(self) -> None:
        for wire in (MARKER.encode(), b"\xff", _text_wire(MARKER) + b"\xff"):
            with self.subTest(wire=wire), self.assertLogs(upload.__name__, level="INFO") as logged:
                self.counter.reset_mock()
                self.parse_outputs[allowlist.ACCEPTED_TYPES["text"].reader_key] = wire
                record = FakeRecord()
                self.run_job(record)
                self.assert_failed(record, self.doc_id, self.sha256, "interrupted")
                self.assertNotIn(MARKER, repr(logged.output))
                self.counter.assert_called_once_with(
                    pipeline.PIPELINES[pipeline.PIPELINE_VERSION].tokenizer, upload.MODELS_ROOT,
                )

    def pdf_wire(self, *, candidate: bool = False) -> bytes:
        """Pair an invented typed page with a blank page or a failed decode."""
        accepted = allowlist.ACCEPTED_TYPES["pdf"]
        plain = f"{MARKER}\nPlum\n7\nInventory"
        wire = io.BytesIO()
        writer = pagewire.PageWriter(wire, limits.PDF_OUTPUT_BYTES)
        for item in (
            pagewire.Header(2, encrypted=True, repaired=False),
            pagewire.Page(1, pagewire.Signals(len(plain), 0, 0, 0, 0, 0, 0), False, text=plain),
            pagewire.Page(2, pagewire.Signals(0, 0, 0, 0, 0, 0, 0), True,
                          text=None if candidate else "", cause="decode" if candidate else None),
            pagewire.Closing(2, int(candidate), len(plain) + 2),
        ):
            writer.write(item)
        layout = io.BytesIO()
        regions = (
            layoutwire.Region("body", (0,)), layoutwire.Region("heading", (3,)),
            layoutwire.Region("table", rows=((1, 2),)),
        )
        layout_writer = layoutwire.LayoutWriter(layout)
        layout_writer.write(layoutwire.Header(2))
        layout_writer.write(layoutwire.Page(1, "read", 4, hashlib.sha256(plain.encode()).hexdigest(), regions))
        layout_writer.write(layoutwire.Page(2, "empty", 0, hashlib.sha256(b"").hexdigest()))
        layout_writer.write(layoutwire.Closing(2, 1, len(regions), 1, 1))
        self.parse_outputs = {
            "detect": allowlist.typed_wire("pdf"), accepted.reader_key: wire.getvalue(),
            "layout": layout.getvalue(), "ocr": b"",
            propertywire.PDF_KIND: propertywire.write_wire(propertywire.PDF_KIND, propertywire.Properties(None, None, None)),
        }
        return wire.getvalue()

    def run_pdf(self, *, seconds: float = limits.WALL_SECONDS) -> tuple[FakeRecord, str]:
        """Run an invented PDF job and check that diagnostics stay content-free."""
        self.parse_call.reset_mock()
        record = FakeRecord()
        record.seconds_result = [(seconds,)]
        with self.assertLogs(upload.__name__, level="INFO") as logged:
            self.run_job(record)
        log = "\n".join(logged.output)
        self.assertNotIn(MARKER, log)
        self.assertNotIn(str(self.staging), log)
        self.assertNotIn("ocr_confidence", log)
        self.assertTrue(all(line.exc_info is None for line in logged.records))
        return record, log

    def pdf_readers(self) -> list[str]:
        """List the reads in order and check that each path was released."""
        calls = self.parse_call.call_args_list
        destinations = [call.args[4] for call in calls]
        self.assertEqual(len(set(destinations)), len(calls))
        for path in destinations:
            self.assertFalse(path.exists())
        return [call.args[2] for call in calls]

    def pdf_attrs(self, record: FakeRecord) -> list[dict[str, Any]]:
        """Read the page facts from the guarded ready transaction."""
        finished = record.transactions[-1]
        self.assertEqual(finished[0][0], upload.FINISH_READY_SQL)
        attrs = []
        for sql, row in finished:
            if sql == documents.ANCHOR_SQL:
                payload = row[7]
                assert isinstance(payload, str)
                attrs.append(json.loads(payload))
        return attrs

    def test_scan_recovers_text_and_keeps_the_broken_pages_cause(self) -> None:
        """Use the replacement wire for the document, offsets, facts and counts."""
        self.pdf_wire(candidate=True)
        scan = pagewire.Signals(0, 0, 0, 0, 1000, 1, 0)
        score = 731
        line = pagewire.OCRLine((101, 202, 303, 404), score)
        read = pagewire.OCR("read", None, score, 0, (line,))
        native = "Invented native page"
        recognised = f"{MARKER} invented scan"
        self.parse_outputs["ocr"] = _ocr_wire(
            pagewire.Page(1, pagewire.Signals(len(native), 0, 0, 0, 0, 0, 0), False, text=native),
            pagewire.Page(2, scan, False, text=recognised, ocr=read),
            pagewire.Page(3, scan, True, cause="load"),
        )
        started = self.monotonic.return_value
        deadline = started + limits.WALL_SECONDS
        until = deadline - upload.LAYOUT_RESERVE_SECONDS
        record, log = self.run_pdf()
        self.assertEqual(self.pdf_readers(), ["detect", "pdf", "ocr", "layout", "pdf-properties"])
        self.assertEqual([call.kwargs["deadline"] for call in self.parse_call.call_args_list],
                         [deadline, deadline, until, until, until])
        text = f"{native}\n{recognised}\n\n"
        digest = hashlib.sha256(text.encode()).hexdigest()
        self.assertEqual(cas.get(RealHost(), digest, root=self.root), text.encode())
        first, second, last = self.pdf_attrs(record)
        self.assertNotIn("ocr", first)
        self.assertEqual(second["ocr"], "read")
        self.assertEqual(second["ocr_confidence"], read.confidence)
        self.assertEqual(second["layout"], "empty")
        self.assertEqual(last["cause"], "load")
        self.assertNotIn("ocr", last)
        self.assertIn("pages=3 unread=1 ", log)
        self.assertIn("ocr_read=1 ocr_no_text=0 ocr_unread=0 ocr_marked=0 ", log)
        self.assertNotIn("ocr_fallback=", log)
        self.assertNotIn(str(score), log)

    def test_held_textless_outcomes_use_the_ocr_wire(self) -> None:
        """A failed first read leaves no wire to assemble or substitute on retry."""
        self.pdf_wire()
        box = pagewire.OCRLine((10, 20, 30, 40), 800)
        self.parse_outputs["ocr"] = _ocr_wire(pagewire.Page(
            1, pagewire.Signals(0, 0, 0, 0, 1000, 1, 0), False, text=MARKER,
            ocr=pagewire.OCR("read", None, box.score, 0, (box,)),
        ))
        for reason in ("empty", "damaged"):
            with self.subTest(reason=reason):
                self.parse_failures = {"pdf": ParseFailure(reason)}
                record, log = self.run_pdf()
                self.assertEqual(self.pdf_readers(), ["detect", "pdf", "ocr", "layout", "pdf-properties"])
                anchor, = self.pdf_attrs(record)
                self.assertEqual(anchor["ocr"], "read")
                self.assertIn("ocr_read=1 ocr_no_text=0 ocr_unread=0 ocr_marked=0 ", log)

    def test_page_refusals_other_than_empty_and_damaged_stop_before_ocr(self) -> None:
        """Refuse a closed or bounded document before the optional passes."""
        self.pdf_wire()
        for reason in ("encrypted", "pages", "memory", "reader", "invalid"):
            with self.subTest(reason=reason):
                self.parse_failures = {"pdf": ParseFailure(reason)}
                record, _ = self.run_pdf()
                self.assertEqual(self.pdf_readers(), ["detect", "pdf"])
                self.assert_failed(record, self.doc_id, self.sha256, upload.PARSE_ROW_REASONS[reason])
                self.assert_before_reservation(record)

    def test_unopenable_files_and_ocr_infrastructure_failures_raise_their_own_reason(self) -> None:
        """Model or protocol failures keep the attempt reopenable even with typed text."""
        self.pdf_wire(candidate=True)
        for first in (None, "damaged"):
            for reason in ("models", "local", "invalid", "damaged", "empty", "pages"):
                with self.subTest(first=first, reason=reason):
                    self.parse_failures = {"ocr": ParseFailure(reason)}
                    if first is not None:
                        self.parse_failures["pdf"] = ParseFailure(first)
                    record, log = self.run_pdf()
                    self.assertEqual(self.pdf_readers(), ["detect", "pdf", "ocr"])
                    expected = "interrupted" if reason in {"models", "local", "invalid"} else reason
                    self.assert_failed(record, self.doc_id, self.sha256, expected)
                    self.assert_before_reservation(record)
                    self.assertIn(f"requested_reason={expected} parse_reason={reason}", log)
                    self.assertNotIn("ocr_fallback=", log)
        self.counter.assert_not_called()

    def test_ocr_bounds_and_reader_failure_with_and_without_native_text(self) -> None:
        """Use the first wire when present and the OCR failure when absent."""
        self.pdf_wire(candidate=True)
        self.assertEqual(upload.OCR_FALLBACK_REASONS, upload.LAYOUT_FALLBACK_REASONS)
        for reason in sorted(upload.OCR_FALLBACK_REASONS):
            for held in (False, True):
                with self.subTest(reason=reason, held=held):
                    self.parse_failures = {"ocr": ParseFailure(reason, Usage(wall_ms=17), admitted=True)}
                    if held:
                        self.parse_failures["pdf"] = ParseFailure("empty")
                    record, log = self.run_pdf()
                    self.assertEqual([line.split("upload ", 1)[1] for line in log.splitlines()
                                      if "ocr_fallback=" in line], [
                        f"job_id={JOB_ID} doc_id={self.doc_id} ocr_fallback={reason}",
                    ])
                    if held:
                        self.assertEqual(self.pdf_readers(), ["detect", "pdf", "ocr"])
                        self.assert_failed(record, self.doc_id, self.sha256, upload.PARSE_ROW_REASONS[reason])
                        self.assert_before_reservation(record)
                        continue
                    self.assertEqual(self.pdf_readers(), ["detect", "pdf", "ocr", "layout", "pdf-properties"])
                    typed, broken = self.pdf_attrs(record)
                    self.assertNotIn("ocr", typed)
                    self.assertEqual(typed["layout"], "read")
                    self.assertEqual(broken["cause"], "decode")
                    self.assertEqual((broken["ocr"], broken["ocr_cause"]), ("unread", reason))
                    self.assertIn("ocr_read=0 ocr_no_text=0 ocr_unread=1 ocr_marked=0 ", log)

    def test_ocr_fallback_survives_layout_wire_retry(self) -> None:
        """Rebuild plain text with the same OCR cause after refusing layout."""
        self.pdf_wire(candidate=True)
        self.parse_failures = {"ocr": ParseFailure("reader")}
        self.parse_outputs["layout"] += MARKER.encode()
        record, log = self.run_pdf()
        first, second = self.pdf_attrs(record)
        self.assertEqual(first["layout"], "mismatch")
        self.assertEqual(second["ocr_cause"], "reader")
        self.assertIn("layout_fallback=wire", log)
        self.assertEqual(log.count("ocr_fallback=reader"), 1)
        self.assertEqual(self.pdf_readers(), ["detect", "pdf", "ocr", "layout", "pdf-properties"])

    def test_reserved_time_skips_ocr_and_layout_with_or_without_a_wire(self) -> None:
        """Do no more reads once only the row reserve remains."""
        self.pdf_wire(candidate=True)
        for held in (False, True):
            with self.subTest(held=held):
                self.parse_failures = {"pdf": ParseFailure("damaged")} if held else {}
                record, log = self.run_pdf(seconds=upload.LAYOUT_RESERVE_SECONDS)
                self.assertEqual(self.pdf_readers(), ["detect", "pdf"])
                self.assertIn("ocr_fallback=deadline", log)
                if held:
                    self.assert_failed(record, self.doc_id, self.sha256, "deadline")
                else:
                    _, second = self.pdf_attrs(record)
                    self.assertEqual(second["ocr_cause"], "deadline")
                    self.assertIn("layout_fallback=deadline", log)

    def test_ocr_wait_distinguishes_pass_and_row_deadlines(self) -> None:
        """A wait can spend the recognition budget before it spends the row."""
        self.pdf_wire(candidate=True)
        started = self.monotonic.return_value
        deadline = started + limits.WALL_SECONDS
        until = deadline - upload.LAYOUT_RESERVE_SECONDS
        for reason in ("cancelled", "busy"):
            for held in (True, False):
                for now in (until, deadline):
                    with self.subTest(reason=reason, held=held, now=now):
                        self.parse_failures = {"ocr": ParseFailure(reason)}
                        if held:
                            self.parse_failures["pdf"] = ParseFailure("empty")
                        self.monotonic.side_effect = [started, started, started, now, now, now]
                        record, log = self.run_pdf()
                        self.assertEqual(self.pdf_readers(), ["detect", "pdf", "ocr"])
                        self.assertEqual(self.parse_call.call_args.kwargs["deadline"], until)
                        if now >= deadline:
                            self.assertNotIn("ocr_fallback=", log)
                            self.assertIn(f"parse_reason={reason}", log)
                        else:
                            self.assertIn("ocr_fallback=deadline", log)
                        if held or now >= deadline:
                            self.assert_failed(record, self.doc_id, self.sha256, "deadline")
                        else:
                            _, second = self.pdf_attrs(record)
                            self.assertEqual(second["ocr_cause"], "deadline")
                            self.assertIn("layout_fallback=deadline", log)

    def test_textless_ocr_output_closes_by_the_readers_page_outcomes(self) -> None:
        """The page builder distinguishes a blank scan from failed recognition."""
        self.pdf_wire()
        self.parse_failures = {"pdf": ParseFailure("empty")}
        blank = pagewire.Signals(0, 0, 0, 0, 1000, 1, 0)
        for facts, reason in (
            (pagewire.OCR("no-text", None, None, 0, ()), "empty"),
            (pagewire.OCR("unread", "render", None, 0, ()), "damaged"),
        ):
            with self.subTest(reason=reason):
                self.parse_outputs["ocr"] = _ocr_wire(pagewire.Page(1, blank, False, text="", ocr=facts))
                record, log = self.run_pdf()
                self.assert_failed(record, self.doc_id, self.sha256, reason)
                self.assert_before_reservation(record)
                self.assertIn(f"requested_reason={reason} parse_reason={reason}", log)
                self.assertNotIn("ocr_fallback=", log)

    def test_pdf_third_parse_uses_the_original_and_leaves_the_row_reserve(self) -> None:
        self.pdf_wire()
        record = FakeRecord()
        seconds = limits.WALL_SECONDS - 12.5
        record.seconds_result = [(seconds,)]
        started = self.monotonic.return_value
        self.monotonic.side_effect = [started, started + 3.0, started + 8.0, started + 10.0]
        reader = allowlist.ACCEPTED_TYPES["pdf"].reader_key
        build = Mock(wraps=upload.OUTPUT_BUILDERS[reader])
        with patch.object(upload, "OUTPUT_BUILDERS", {reader: build}):
            self.run_job(record)
        calls = self.parse_call.call_args_list
        self.assertEqual([call.args[2] for call in calls], ["detect", reader, "layout", propertywire.PDF_KIND])
        deadline = started + seconds
        self.assertEqual([call.kwargs["deadline"] for call in calls],
                         [deadline, deadline, deadline - upload.LAYOUT_RESERVE_SECONDS, deadline - upload.LAYOUT_RESERVE_SECONDS])
        destinations = [call.args[4] for call in calls]
        self.assertEqual(len(set(destinations)), len(calls))
        for path in destinations:
            self.assertFalse(path.exists())
        build.assert_called_once_with(destinations[1], destinations[2], pipeline.PIPELINES[pipeline.PIPELINE_VERSION], len)

    def assert_plain_pdf(self, record: FakeRecord, reason: str, state: str = "file") -> None:
        with self.assertLogs(upload.__name__, level="INFO") as logged:
            self.run_job(record)
        text = f"{MARKER}\nPlum\n7\nInventory\n\n"
        digest = hashlib.sha256(text.encode()).hexdigest()
        self.assertEqual(cas.get(RealHost(), digest, root=self.root), text.encode())
        finished = record.transactions[-1]
        self.assertEqual(finished[0], (
            upload.FINISH_READY_SQL,
            (self.doc_id, JOB_ID, self.sha256, digest, NOW, allowlist.FORMAT_FILE_TYPES["pdf"]),
        ))
        section, = [row for sql, row in finished if sql == documents.SECTION_SQL]
        self.assertEqual(section[4:], ("unknown", "none", 0, len(text), None, None, None))
        anchors = [row for sql, row in finished if sql == documents.ANCHOR_SQL]
        self.assertEqual([row[5:7] for row in anchors], [(0, len(text) - 1), (len(text) - 1, len(text))])
        for row in anchors:
            payload = row[7]
            assert isinstance(payload, str)
            self.assertEqual(json.loads(payload)["layout"], state)
        fallback, properties, _, ready = logged.records
        self.assertIn(f"properties={propertywire.PDF_KIND} ", properties.getMessage())
        self.assertEqual(fallback.getMessage(), f"upload job_id={JOB_ID} doc_id={self.doc_id} layout_fallback={reason}")
        self.assertIsNone(fallback.exc_info)
        self.assertIn("state=ready", ready.getMessage())
        self.assertIn(f"layout_{state}={len(anchors)} ", ready.getMessage())
        self.assertIn(
            "tables=0 rows=0 tables_cells=0 tables_kept_empty=0 tables_kept_unplaced=0 "
            "tables_kept_unsplit=0 tables_kept_mismatch=0 embedded=0 home_seconds=0.000 seconds=",
            ready.getMessage(),
        )
        self.assertNotIn(MARKER, repr(logged.output))
        self.assertNotIn(str(self.staging), repr(logged.output))
        self.assertNotIn(MARKER, repr(finished))

    def test_layout_deadline_reached_or_past_skips_the_third_parse(self) -> None:
        self.pdf_wire()
        for remaining in (upload.LAYOUT_RESERVE_SECONDS, upload.LAYOUT_RESERVE_SECONDS - 1):
            with self.subTest(remaining=remaining):
                self.parse_call.reset_mock()
                record = FakeRecord()
                record.seconds_result = [(remaining,)]
                self.assert_plain_pdf(record, "deadline")
                self.assertEqual([call.args[2] for call in self.parse_call.call_args_list], ["detect", "pdf"])

    def test_only_the_layout_bounds_and_reader_failure_keep_the_plain_file(self) -> None:
        self.pdf_wire()
        reasons = {"memory", "cpu", "wall", "written", "scratch", "processes", "reader"}
        self.assertEqual(upload.LAYOUT_FALLBACK_REASONS, reasons)
        for reason in sorted(reasons):
            with self.subTest(reason=reason):
                record = FakeRecord()
                record.seconds_result = [(limits.WALL_SECONDS,)]
                self.parse_failures = {"layout": ParseFailure(reason, Usage(wall_ms=17), admitted=True)}
                self.assert_plain_pdf(record, reason)
                self.assertEqual(self.parse_call.call_args_list[-2].args[2], "layout")
                self.assertEqual(self.parse_call.call_args.args[2], propertywire.PDF_KIND)
                self.assertFalse(self.parse_call.call_args.args[4].exists())

    def test_busy_and_cancelled_use_the_row_deadline_after_the_layout_wait(self) -> None:
        self.pdf_wire()
        started = self.monotonic.return_value
        deadline = started + limits.WALL_SECONDS
        until = deadline - upload.LAYOUT_RESERVE_SECONDS
        for reason in ("busy", "cancelled"):
            for now in (until, deadline - 0.5, deadline, deadline + 0.5):
                with self.subTest(reason=reason, now=now):
                    self.monotonic.side_effect = [started, started, started, now, now, now]
                    record = FakeRecord()
                    record.seconds_result = [(limits.WALL_SECONDS,)]
                    self.parse_failures = {"layout": ParseFailure(reason)}
                    if now < deadline:
                        self.assert_plain_pdf(record, reason)
                    else:
                        with self.assertLogs(upload.__name__, level="INFO") as logged:
                            self.run_job(record)
                        self.assert_failed(record, self.doc_id, self.sha256, "deadline")
                        self.assertNotIn("layout_fallback", "\n".join(logged.output))
                    self.assertEqual(self.parse_call.call_args.kwargs["deadline"], until)

    def test_models_and_infrastructure_failures_during_layout_close_the_row_before_reserving(self) -> None:
        self.pdf_wire()
        for reason in ("models", "local", "invalid"):
            with self.subTest(reason=reason), self.assertLogs(upload.__name__, level="INFO") as logged:
                record = FakeRecord()
                record.seconds_result = [(limits.WALL_SECONDS,)]
                self.parse_failures = {"layout": ParseFailure(reason)}
                self.run_job(record)
                self.assert_failed(record, self.doc_id, self.sha256, "interrupted")
                self.assert_before_reservation(record)
                self.assertIn(f"requested_reason=interrupted parse_reason={reason}", "\n".join(logged.output))
                self.assertNotIn("layout_fallback", "\n".join(logged.output))
                self.assertNotIn(MARKER, repr(logged.output))
        self.counter.assert_not_called()

    def test_refused_layout_rebuilds_only_from_page_text_and_marks_every_anchor_mismatch(self) -> None:
        self.pdf_wire()
        self.parse_outputs["layout"] += MARKER.encode()
        record = FakeRecord()
        record.seconds_result = [(limits.WALL_SECONDS,)]
        with (
            patch.object(upload.pdfpages, "build", wraps=upload.pdfpages.build) as build,
            patch.object(upload, "_rows", wraps=upload._rows) as rows,
        ):
            self.assert_plain_pdf(record, "wire", "mismatch")
        rows.assert_called_once()
        _, _, _, _, protected, facts = rows.call_args.args[3]
        self.assertEqual(protected, ())
        self.assertIsNone(facts)
        first, retry = build.call_args_list
        self.assertIsNotNone(first.args[3])
        self.assertEqual(len(retry.args), 3)
        self.assertEqual(retry.kwargs, {"layout_refused": True, "ocr_fallback": None})
        self.assertEqual(self.parse_call.call_count, 4)

    def test_pdf_ready_stores_laid_out_sections_and_file_page_anchors(self) -> None:
        self.pdf_wire()
        record = FakeRecord()
        record.seconds_result = [(limits.WALL_SECONDS,)]
        with self.assertLogs(upload.__name__, level="INFO") as logged:
            self.run_job(record)
        body = MARKER + "\n\n"
        text = body + "Inventory\n\nPlum\t7\n\n\n"
        self.assert_chunk_ids(record, ((0, len(body)), (len(body), len(text))))
        digest = hashlib.sha256(text.encode()).hexdigest()
        self.assertEqual(cas.get(RealHost(), digest, root=self.root), text.encode())
        finished = record.transactions[-1]
        self.assertNotIn(upload.TEXT_ENCODING_SQL, [sql for sql, _ in finished])
        self.assertEqual(finished[0], (
            upload.FINISH_READY_SQL,
            (self.doc_id, JOB_ID, self.sha256, digest, NOW, allowlist.FORMAT_FILE_TYPES["pdf"]),
        ))
        self.assertEqual([row[4:] for sql, row in finished if sql == documents.SECTION_SQL], [
            ("body", "layout", 0, len(body), None, None, None),
            ("table", "layout", len(body), len(text), None, None, None),
        ])
        anchors = [row for sql, row in finished if sql == documents.ANCHOR_SQL]
        ranges = ((0, len(text) - 1), (len(text) - 1, len(text)))
        for number, (row, (start, end)) in enumerate(zip(anchors, ranges, strict=True), 1):
            expected_id = documents.anchor_id(
                self.doc_id, pipeline.PIPELINE_VERSION, "pdf_page", "file", start, end,
            )
            self.assertEqual(row[:7], (
                expected_id, self.doc_id, pipeline.PIPELINE_VERSION, "pdf_page", str(number), start, end,
            ))
            payload = row[7]
            assert isinstance(payload, str)
            attrs = json.loads(payload)
            self.assertEqual(attrs["scheme"], "file")
            self.assertEqual(attrs["layout"], "read" if number == 1 else "empty")
            self.assertEqual(attrs["layout_rule"], layoutwire.LAYOUT_RULE)
        log = "\n".join(logged.output)
        self.assertIn(f"state=ready type={allowlist.ACCEPTED_TYPES['pdf'].key}", log)
        self.assertIn(
            "anchors=2 pages=2 unread=0 class_typed=1 class_typed-picture=0 "
            "class_scan-text-layer=0 class_scan-no-text-layer=0 class_stamp-only=0 "
            "class_blank=1 class_unread=0 ocr_read=0 ocr_no_text=0 ocr_unread=0 ocr_marked=0 encrypted=1 repaired=0 "
            "layout_read=1 layout_empty=1 layout_model=0 layout_timeout=0 layout_mismatch=0 layout_file=0 "
            "tables=1 rows=1 tables_cells=0 tables_kept_empty=0 tables_kept_unplaced=0 "
            "tables_kept_unsplit=0 tables_kept_mismatch=0 embedded=0 home_seconds=0.000 seconds=", log,
        )
        self.assertNotIn(MARKER, log)
        self.assertNotIn(MARKER, repr(finished))

    def test_layout_destination_is_removed_when_counter_loading_fails_after_the_third_parse(self) -> None:
        self.pdf_wire()
        record = FakeRecord()
        record.seconds_result = [(limits.WALL_SECONDS,)]
        self.counter.side_effect = tokens.TokenizerProblem("fictitious", "absent")
        self.run_job(record)
        self.assert_failed(record, self.doc_id, self.sha256, "interrupted")
        self.assertEqual(self.parse_call.call_args.args[2], "layout")
        self.assertFalse(self.parse_call.call_args.args[4].exists())

    def test_refused_page_wire_interrupts_before_reserve(self) -> None:
        wire = self.pdf_wire()
        for data, ceiling in ((wire[:-1], limits.PDF_OUTPUT_BYTES), (wire, len(wire) - 1)):
            with self.subTest(ceiling=ceiling), patch.object(limits, "PDF_OUTPUT_BYTES", ceiling):
                self.parse_outputs[allowlist.ACCEPTED_TYPES["pdf"].reader_key] = data
                record = FakeRecord()
                record.seconds_result = [(limits.WALL_SECONDS,)]
                with self.assertLogs(upload.__name__, level="INFO") as logged:
                    self.run_job(record)
                self.assert_failed(record, self.doc_id, self.sha256, "interrupted")
                self.assert_before_reservation(record)
                self.assertNotIn(MARKER, "\n".join(logged.output))
                self.assertEqual([path for path in self.root.rglob("*") if path.is_file()],
                                 [cas.object_path(self.sha256, self.root)])

    def word_wire(self) -> bytes:
        wire = io.BytesIO()
        writer = docwire.DocumentWriter(wire, limits.WORD_OUTPUT_BYTES)
        for record in (
            docwire.Header(), docwire.Story("body"),
            docwire.Block("paragraph", MARKER, marks=(docwire.Mark("deleted", "formerly", 0),)),
            docwire.StoryEnd(),
        ):
            writer.write(record)
        writer.write(writer.closing())
        accepted = allowlist.ACCEPTED_TYPES["word"]
        self.parse_outputs = {"detect": allowlist.typed_wire("ooxml-word"), accepted.reader_key: wire.getvalue()}
        return wire.getvalue()

    def test_wrong_form_for_presentation_interrupts_before_reserve(self) -> None:
        data = self.word_wire()
        accepted = allowlist.ACCEPTED_TYPES["presentation"]
        self.parse_outputs = {"detect": allowlist.typed_wire("ooxml-presentation"), accepted.reader_key: data}
        record = FakeRecord()
        self.run_job(record)
        self.assert_failed(record, self.doc_id, self.sha256, "interrupted")
        self.assertEqual(len(record.transactions), 3)

    def test_presentation_composition_ceiling_ends_written_before_reserve(self) -> None:
        wire = io.BytesIO()
        writer = docwire.DocumentWriter(wire, limits.PRESENTATION_OUTPUT_BYTES)
        writer.write(docwire.Header(form="presentation", first_slide_number=1))
        writer.write(docwire.Story("slide", 1))
        writer.write(docwire.Block("paragraph", MARKER))
        writer.write(docwire.StoryEnd())
        writer.write(writer.closing())
        accepted = allowlist.ACCEPTED_TYPES["presentation"]
        self.parse_outputs = {"detect": allowlist.typed_wire("ooxml-presentation"), accepted.reader_key: wire.getvalue()}
        wire.seek(0)
        assembled = docwire.assemble(wire, limits.PRESENTATION_OUTPUT_BYTES)
        record = FakeRecord()
        with (
            patch.object(docwire, "assemble", return_value=assembled),
            patch.object(limits, "PRESENTATION_OUTPUT_BYTES", len(MARKER.encode()) - 1),
            self.assertLogs(upload.__name__, level="INFO") as logged,
        ):
            self.run_job(record)
        self.assert_failed(record, self.doc_id, self.sha256, "written")
        self.assertEqual(len(record.transactions), 3)
        self.assertNotIn(MARKER, repr(logged.output))

    def test_page_wire_refusal_and_composition_overflow_end_before_reserve(self) -> None:
        accepted = allowlist.ACCEPTED_TYPES["html"]
        self.parse_outputs["detect"] = allowlist.typed_wire("html")
        wire = io.BytesIO()
        writer = blockwire.BlockWriter(wire, limits.HTML_OUTPUT_BYTES)
        writer.write(blockwire.Header(encoding.settle(ORIGINAL).facts))
        writer.write(blockwire.Paragraph(MARKER))
        writer.write(writer.closing())
        data = wire.getvalue()
        for output, bound in ((data[:-1], limits.HTML_OUTPUT_BYTES), (data, len(data) - 1)):
            with self.subTest(bound=bound), patch.object(limits, "HTML_OUTPUT_BYTES", bound):
                self.parse_outputs[accepted.reader_key] = output
                record = FakeRecord()
                self.run_job(record)
                self.assert_failed(record, self.doc_id, self.sha256, "interrupted")
                self.assertEqual(len(record.transactions), 3)

        assembled = blockwire.assemble(io.BytesIO(data), limits.HTML_OUTPUT_BYTES)
        self.parse_outputs[accepted.reader_key] = data
        record = FakeRecord()
        with (
            patch.object(blockwire, "assemble", return_value=assembled),
            patch.object(limits, "HTML_OUTPUT_BYTES", len(MARKER.encode()) - 1),
            self.assertLogs(upload.__name__, level="INFO") as logged,
        ):
            self.run_job(record)
        self.assert_failed(record, self.doc_id, self.sha256, "written")
        self.assertEqual(len(record.transactions), 3)
        self.assertNotIn(MARKER, repr(logged.output))

    def test_word_wire_refusal_and_assembler_bound_interrupt_before_reserve(self) -> None:
        data = self.word_wire()
        key = allowlist.ACCEPTED_TYPES["word"].reader_key
        for wire, bound in ((data[:-1], limits.WORD_OUTPUT_BYTES), (data, len(data) - 1)):
            with self.subTest(bound=bound), patch.object(limits, "WORD_OUTPUT_BYTES", bound):
                self.parse_outputs[key] = wire
                record = FakeRecord()
                with self.assertLogs(upload.__name__, level="INFO") as logged:
                    self.run_job(record)
                self.assert_failed(record, self.doc_id, self.sha256, "interrupted")
                self.assertEqual(len(record.transactions), 3)
                self.assertNotIn(MARKER, repr(logged.output))

    def test_word_composition_bound_ends_written_before_reserve(self) -> None:
        assembled = docwire.assemble(io.BytesIO(self.word_wire()), limits.WORD_OUTPUT_BYTES)
        record = FakeRecord()
        # Lower only the composed text allowance after the complete wire has passed.
        with (
            patch.object(docwire, "assemble", return_value=assembled),
            patch.object(limits, "WORD_OUTPUT_BYTES", len(MARKER.encode())),
            self.assertLogs(upload.__name__, level="INFO") as logged,
        ):
            self.run_job(record)
        self.assert_failed(record, self.doc_id, self.sha256, "written")
        self.assertEqual(len(record.transactions), 3)
        self.assertNotIn(MARKER, repr(logged.output))

    def test_picture_only_paragraph_counts_at_ready_without_taking_an_anchor_number(self) -> None:
        first, last = "Invented pier", "Invented lighthouse"
        picture = "<w:p><w:r><w:drawing/></w:r></w:p>"
        original = zip_bytes(_parts(_paragraph(first) + picture + _paragraph(last)))
        source, output = self.root.parent / "letter.docx", self.root.parent / "wire"
        source.write_bytes(original)
        word.read_path(source, output, limits.Limits())
        wire = output.read_bytes()
        document = docwire.assemble(io.BytesIO(wire), limits.WORD_OUTPUT_BYTES)
        self.assertEqual(document.stories[0].end.pictures, 1)
        self.assertEqual(document.counts.pictures, 1)

        accepted = allowlist.ACCEPTED_TYPES["word"]
        self.parse_outputs = {"detect": allowlist.typed_wire("ooxml-word"), accepted.reader_key: wire}
        record = FakeRecord()
        with self.assertLogs(upload.__name__, level="INFO") as logged:
            self.run_job(record, original=original)
        finished = record.transactions[-1]
        self.assertEqual(finished[0][0], upload.FINISH_READY_SQL)
        self.assertEqual(finished[0][1][-1], allowlist.FORMAT_FILE_TYPES["ooxml-word"])
        anchors = [params for sql, params in finished if sql == documents.ANCHOR_SQL]
        text = first + "\n\n" + last
        self.assertEqual([anchor[3:7] for anchor in anchors], [
            ("paragraph", "1", 0, len(first)), ("paragraph", "2", text.index(last), len(text)),
        ])
        ready, = [line for line in logged.output if "state=ready" in line]
        self.assertIn(" pictures=1 ", ready)

    def test_word_mark_spans_reach_the_chunker_and_counts_reach_the_ready_log(self) -> None:
        self.word_wire()
        record = FakeRecord()
        with (
            patch.object(documents.chunker, "chunk", wraps=documents.chunker.chunk) as chunk,
            self.assertLogs(upload.__name__, level="INFO") as logged,
        ):
            self.run_job(record)
        self.assertEqual(record.transactions[-1][0][0], upload.FINISH_READY_SQL)
        text, _, spans = chunk.call_args.args[2:5]
        left, right = spans[0]
        self.assertEqual(text[left:right], "[Deleted: formerly]")
        ready, = [line for line in logged.output if "state=ready" in line]
        self.assertIn(" paragraphs=1 ", ready)
        self.assertIn(" deletions=1 ", ready)
        self.assertNotIn(MARKER, ready)
        self.assertNotIn("formerly", ready)

    def delimited_wire(self) -> bytes:
        accepted = allowlist.ACCEPTED_TYPES["sheet"]
        wire = io.BytesIO()
        writer = table.TableWriter(wire, limits.SHEET_OUTPUT_BYTES)
        for item in (table.Header(), table.Sheet(1, None, "visible", True),
                     table.Row(1, False, (table.Cell(1, MARKER, "text"),)),
                     table.SheetEnd(), table.Closing(1, 1, 1, 0, 0, 0, 0)):
            writer.write(item)
        self.parse_outputs = {"detect": allowlist.typed_wire("delimited"), accepted.reader_key: wire.getvalue()}
        return wire.getvalue()

    def test_delimited_rows_store_their_own_type_under_the_sheet_reader(self) -> None:
        self.delimited_wire()
        record = FakeRecord()
        self.run_job(record)
        finish, values = record.transactions[-1][0]
        self.assertEqual(finish, upload.FINISH_READY_SQL)
        self.assertEqual(values[-1], allowlist.FORMAT_FILE_TYPES["delimited"])

    def test_sheet_wire_refusals_end_the_attempt_and_remove_the_output(self) -> None:
        accepted = allowlist.ACCEPTED_TYPES["sheet"]
        valid = self.delimited_wire()
        for data, ceiling in ((valid[:-1], limits.SHEET_OUTPUT_BYTES), (valid, len(valid) - 1)):
            with self.subTest(ceiling=ceiling), patch.object(limits, "SHEET_OUTPUT_BYTES", ceiling):
                record = FakeRecord()
                self.parse_outputs[accepted.reader_key] = data
                with self.assertLogs(upload.__name__, level="INFO") as logged:
                    self.run_job(record)
                self.assert_failed(record, self.doc_id, self.sha256, "interrupted")
                self.assert_before_reservation(record)
                self.assertNotIn(MARKER, "\n".join(logged.output))
                self.assertEqual([path for path in self.root.rglob("*") if path.is_file()],
                                 [cas.object_path(self.sha256, self.root)])

    def test_sheet_ready_log_reports_wire_counts_without_values(self) -> None:
        accepted = allowlist.ACCEPTED_TYPES["sheet"]
        name = "FICTITIOUS_SHEET_NAME_SENTINEL"
        chart = "Fictitious chart"
        wire = io.BytesIO()
        writer = table.TableWriter(wire, limits.SHEET_OUTPUT_BYTES)
        for item in (
            table.Header(), table.Sheet(1, name, "visible", True),
            table.Row(1, False, (table.Cell(1, MARKER, "text"), table.Cell(2, "41", "number"))),
            table.SheetEnd(formulas_without_cache=2, drawings_not_read=3, formats_not_rendered=1),
            table.Sheet(2, chart, "visible", False), table.SheetEnd(),
            table.Closing(2, 1, 2, 2, 1, 3, 1),
        ):
            writer.write(item)
        self.parse_outputs = {"detect": allowlist.typed_wire("ooxml-sheet"), accepted.reader_key: wire.getvalue()}
        record = FakeRecord()
        with self.assertLogs(upload.__name__, level="INFO") as logged:
            self.run_job(record)
        self.assertEqual(record.transactions[-1][0][0], upload.FINISH_READY_SQL)
        self.assertEqual(record.transactions[-1][0][1][-1], allowlist.FORMAT_FILE_TYPES["ooxml-sheet"])
        row, = [params for statement, params in record.transactions[-1] if statement == documents.ANCHOR_SQL]
        start = len(name) + len("\n\n")
        chart_start = start + len(MARKER + "\t41\n\n")
        self.assert_chunk_ids(record, ((0, chart_start), (chart_start, chart_start + len(chart))))
        self.assertEqual(row[3:7], ("sheet_row", "1", start, start + len(MARKER + "\t41")))
        log = "\n".join(logged.output)
        self.assertIn(
            "anchors=1 sheets=2 rows=1 formulas_without_cache=2 sheets_not_read=1 "
            "drawings_not_read=3 formats_not_rendered=1", log,
        )
        self.assertNotIn(MARKER, log)
        self.assertNotIn(name, log)
        self.assertNotIn(MARKER, repr(record.transactions))
        self.assertNotIn(name, repr(record.transactions))

    def test_missing_or_corrupt_original_does_not_record_an_unverified_hash(self) -> None:
        for missing in (True, False):
            with self.subTest(missing=missing):
                sha256, doc_id = self.store(ORIGINAL)
                path = cas.object_path(sha256, self.root)
                if missing:
                    path.unlink()
                else:
                    path.chmod(0o600)
                    path.write_bytes(b"different invented text")
                record = FakeRecord()
                upload.ingest(
                    self.root, self.sockets, self.client_directory, doc_id, sha256, JOB_ID,
                    record, parse_call=self.parse_call, counter_loader=self.counter,
                    finder=find_nothing,
                )
                self.assert_failed(record, doc_id, None, "interrupted")
                self.assertTrue(record.closed)
                path.unlink(missing_ok=True)
        self.counter.assert_not_called()

    def test_writer_refusals_end_the_attempt_as_interrupted(self) -> None:
        failures = (
            (documents, "put", documents.DocumentFailure("store")),
            (documents, "chunk_rows", documents.DocumentFailure("chunker")),
            (documents, "section_rows", OSError(MARKER)),
            (documents, "anchor_rows", OSError(MARKER)),
        )
        for module, name, failure in failures:
            with self.subTest(name=name), patch.object(module, name, side_effect=failure):
                record = FakeRecord()
                self.run_job(record)
                self.assert_failed(record, self.doc_id, self.sha256, "interrupted")
        self.counter.side_effect = tokens.TokenizerProblem("tokenizer.json", "absent")
        record = FakeRecord()
        self.run_job(record)
        self.assert_failed(record, self.doc_id, self.sha256, "interrupted")

    def test_ready_or_child_refusal_uses_one_guarded_failure_path(self) -> None:
        for refused_statement in (
            upload.FINISH_READY_SQL, documents.SECTION_SQL, upload.TEXT_ENCODING_SQL, documents.CHUNK_SQL, upload.SETTLE_SQL,
        ):
            for written in (True, False, None):
                with self.subTest(statement=refused_statement, written=written):
                    record = FakeRecord(failed=bool(written))
                    record.refusals[refused_statement] = documents.DocumentFailure("database")
                    if written is None:
                        record.refusals[upload.FINISH_FAILED_SQL] = documents.DocumentFailure("database")
                        with self.assertRaises(upload.UploadFailure) as raised:
                            self.run_job(record)
                        self.assertEqual(str(raised.exception), "database")
                        self.assertTrue(record.closed)
                    else:
                        self.run_job(record)
                    if written is False:
                        self.assertEqual(record.transactions[-1], ((upload.EXPIRE_SQL, (self.doc_id,)),))
                        self.assertEqual(len(record.transactions), 6)
                        self.assertEqual(record.transactions[-2], ((upload.FINISH_FAILED_SQL, (
                            self.doc_id, JOB_ID, "interrupted", self.sha256,
                        )),))
                        continue
                    self.assertEqual(len(record.transactions), 5)
                    self.assert_failed(record, self.doc_id, self.sha256, "interrupted")

    def test_start_refusal_does_not_claim_a_document_or_touch_the_store(self) -> None:
        record = FakeRecord()
        record.refusals[upload.START_SQL] = documents.DocumentFailure("database")
        with patch.object(cas, "get") as get, self.assertRaises(upload.UploadFailure) as raised:
            self.run_job(record)
        self.assertEqual(str(raised.exception), "database")
        self.assertTrue(record.closed)
        self.assertEqual(len(record.transactions), 1)
        get.assert_not_called()

    def test_expire_returns_the_schema_reply(self) -> None:
        record = FakeRecord()
        self.assertIsNone(record.expire(self.doc_id))
        record.expire_result = [("failed", "deadline", None, NOW)]
        self.assertEqual(record.expire(self.doc_id), record.expire_result[0])
        self.assertEqual(record.transactions, [((upload.EXPIRE_SQL, (self.doc_id,)),)] * 2)

    def test_content_is_absent_from_real_log_handler_and_refusals(self) -> None:
        output = io.StringIO()
        root = logging.getLogger()
        handlers, level = root.handlers[:], root.level
        try:
            logs.install_handler(output)
            logging.getLogger(__name__).info(MARKER)
            self.assertIn(MARKER, output.getvalue())
            output.truncate(0)
            output.seek(0)
            self.run_job(FakeRecord())
            self.parse_failures = {"detect": ParseFailure("reader", admitted=True)}
            self.run_job(FakeRecord())
            self.parse_failures.clear()
            record = FakeRecord()
            record.refusals[upload.FINISH_FAILED_SQL] = documents.DocumentFailure("database", error=MARKER)
            with patch.object(cas, "get", return_value=Problem(MARKER, MARKER)), self.assertRaises(upload.UploadFailure) as raised:
                self.run_job(record)
            self.assertNotIn(MARKER, str(raised.exception))
            self.assertNotIn(MARKER, repr(raised.exception))
            self.assertNotIn(MARKER, repr(record.transactions))
        finally:
            root.handlers[:] = handlers
            root.setLevel(level)
        self.assertIn(f"doc_id={self.doc_id}", output.getvalue())
        self.assertNotIn(MARKER, output.getvalue())
