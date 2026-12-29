"""The upload job over a fake record and a temporary content-addressed store."""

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
from collections.abc import Callable
from dataclasses import asdict, astuple, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO
from unittest.mock import Mock, patch

import openpyxl
from parse_type_cases import TYPE_CASES, WORKBOOK_TYPE_CASES, zip_bytes
from test_parse_service import TEST_LIMITS, running_server
from test_parse_word import WordSentinel, _paragraph, _parts
from test_worker_citations import found_at

from gideon.casecite.found import FoundCitation
from gideon.host import cas
from gideon.host.report import Problem
from gideon.host.sysio import RealHost
from gideon.parse import allowlist, docwire, layoutwire, limits, pagewire, table, word
from gideon.parse.client import ParseFailure
from gideon.parse.limits import BOUND_REASONS, READER_REFUSAL_REASONS, REASON_CODES
from gideon.parse.protocol import Usage
from gideon.worker import (
    assertions,
    dense,
    documents,
    logs,
    members,
    parsing,
    pipeline,
    room,
    settings,
    staging,
    tokens,
    upload,
)

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2099, 1, 2, 12, 34, tzinfo=UTC)
JOB_ID = 17
MARKER = "FICTITIOUS_UPLOAD_BODY_SENTINEL"
ORIGINAL = codecs.BOM_UTF8 + f"Cafe\u0301\r\n{MARKER}\fEnd.".encode()
CANONICAL = f"Caf\u00e9\n{MARKER}\nEnd."


def find_nothing(text: str) -> tuple[()]:
    return ()


class FakeRecord(upload.PsycopgContainerRecord):
    """Capture the real writer's grouped statements and simulate its replies."""

    def __init__(self, start: str = "run", failed: bool = True) -> None:
        super().__init__()
        self.start_state = start
        self.failed_result = failed
        self.seconds_result: list[tuple[Any, ...]] = [(30.0,)]
        self.expire_result: list[tuple[Any, ...]] = []
        self.reserve_replies: list[list[tuple[Any, ...]]] = []
        self.transactions: list[tuple[tuple[str, tuple[object, ...]], ...]] = []
        self.refusals: dict[str, documents.DocumentFailure] = {}
        self.closed = False

    def _run(
        self, statements: tuple[tuple[str, tuple[object, ...]], ...], *, read: bool = False,
    ) -> list[tuple[Any, ...]]:
        self.transactions.append(statements)
        for statement, _ in statements:
            if statement in self.refusals:
                raise self.refusals[statement]
        first = statements[0][0]
        if first == upload.START_SQL:
            return [(self.start_state,)]
        if first == upload.SECONDS_LEFT_SQL:
            return self.seconds_result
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

    def test_reserve_answers_and_statements_match_the_migration(self) -> None:
        sql = (ROOT / "migrations/0067_search_room.sql").read_text()
        reserve = re.search(r"CREATE OR REPLACE FUNCTION public\.(upload_reserve)\(([^)]+)\).*?\$function\$;", sql, re.DOTALL)
        settle = re.search(r"CREATE OR REPLACE FUNCTION public\.(upload_settle)\(([^)]+)\).*?\$function\$;", sql, re.DOTALL)
        assert reserve is not None and settle is not None
        self.assertEqual(upload.RESERVE_STATES, set(re.findall(r"RETURN '([^']+)';", reserve[0])))
        for function, statement in ((reserve, upload.RESERVE_SQL), (settle, upload.SETTLE_SQL)):
            placeholders = ", ".join("%s" for _ in function[2].split(","))
            self.assertEqual(statement, f"SELECT public.{function[1]}({placeholders})")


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
            "filetype": accepted.key.encode("ascii"), accepted.reader_key: CANONICAL.encode(),
        }
        self.parse_exceptions: list[ParseFailure] = []
        self.parse_failures: dict[str, ParseFailure] = {}
        self.original = ORIGINAL
        self.parse_call = Mock(side_effect=self.fake_parse)
        self.monotonic = Mock(return_value=100.0)
        self.measures = parsing.ParseMeasures()
        self.reading = Mock()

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
    ) -> None:
        sha256, doc_id = self.store(original)
        self.original = original
        try:
            upload.ingest(
                self.root, self.sockets, self.client_directory, doc_id, sha256, JOB_ID, record,
                parse_call=self.parse_call, counter_loader=self.counter, clock=lambda: NOW,
                monotonic=self.monotonic, reading=self.reading,
                finder=finder,
            )
        finally:
            self.assertTrue(record.closed)
            self.assertEqual(list(self.work.iterdir()), [])
            if self.staging.is_dir():
                self.assertEqual(list(self.staging.iterdir()), [])

    def assert_failed(self, record: FakeRecord, doc_id: str, sha256: str | None, reason: str) -> None:
        self.assertEqual(record.transactions[-1], ((upload.FINISH_FAILED_SQL, (doc_id, JOB_ID, reason, sha256)),))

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

    def assert_chunk_ids(self, record: FakeRecord, spans: tuple[tuple[int, int], ...]) -> None:
        """These short fixtures each fit one chunk per original section."""
        actual = [args[0] for sql, args in record.transactions[-1] if sql == documents.CHUNK_SQL]
        expected = [
            hashlib.sha256(f"{self.doc_id}\n{pipeline.PIPELINE_VERSION}\n{left}\n{right}".encode()).hexdigest()
            for left, right in spans
        ]
        self.assertEqual(actual, expected)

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
        started, seconds, reserved, finished = record.transactions
        self.assertEqual(started, ((upload.START_SQL, (self.doc_id, JOB_ID)),))
        self.assertEqual(seconds, ((upload.SECONDS_LEFT_SQL, (self.doc_id, JOB_ID)),))
        self.assertEqual(finished[0], (upload.FINISH_READY_SQL, (self.doc_id, JOB_ID, self.sha256, canonical, NOW)))
        section_id = documents.section_id(self.doc_id, version, 0, len(CANONICAL))
        self.assertEqual(finished[1], (documents.SECTION_SQL, (
            section_id, self.doc_id, version, 0, "unknown", "none", 0, len(CANONICAL), None, None, None,
        )))
        body = finished[2:-1]
        for statement, _ in body:
            self.assertIn(statement, (documents.CHUNK_SQL, assertions.INSERT_SQL, assertions.MARK_CITED_SQL))
        self.assertEqual(body[0], (assertions.MARK_CITED_SQL, (NOW, self.doc_id)))
        chunks = [row for statement, row in body if statement == documents.CHUNK_SQL]
        self.assertTrue(chunks)
        self.assertEqual(len(body), len(chunks) + 1)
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
        self.assertEqual(finished[first + 1], (assertions.MARK_CITED_SQL, (finished[0][1][-1], self.doc_id)))
        self.assertEqual(sql[first + 2], documents.CHUNK_SQL)
        self.assertEqual(finished[first][1][:3], (self.doc_id, pipeline.PIPELINE_VERSION, 0))

    def test_an_overruling_in_a_brief_writes_only_the_uploads_assertions(self) -> None:
        text = f"{MARKER}. We overruled 1 Example 2 in 7 Other 8."
        self.parse_outputs[allowlist.ACCEPTED_TYPES["text"].reader_key] = text.encode()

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
        self.assertEqual(record.transactions[-1][-1][0], members.MEMBER_CLOSE_FINISH_SQL)
        for transaction in record.transactions:
            for sql, _ in transaction:
                self.assertNotIn(sql, (assertions.INSERT_SQL, assertions.MARK_CITED_SQL))

    def test_a_citation_across_a_chunk_boundary_keeps_the_same_chunks(self) -> None:
        maximum = pipeline.PIPELINES[pipeline.PIPELINE_VERSION].chunk_maximum
        cite = "1 Example 2"
        text = "x" * (maximum - len(" 1 ")) + " " + cite + " ends here."
        self.parse_outputs[allowlist.ACCEPTED_TYPES["text"].reader_key] = text.encode()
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
        self.parse_outputs[allowlist.ACCEPTED_TYPES["text"].reader_key] = text.encode()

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

    def test_unread_takes_one_reading_and_retries_the_same_count(self) -> None:
        canonical = cas.object_path(hashlib.sha256(CANONICAL.encode()).hexdigest(), self.root)
        for answer in ("unread", "skip", room.ROOM_REASON, "reserved"):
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
                finder=find_nothing,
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
        self.assertEqual(record.transactions[1], ((
            "SELECT EXTRACT(EPOCH FROM (deadline_at - clock_timestamp()))::double precision "
            "FROM public.documents WHERE doc_id = %s AND profile = 'matter' "
            "AND status = 'processing' AND job_id = %s", (self.doc_id, JOB_ID),
        ),))
        first, second = self.parse_call.call_args_list
        self.assertEqual(
            [first.args[2], second.args[2]], ["filetype", allowlist.ACCEPTED_TYPES["text"].reader_key],
        )
        self.assertEqual([first.kwargs["deadline"], second.kwargs["deadline"]], [112.5, 112.5])
        self.assertNotEqual(first.args[4], second.args[4])
        self.assertFalse(first.args[4].exists())
        self.assertFalse(second.args[4].exists())

    def test_reader_key_and_ready_type_come_from_the_accepted_entry(self) -> None:
        accepted = allowlist.AcceptedType("fictitious-type", "fictitious-reader", "fictitious files")
        self.parse_outputs = {
            "filetype": accepted.key.encode("ascii"), accepted.reader_key: CANONICAL.encode(),
        }
        record = FakeRecord()
        build = Mock(wraps=upload.OUTPUT_BUILDERS[allowlist.ACCEPTED_TYPES["text"].reader_key])
        with (
            patch.object(allowlist, "ACCEPTED_TYPES", {accepted.key: accepted}),
            patch.object(upload, "OUTPUT_BUILDERS", {accepted.reader_key: build}),
            self.assertLogs(upload.__name__, level="INFO") as output,
        ):
            self.run_job(record)
        self.assertEqual(record.transactions[-1][0][0], upload.FINISH_READY_SQL)
        self.assertEqual([call.args[2] for call in self.parse_call.call_args_list], ["filetype", accepted.reader_key])
        build.assert_called_once_with(
            self.parse_call.call_args.args[4], None, pipeline.PIPELINES[pipeline.PIPELINE_VERSION], len,
        )
        self.assertIn(f"state=ready type={accepted.key}", "\n".join(output.output))

    def test_invalid_type_check_output_ends_the_attempt_as_interrupted(self) -> None:
        accepted = allowlist.ACCEPTED_TYPES["text"].key.encode("ascii")
        for data in (b"", MARKER.encode(), b"filetype", accepted + b"\n", b"\xff", accepted + b"\x00"):
            with self.subTest(data=data), self.assertLogs(upload.__name__, level="INFO") as output:
                self.parse_call.reset_mock()
                self.parse_outputs["filetype"] = data
                record = FakeRecord()
                self.run_job(record)
                self.assert_failed(record, self.doc_id, self.sha256, "interrupted")
                self.parse_call.assert_called_once()
                self.assertEqual(self.parse_call.call_args.args[2], "filetype")
                self.assertFalse(self.parse_call.call_args.args[4].exists())
                self.assertIn(f"doc_id={self.doc_id} reason=local", "\n".join(output.output))
                self.assertNotIn(MARKER, "\n".join(output.output))
        self.counter.assert_not_called()

    def test_parse_destinations_are_removed_when_either_call_fails(self) -> None:
        reader_keys = ("filetype", allowlist.ACCEPTED_TYPES["text"].reader_key)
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
                    finder=find_nothing,
                )
                self.assertEqual(destination.read_bytes(), self.parse_outputs[reader])
            return usage

        for overlap_reader in ("filetype", allowlist.ACCEPTED_TYPES["text"].reader_key):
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
            finder=find_nothing,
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

    def test_real_server_presentation_alone_and_in_an_archive_stays_unlisted(self) -> None:
        slides = next(case.data for case in WORKBOOK_TYPE_CASES if case.name == "invented-presentation.txt")
        digest, doc_id = self.store(slides)
        with running_server() as spool:
            single = ContainerRecord()
            self.server_job(spool, single, doc_id, digest, JOB_ID)
            self.assert_failed(single, doc_id, digest, "unlisted")
            self.assertFalse(single.links)
            record, container = self.read_archive(spool, _archive({"invented.pptx": slides}))
        self.assertEqual(record.links, {container: {0: (None, "unlisted")}})
        self.assertEqual(record.jobs, [])
        self.assertEqual(record.ready, [container])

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
        self.assertEqual(finished[0], (upload.FINISH_READY_SQL, (doc_id, JOB_ID, digest, canonical, NOW)))
        self.assertEqual(cas.get(RealHost(), canonical, root=self.root), text.encode())
        anchors = [params for sql, params in finished if sql == documents.ANCHOR_SQL]
        for number, (anchor, block) in enumerate(zip(anchors, blocks, strict=True), 1):
            self.assertEqual(anchor[3:5], ("paragraph", str(number)))
            self.assertEqual(anchor[5:7], (text.index(block), text.index(block) + len(block)))
        ready, = [line for line in logged.output if "state=ready" in line]
        self.assertIn(f"type={allowlist.ACCEPTED_TYPES['word'].key}", ready)
        self.assertIn(f"anchors={len(blocks)} ", ready)
        counts = docwire.Closing(paragraphs=1, headings=1, tables=1, rows=1)
        for name, value in asdict(counts).items():
            self.assertIn(f" {name}={value} ", ready)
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
                finder=find_nothing,
            )
            self.assertEqual(list((spool / "scratch").iterdir()), [])
        canonical = hashlib.sha256(CANONICAL.encode()).hexdigest()
        self.assertEqual(record.transactions[-1][0], (
            upload.FINISH_READY_SQL, (self.doc_id, JOB_ID, self.sha256, canonical, NOW),
        ))
        self.assertEqual(cas.get(RealHost(), canonical, root=self.root), CANONICAL.encode())
        self.assertEqual(cas.get(RealHost(), self.sha256, root=self.root), ORIGINAL)
        self.assertEqual(list(self.staging.iterdir()), [])
        self.assertTrue(record.closed)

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
                        finder=find_nothing,
                    )
                    self.assertTrue(record.closed)
                    self.assertEqual(list((spool / "scratch").iterdir()), [])
                    self.assertEqual(list(self.staging.iterdir()), [])
                    # The invented PDF has only a signature. The dev child has no PDF libraries.
                    if case.format_key == "pdf":
                        self.assertEqual(len(record.transactions), 3)
                        self.assert_failed(record, doc_id, sha256, upload.PARSE_ROW_REASONS["reader"])
                        continue
                    document = isinstance(case.verdict, allowlist.AcceptedType) and not case.verdict.container
                    self.assertEqual(len(record.transactions), 4 if document else 3)
                    if isinstance(case.verdict, str):
                        self.assert_failed(record, doc_id, sha256, case.verdict)
                    elif case.verdict.container:
                        # The fixture has a zip signature alone, so the reader cannot open it.
                        self.assert_failed(record, doc_id, sha256, upload.PARSE_ROW_REASONS["damaged"])
                    else:
                        expected_rows = (
                            (1, "Invented\tCount"), (3, "FICTITIOUS_SHEET_CELL_SENTINEL\nnote\t007"),
                        ) if case.format_key == "delimited" else ()
                        expected_text = (
                            "\n\n".join(row for _, row in expected_rows) if expected_rows else case.data.decode("utf-8")
                        )
                        canonical = hashlib.sha256(expected_text.encode()).hexdigest()
                        finished = record.transactions[-1]
                        self.assertEqual(finished[0], (
                            upload.FINISH_READY_SQL, (doc_id, JOB_ID, sha256, canonical, NOW),
                        ))
                        self.assertEqual(cas.get(RealHost(), sha256, root=self.root), case.data)
                        self.assertEqual(cas.get(RealHost(), canonical, root=self.root), expected_text.encode())
                        section_rows = [params for statement, params in finished if statement == documents.SECTION_SQL]
                        anchor_rows = [params for statement, params in finished if statement == documents.ANCHOR_SQL]
                        self.assertEqual(len(anchor_rows), len(expected_rows))
                        if expected_rows:
                            self.assert_delimited_anchors(expected_text, anchor_rows, expected_rows)
                        else:
                            self.assertEqual(len(section_rows), 1)
                            self.assertEqual(section_rows[0][4:], ("unknown", "none", 0, len(expected_text), None, None, None))
                        log = "\n".join(logged.output)
                        self.assertIn(f"state=ready type={case.verdict.key}", log)
                        self.assertIn(
                            f"anchors={len(expected_rows)} sheets={int(bool(expected_rows))} rows={len(expected_rows)} "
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
            ("filetype", case.verdict if isinstance(case.verdict, str) else "success") for case in TYPE_CASES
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
                finder=find_nothing,
            )
            self.assertEqual(list((spool / "scratch").iterdir()), [])
        self.assert_failed(record, doc_id, sha256, "interrupted")
        self.assertEqual(len(record.transactions), 3)
        self.assertTrue(record.closed)
        self.assertEqual(list(self.staging.iterdir()), [])
        self.assertEqual({path for path in self.root.rglob("*") if path.is_file()}, {
            cas.object_path(self.sha256, self.root), cas.object_path(sha256, self.root),
        })
        self.assertEqual({key: count for key, count in self.measures.snapshot().counts.items() if count}, {
            ("filetype", "success"): 1, (accepted.reader_key, "success"): 1,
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
                finder=find_nothing,
            )
            self.assertEqual(list((spool / "scratch").iterdir()), [])
        self.assertEqual(len(record.transactions), 3)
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

    def test_content_is_absent_from_both_services_on_success_and_refusal(self) -> None:
        """The job receives no file name by construction."""

        refused_sha256, refused_doc_id = self.store(MARKER.encode() + b"\xff")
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
                    (refused_doc_id, refused_sha256, refused),
                    (marked_doc_id, marked_sha256, marked_refused),
                    (word_id, word_sha256, word_ready),
                    (damaged_id, damaged_sha256, damaged),
                ):
                    upload.ingest(
                        self.root, (spool / "spool" / "parse.sock",), spool / "private",
                        doc_id, sha256, JOB_ID, record, parse_call=self.observe_parse,
                        counter_loader=self.counter, clock=lambda: NOW,
                        finder=find_nothing,
                    )
                    self.assertTrue(record.closed)
                    self.assertEqual(list((spool / "scratch").iterdir()), [])
                    self.assertEqual(list(self.staging.iterdir()), [])
        finally:
            root_logger.handlers[:] = handlers
            root_logger.setLevel(level)

        canonical = hashlib.sha256(CANONICAL.encode()).hexdigest()
        self.assertEqual(ready.transactions[-1][0], (
            upload.FINISH_READY_SQL, (self.doc_id, JOB_ID, self.sha256, canonical, NOW),
        ))
        self.assertEqual(cas.get(RealHost(), canonical, root=self.root), CANONICAL.encode())
        word_text = letter.canonical().encode()
        word_digest = hashlib.sha256(word_text).hexdigest()
        finished = word_ready.transactions[-1]
        self.assertEqual(finished[0], (
            upload.FINISH_READY_SQL, (word_id, JOB_ID, word_sha256, word_digest, NOW),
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

        reason = allowlist.FORMAT_VERDICTS["windows-1252-text"]
        assert isinstance(reason, str)
        self.assert_failed(refused, refused_doc_id, refused_sha256, reason)
        self.assert_failed(marked_refused, marked_doc_id, marked_sha256, media.verdict)
        self.assertEqual(len(refused.transactions), 3)
        self.assertEqual(len(marked_refused.transactions), 3)
        self.assertEqual([failure.reason for failure in self.parse_exceptions], [reason, media.verdict, "reader"])
        worker_log = worker_output.getvalue()
        server_log = "\n".join(server_logs)
        self.assertIn(f"doc_id={self.doc_id} state=ready", worker_log)
        self.assertIn(f"doc_id={refused_doc_id} state=failed requested_reason={reason}", worker_log)
        self.assertIn(f"doc_id={marked_doc_id} state=failed requested_reason={media.verdict}", worker_log)
        self.assertIn("reader=filetype reason=success", server_log)
        self.assertIn("reader=text reason=success", server_log)
        self.assertIn(f"reader=filetype reason={reason}", server_log)
        self.assertIn(f"reader=filetype reason={media.verdict}", server_log)
        self.assertIn(f"doc_id={word_id} state=ready", worker_log)
        self.assertIn(f"doc_id={damaged_id} state=failed requested_reason=unparseable", worker_log)
        reader = allowlist.ACCEPTED_TYPES["word"].reader_key
        self.assertIn(f"reader={reader} reason=success", server_log)
        self.assertIn(f"reader={reader} reason=reader", server_log)
        for surface in (
            raw_output.getvalue(), worker_log, server_log, json.dumps(attrs),
            repr(word_ready.transactions), repr(damaged.transactions),
            *(surface for failure in self.parse_exceptions for surface in (failure.reason, str(failure), repr(failure))),
            repr(ready.transactions), repr(refused.transactions), repr(marked_refused.transactions),
        ):
            for marker in (MARKER, name_marker, *astuple(letter)):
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
                finder=find_nothing,
            )
        expected = b"Invented amounts\n\n-1,234.507\t42"
        digest = hashlib.sha256(expected).hexdigest()
        self.assertEqual(record.transactions[-1][0], (
            upload.FINISH_READY_SQL, (doc_id, JOB_ID, sha256, digest, NOW),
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

    def test_workbook_content_is_absent_from_both_services_on_success_and_refusal(self) -> None:
        sheet_marker = "FICTITIOUS_SHEET_NAME_SENTINEL"
        cell_marker = "FICTITIOUS_CELL_VALUE_SENTINEL"
        formula_marker = "FICTITIOUS_FORMULA_SENTINEL"
        stored_marker = "837461.234567"
        literal_marker = "FICTITIOUS_FORMAT_SENTINEL"
        workbook = openpyxl.Workbook()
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
                        finder=find_nothing,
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
            upload.FINISH_READY_SQL, (doc_id, JOB_ID, sha256, canonical, NOW),
        ))
        self.assertEqual(cas.get(RealHost(), canonical, root=self.root), canonical_text.encode())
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
        self.assertEqual(len(refused.transactions), 3)
        self.assertEqual([failure.reason for failure in self.parse_exceptions], ["reader"])
        worker_log = worker_output.getvalue()
        server_log = "\n".join(server_logs)
        accepted = allowlist.ACCEPTED_TYPES["sheet"]
        ready_line, = [line for line in worker_log.splitlines() if f"doc_id={doc_id} state=ready" in line]
        self.assertIn(f"state=ready type={accepted.key}", ready_line)
        self.assertIn("formulas_without_cache=1 sheets_not_read=0 drawings_not_read=0 formats_not_rendered=1", ready_line)
        self.assertIn(f"doc_id={refused_doc_id} state=failed requested_reason=unparseable", worker_log)
        self.assertEqual(server_log.count("reader=filetype reason=success"), 2)
        self.assertIn(f"reader={accepted.reader_key} reason=success", server_log)
        self.assertIn(f"reader={accepted.reader_key} reason=reader", server_log)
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
        for original, reason in ((b" \n\t", "empty"), (b"\xff", "undecodable"), (b"\x00", "undecodable")):
            with self.subTest(reason=reason):
                sha256, doc_id = self.store(original)
                record = FakeRecord()
                self.parse_failures = {
                    allowlist.ACCEPTED_TYPES["text"].reader_key: ParseFailure(reason, Usage(wall_ms=17), admitted=True),
                }
                self.run_job(record, original=original)
                self.assertEqual(len(record.transactions), 3)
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
                self.parse_failures = {"filetype": ParseFailure(reason)}
                record = FakeRecord()
                self.run_job(record)
                self.assert_failed(record, self.doc_id, self.sha256, row_reason)
                self.assertIn(f"requested_reason={row_reason} parse_reason={reason}", "\n".join(output.output))
                # The original is the store's one object: no canonical text was put.
                self.assertEqual([path for path in self.root.rglob("*") if path.is_file()],
                                 [cas.object_path(self.sha256, self.root)])
        self.counter.assert_not_called()

    def test_cancelled_once_the_deadline_passed_is_the_deadline(self) -> None:
        self.parse_failures = {"filetype": ParseFailure("cancelled", admitted=True)}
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

    def test_non_utf8_output_ends_the_attempt_and_is_removed(self) -> None:
        self.parse_outputs[allowlist.ACCEPTED_TYPES["text"].reader_key] = b"\xff"
        record = FakeRecord()
        self.run_job(record)
        self.assert_failed(record, self.doc_id, self.sha256, "interrupted")
        self.counter.assert_called_once_with(pipeline.PIPELINES[pipeline.PIPELINE_VERSION].tokenizer, upload.MODELS_ROOT)

    def pdf_wire(self) -> bytes:
        accepted = allowlist.ACCEPTED_TYPES["pdf"]
        plain = f"{MARKER}\nPlum\n7\nInventory"
        wire = io.BytesIO()
        writer = pagewire.PageWriter(wire, limits.PDF_OUTPUT_BYTES)
        for item in (
            pagewire.Header(2, encrypted=True, repaired=False),
            pagewire.Page(1, pagewire.Signals(len(plain), 0, 0, 0, 0, 0, 0), False, text=plain),
            pagewire.Page(2, pagewire.Signals(0, 0, 0, 0, 0, 0, 0), True, cause="decode"),
            pagewire.Closing(2, 1, len(plain) + 2),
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
            "filetype": accepted.key.encode("ascii"), accepted.reader_key: wire.getvalue(),
            "layout": layout.getvalue(),
        }
        return wire.getvalue()

    def test_pdf_third_parse_uses_the_original_and_leaves_the_row_reserve(self) -> None:
        self.pdf_wire()
        record = FakeRecord()
        seconds = limits.WALL_SECONDS - 12.5
        record.seconds_result = [(seconds,)]
        started = self.monotonic.return_value
        self.monotonic.side_effect = [started, started + 3.0, started + 8.0]
        reader = allowlist.ACCEPTED_TYPES["pdf"].reader_key
        build = Mock(wraps=upload.OUTPUT_BUILDERS[reader])
        with patch.object(upload, "OUTPUT_BUILDERS", {reader: build}):
            self.run_job(record)
        calls = self.parse_call.call_args_list
        self.assertEqual([call.args[2] for call in calls], ["filetype", reader, "layout"])
        deadline = started + seconds
        self.assertEqual([call.kwargs["deadline"] for call in calls],
                         [deadline, deadline, deadline - upload.LAYOUT_RESERVE_SECONDS])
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
            upload.FINISH_READY_SQL, (self.doc_id, JOB_ID, self.sha256, digest, NOW),
        ))
        section, = [row for sql, row in finished if sql == documents.SECTION_SQL]
        self.assertEqual(section[4:], ("unknown", "none", 0, len(text), None, None, None))
        anchors = [row for sql, row in finished if sql == documents.ANCHOR_SQL]
        self.assertEqual([row[5:7] for row in anchors], [(0, len(text) - 1), (len(text) - 1, len(text))])
        for row in anchors:
            payload = row[7]
            assert isinstance(payload, str)
            self.assertEqual(json.loads(payload)["layout"], state)
        fallback, _, ready = logged.records
        self.assertEqual(fallback.getMessage(), f"upload job_id={JOB_ID} doc_id={self.doc_id} layout_fallback={reason}")
        self.assertIsNone(fallback.exc_info)
        self.assertIn("state=ready", ready.getMessage())
        self.assertIn(f"layout_{state}={len(anchors)} ", ready.getMessage())
        self.assertIn("tables=0 rows=0 seconds=", ready.getMessage())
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
                self.assertEqual([call.args[2] for call in self.parse_call.call_args_list], ["filetype", "pdf"])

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
                self.assertEqual(self.parse_call.call_args.args[2], "layout")
                self.assertFalse(self.parse_call.call_args.args[4].exists())

    def test_busy_and_cancelled_use_the_row_deadline_after_the_layout_wait(self) -> None:
        self.pdf_wire()
        started = self.monotonic.return_value
        deadline = started + limits.WALL_SECONDS
        until = deadline - upload.LAYOUT_RESERVE_SECONDS
        for reason in ("busy", "cancelled"):
            for now in (until, deadline - 0.5, deadline, deadline + 0.5):
                with self.subTest(reason=reason, now=now):
                    self.monotonic.side_effect = [started, started, started, now, now]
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
                self.assertEqual(len(record.transactions), 3)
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
        self.assertEqual(rows.call_args.args[3][-1], ())
        first, retry = build.call_args_list
        self.assertIsNotNone(first.args[3])
        self.assertEqual(len(retry.args), 3)
        self.assertEqual(retry.kwargs, {"layout_refused": True})
        self.assertEqual(self.parse_call.call_count, 3)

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
        self.assertEqual(finished[0], (
            upload.FINISH_READY_SQL, (self.doc_id, JOB_ID, self.sha256, digest, NOW),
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
            "anchors=2 pages=2 unread=1 class_typed=1 class_typed-picture=0 "
            "class_scan-text-layer=0 class_scan-no-text-layer=0 class_stamp-only=0 "
            "class_blank=0 class_unread=1 encrypted=1 repaired=0 "
            "layout_read=1 layout_empty=1 layout_model=0 layout_timeout=0 layout_mismatch=0 layout_file=0 "
            "tables=1 rows=1 seconds=", log,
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
                self.assertEqual(len(record.transactions), 3)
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
        self.parse_outputs = {"filetype": accepted.key.encode("ascii"), accepted.reader_key: wire.getvalue()}
        return wire.getvalue()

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
        self.parse_outputs = {"filetype": accepted.key.encode("ascii"), accepted.reader_key: wire}
        record = FakeRecord()
        with self.assertLogs(upload.__name__, level="INFO") as logged:
            self.run_job(record, original=original)
        finished = record.transactions[-1]
        self.assertEqual(finished[0][0], upload.FINISH_READY_SQL)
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

    def test_sheet_wire_refusals_end_the_attempt_and_remove_the_output(self) -> None:
        accepted = allowlist.ACCEPTED_TYPES["sheet"]
        self.parse_outputs["filetype"] = accepted.key.encode("ascii")
        wire = io.BytesIO()
        writer = table.TableWriter(wire, limits.SHEET_OUTPUT_BYTES)
        for item in (table.Header(), table.Sheet(1, None, "visible", True),
                     table.Row(1, False, (table.Cell(1, MARKER, "text"),)),
                     table.SheetEnd(), table.Closing(1, 1, 1, 0, 0, 0, 0)):
            writer.write(item)
        valid = wire.getvalue()
        for data, ceiling in ((valid[:-1], limits.SHEET_OUTPUT_BYTES), (valid, len(valid) - 1)):
            with self.subTest(ceiling=ceiling), patch.object(limits, "SHEET_OUTPUT_BYTES", ceiling):
                record = FakeRecord()
                self.parse_outputs[accepted.reader_key] = data
                with self.assertLogs(upload.__name__, level="INFO") as logged:
                    self.run_job(record)
                self.assert_failed(record, self.doc_id, self.sha256, "interrupted")
                self.assertEqual(len(record.transactions), 3)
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
        self.parse_outputs = {"filetype": accepted.key.encode("ascii"), accepted.reader_key: wire.getvalue()}
        record = FakeRecord()
        with self.assertLogs(upload.__name__, level="INFO") as logged:
            self.run_job(record)
        self.assertEqual(record.transactions[-1][0][0], upload.FINISH_READY_SQL)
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
        for refused_statement in (upload.FINISH_READY_SQL, documents.SECTION_SQL, documents.CHUNK_SQL, upload.SETTLE_SQL):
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
            self.parse_failures = {"filetype": ParseFailure("reader", admitted=True)}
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
