"""Document row mapping, transaction boundaries, and shared writer contracts."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

import psycopg

from gideon.host import cas
from gideon.host.report import Problem
from gideon.host.sysio import RealHost
from gideon.worker import (
    anchors,
    caselaw,
    chunker,
    citations,
    documents,
    pipeline,
    sections,
    settings,
    upload,
)

DOC_ID = "a" * 64
VERSION = pipeline.PIPELINE_VERSION
PIPELINE = pipeline.PIPELINES[VERSION]
NOW = datetime(2099, 1, 2, 12, 34, tzinfo=UTC)
SENTINEL = "FICTITIOUS_DOCUMENT_BODY_SENTINEL"


@dataclass(frozen=True)
class _Anchor:
    kind: str
    label: str
    char_start: int
    char_end: int
    attrs: dict[str, str]


def _assert_safe_failure(
    case: unittest.TestCase, failure: documents.DocumentFailure,
    reason: str, error: str | None,
) -> None:
    case.assertEqual((failure.reason, failure.error), (reason, error))
    for exposed in (str(failure), repr(failure), failure.reason, failure.error or ""):
        case.assertNotIn(SENTINEL, exposed)


class RowMapping(unittest.TestCase):
    def test_section_id_binds_document_pipeline_and_offsets(self) -> None:
        fields = (DOC_ID, VERSION, "4", "19")
        expected = hashlib.sha256("\n".join(fields).encode()).hexdigest()
        self.assertEqual(documents.section_id(DOC_ID, VERSION, 4, 19), expected)

    def test_anchor_id_binds_document_pipeline_kind_scheme_and_offsets(self) -> None:
        fields = (DOC_ID, VERSION, "reporter_page", "fictional-scheme", "4", "19")
        expected = hashlib.sha256("\n".join(fields).encode()).hexdigest()
        self.assertEqual(
            documents.anchor_id(DOC_ID, VERSION, "reporter_page", "fictional-scheme", 4, 19),
            expected,
        )

    def test_section_rows_keep_ordinals_and_resolve_parent_positions(self) -> None:
        spans = (
            sections.Section("footnote", "markup", 0, 4, "1", 7, 2),
            sections.Section("headmatter", "markup", 4, 6, None, None, None),
            sections.Section("unknown", "none", 6, 19, None, None, None),
        )
        ids = tuple(documents.section_id(DOC_ID, VERSION, span.char_start, span.char_end)
                    for span in spans)
        self.assertEqual(documents.section_rows(DOC_ID, VERSION, spans), (
            documents.NewSection(ids[0], DOC_ID, 0, "footnote", "markup", 0, 4, "1", 7, ids[2]),
            documents.NewSection(ids[1], DOC_ID, 1, "headmatter", "markup", 4, 6, None, None, None),
            documents.NewSection(ids[2], DOC_ID, 2, "unknown", "none", 6, 19, None, None, None),
        ))

    def test_anchor_rows_bind_schemes_and_copy_attributes(self) -> None:
        first_attrs = {"scheme": "fictional-first", "marker": "*"}
        second_attrs = {"scheme": "fictional-second", "marker": "**"}
        spans = (
            _Anchor("reporter_page", "7", 4, 19, first_attrs),
            _Anchor("reporter_page", "8", 4, 19, second_attrs),
        )
        rows = documents.anchor_rows(DOC_ID, VERSION, spans)
        self.assertEqual(rows, tuple(
            documents.NewAnchor(
                documents.anchor_id(DOC_ID, VERSION, span.kind, span.attrs["scheme"],
                                     span.char_start, span.char_end),
                DOC_ID, span.kind, span.label, span.char_start, span.char_end, span.attrs,
            )
            for span in spans
        ))
        self.assertNotEqual(rows[0].anchor_id, rows[1].anchor_id)
        for row, span in zip(rows, spans, strict=True):
            self.assertIsNot(row.attrs, span.attrs)
        first_attrs["marker"] = "changed"
        self.assertEqual(rows[0].attrs["marker"], "*")

    def test_chunk_edges_respect_citations_and_protected_ranges_together(self) -> None:
        text = "abcDEFgHIJklmno"
        small = replace(PIPELINE, chunk_minimum=1, chunk_target=5, chunk_maximum=5)
        rows = documents.section_rows(DOC_ID, VERSION, (
            sections.Section("body", "element", 0, len(text), None, None, None),
        ))
        start = text.index("DEF")
        end = start + len("DEF")
        citation = citations.NewCitation(
            "b" * 64, DOC_ID, 0, start, end, rows[0].section_id, rows[0].section_type,
            "case_cite", "full", text[start:end], None, None, None, None, "fictional-pattern",
        )
        mark = (text.index("HIJ"), text.index("HIJ") + len("HIJ"))
        ordinary = documents.chunk_rows(DOC_ID, small, text, rows, (citation,), len)
        self.assertEqual(ordinary, chunker.chunk(DOC_ID, small, text, rows, ((start, end),), len))
        self.assertTrue(any(mark[0] < row.char_end < mark[1] for row in ordinary))
        protected = documents.chunk_rows(DOC_ID, small, text, rows, (citation,), len, protected=(mark,))
        self.assertEqual("".join(text[row.char_start:row.char_end] for row in protected), text)
        for row in protected:
            for edge in (row.char_start, row.char_end):
                for left, right in ((start, end), mark):
                    self.assertFalse(left < edge < right)

    def test_anchor_without_scheme_has_no_id(self) -> None:
        span = anchors.Anchor("pdf_page", "1", 0, 19, ())
        with self.assertRaises(KeyError) as raised:
            documents.anchor_rows(DOC_ID, VERSION, (span,))
        self.assertEqual(raised.exception.args, ("scheme",))


class _CapturedConnection:
    """Capture SQL calls and transaction boundaries without a database."""

    def __init__(self) -> None:
        self.statements: list[tuple[str, tuple[object, ...]]] = []
        self.commits = 0
        self.rollbacks = 0
        self.fail_execute: int | None = None

    def cursor(self) -> _CapturedConnection:
        return self

    def __enter__(self) -> _CapturedConnection:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, statement: str, parameters: tuple[object, ...]) -> None:
        self.statements.append((statement, parameters))
        if len(self.statements) == self.fail_execute:
            raise psycopg.OperationalError(SENTINEL)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        pass


class PsycopgDocumentRecord(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        password = Path(temporary.name) / "password"
        password.write_text("fictitious-secret")
        self.configuration = settings.Settings(
            "db.example.test", 5432, "example-db", "example-writer", password, 2,
            "http://store.example.test:9200", "example-user", password,
            "http://vectors.example.test:6333", password,
            "http://embed.example.test:8000", password,
            "corpus.example.test", 5432, "example-corpus", "example-reader", password,
        )
        self.connection = _CapturedConnection()
        self.record = documents.PsycopgDocumentRecord(
            connect=lambda **_kwargs: self.connection, worker_settings=self.configuration,
        )
        self.addCleanup(self.record.close)
        self.document = documents.NewDocument(DOC_ID, "matter", "fictional-dump", NOW.date(), None, NOW)
        text = "A fictitious note.\nA fictitious body."
        split = text.index("\n") + 1
        self.sections = documents.section_rows(DOC_ID, VERSION, (
            sections.Section("footnote", "markup", 0, split, "1", split, 1),
            sections.Section("unknown", "none", split, len(text), None, None, None),
        ))
        self.anchors = documents.anchor_rows(DOC_ID, VERSION, (
            anchors.Anchor("reporter_page", "1", 0, len(text), (("scheme", "fictional"),)),
        ))
        self.chunks = documents.chunk_rows(DOC_ID, PIPELINE, text, self.sections, (), len)
        self.original_hash = hashlib.sha256((text + "\n").encode()).hexdigest()
        self.canonical_hash = hashlib.sha256(text.encode()).hexdigest()

    def test_matter_begin_writes_only_the_document_in_one_commit(self) -> None:
        document = self.document
        self.record.begin_document(document)
        self.assertEqual(self.connection.statements, [
            (documents.BEGIN_DOCUMENT_SQL, (
                document.doc_id, document.profile, document.source,
                document.source_snapshot, document.text_source, document.begun_at,
            )),
        ])
        self.assertIn("'processing', 1", documents.BEGIN_DOCUMENT_SQL)
        self.assertEqual((self.connection.commits, self.connection.rollbacks), (1, 0))

    def test_matter_finish_writes_all_rows_in_one_commit_without_citation_marks(self) -> None:
        self.record.begin_document(self.document)
        self.record.finish_document_ready(
            DOC_ID, VERSION, self.original_hash, self.canonical_hash, NOW,
            self.sections, self.anchors, self.chunks,
        )
        child, parent = self.sections
        anchor, = self.anchors
        self.assertTrue(self.chunks)
        self.assertEqual(self.connection.statements[1:], [
            (documents.READY_DOCUMENT_SQL, (self.original_hash, self.canonical_hash, NOW, NOW, DOC_ID)),
            (documents.SECTION_SQL, (
                parent.section_id, DOC_ID, VERSION, parent.ordinal, parent.section_type, parent.typed_by,
                parent.char_start, parent.char_end, parent.label, parent.ref_offset, None,
            )),
            (documents.SECTION_SQL, (
                child.section_id, DOC_ID, VERSION, child.ordinal, child.section_type, child.typed_by,
                child.char_start, child.char_end, child.label, child.ref_offset, parent.section_id,
            )),
            (documents.ANCHOR_SQL, (
                anchor.anchor_id, DOC_ID, VERSION, anchor.kind, anchor.label, anchor.char_start,
                anchor.char_end, json.dumps(dict(anchor.attrs), sort_keys=True),
            )),
            *((documents.CHUNK_SQL, (
                row.chunk_id, DOC_ID, row.pipeline, row.ordinal, row.section_id, row.section_type,
                row.char_start, row.char_end, row.content_hash, row.token_count,
            )) for row in self.chunks),
        ])
        update = self.connection.statements[1][0]
        self.assertIn("status = 'ready'", update)
        self.assertIn("anchored_at", update)
        for mark in ("citations_parsed_at", "treatment_pattern_set", "treated_at", "treated_pipeline"):
            self.assertNotIn(mark, update)
        self.assertEqual((self.connection.commits, self.connection.rollbacks), (2, 0))

    def test_failed_ready_statement_rolls_back_without_committing(self) -> None:
        self.connection.fail_execute = 3
        with self.assertNoLogs(level="DEBUG"), self.assertRaises(documents.DocumentFailure) as raised:
            self.record.finish_document_ready(
                DOC_ID, VERSION, self.original_hash, self.canonical_hash, NOW,
                self.sections, self.anchors, self.chunks,
            )
        self.assertEqual([statement for statement, _ in self.connection.statements], [
            documents.READY_DOCUMENT_SQL, documents.SECTION_SQL, documents.SECTION_SQL,
        ])
        self.assertEqual((self.connection.commits, self.connection.rollbacks), (0, 1))
        _assert_safe_failure(self, raised.exception, "database", "OperationalError")

    def test_upload_settlement_is_last_and_its_refusal_rolls_back_the_finish(self) -> None:
        job_id = 17
        update = (upload.FINISH_READY_SQL, (DOC_ID, job_id, self.original_hash, self.canonical_hash, NOW))
        closing = ((upload.SETTLE_SQL, (DOC_ID, job_id)),)
        expected = documents.ready_statements(
            DOC_ID, VERSION, self.sections, self.anchors, (), self.chunks,
            update=update,
        )
        for refuse in (False, True):
            with self.subTest(refuse=refuse):
                self.connection.statements.clear()
                self.connection.commits = self.connection.rollbacks = 0
                self.connection.fail_execute = len(expected) + 1 if refuse else None
                arguments = (DOC_ID, VERSION, self.original_hash, self.canonical_hash, NOW,
                             self.sections, self.anchors, self.chunks)
                if refuse:
                    with self.assertRaises(documents.DocumentFailure) as raised:
                        self.record.finish_document_ready(*arguments, update=update, closing_statements=closing)
                    _assert_safe_failure(self, raised.exception, "database", "OperationalError")
                else:
                    self.record.finish_document_ready(*arguments, update=update, closing_statements=closing)
                self.assertEqual(self.connection.statements, [*expected, *closing])
                self.assertEqual(self.connection.statements[-2][0], documents.CHUNK_SQL)
                self.assertEqual((self.connection.commits, self.connection.rollbacks), (0, 1) if refuse else (1, 0))

    def test_caselaw_finish_ends_with_chunks(self) -> None:
        record = caselaw.PsycopgRecord(
            connect=lambda **_kwargs: self.connection, worker_settings=self.configuration,
        )
        self.addCleanup(record.close)
        record.finish_ready(
            DOC_ID, VERSION, self.original_hash, self.canonical_hash, NOW,
            self.sections, self.anchors, (), (), (), self.chunks,
        )
        self.assertEqual(self.connection.statements[0][0], caselaw.FINISH_READY_SQL)
        self.assertEqual(self.connection.statements[-len(self.chunks):], list(documents.chunk_statements(DOC_ID, self.chunks)))
        self.assertNotIn(upload.SETTLE_SQL, [statement for statement, _ in self.connection.statements])
        self.assertEqual((self.connection.commits, self.connection.rollbacks), (1, 0))

    def test_ready_statements_order_with_and_without_profile_rows(self) -> None:
        parent = self.sections[1]
        citation = citations.NewCitation(
            "b" * 64, DOC_ID, 0, parent.char_start, parent.char_end, parent.section_id,
            parent.section_type, "case_cite", "full", "1 Example 2", "1 Example 2",
            None, None, None, "fictional-pattern",
        )
        update = (documents.READY_DOCUMENT_SQL, (self.original_hash, self.canonical_hash, NOW, NOW, DOC_ID))
        profile_update = (caselaw.FINISH_READY_SQL, (
            self.original_hash, self.canonical_hash, NOW, NOW, NOW, "fictional-pattern", NOW, VERSION, DOC_ID,
        ))
        extra = ("INSERT INTO fictional_profile (doc_id) VALUES (%s)", (DOC_ID,))
        for citations_to_write, selected_update, extras in (
            ((), update, ()),
            ((citation,), profile_update, (extra,)),
        ):
            with self.subTest(extra_statements=bool(extras)):
                statements = documents.ready_statements(
                    DOC_ID, VERSION, self.sections, self.anchors, citations_to_write, self.chunks,
                    update=selected_update, extra_statements=extras,
                )
                self.assertEqual([statement for statement, _ in statements], [
                    selected_update[0], documents.SECTION_SQL, documents.SECTION_SQL,
                    documents.ANCHOR_SQL, *([documents.CITATION_SQL] if citations_to_write else []),
                    *(statement for statement, _ in extras),
                    *([documents.CHUNK_SQL] * len(self.chunks)),
                ])
                self.assertEqual(statements[0], selected_update)
                self.assertEqual(statements[1][1][0], parent.section_id)
                if extras:
                    self.assertEqual(statements[5], extra)


class Failures(unittest.TestCase):
    def test_citation_pass_exposes_only_reason_and_error_class(self) -> None:
        with (patch.object(citations, "edges", side_effect=RuntimeError(SENTINEL)),
              self.assertNoLogs(level="DEBUG"), self.assertRaises(documents.DocumentFailure) as raised):
            documents.citation_rows(DOC_ID, VERSION, SENTINEL, (), lambda _text: (), lambda _key: None)
        _assert_safe_failure(self, raised.exception, "citations", "RuntimeError")

    def test_chunk_pass_exposes_only_reason_and_error_class(self) -> None:
        with (patch.object(chunker, "chunk", side_effect=ValueError(SENTINEL)),
              self.assertNoLogs(level="DEBUG"), self.assertRaises(documents.DocumentFailure) as raised):
            documents.chunk_rows(DOC_ID, PIPELINE, SENTINEL, (), (), len)
        _assert_safe_failure(self, raised.exception, "chunker", "ValueError")

    def test_store_refusal_exposes_only_reason(self) -> None:
        with (patch.object(cas, "put", return_value=Problem(SENTINEL, SENTINEL)) as put,
              self.assertNoLogs(level="DEBUG"), self.assertRaises(documents.DocumentFailure) as raised):
            host = RealHost()
            root = Path("fictional-store")
            documents.put(host, root, SENTINEL)
        put.assert_called_once_with(host, SENTINEL.encode("utf-8"), root=root)
        _assert_safe_failure(self, raised.exception, "store", None)

    def test_settings_refusal_exposes_only_reason_and_error_class(self) -> None:
        connect = Mock(side_effect=AssertionError("unexpected database connection"))
        record = documents.PsycopgDocumentRecord(connect=connect)
        with (patch.object(settings, "load_settings", side_effect=settings.WorkerSettingsError(SENTINEL)),
              self.assertNoLogs(level="DEBUG"), self.assertRaises(documents.DocumentFailure) as raised):
            record.retry(DOC_ID)
        connect.assert_not_called()
        _assert_safe_failure(self, raised.exception, "local", "WorkerSettingsError")


class SharedWriter(unittest.TestCase):
    def test_each_document_insert_has_one_home(self) -> None:
        worker = Path(documents.__file__).parent
        sources = {path.relative_to(worker): path.read_text(encoding="utf-8")
                   for path in worker.rglob("*.py")}
        for table in ("documents", "sections", "anchors", "citations", "chunks"):
            prefix = f"INSERT INTO {table} ("
            with self.subTest(table=table):
                self.assertEqual({
                    path: source.count(prefix) for path, source in sources.items() if prefix in source
                }, {Path("documents.py"): 1})

    def test_caselaw_binds_the_shared_objects(self) -> None:
        for name in (
            "NewDocument", "NewSection", "NewAnchor",
            "BEGIN_DOCUMENT_SQL", "RETRY_SQL", "GIVE_BACK_SQL", "FINISH_FAILED_SQL",
            "SECTION_SQL", "ANCHOR_SQL", "CITATION_SQL", "CHUNK_SQL",
        ):
            with self.subTest(name=name):
                self.assertIs(getattr(caselaw, name), getattr(documents, name))
        for name in (
            "section_id", "anchor_id", "section_statements", "anchor_statements",
            "citation_statements", "chunk_statements",
        ):
            with self.subTest(name=name):
                self.assertIs(getattr(caselaw, f"_{name}"), getattr(documents, name))


if __name__ == "__main__":
    unittest.main()
