"""The upload job over a fake record and a temporary content-addressed store."""

import codecs
import hashlib
import io
import logging
import re
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from gideon.host import cas
from gideon.host.report import Problem
from gideon.host.sysio import RealHost
from gideon.worker import documents, logs, pipeline, staging, tokens, upload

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

    def store(self, data: bytes) -> tuple[str, str]:
        digest = cas.put(RealHost(), data, root=self.root)
        assert isinstance(digest, str)
        return digest, upload.document_id(digest)

    def run_job(self, record: FakeRecord, *, original: bytes = ORIGINAL) -> None:
        sha256, doc_id = self.store(original)
        upload.ingest(self.root, doc_id, sha256, JOB_ID, record, counter_loader=self.counter, clock=lambda: NOW)
        self.assertTrue(record.closed)
        self.assertEqual(list(self.work.iterdir()), [])

    def assert_failed(self, record: FakeRecord, doc_id: str, sha256: str | None, reason: str) -> None:
        self.assertEqual(record.transactions[-1], ((upload.FINISH_FAILED_SQL, (doc_id, JOB_ID, reason, sha256)),))

    def test_ready_uses_the_shared_writer_with_one_section_and_no_anchors_or_citations(self) -> None:
        record = FakeRecord()
        self.run_job(record)
        canonical = hashlib.sha256(CANONICAL.encode()).hexdigest()
        self.assertEqual(cas.get(RealHost(), self.sha256, root=self.root), ORIGINAL)
        self.assertEqual(cas.get(RealHost(), canonical, root=self.root), CANONICAL.encode())
        version = pipeline.PIPELINE_VERSION
        self.counter.assert_called_once_with(pipeline.PIPELINES[version].tokenizer, upload.MODELS_ROOT)
        started, finished = record.transactions
        self.assertEqual(started, ((upload.START_SQL, (self.doc_id, JOB_ID)),))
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

    def test_non_running_attempts_never_read_or_write_the_store(self) -> None:
        for state in ("skip", "closed"):
            with self.subTest(state=state), patch.object(cas, "get") as get, patch.object(documents, "put") as put:
                record = FakeRecord(start=state)
                self.run_job(record)
                self.assertEqual(record.transactions, [((upload.START_SQL, (self.doc_id, JOB_ID)),)])
                get.assert_not_called()
                put.assert_not_called()
        self.counter.assert_not_called()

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
                    upload.ingest(self.root, doc_id, sha256, job_id, record, counter_loader=self.counter)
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
                self.run_job(record, original=original)
                self.assertEqual(len(record.transactions), 2)
                self.assert_failed(record, doc_id, sha256, reason)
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
                upload.ingest(self.root, doc_id, sha256, JOB_ID, record, counter_loader=self.counter)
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
                    self.assertEqual(len(record.transactions), 3)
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
