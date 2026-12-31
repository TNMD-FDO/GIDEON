"""Verify the whole opinion against the cited chunk and the source chip's citation."""

import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from hashlib import sha256
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock, patch

from psycopg import DataError, OperationalError
from test_turn_canonical import FICTITIOUS_PIPELINE
from test_turn_chip import _citation_hit
from test_turn_citation import FIXTURE
from test_turn_generation import record_with_rows

from gideon.api import opinionpage, opinionread
from gideon.api.settings import RecordCoordinates
from gideon.host.cas import object_path
from gideon.turn import chip, citation, opinions, research
from gideon.turn.finalset import FinalHit
from gideon.turn.passages import Passage
from gideon.turn.scope import CourtFile
from gideon.turn.tier import Jurisdiction

_PASSAGE = "The fictitious café opened."
_TEXT = f"§ Fixture.\n{_PASSAGE}\nEnd of opinion."
_START = _TEXT.index(_PASSAGE)
_END = _START + len(_PASSAGE)
_ID = sha256(b"fixture chunk").hexdigest()
_DOC = "fixture-opinion"
_SECTION = "fixture-section"
_COURT = "fixture-court"
_JURISDICTION = Jurisdiction((), (_COURT,), (), ())
_QUERY = (
    "SELECT c.chunk_id, c.doc_id, c.pipeline, c.section_id, c.section_type, "
    "c.char_start, c.char_end, c.content_hash, d.canonical_text_sha256 "
    "FROM public.chunks AS c JOIN public.documents AS d ON d.doc_id = c.doc_id "
    "WHERE c.chunk_id = %s AND d.profile = 'caselaw' AND d.status = 'ready'"
)


class OpinionRead(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        password = root / "password"
        password.write_text("fixture-password\n", encoding="utf-8")
        self.record = RecordCoordinates("fixture.invalid", 5432, "fixture-db", "fixture-role", password)
        self.root = root / "cas"
        self.row = (
            _ID, _DOC, FICTITIOUS_PIPELINE, _SECTION, "majority", _START, _END,
            sha256(_PASSAGE.encode()).hexdigest(), self.store(_TEXT.encode()),
        )
        self.connection, self.cursor = record_with_rows([self.row])
        self.metadata, self.facts = record_with_rows([
            (_DOC, "Fixture v. Sample", _COURT, date(2099, 1, 1), False, None, "published",
             ["999 F.3d 100"], 1, None, None, None, None),
        ])
        self.connect = AsyncMock(side_effect=[self.connection, self.metadata])
        self.courts = CourtFile({}, {}, {}, {_COURT: "Fixture Cir."})

    def store(self, data: bytes) -> str:
        name = sha256(data).hexdigest()
        path = object_path(name, self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return name

    async def read(
        self, passage_id: str = _ID, **deadlines: float,
    ) -> opinionread.Opinion | None:
        return await opinionread.read_opinion(
            self.record, self.root, self.courts, _JURISDICTION, passage_id, connect=self.connect, **deadlines,
        )

    async def test_whole_opinion_with_character_offsets_and_private_repr(self) -> None:
        result = await self.read()
        assert result is not None
        self.assertEqual(result.text, _TEXT)
        self.assertEqual((result.start, result.end), (_START, _END))
        self.assertEqual(result.citation, "Fixture v. Sample, 999 F.3d 100 (Fixture Cir. 2099)")
        self.assertNotIn(result.citation, repr(result))
        self.assertNotIn(_PASSAGE, repr(result))
        self.cursor.execute.assert_awaited_once_with(_QUERY, (_ID,))
        self.assertEqual(self.facts.execute.await_count, 1)
        self.connection.close.assert_awaited_once()
        self.metadata.close.assert_awaited_once()

    async def test_only_ready_case_law_can_leave_the_record(self) -> None:
        for reason in ("matter", "withdrawn", "unknown"):
            passage_id = sha256(reason.encode()).hexdigest()
            connection, cursor = record_with_rows([])
            self.connect.side_effect = [connection]
            with self.subTest(reason=reason):
                self.assertIsNone(await self.read(passage_id))
                cursor.execute.assert_awaited_once_with(_QUERY, (passage_id,))
                connection.close.assert_awaited_once()
        self.metadata.cursor.assert_not_called()

    async def refusal(self, state: str, **deadlines: float) -> None:
        with self.assertRaises(opinionread.OpinionReadFailure) as caught:
            await self.read(_ID, **deadlines)
        self.assertEqual(caught.exception.state, state)
        self.assertEqual(caught.exception.args, (state,))
        self.assertIsNone(caught.exception.__cause__)
        self.connection.close.assert_awaited_once()

    async def test_invalid_rows_and_unverified_spans_refuse(self) -> None:
        for index, value in enumerate((
            "another chunk", "", "", "", "invented", True, _START, None, None,
        )):
            with self.subTest(column=index):
                self.connection, self.cursor = record_with_rows([self.row[:index] + (value,) + self.row[index + 1:]])
                self.connect.side_effect = [self.connection]
                await self.refusal("invalid")
        for rows in (
            [self.row[:-1]], [self.row, self.row],
            [(*self.row[:5], -1, *self.row[6:])],
            [(*self.row[:6], len(_TEXT) + 1, sha256(_TEXT[_START:].encode()).hexdigest(), self.row[-1])],
            [(*self.row[:7], sha256(b"other").hexdigest(), self.row[-1])],
            [(*self.row[:-1], self.store(b"\xff"))],
        ):
            with self.subTest(rows=rows):
                self.connection, self.cursor = record_with_rows(rows)
                self.connect.side_effect = [self.connection]
                await self.refusal("invalid")

    async def test_missing_object(self) -> None:
        object_path(self.row[-1], self.root).unlink()
        await self.refusal("unavailable")

    async def test_blank_password(self) -> None:
        self.record.password_file.write_text(" \n", encoding="utf-8")
        with self.assertRaises(opinionread.OpinionReadFailure) as caught:
            await self.read()
        self.assertEqual(caught.exception.state, "unavailable")
        self.connect.assert_not_awaited()

    async def test_record_diagnostics_stay_private(self) -> None:
        self.cursor.fetchall.side_effect = DataError(_TEXT)
        await self.refusal("invalid")

    async def test_driver_failure(self) -> None:
        self.cursor.execute.side_effect = OperationalError(_TEXT)
        await self.refusal("unavailable")

    async def test_invalid_opinion_header(self) -> None:
        self.facts.fetchall.return_value = []
        await self.refusal("invalid")
        self.metadata.close.assert_awaited_once()

    async def test_each_deadline_closes_its_connection(self) -> None:
        async def stall(*args: object) -> None:
            await asyncio.Future[None]()

        self.cursor.execute.side_effect = stall
        await self.refusal("timeout", timeout=0)
        self.connection, self.cursor = record_with_rows([self.row])
        self.connect.side_effect = [self.connection, self.metadata]
        self.facts.execute.side_effect = stall
        await self.refusal("timeout", opinions_timeout=0)
        self.metadata.close.assert_awaited_once()

    async def test_disconnect_closes_before_waiting_for_driver_cleanup(self) -> None:
        started = asyncio.Event()
        closed = asyncio.Event()

        async def stall(*args: object) -> None:
            started.set()
            try:
                await asyncio.Future[None]()
            finally:
                await asyncio.wait_for(closed.wait(), 1)

        self.connection.close.side_effect = closed.set
        self.cursor.execute.side_effect = stall
        task = asyncio.create_task(self.read())
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.connection.close.assert_awaited_once()
        self.assertTrue(closed.is_set())

    async def test_store_runs_off_the_loop_under_the_deadline(self) -> None:
        loop = asyncio.get_running_loop()
        started = asyncio.Event()

        release = Event()

        def stall(*args: object, **kwargs: object) -> bytes:
            loop.call_soon_threadsafe(started.set)
            if not release.wait(2):
                raise AssertionError("The store blocked the event loop.")
            return _TEXT.encode()

        with patch.object(opinionread, "get", stall):
            try:
                await self.refusal("timeout", timeout=0.25)
                self.assertTrue(started.is_set())
            finally:
                release.set()

    async def test_read_matches_the_source_chip_for_each_case_law_hit(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        examples = {name: fixture["defaults"] | item["hit"] for name, item in fixture["examples"].items()}
        for name, facts in examples.items():
            with self.subTest(name=name):
                hit = _citation_hit(facts)
                source = self.source(hit)
                result = await self.read_hit(hit, facts.get("family_names"))
                self.assertEqual(result.citation, source.bare_citation)

        unnamed = next(
            facts for facts in examples.values()
            if not facts["case_name"] and not facts["reporter_cites"] and not facts["docket"]
        )
        hit = replace(_citation_hit(unnamed), section_type=fixture["defaults"]["section_type"])
        result = await self.read_hit(hit, None)
        self.assertEqual(result.citation, "")
        page = opinionpage.opinion_page(result.citation, result.text, result.start, result.end)
        self.assertIn(f"<title>{opinionpage.FALLBACK_HEADING}</title>", page)
        self.assertIn(f"<h1>{opinionpage.FALLBACK_HEADING}</h1>", page)

    @staticmethod
    def source(hit: citation.CitationHit) -> chip.Chip:
        final = FinalHit(hit.number, hit.chunk_id, 1, 1, None, hit.authority_tier, "score", None, hit.doc_id, 1)
        passage = Passage(hit.chunk_id, 1, hit.section_type, _PASSAGE, hit.doc_id, _SECTION, 1)
        source, = chip.build_chips((final,), (passage,), (hit,), (None,), research.RESEARCH_CONFIG)
        return source

    async def read_hit(self, hit: citation.CitationHit, names: object) -> opinionread.Opinion:
        chunk = (hit.chunk_id, hit.doc_id, FICTITIOUS_PIPELINE, _SECTION, hit.section_type, *self.row[5:])
        connection, cursor = record_with_rows([chunk])
        metadata, facts = record_with_rows([])
        self.connect.side_effect = [connection, metadata]
        header = (
            hit.doc_id, hit.case_name, _COURT, hit.decided_date or date(2099, 1, 1), hit.decided_date is None,
            hit.docket, hit.precedential, list(hit.reporter_cites), 1, None, hit.en_banc, None, names,
        )
        section = (
            _SECTION, hit.footnote_label, "row", hit.section_author, hit.section_form,
            hit.parent_section_type, "row" if hit.parent_section_type else None,
            hit.parent_section_author, hit.parent_section_form,
        )

        async def execute(query: str, params: object) -> None:
            if "FROM public.opinions WHERE" in query:
                self.assertEqual(params, ([hit.doc_id],))
                facts.fetchall.return_value = [header]
            elif "FROM public.sections" in query:
                self.assertEqual(params, ([_SECTION],))
                facts.fetchall.return_value = [section]
            else:
                self.assertIn("JOIN public.opinions", query)
                self.assertEqual(params, (FICTITIOUS_PIPELINE, [hit.doc_id]))
                facts.fetchall.return_value = []

        facts.execute.side_effect = execute
        self.courts = CourtFile({}, {}, {}, {_COURT: hit.court_form} if hit.court_form is not None else {})
        result = await self.read(hit.chunk_id)
        assert result is not None
        cursor.execute.assert_awaited_once_with(_QUERY, (hit.chunk_id,))
        self.assertEqual(
            any("FROM public.sections" in call.args[0] for call in facts.execute.await_args_list),
            hit.section_type in opinions.SECTION_READ_TYPES,
        )
        connection.close.assert_awaited_once()
        metadata.close.assert_awaited_once()
        return result
