"""Canonical span and reporter-page reads, refusal states, and connection cleanup."""

import asyncio
import re
import tempfile
import unittest
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import replace
from functools import partial
from hashlib import sha256
from pathlib import Path
from threading import Event, get_ident
from typing import Any
from unittest.mock import AsyncMock, Mock, call

import anyio
from psycopg import DataError, OperationalError
from test_turn_citation import fictitious_hit
from test_turn_generation import record_with_rows

from gideon.api.settings import RecordCoordinates
from gideon.host.cas import get, object_path
from gideon.host.report import Problem
from gideon.host.sysio import PathLike, ReadBytesHost, RealHost
from gideon.turn import asserted, canonical
from gideon.turn.canonical import read_bound_documents, read_canonical
from gideon.turn.citation import CanonicalSpan, PageFacts, PageRow, render_citation
from gideon.turn.matterfacts import AUTHOR_LIMIT, FILE_TYPES, MatterFacts
from gideon.turn.states import State, TurnFailure

_FIRST_TEXT = "Fictitious café excerpt"
_SECOND_TEXT = "Fictitious résumé excerpt"
_OTHER_TEXT = "Fictitious harbor excerpt"
_DOCUMENT_TEXT = f"⚖ Préface. {_FIRST_TEXT}.\n{_SECOND_TEXT}"
_DIAGNOSTIC = "Fictitious private record diagnostics"
FICTITIOUS_PIPELINE = "71.82.93"
_OTHER_PIPELINE = "93.82.71"
_PAGE_LABEL = "81949"
CHUNKS_QUERY = (
    "SELECT c.chunk_id, c.doc_id, c.char_start, c.char_end, c.content_hash, d.canonical_text_sha256, c.pipeline "
    "FROM public.chunks AS c JOIN public.documents AS d ON d.doc_id = c.doc_id "
    "WHERE c.chunk_id = ANY(%s)"
)
PAGE_ROWS_QUERY = (
    "SELECT c.chunk_id, a.label, a.char_start, a.char_end, a.attrs ->> 'scheme' "
    "FROM public.chunks AS c "
    "JOIN public.anchors AS a ON a.doc_id = c.doc_id AND a.pipeline = c.pipeline AND a.kind = 'reporter_page' "
    "AND a.char_start < c.char_end AND c.char_start < a.char_end "
    "WHERE c.chunk_id = ANY(%s) ORDER BY c.chunk_id, a.char_start"
)
DOCUMENT_PAGES_QUERY = (
    "SELECT c.doc_id, c.pipeline, count(DISTINCT a.attrs ->> 'scheme'), "
    "min(CASE WHEN a.label ~ '^[0-9]{1,6}$' THEN a.label::integer END) "
    "FROM (SELECT DISTINCT doc_id, pipeline FROM public.chunks WHERE chunk_id = ANY(%s)) AS c "
    "JOIN public.anchors AS a ON a.doc_id = c.doc_id AND a.pipeline = c.pipeline AND a.kind = 'reporter_page' "
    "GROUP BY c.doc_id, c.pipeline"
)

# The matter reader returns only agreed names for the granted bases and requested documents.
NAMES_QUERY = "SELECT doc_id, name FROM public.matter_document_names(%s, %s)"
PROPERTIES_QUERY = "SELECT doc_id, created, author FROM public.matter_document_properties(%s, %s)"
FILE_TYPES_QUERY = "SELECT doc_id, file_type FROM public.documents WHERE profile = 'matter' AND doc_id = ANY(%s)"

# The asserted read repeats the grant check for each asked chunk.
ASSERTED_QUERY = (
    "SELECT chunk_id, state, ordinal, char_start, char_end, cite_form, reporter_cite "
    "FROM public.matter_asserted_citations(%s, %s) ORDER BY chunk_id, ordinal"
)

type CanonicalRow = tuple[str, str, int, int, str, str, str]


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
        self.rows: dict[str, Sequence[tuple[object, ...]]] = {
            CHUNKS_QUERY: [self.row], PAGE_ROWS_QUERY: (), DOCUMENT_PAGES_QUERY: (),
        }
        # The matter form's properties and asserted statements, read when a test sets no rows of its own.
        self.matter_defaults: dict[str, Sequence[tuple[object, ...]]] = {
            PROPERTIES_QUERY: (), ASSERTED_QUERY: [(self.hit.chunk_id, "unread", None, None, None, None, None)],
        }
        self.cursor.execute.side_effect = self.execute

    async def execute(self, query: str, _: tuple[list[str]]) -> None:
        self.cursor.fetchall.return_value = self.rows[query] if query in self.rows else self.matter_defaults[query]

    def store(self, data: bytes) -> str:
        name = sha256(data).hexdigest()
        path = object_path(name, self.cas_root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return name

    @staticmethod
    def chunk_row(
        chunk_id: str, doc_id: str, document: str, text: str, doc_hash: str,
    ) -> CanonicalRow:
        start = document.index(text)
        return (
            chunk_id, doc_id, start, start + len(text), sha256(text.encode("utf-8")).hexdigest(), doc_hash,
            FICTITIOUS_PIPELINE,
        )

    def assert_refusal(self, failure: TurnFailure, state: State) -> None:
        error = failure.to_body()["error"]
        self.assertEqual((failure.state, failure.word, error["code"], error["param"]),
                         (state, "canonical", state.value, "canonical"))
        for diagnostic in (repr(failure), str(failure), repr(error)):
            for value in (_DIAGNOSTIC, _FIRST_TEXT, self.row[4], self.doc_hash, _PAGE_LABEL):
                self.assertNotIn(value, diagnostic)
        self.assertIsNone(failure.__cause__)

    async def test_reads_spans_and_reporter_pages_then_reads_each_document_off_loop(self) -> None:
        second = self.chunk_row("fixture-footnote", self.hit.doc_id, _DOCUMENT_TEXT, _SECOND_TEXT, self.doc_hash)
        other_hash = self.store(_OTHER_TEXT.encode("utf-8"))
        other = self.chunk_row("fixture-harbor-chunk", "fixture-harbor-opinion", _OTHER_TEXT, _OTHER_TEXT, other_hash)
        another_pipeline = ("fixture-chunk-other-pipeline", *self.row[1:-1], _OTHER_PIPELINE)
        self.rows[CHUNKS_QUERY] = [second, other, self.row, another_pipeline]
        requested = (*self.request, second[:2], other[:2], another_pipeline[:2])
        start, end = self.row[2:4]
        first_page = (self.hit.chunk_id, _PAGE_LABEL, start - 1, start + 5, "fictitious-first-scheme")
        next_page = (self.hit.chunk_id, str(int(_PAGE_LABEL) + 1), start + 5, end, first_page[-1])
        nonnumeric = (another_pipeline[0], "fictitious-page-iv", start, end, "fictitious-other-scheme")
        first_document = (self.hit.doc_id, FICTITIOUS_PIPELINE, 1, int(_PAGE_LABEL) - 1)
        other_document = (self.hit.doc_id, _OTHER_PIPELINE, 2, None)
        self.rows[PAGE_ROWS_QUERY] = [first_page, next_page, nonnumeric]
        self.rows[DOCUMENT_PAGES_QUERY] = [first_document, other_document]
        loop_thread = get_ident()
        reads: list[tuple[str, PathLike, int, ReadBytesHost]] = []

        def read_object(host: ReadBytesHost, name: str, *, root: PathLike) -> bytes | Problem:
            self.assertEqual(self.cursor.fetchall.await_count, 3)
            reads.append((name, root, get_ident(), host))
            return get(host, name, root=root)

        result = await read_canonical(
            self.record, iter(requested), self.cas_root, connect=self.connect, read_object=read_object,
        )

        self.assertEqual(result.spans, {
            row[0]: CanonicalSpan(*row[:4], text)
            for row, text in (
                (self.row, _FIRST_TEXT), (second, _SECOND_TEXT), (other, _OTHER_TEXT), (another_pipeline, _FIRST_TEXT),
            )
        })
        self.assertEqual(result.page_facts, {
            self.hit.chunk_id: PageFacts(
                (PageRow(*first_page[1:4]), PageRow(*next_page[1:4])), *first_document[2:],
            ),
            second[0]: PageFacts((), *first_document[2:]),
            other[0]: PageFacts((), 0, None),
            another_pipeline[0]: PageFacts((PageRow(*nonnumeric[1:4]),), *other_document[2:]),
        })
        self.assertEqual(result.matter_facts, {})
        self.assertEqual(result.asserted, {})
        for label in (str(first_document[3]), first_page[1], next_page[1], nonnumeric[1]):
            self.assertNotIn(label, repr(result))
        self.assertCountEqual([name for name, _, _, _ in reads], [self.doc_hash, other_hash])
        for _, root, thread, host in reads:
            self.assertEqual(root, self.cas_root)
            self.assertNotEqual(thread, loop_thread)
            self.assertIsInstance(host, RealHost)
        self.connect.assert_awaited_once_with(
            host=self.record.host, port=self.record.port, dbname=self.record.database_name,
            user=self.record.role, password=self.record.password_file.read_text(encoding="utf-8").strip(), autocommit=True,
        )
        params = ([chunk for chunk, _ in requested],)
        self.assertEqual(self.cursor.execute.await_args_list, [
            call(CHUNKS_QUERY, params), call(PAGE_ROWS_QUERY, params), call(DOCUMENT_PAGES_QUERY, params),
        ])
        self.connection.close.assert_awaited_once()

    async def test_matter_spans_have_no_pages_and_only_agreed_names_under_the_grants(self) -> None:
        """Read the upload once for two chunks and keep no name for an unnamed bound document."""
        second = self.chunk_row("fixture-second", self.hit.doc_id, _DOCUMENT_TEXT, _SECOND_TEXT, self.doc_hash)
        other = self.chunk_row("fixture-other", "fixture-unnamed", _OTHER_TEXT, _OTHER_TEXT, self.store(_OTHER_TEXT.encode()))
        self.rows[CHUNKS_QUERY] = [other, second, self.row]
        self.rows[NAMES_QUERY] = [(self.hit.doc_id, _DIAGNOSTIC), ("fixture-unnamed", None)]
        self.rows[FILE_TYPES_QUERY] = [(other[1], None), (self.hit.doc_id, "word")]
        created, author = "2096-02-29", "Fictitious Aster Quill"
        self.rows[PROPERTIES_QUERY] = [(self.hit.doc_id, created, author)]
        left, right = self.row[2:4]
        self.rows[canonical._MATTER_ANCHORS_SQL] = [
            (second[0], "paragraph", second[2], second[3], {}),
            (self.hit.chunk_id, "paragraph", left - 1, right, {"hidden": [[left - 1, left + 1]]}),
        ]
        grants = ("fixture-west", "fixture-east")
        requested = (*self.request, second[:2], other[:2])
        self.rows[ASSERTED_QUERY] = [
            (second[0], "read", None, None, None, None, None),
            (other[0], "listing", None, None, None, None, None),
            (self.hit.chunk_id, "read", None, None, None, None, None),
        ]
        result = await read_canonical(self.record, requested, self.cas_root, kb_ids=grants, connect=self.connect)
        self.connect.assert_awaited_once()
        self.assertEqual(self.cursor.execute.await_args_list, [
            call(CHUNKS_QUERY, ([chunk for chunk, _ in requested],)),
            call(NAMES_QUERY, (list(grants), sorted({doc for _, doc in requested}))),
            call(FILE_TYPES_QUERY, (sorted({doc for _, doc in requested}),)),
            call(PROPERTIES_QUERY, (list(grants), sorted({doc for _, doc in requested}))),
            call(canonical._MATTER_ANCHORS_SQL, ([chunk for chunk, _ in requested],)),
            call(ASSERTED_QUERY, (list(grants), [chunk for chunk, _ in requested])),
        ])
        self.connection.close.assert_awaited_once()
        self.assertEqual(result.names, {self.hit.doc_id: _DIAGNOSTIC})
        self.assertEqual(result.page_facts, {chunk: PageFacts((), 0, None) for chunk, _ in requested})
        self.assertEqual(result.matter_facts, {
            self.hit.chunk_id: MatterFacts("word", ("hidden_text",), created, author),
            second[0]: MatterFacts("word", (), created, author),
            other[0]: MatterFacts(None, ()),
        })
        self.assertNotIn("matter_facts", repr(result))
        self.assertNotIn("asserted", repr(result))
        self.assertEqual(result.asserted, {
            self.hit.chunk_id: asserted.AssertedPassage("read", ()),
            second[0]: asserted.AssertedPassage("read", ()),
            other[0]: asserted.AssertedPassage("listing", ()),
        })
        self.assertEqual(result.spans[second[0]].text, _SECOND_TEXT)
        for private in (_DIAGNOSTIC, _FIRST_TEXT, _SECOND_TEXT, _OTHER_TEXT, created, author):
            self.assertNotIn(private, repr(result))

    async def test_bound_documents_include_unnamed_rows_and_allow_missing_bindings(self) -> None:
        grants = ("fixture-west", "fixture-east")
        docs = (self.hit.doc_id, "fixture-unnamed", "fixture-missing", self.hit.doc_id)
        self.rows[NAMES_QUERY] = [(docs[0], _DIAGNOSTIC), (docs[1], None)]
        bound = await read_bound_documents(self.record, docs, kb_ids=grants, word="carry", connect=self.connect)
        self.assertIsInstance(bound, frozenset)
        self.assertEqual(bound, frozenset(docs[:2]))
        self.connect.assert_awaited_once()
        self.cursor.execute.assert_awaited_once_with(NAMES_QUERY, (list(grants), sorted(set(docs))))
        self.connection.close.assert_awaited_once()
        self.rows[NAMES_QUERY] = []
        self.assertEqual(await read_bound_documents(self.record, docs, kb_ids=grants, word="carry", connect=self.connect), set())

    async def test_bound_read_refuses_an_empty_password_before_connecting(self) -> None:
        self.record.password_file.write_text(" ", encoding="utf-8")
        with self.assertRaises(TurnFailure) as caught:
            await read_bound_documents(self.record, [self.hit.doc_id], kb_ids=("fixture-west",), word="carry", connect=self.connect)
        self.assertEqual((caught.exception.state, caught.exception.word), (State.RECORD_UNAVAILABLE, "carry"))
        self.connect.assert_not_called()

    async def test_bound_read_deadline_and_record_failures_close_the_connection(self) -> None:
        async def stall() -> None:
            await asyncio.Future()

        for failure, state in (
            (DataError(_DIAGNOSTIC), State.RECORD_REPLY_INVALID),
            (OperationalError(_DIAGNOSTIC), State.RECORD_UNAVAILABLE),
            (None, State.RETRIEVAL_TIMEOUT),
        ):
            with self.subTest(state=state):
                self.connection.close.reset_mock()
                self.rows[NAMES_QUERY] = []
                self.cursor.fetchall.side_effect = failure if failure else stall
                with self.assertRaises(TurnFailure) as caught:
                    await read_bound_documents(
                        self.record, [self.hit.doc_id], kb_ids=("fixture-west",), word="carry",
                        connect=self.connect, timeout=0 if failure is None else 1,
                    )
                self.assertEqual((caught.exception.state, caught.exception.word), (state, "carry"))
                self.connection.close.assert_awaited_once()

    def test_matter_anchor_scan_is_bounded_per_chunk_pipeline_and_kind(self) -> None:
        sql = " ".join(canonical._MATTER_ANCHORS_SQL.split())
        for clause in (
            "SELECT c.chunk_id, a.kind, a.char_start, a.char_end,",
            "CROSS JOIN (VALUES ('sheet_row'), ('paragraph'), ('pdf_page')) AS k(kind)",
            "JOIN public.anchors AS a ON a.doc_id = c.doc_id AND a.pipeline = c.pipeline AND a.kind = k.kind",
            "a.char_start >= COALESCE(( SELECT prior.char_start FROM public.anchors AS prior "
            "WHERE prior.doc_id = c.doc_id AND prior.pipeline = c.pipeline AND prior.kind = k.kind "
            "AND prior.char_start <= c.char_start ORDER BY prior.char_start DESC LIMIT 1 ), c.char_start)",
            "a.char_start < c.char_end AND a.char_end > c.char_start",
            "WHERE c.chunk_id = ANY(%s)",
        ):
            self.assertIn(clause, sql)
        self.assertEqual(set(re.findall(r"a\.attrs -> '(\w+)'", sql)), {"hidden", "state", "cells", "class"})
        self.assertEqual(set(re.findall(r"cell -> '(\w+)'", sql)), {"start", "end", "hidden"})
        self.assertNotIn("a.label", sql)

    async def test_matter_types_with_no_anchors_and_facts_with_no_type(self) -> None:
        chunk, doc, start, end = self.row[:4]
        self.rows[NAMES_QUERY] = [(doc, None)]
        self.rows[PROPERTIES_QUERY] = []
        self.rows[ASSERTED_QUERY] = [(chunk, "unread", None, None, None, None, None)]
        for word in (*FILE_TYPES, None):
            with self.subTest(word=word):
                self.rows[FILE_TYPES_QUERY] = [(doc, word)]
                self.rows[canonical._MATTER_ANCHORS_SQL] = [] if word else [
                    (chunk, "pdf_page", start, end, {"class": "scan-text-layer"}),
                ]
                result = await read_canonical(
                    self.record, self.request, self.cas_root, kb_ids=("fixture-west",), connect=self.connect,
                )
                self.assertEqual(result.matter_facts, {chunk: MatterFacts(word, () if word else ("scanned_text",))})
                self.assertEqual(result.asserted, {chunk: asserted.AssertedPassage("unread", ())})

    async def test_straddling_case_and_pins_beyond_the_chunks_share_one_document_read(self) -> None:
        cite = "9 Test 1"
        document = f"⚖ {cite}, 23–24 & n.2. Id. at 26"
        name = self.store(document.encode())
        doc = self.hit.doc_id
        first = self.chunk_row("fixture-first", doc, document, "⚖ 9 Test", name)
        second = self.chunk_row("fixture-next", doc, document, " 1, 23–24 & n.2. Id.", name)
        self.rows[CHUNKS_QUERY] = [first, second]
        self.rows[NAMES_QUERY] = [(doc, None)]
        self.rows[FILE_TYPES_QUERY] = [(doc, None)]
        self.rows[canonical._MATTER_ANCHORS_SQL] = []
        start = document.index(cite)
        full = (0, start, start + len(cite), "full", cite)
        self.rows[ASSERTED_QUERY] = [
            (first[0], "read", *full), (second[0], "read", *full),
            (second[0], "read", 1, document.index("Id."), second[3], "id", None),
        ]
        reader = Mock(wraps=get)
        result = await read_canonical(
            self.record, [first[:2], second[:2]], self.cas_root, kb_ids=("fixture-west",),
            connect=self.connect, read_object=reader,
        )
        reader.assert_called_once()
        shared = asserted.AssertedRow(0, "full", cite, "23–24 & n.2")
        self.assertEqual(result.asserted, {
            first[0]: asserted.AssertedPassage("read", (shared,)),
            second[0]: asserted.AssertedPassage("read", (shared, asserted.AssertedRow(1, "id", None, "26"))),
        })

    async def test_pin_window_stops_at_the_document_or_refuses_a_cut_number(self) -> None:
        chunk, doc = self.request[0]
        self.rows[NAMES_QUERY] = [(doc, None)]
        self.rows[FILE_TYPES_QUERY] = [(doc, None)]
        self.rows[canonical._MATTER_ANCHORS_SQL] = []
        text = "Id."
        self.rows[ASSERTED_QUERY] = [(chunk, "read", 0, 0, len(text), "id", None)]
        for suffix, expected in (("", "23"), ("4", None)):
            with self.subTest(suffix=suffix):
                document = text + " at 23".rjust(asserted.PIN_WINDOW) + suffix
                self.rows[CHUNKS_QUERY] = [self.chunk_row(chunk, doc, document, text, self.store(document.encode()))]
                result = await read_canonical(
                    self.record, self.request, self.cas_root, kb_ids=("fixture-west",), connect=self.connect,
                )
                self.assertEqual(result.asserted[chunk].rows[0].pin, expected)

    async def test_invalid_asserted_rows_and_lost_grants_refuse_before_the_store(self) -> None:
        chunk, doc, start, end = self.row[:4]
        second = self.chunk_row("fixture-second", doc, _DOCUMENT_TEXT, _SECOND_TEXT, self.doc_hash)
        self.rows[CHUNKS_QUERY] = [self.row, second]
        self.rows[NAMES_QUERY] = [(doc, None)]
        self.rows[FILE_TYPES_QUERY] = [(doc, None)]
        self.rows[canonical._MATTER_ANCHORS_SQL] = []
        valid = (chunk, "read", 0, start, end, "full", "9 Test 1")
        empty = (second[0], "read", None, None, None, None, None)
        defects: list[tuple[object, ...]] = [
            valid[:-1], (*valid, None), (None, *valid[1:]), ("fixture-extra", *valid[1:]),
            (chunk, [], *valid[2:]), (chunk, _DIAGNOSTIC, *valid[2:]),
            (chunk, "unread", *valid[2:]), (chunk, "listing", *valid[2:]),
            (chunk, "read", 0, 0, start, "id", None), (chunk, "read", 0, end, end + 1, "id", None),
            (chunk, "read", 0, start, start, "id", None), (chunk, "read", 0, -1, end, "id", None),
            (chunk, "read", None, None, None, None, _DIAGNOSTIC),
        ]
        bad_columns: tuple[tuple[int, tuple[object, ...]], ...] = (
            (2, (None, -1, True)), (3, (None, False)), (4, (None, True)), (5, (None, [], _DIAGNOSTIC)),
            (6, (1, "", "9\x00Test", "9\nTest", "9\x7fTest", "9\x85Test", "9\u2028Test", "9\u2029Test")),
        )
        for index, values in bad_columns:
            for value in values:
                defects.append((*valid[:index], value, *valid[index + 1:]))
        replies: list[tuple[tuple[object, ...], ...]] = [(bad, empty) for bad in defects]
        replies.extend([
            (valid, (second[0], "unread", *empty[2:])), (valid, valid, empty),
            (valid, (chunk, *empty[1:]), empty), ((chunk, *empty[1:]), valid, empty),
        ])
        for rows in [*replies, (valid,)]:
            with self.subTest(rows=rows):
                self.rows[ASSERTED_QUERY] = rows
                reader = Mock()
                with self.assertRaises(TurnFailure) as caught:
                    await read_canonical(
                        self.record, [*self.request, second[:2]], self.cas_root, kb_ids=("fixture-west",),
                        connect=self.connect, read_object=reader,
                    )
                self.assert_refusal(caught.exception, State.RECORD_UNAVAILABLE if len(rows) == 1 else State.RECORD_REPLY_INVALID)
                reader.assert_not_called()

    async def test_citation_past_the_stored_document_is_invalid(self) -> None:
        chunk, doc, start = self.row[:3]
        self.rows[NAMES_QUERY] = [(doc, None)]
        self.rows[FILE_TYPES_QUERY] = [(doc, None)]
        self.rows[canonical._MATTER_ANCHORS_SQL] = []
        self.rows[ASSERTED_QUERY] = [(chunk, "read", 0, start, len(_DOCUMENT_TEXT) + 1, "id", None)]
        with self.assertRaises(TurnFailure) as caught:
            await read_canonical(self.record, self.request, self.cas_root, kb_ids=("fixture-west",), connect=self.connect)
        self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID)

    async def test_each_file_value_can_stand_alone_without_a_name(self) -> None:
        chunk, doc = self.request[0]
        self.rows[NAMES_QUERY] = [(doc, None)]
        self.rows[FILE_TYPES_QUERY] = [(doc, "pdf")]
        self.rows[canonical._MATTER_ANCHORS_SQL] = []
        for created, author in (("2096-02-29", None), (None, _DIAGNOSTIC)):
            with self.subTest(created=created, author=author):
                self.rows[PROPERTIES_QUERY] = [(doc, created, author)]
                result = await read_canonical(
                    self.record, self.request, self.cas_root, kb_ids=("fixture-west",), connect=self.connect,
                )
                self.assertEqual(result.matter_facts[chunk], MatterFacts("pdf", (), created, author))

    async def test_bad_matter_rows_refuse_before_reading_any_document(self) -> None:
        chunk, doc, start, end = self.row[:4]
        self.rows[NAMES_QUERY] = [(doc, None)]
        valid = (doc, None)
        self.rows[canonical._MATTER_ANCHORS_SQL] = []
        bad_properties: tuple[Sequence[tuple[object, ...]], ...] = (
            ((doc, None),), ((doc, None, _DIAGNOSTIC, None),), ((None, None, _DIAGNOSTIC),),
            (([], None, _DIAGNOSTIC),), (("fixture-extra", None, _DIAGNOSTIC),), ((doc, None, None),),
            ((doc, None, _DIAGNOSTIC), (doc, "2096-02-29", None)), ((doc, 1, _DIAGNOSTIC),),
            ((doc, "2096-02-29", []),), ((doc, "20960229", None),), ((doc, "2099-02-29", _DIAGNOSTIC),),
            ((doc, None, ""),), ((doc, None, "A" * (AUTHOR_LIMIT + 1)),),
        )
        bad_types: tuple[Sequence[tuple[object, ...]], ...] = (
            (), ((doc,),), ((doc, None, None),), ((None, None),), (("fixture-extra", None),),
            ((doc, 1),), ((doc, []),), ((doc, _DIAGNOSTIC),), (valid, valid), (valid, (doc, "word")),
        )
        anchor: tuple[str, str, int, int, object] = (chunk, "paragraph", start, end, {})
        bad_anchors: tuple[tuple[object, ...], ...] = (
            anchor[:-1], (*anchor, None), (None, *anchor[1:]), ("fixture-extra", *anchor[1:]),
            (chunk, None, start, end, {}), (chunk, _DIAGNOSTIC, start, end, {}),
            (chunk, "sheet_row", True, end, {}), (chunk, "paragraph", start, False, {}),
            (chunk, "paragraph", -1, end, {}), (chunk, "paragraph", start, start, {}),
            (chunk, "paragraph", 0, start, {}), (chunk, "paragraph", end, end + 1, {}),
            (chunk, "sheet_row", start, end, {"cells": [None]}),
            (chunk, "paragraph", start, end, {"hidden": [_DIAGNOSTIC]}),
            (chunk, "pdf_page", start, end, {"class": None}), (*anchor[:-1], []),
        )
        for query, replies in (
            (FILE_TYPES_QUERY, bad_types),
            (PROPERTIES_QUERY, bad_properties),
            (canonical._MATTER_ANCHORS_SQL, [(row,) for row in bad_anchors]),
        ):
            for rows in replies:
                with self.subTest(query=query, rows=rows):
                    self.rows[query] = rows
                    read_object = Mock()
                    self.cursor.execute.reset_mock()
                    self.connection.close.reset_mock()
                    with self.assertRaises(TurnFailure) as caught:
                        await read_canonical(
                            self.record, self.request, self.cas_root, kb_ids=("fixture-west",),
                            connect=self.connect, read_object=read_object,
                        )
                    self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID)
                    self.assertEqual(self.cursor.execute.await_args_list[-1].args[0], query)
                    self.connection.close.assert_awaited_once()
                    read_object.assert_not_called()
            self.rows[FILE_TYPES_QUERY] = [valid]
            self.rows[PROPERTIES_QUERY] = []

    async def test_matter_names_refuse_malformed_duplicate_and_unrequested_rows(self) -> None:
        doc = self.hit.doc_id
        for rows in (
            [(doc,)], [(doc, _DIAGNOSTIC, None)], [(None, _DIAGNOSTIC)], [(doc, 1)], [(doc, "")],
            [(doc, _DIAGNOSTIC), (doc, _DIAGNOSTIC)], [("fixture-unasked", _DIAGNOSTIC)],
        ):
            with self.subTest(rows=rows):
                self.rows[NAMES_QUERY] = rows
                with self.assertRaises(TurnFailure) as caught:
                    await read_canonical(self.record, self.request, self.cas_root, kb_ids=("fixture-west",), connect=self.connect)
                self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID)

                with self.assertRaises(TurnFailure) as invalid:
                    await read_bound_documents(self.record, [doc], kb_ids=("fixture-west",), word="carry", connect=self.connect)
                self.assertEqual((invalid.exception.state, invalid.exception.word), (State.RECORD_REPLY_INVALID, "carry"))

    async def test_a_document_no_granted_base_still_binds_is_never_read(self) -> None:
        """A document mid-removal fails the read before its text leaves the store."""
        self.rows[NAMES_QUERY] = []
        read_object = Mock()
        with self.assertRaises(TurnFailure) as caught:
            await read_canonical(
                self.record, self.request, self.cas_root, kb_ids=("fixture-west",), connect=self.connect,
                read_object=read_object,
            )
        self.assert_refusal(caught.exception, State.RECORD_UNAVAILABLE)
        read_object.assert_not_called()

    async def test_span_and_hit_reprs_keep_only_public_facts(self) -> None:
        result = await read_canonical(self.record, self.request, self.cas_root, connect=self.connect)
        span = result.spans[self.hit.chunk_id]
        hit = replace(self.hit, span=span, page_facts=result.page_facts[self.hit.chunk_id])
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
            [(*row[:4], None, *row[5:])], [(*row[:5], None, row[6])], [(*row[:6], None)],
        ):
            with self.subTest(rows=rows):
                self.rows[CHUNKS_QUERY] = rows
                self.connection.close.reset_mock()
                with self.assertRaises(TurnFailure) as caught:
                    await read_canonical(self.record, self.request, self.cas_root, connect=self.connect)
                self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID)
                self.connection.close.assert_awaited_once()

    async def test_malformed_page_and_document_rows_are_invalid(self) -> None:
        chunk_id, doc_id, start, end, _, _, pipeline = self.row
        page = (chunk_id, _PAGE_LABEL, start, end, "fictitious-scheme")
        document = (doc_id, pipeline, 1, int(_PAGE_LABEL))
        bad_pages = (
            page[:-1], ("fixture-unknown-chunk", *page[1:]), (chunk_id, "", *page[2:]),
            (chunk_id, None, *page[2:]), (*page[:2], True, *page[3:]),
            (*page[:3], start, page[-1]), (*page[:2], 0, start, page[-1]),
            (*page[:2], end, end + 1, page[-1]), (*page[:-1], None),
        )
        bad_documents = (
            document[:-1], ("fixture-unknown-document", *document[1:]),
            (doc_id, _OTHER_PIPELINE, *document[2:]), (doc_id, None, *document[2:]),
            (*document[:2], 0, document[3]), (*document[:2], True, document[3]),
            (*document[:3], _PAGE_LABEL), (*document[:3], -1),
        )
        for query, replies in (
            (PAGE_ROWS_QUERY, [(row,) for row in bad_pages]),
            (DOCUMENT_PAGES_QUERY, [*((row,) for row in bad_documents), (document, document)]),
        ):
            for rows in replies:
                with self.subTest(query=query, rows=rows):
                    self.rows[query] = rows
                    self.connection.close.reset_mock()
                    read_object = Mock()
                    with self.assertRaises(TurnFailure) as caught:
                        await read_canonical(
                            self.record, self.request, self.cas_root, connect=self.connect, read_object=read_object,
                        )
                    self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID)
                    self.connection.close.assert_awaited_once()
                    read_object.assert_not_called()
            self.rows[query] = ()

    async def test_bad_offsets_slice_hash_and_utf8_are_invalid(self) -> None:
        chunk, doc, start, end, content_hash, canonical_hash, pipeline = self.row
        invalid_utf8 = self.store(b"Fictitious invalid text: \xff")
        wrong_slice_hash = sha256(_SECOND_TEXT.encode("utf-8")).hexdigest()
        for row in (
            (chunk, doc, -1, end, content_hash, canonical_hash, pipeline),
            (chunk, doc, start, start, content_hash, canonical_hash, pipeline),
            (chunk, doc, start, len(_DOCUMENT_TEXT) + 1, content_hash, canonical_hash, pipeline),
            (chunk, doc, start, end, wrong_slice_hash, canonical_hash, pipeline),
            (chunk, doc, start, end, content_hash, invalid_utf8, pipeline),
        ):
            with self.subTest(row=row):
                self.rows[CHUNKS_QUERY] = [row]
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
        self.connect.side_effect = OperationalError(_DIAGNOSTIC)
        with self.assertRaises(TurnFailure) as caught:
            await read_canonical(self.record, self.request, self.cas_root, connect=self.connect)
        self.assert_refusal(caught.exception, State.RECORD_UNAVAILABLE)
        self.connection.close.assert_not_awaited()
        self.connect.side_effect = None

        async def fail_statement(
            query: str, params: tuple[list[str]], *, target: str,
            operation: str, error: type[OperationalError] | type[DataError],
        ) -> None:
            if query == target and operation == "execute":
                raise error(_DIAGNOSTIC)
            await self.execute(query, params)
            self.cursor.fetchall.side_effect = error(_DIAGNOSTIC) if query == target else None

        for query in self.rows:
            for operation, error, state in (
                ("execute", OperationalError, State.RECORD_UNAVAILABLE),
                ("fetchall", OperationalError, State.RECORD_UNAVAILABLE),
                ("fetchall", DataError, State.RECORD_REPLY_INVALID),
            ):
                with self.subTest(query=query, operation=operation, error=error):
                    self.connection.close.reset_mock()
                    self.cursor.execute.side_effect = partial(fail_statement, target=query, operation=operation, error=error)
                    with self.assertRaises(TurnFailure) as caught:
                        await read_canonical(self.record, self.request, self.cas_root, connect=self.connect)
                    self.assert_refusal(caught.exception, state)
                    self.connection.close.assert_awaited_once()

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

    async def test_deadline_covers_connection_and_each_statement(self) -> None:
        cancelled: list[bool] = []

        async def stall(*args: object, **kwargs: object) -> None:
            try:
                await asyncio.Future()
            finally:
                cancelled.append(self.connection.close.await_count == 1)

        async def stall_statement(query: str, params: tuple[list[str]], *, target: str) -> None:
            if query == target:
                await stall()
            await self.execute(query, params)

        for query in (None, *self.rows):
            with self.subTest(query=query):
                self.connection.close.reset_mock()
                self.connect.side_effect = stall if query is None else None
                self.cursor.execute.side_effect = self.execute if query is None else partial(stall_statement, target=query)
                with self.assertRaises(TurnFailure) as caught:
                    await read_canonical(self.record, self.request, self.cas_root, connect=self.connect, timeout=0)
                self.assert_refusal(caught.exception, State.RETRIEVAL_TIMEOUT)
                connected = query is not None
                self.assertEqual(cancelled.pop(), connected)
                self.assertEqual(self.connection.close.await_count, int(connected))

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
        cancelled = await self.disconnect_during(
            DOCUMENT_PAGES_QUERY, partial(read_canonical, self.record, self.request, self.cas_root, connect=self.connect),
        )
        self.connection.close.assert_awaited_once()
        self.assertTrue(cancelled.is_set())

    async def test_bound_document_read_closes_before_waiting_for_the_driver(self) -> None:
        cancelled = await self.disconnect_during(NAMES_QUERY, partial(
            read_bound_documents, self.record, [self.hit.doc_id], kb_ids=("fixture-west",),
            word="carry", connect=self.connect,
        ))
        self.connection.close.assert_awaited_once()
        self.assertTrue(cancelled.is_set())

    async def disconnect_during(self, stalled_query: str, read: Callable[[], Coroutine[Any, Any, object]]) -> asyncio.Event:
        reading, closed, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def stall(query: str, params: tuple[list[str]]) -> None:
            if query != stalled_query:
                await self.execute(query, params)
                return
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
            group.start_soon(read)
            await asyncio.wait_for(reading.wait(), timeout=1)
            group.cancel_scope.cancel()
        return cancelled
