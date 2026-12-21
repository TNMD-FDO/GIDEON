"""The upload job over a fake record and a temporary content-addressed store."""

import codecs
import hashlib
import io
import logging
import re
import tempfile
import unittest
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO
from unittest.mock import Mock, patch

from parse_type_cases import TYPE_CASES
from test_parse_service import TEST_LIMITS, running_server

from gideon.host import cas
from gideon.host.report import Problem
from gideon.host.sysio import RealHost
from gideon.parse import allowlist
from gideon.parse.client import ParseFailure
from gideon.parse.limits import BOUND_REASONS, REASON_CODES
from gideon.parse.protocol import Usage
from gideon.worker import documents, logs, parsing, pipeline, staging, tokens, upload

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2099, 1, 2, 12, 34, tzinfo=UTC)
JOB_ID = 17
MARKER = "FICTITIOUS_UPLOAD_BODY_SENTINEL"
ORIGINAL = codecs.BOM_UTF8 + f"Cafe\u0301\r\n{MARKER}\fEnd.".encode()
CANONICAL = f"Caf\u00e9\n{MARKER}\nEnd."


class FakeRecord(upload.PsycopgUploadRecord):
    """Capture the real writer's grouped statements and simulate its replies."""

    def __init__(self, start: str = "run", failed: bool = True) -> None:
        super().__init__()
        self.start_state = start
        self.failed_result = failed
        self.seconds_result: list[tuple[Any, ...]] = [(30.0,)]
        self.expire_result: list[tuple[Any, ...]] = []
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
        if first == upload.FINISH_FAILED_SQL:
            return [(self.failed_result,)]
        if first == upload.EXPIRE_SQL:
            return self.expire_result
        return []

    def close(self) -> None:
        self.closed = True


class UploadIdentity(unittest.TestCase):
    def test_job_identity_matches_the_migration(self) -> None:
        sql = (ROOT / "migrations/0060_upload_documents.sql").read_text()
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
        self.parse_failures: dict[str, ParseFailure] = {}
        self.original = ORIGINAL
        self.parse_call = Mock(side_effect=self.fake_parse)
        self.monotonic = Mock(return_value=100.0)
        self.measures = parsing.ParseMeasures()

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

    def run_job(self, record: FakeRecord, *, original: bytes = ORIGINAL) -> None:
        sha256, doc_id = self.store(original)
        self.original = original
        try:
            upload.ingest(
                self.root, self.sockets, self.client_directory, doc_id, sha256, JOB_ID, record,
                parse_call=self.parse_call, counter_loader=self.counter, clock=lambda: NOW,
                monotonic=self.monotonic,
            )
        finally:
            self.assertTrue(record.closed)
            self.assertEqual(list(self.work.iterdir()), [])
            if self.staging.is_dir():
                self.assertEqual(list(self.staging.iterdir()), [])

    def assert_failed(self, record: FakeRecord, doc_id: str, sha256: str | None, reason: str) -> None:
        self.assertEqual(record.transactions[-1], ((upload.FINISH_FAILED_SQL, (doc_id, JOB_ID, reason, sha256)),))

    def test_ready_uses_the_shared_writer_with_one_section_and_no_anchors_or_citations(self) -> None:
        record = FakeRecord()
        self.assertFalse(self.staging.exists())
        with self.assertLogs(upload.__name__, level="INFO") as output:
            self.run_job(record)
        self.assertIn(f"state=ready type={allowlist.ACCEPTED_TYPES['text'].key}", "\n".join(output.output))
        self.assertTrue(self.staging.is_dir())
        canonical = hashlib.sha256(CANONICAL.encode()).hexdigest()
        self.assertEqual(cas.get(RealHost(), self.sha256, root=self.root), ORIGINAL)
        self.assertEqual(cas.get(RealHost(), canonical, root=self.root), CANONICAL.encode())
        version = pipeline.PIPELINE_VERSION
        self.counter.assert_called_once_with(pipeline.PIPELINES[version].tokenizer, upload.MODELS_ROOT)
        started, seconds, finished = record.transactions
        self.assertEqual(started, ((upload.START_SQL, (self.doc_id, JOB_ID)),))
        self.assertEqual(seconds, ((upload.SECONDS_LEFT_SQL, (self.doc_id, JOB_ID)),))
        self.assertEqual(finished[0], (upload.FINISH_READY_SQL, (self.doc_id, JOB_ID, self.sha256, canonical, NOW)))
        section_id = documents.section_id(self.doc_id, version, 0, len(CANONICAL))
        self.assertEqual(finished[1], (documents.SECTION_SQL, (
            section_id, self.doc_id, version, 0, "unknown", "none", 0, len(CANONICAL), None, None, None,
        )))
        self.assertTrue(finished[2:])
        for ordinal, (statement, row) in enumerate(finished[2:]):
            self.assertEqual(statement, documents.CHUNK_SQL)
            self.assertEqual(row[1:6], (self.doc_id, version, ordinal, section_id, "unknown"))
            start, end = row[6:8]
            assert isinstance(start, int) and isinstance(end, int)
            span = CANONICAL[start:end]
            self.assertEqual(row[8:], (hashlib.sha256(span.encode()).hexdigest(), len(span)))
        self.assertNotIn(MARKER, repr(record.transactions))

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
        with (
            patch.object(allowlist, "ACCEPTED_TYPES", {accepted.key: accepted}),
            self.assertLogs(upload.__name__, level="INFO") as output,
        ):
            self.run_job(record)
        self.assertEqual(record.transactions[-1][0][0], upload.FINISH_READY_SQL)
        self.assertEqual([call.args[2] for call in self.parse_call.call_args_list], ["filetype", accepted.reader_key])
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
                )
                self.assertEqual(destination.read_bytes(), self.parse_outputs[reader])
            return usage

        for overlap_reader in ("filetype", allowlist.ACCEPTED_TYPES["text"].reader_key):
            with self.subTest(reader=overlap_reader):
                first, second = FakeRecord(), FakeRecord()
                self.parse_call = Mock(side_effect=overlapped)
                self.run_job(first)
                for record in (first, second):
                    self.assertEqual(len(record.transactions), 3)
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

    def test_real_parse_server_produces_the_canonical_object(self) -> None:
        record = FakeRecord()
        with running_server() as spool:
            upload.ingest(
                self.root, (spool / "spool" / "parse.sock",), spool / "private",
                self.doc_id, self.sha256, JOB_ID, record,
                parse_call=partial(parsing.parse_file, measures=self.measures),
                counter_loader=self.counter, clock=lambda: NOW,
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
                with self.subTest(name=case.name):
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
                    )
                    self.assertTrue(record.closed)
                    self.assertEqual(len(record.transactions), 3)
                    self.assertEqual(list((spool / "scratch").iterdir()), [])
                    self.assertEqual(list(self.staging.iterdir()), [])
                    if isinstance(case.verdict, allowlist.AcceptedType):
                        self.assertEqual(record.transactions[-1][0], (
                            upload.FINISH_READY_SQL, (doc_id, JOB_ID, sha256, sha256, NOW),
                        ))
                        self.assertEqual(cas.get(RealHost(), sha256, root=self.root), case.data)
                    else:
                        self.assert_failed(record, doc_id, sha256, case.verdict)
        finished = [
            parameters[0]
            for record in records for transaction in record.transactions
            for statement, parameters in transaction
            if statement in {upload.FINISH_READY_SQL, upload.FINISH_FAILED_SQL}
        ]
        self.assertCountEqual(finished, [
            upload.document_id(hashlib.sha256(case.data).hexdigest()) for case in TYPE_CASES
        ])
        accepted = [case.verdict for case in TYPE_CASES if isinstance(case.verdict, allowlist.AcceptedType)]
        self.assertEqual(self.counter.call_count, len(accepted))
        expected_counts = Counter(
            ("filetype", case.verdict if isinstance(case.verdict, str) else "success") for case in TYPE_CASES
        )
        expected_counts.update((entry.reader_key, "success") for entry in accepted)
        counts = self.measures.snapshot().counts
        self.assertEqual({key: count for key, count in counts.items() if count}, dict(expected_counts))

    def test_real_server_written_bound_leaves_only_the_original(self) -> None:
        record = FakeRecord()
        limits = replace(TEST_LIMITS, written_bytes=len(ORIGINAL) - 1)
        with running_server(limits) as spool:
            upload.ingest(
                self.root, (spool / "spool" / "parse.sock",), spool / "private",
                self.doc_id, self.sha256, JOB_ID, record,
                parse_call=partial(parsing.parse_file, measures=self.measures), counter_loader=self.counter,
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
        failures: list[ParseFailure] = []

        def observe_parse(
            sockets: tuple[Path, ...], client_directory: Path, reader: str,
            source: BinaryIO, destination: Path, *, deadline: float, clock: Callable[[], float],
        ) -> Usage:
            try:
                return parsing.parse_file(
                    sockets, client_directory, reader, source, destination,
                    deadline=deadline, clock=clock, measures=self.measures,
                )
            except ParseFailure as failure:
                failures.append(failure)
                raise

        worker_output = io.StringIO()
        server_logs: list[str] = []
        root_logger = logging.getLogger()
        handlers, level = root_logger.handlers[:], root_logger.level
        try:
            logs.install_handler(worker_output)
            with running_server(logs=server_logs) as spool:
                for doc_id, sha256, record in (
                    (self.doc_id, self.sha256, ready),
                    (refused_doc_id, refused_sha256, refused),
                    (marked_doc_id, marked_sha256, marked_refused),
                ):
                    upload.ingest(
                        self.root, (spool / "spool" / "parse.sock",), spool / "private",
                        doc_id, sha256, JOB_ID, record, parse_call=observe_parse,
                        counter_loader=self.counter, clock=lambda: NOW,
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
        reason = allowlist.FORMAT_VERDICTS["windows-1252-text"]
        assert isinstance(reason, str)
        self.assert_failed(refused, refused_doc_id, refused_sha256, reason)
        self.assert_failed(marked_refused, marked_doc_id, marked_sha256, media.verdict)
        self.assertEqual(len(refused.transactions), 3)
        self.assertEqual(len(marked_refused.transactions), 3)
        self.assertEqual([failure.reason for failure in failures], [reason, media.verdict])
        worker_log = worker_output.getvalue()
        server_log = "\n".join(server_logs)
        self.assertIn(f"doc_id={self.doc_id} state=ready", worker_log)
        self.assertIn(f"doc_id={refused_doc_id} state=failed requested_reason={reason}", worker_log)
        self.assertIn(f"doc_id={marked_doc_id} state=failed requested_reason={media.verdict}", worker_log)
        self.assertIn("reader=filetype reason=success", server_log)
        self.assertIn("reader=text reason=success", server_log)
        self.assertIn(f"reader=filetype reason={reason}", server_log)
        self.assertIn(f"reader=filetype reason={media.verdict}", server_log)
        for surface in (
            worker_log, server_log,
            *(surface for failure in failures for surface in (failure.reason, str(failure), repr(failure))),
            repr(ready.transactions), repr(refused.transactions), repr(marked_refused.transactions),
        ):
            self.assertNotIn(MARKER, surface)
            self.assertNotIn(name_marker, surface)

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
            **{reason: reason for reason in BOUND_REASONS | allowlist.REFUSAL_REASONS | {"undecodable"}},
            "reader": "unparseable", "busy": "deadline",
            "cancelled": "interrupted", "invalid": "interrupted", "local": "interrupted",
        }
        self.assertEqual(expected.keys(), REASON_CODES.keys())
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
        self.counter.assert_not_called()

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
        for refused_statement in (upload.FINISH_READY_SQL, documents.SECTION_SQL, documents.CHUNK_SQL):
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
                    self.assertEqual(len(record.transactions), 4)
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
