"""The cited-case record read, bounded case set, and reserved seats."""

import asyncio
import tempfile
import unittest
from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock

import anyio
from psycopg import DataError, OperationalError
from test_turn_canonical import FICTITIOUS_PIPELINE
from test_turn_carry import chunk
from test_turn_finalset import config_for, documents, entry
from test_turn_generation import record_with_rows

from gideon.api.settings import RecordCoordinates
from gideon.host.render.api import TURN_READER_ROLE
from gideon.turn import citedcases
from gideon.turn.finalset import choose
from gideon.turn.provenance import RequestSpan
from gideon.turn.states import State, TurnFailure

_THREAD = chunk("earlier passage")
_OTHER = chunk("other thread passage")
_DOC = chunk("case document")
_PASSAGE = chunk("new passage")
_COURT = "fixturecourt"
_ROW = (101, [_THREAD], _DOC, _COURT, [_PASSAGE])


class CaseReader(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        password = Path(self.enterContext(tempfile.TemporaryDirectory())) / "password"
        password.write_text("fictitious-corpus-password\n", encoding="utf-8")
        self.record = RecordCoordinates("corpus.example.invalid", 6543, "fictitious-corpus", TURN_READER_ROLE, password)
        self.connection, self.cursor = record_with_rows([_ROW])
        self.connect = AsyncMock(return_value=self.connection)

    async def read(self, *, timeout: float = citedcases.CITED_CASES_TIMEOUT_SECONDS) -> citedcases.CaseRead:
        return await citedcases.read_cases(
            self.record, (_THREAD, _OTHER, _THREAD), FICTITIOUS_PIPELINE,
            connect=self.connect, clock=iter((3.0, 3.25)).__next__, timeout=timeout,
        )

    async def assert_failure(self, state: State, *, timeout: float = citedcases.CITED_CASES_TIMEOUT_SECONDS) -> None:
        with self.assertRaises(TurnFailure) as caught:
            await self.read(timeout=timeout)
        self.assertEqual((caught.exception.state, caught.exception.word), (state, "cited_cases"))
        self.assertNotIn(_THREAD, repr(caught.exception.to_body()))

    async def test_one_statement_reads_cases_across_pipelines_and_orders_passages(self) -> None:
        read = await self.read()
        self.assertEqual(read.thread_cases, {_THREAD: _ROW[0]})
        self.assertEqual(read.documents, (citedcases.CaseDocument(_ROW[0], _DOC, _COURT, (_PASSAGE,)),))
        self.assertEqual(read.span, RequestSpan(3.0, 3.25))
        query, params = self.cursor.execute.call_args.args
        self.assertIn("JOIN public.opinions AS o ON o.doc_id = c.doc_id", query)
        self.assertIn("JOIN public.opinions AS o ON o.cluster_id = t.cluster_id", query)
        self.assertIn("c.pipeline = %s ORDER BY c.ordinal", query)
        self.assertEqual(params, ([_THREAD, _OTHER], FICTITIOUS_PIPELINE))
        self.cursor.execute.assert_awaited_once()
        self.cursor.fetchall.assert_awaited_once()
        self.connect.assert_awaited_once_with(
            host=self.record.host, port=self.record.port, dbname=self.record.database_name,
            user=self.record.role, password=self.record.password_file.read_text().strip(), autocommit=True,
        )
        self.connection.close.assert_awaited_once()
        for private in (_THREAD, _DOC, _PASSAGE, _COURT, str(_ROW[0])):
            self.assertNotIn(private, repr(read))
            self.assertNotIn(private, repr(read.documents[0]))

    async def test_malformed_rows_refuse(self) -> None:
        for reply in (
            None, [_ROW[:-1]], [list(_ROW)], [(True, *_ROW[1:])],
            [(_ROW[0], [chunk("foreign")], *_ROW[2:])],
            [(_ROW[0], ["bad-id"], *_ROW[2:])],
            [(_ROW[0], [_THREAD, _THREAD], *_ROW[2:])],
            [_ROW, _ROW], [_ROW, (_ROW[0], [_THREAD], chunk("second document"), _COURT, [_PASSAGE])],
            [(_ROW[0], [_THREAD], "bad-doc", _COURT, [_PASSAGE])],
            [(_ROW[0], [_THREAD], _DOC, "bad court!", [_PASSAGE])],
            [(_ROW[0], [_THREAD], _DOC, _COURT, _PASSAGE)],
            [(_ROW[0], [_THREAD], _DOC, _COURT, ["bad-chunk"])],
            [(_ROW[0], [_THREAD], _DOC, _COURT, [_PASSAGE, _PASSAGE])],
        ):
            with self.subTest(reply=reply):
                self.cursor.fetchall.return_value = reply
                self.connection.close.reset_mock()
                await self.assert_failure(State.RECORD_REPLY_INVALID)
                self.connection.close.assert_awaited_once()

    async def test_read_failures_are_named_and_content_free(self) -> None:
        for operation in (self.connect, self.cursor.execute, self.cursor.fetchall):
            with self.subTest(operation=operation):
                operation.side_effect = OperationalError(_THREAD)
                await self.assert_failure(State.RECORD_UNAVAILABLE)
                operation.side_effect = None
        self.cursor.fetchall.side_effect = DataError(_THREAD)
        await self.assert_failure(State.RECORD_REPLY_INVALID)
        self.cursor.fetchall.side_effect = None
        self.record.password_file.write_text(" ")
        self.connect.reset_mock()
        await self.assert_failure(State.RECORD_UNAVAILABLE)
        self.connect.assert_not_awaited()

    async def test_deadline_and_disconnect_close_the_socket(self) -> None:
        for disconnect in (False, True):
            with self.subTest(disconnect=disconnect):
                reading, closed, drained = asyncio.Event(), asyncio.Event(), asyncio.Event()

                async def stall(
                    *_args: object, reading: asyncio.Event = reading, closed: asyncio.Event = closed,
                    drained: asyncio.Event = drained,
                ) -> None:
                    reading.set()
                    try:
                        await asyncio.Future()
                    finally:
                        await asyncio.wait_for(closed.wait(), timeout=1)
                        drained.set()

                async def close(closed: asyncio.Event = closed) -> None:
                    closed.set()

                self.cursor.execute.side_effect = stall
                self.connection.close.side_effect = close
                self.connection.close.reset_mock()
                if disconnect:
                    async with anyio.create_task_group() as group:
                        group.start_soon(partial(self.read))
                        await reading.wait()
                        group.cancel_scope.cancel()
                else:
                    await self.assert_failure(State.RETRIEVAL_TIMEOUT, timeout=0)
                self.connection.close.assert_awaited_once()
                self.assertTrue(drained.is_set())


class CaseSet(unittest.TestCase):
    def test_scope_order_and_whole_case_cap(self) -> None:
        cap = citedcases.CITED_CASE_PASSAGE_CAP
        first = tuple(chunk(f"first-{i}") for i in range(cap - 1))
        second = (chunk("second passage"),)
        threads = tuple(chunk(f"thread {i}") for i in range(8))
        cases = dict(zip(threads, (12, 11, 12, 13, 14, 16, 15), strict=False))
        docs = (
            citedcases.CaseDocument(11, "doc-a", _COURT, second),
            citedcases.CaseDocument(12, "doc-c", _COURT, first[1:]),
            citedcases.CaseDocument(12, "doc-b", _COURT, first[:1]),
            citedcases.CaseDocument(12, "outside", "othercourt", (chunk("outside"),)),
            citedcases.CaseDocument(13, "empty", "othercourt", ()),
            citedcases.CaseDocument(14, "too-large", _COURT, (chunk("over"), chunk("over2"))),
            citedcases.CaseDocument(16, "empty-after-cap", _COURT, ()),
            citedcases.CaseDocument(15, "later-small", _COURT, (chunk("later"),)),
        )
        read = citedcases.CaseRead(cases, docs, RequestSpan(0, 1))
        searched = citedcases.search_set(threads, read, courts=(_COURT,))
        self.assertEqual(searched.doc_ids, ("doc-b", "doc-c", "doc-a"))
        self.assertEqual(searched.chunk_ids, (*first, *second))
        self.assertEqual((searched.cases, searched.outside_scope, searched.past_cap, searched.without_case), (2, 1, 2, 1))
        # The first non-fitting case closes the prefix even if a later one would fit.
        smaller = citedcases.search_set(threads, read, courts=(_COURT,), cap=cap - 2)
        self.assertEqual((smaller.doc_ids, smaller.chunk_ids, smaller.past_cap), ((), (), 4))
        empty = citedcases.search_set(threads, read, courts=())
        self.assertEqual((empty.cases, empty.past_cap, empty.outside_scope), (0, 0, sum(bool(doc.chunk_ids) for doc in docs)))

    def test_provenance_has_fixed_keys_and_contains_only_words_and_counts(self) -> None:
        keys = {"state", "cases", "documents", "passages", "outside_scope", "past_cap", "without_case",
                "dense_returned", "lexical_returned", "fused", "scored", "seated", "appended", "left_out"}
        for state in ("off", "no_thread", "no_cases", "searched"):
            with self.subTest(state=state):
                value = citedcases.provenance_entry(state)
                self.assertEqual(value, {**dict.fromkeys(keys - {"state", "left_out"}, 0), "state": state,
                                         "left_out": dict.fromkeys(citedcases.LEFT_OUT_REASONS, 0)})
        searched = citedcases.SearchSet((_DOC,), (_PASSAGE,), 1, 2, 3, 4)
        value = citedcases.provenance_entry("searched", searched=searched, dense_returned=1, lexical_returned=2,
                                            fused=2, scored=1, seated=1, appended=1, left_out={"duplicate": 1})
        self.assertEqual(value, {"state": "searched", "cases": 1, "documents": 1, "passages": 1, "outside_scope": 2,
                                 "past_cap": 3, "without_case": 4, "dense_returned": 1, "lexical_returned": 2,
                                 "fused": 2, "scored": 1, "seated": 1, "appended": 1,
                                 "left_out": {"in_set": 0, "duplicate": 1, "budget": 0}})
        self.assertNotIn(_DOC, repr(searched))
        self.assertNotIn(_PASSAGE, repr(searched))
        self.assertNotIn(_DOC, repr(value))
        self.assertNotIn(_PASSAGE, repr(value))


class CaseSelection(unittest.TestCase):
    def setUp(self) -> None:
        self.config = config_for(stage_scored=True)
        self.first = entry("fixture-own", 1, 1.0)
        self.held = entry("fixture-first-pool", 2, self.config["abstention.floor"] / 4)
        self.amendment = replace(entry("fixture-amendment", 3, 1.0), appended=True)
        own = choose((self.first,), documents((self.first,)), self.config, {}, {}, stage_scored=True)
        amendment_hit = replace(
            own.hits[0], number=2, chunk_id=self.amendment.chunk_id, pool_rank=self.amendment.pool_rank,
            rank=self.amendment.rank, stage2_score=self.amendment.stage2_score, seat="amendment", doc_id="fixture-amendment-doc",
        )
        self.own = replace(own, hits=(*own.hits, amendment_hit), appended_entries=(self.amendment,))
        self.pool = (self.first, self.held, self.amendment)

    def test_candidates_exclude_own_chunk_and_cluster_before_read(self) -> None:
        duplicate = replace(entry("fixture-copy", 2, None), dupe_cluster=self.first.dupe_cluster)
        remaining = entry("fixture-new", 3, None)
        candidates = citedcases.candidates_to_read((self.first, duplicate, remaining), self.own, self.pool)
        self.assertEqual(candidates.entries, (remaining,))
        self.assertEqual(candidates.left_out, {"in_set": 1, "duplicate": 1, "budget": 0})
        self.assertNotIn(remaining.chunk_id, repr(candidates))

    def test_scores_ties_duplicates_tail_and_budget(self) -> None:
        floor = self.config["abstention.floor"]
        first = replace(self.held, pool_rank=4, rank=4, stage2_score=floor / 2, authority_tier="scotus")
        second = entry("fixture-new-a", 1, 1.0)
        duplicate = replace(entry("fixture-repeat", 2, 1.0), dupe_cluster=second.dupe_cluster)
        tie = entry("fixture-new-b", 1, 1.0)
        tail = tuple(entry(f"fixture-tail-{i}", i + 5, 0.0) for i in range(citedcases.CITED_CASE_SEATS))
        candidates = (first, duplicate, tie, second, *tail)
        found = documents(candidates, {item.chunk_id: "fixture-shared-document" for item in candidates})
        for item in tail:
            found[item.chunk_id] = replace(found[item.chunk_id], token_count=1)
        ordered = (second, tie, first, *tail)[:citedcases.CITED_CASE_SEATS]
        result = citedcases.select(self.own, self.pool, candidates, found, budget=1000, stage_scored=True)
        final = result.final_set
        self.assertEqual(final.hits[:len(self.own.hits)], self.own.hits)
        self.assertEqual((final.counts, final.support_level, final.floor_dropped),
                         (self.own.counts, self.own.support_level, self.own.floor_dropped))
        self.assertEqual(final.cited_case_count, len(ordered))
        self.assertEqual([hit.chunk_id for hit in final.hits[len(self.own.hits):]], [item.chunk_id for item in ordered])
        self.assertEqual([hit.number for hit in final.hits], list(range(1, len(final.hits) + 1)))
        self.assertEqual(result.left_out["duplicate"], 1)
        hit = next(hit for hit in final.hits if hit.chunk_id == first.chunk_id)
        self.assertEqual((hit.pool_rank, hit.rank, hit.stage2_score, hit.seat, hit.object),
                         (self.held.pool_rank, self.held.rank, first.stage2_score, "cited_case", None))
        self.assertEqual(hit.authority_tier, first.authority_tier)
        self.assertEqual(self.held.stage2_score, floor / 4)
        self.assertNotIn(self.held.chunk_id, {item.chunk_id for item in final.appended_entries})
        self.assertEqual(final.appended_entries[0], self.amendment)
        for rank, item in enumerate(final.appended_entries[1:], self.amendment.pool_rank + 1):
            self.assertEqual((item.pool_rank, item.rank, item.stage2_score, item.score, item.leg_ranks, item.reserved),
                             (rank, rank, None, 0.0, (), "cited_case"))
        budget = sum(hit.tokens for hit in self.own.hits) + found[second.chunk_id].token_count + 1
        shorter = citedcases.select(self.own, self.pool, candidates, found, budget=budget, stage_scored=True)
        self.assertEqual(shorter.final_set.hits, final.hits[:len(self.own.hits) + 1])
        self.assertEqual(shorter.left_out["budget"], len(ordered) - 1)
        for item in candidates:
            self.assertNotIn(item.chunk_id, repr(result))
            self.assertNotIn(found[item.chunk_id].text, repr(result))

    def test_stage_off_uses_fused_order_and_none_seats_nothing(self) -> None:
        items = tuple(entry(chunk(f"new-{i}"), i + 1, None) for i in range(citedcases.CITED_CASE_SEATS + 1))
        found = documents(items)
        result = citedcases.select(self.own, self.pool, tuple(reversed(items)), found, budget=1000, stage_scored=False)
        self.assertEqual([hit.chunk_id for hit in result.final_set.hits[len(self.own.hits):]],
                         [item.chunk_id for item in items[:citedcases.CITED_CASE_SEATS]])
        self.assertTrue(all(hit.stage2_score is None for hit in result.final_set.hits[len(self.own.hits):]))
        none = replace(self.own, hits=(), appended_entries=(), support_level="none")
        self.assertEqual(citedcases.select(none, self.pool, items, {}, budget=1000, stage_scored=False).final_set, none)
