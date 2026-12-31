"""Citation factors, the scoped opinion read, and the counts over distinct documents."""

import ast
import asyncio
import math
import sys
import tempfile
import unittest
from functools import partial
from hashlib import sha256
from http import HTTPStatus
from pathlib import Path
from unittest.mock import AsyncMock

import anyio
from psycopg import DataError, OperationalError
from test_host_import_boundary import absolute_targets
from test_turn_generation import record_with_rows

from gideon.api.settings import RecordCoordinates
from gideon.host.render.api import TURN_READER_ROLE
from gideon.turn import citationprior, finalset
from gideon.turn.citationprior import (
    CITATION_PRIOR_SATURATION,
    CITATION_PRIOR_WEIGHT,
    CitationCount,
    chunk_factors,
    factor,
    read_citation_prior,
)
from gideon.turn.config import OverrideRefusal, effective_config
from gideon.turn.passagevalue import Passage
from gideon.turn.provenance import RequestSpan
from gideon.turn.states import State, TurnFailure

_OWN = sha256(b"fictitious opinion").hexdigest()
_SHARED = sha256(b"fictitious opinion with a shared cite").hexdigest()
_OTHER = sha256(b"fictitious authority").hexdigest()
_ROW = (_OWN, 37, False)
_COURTS = {"fixtureb", "fixturea"}
_DATES = {"2001-02-03", "2000-01-02"}


class CitationFactors(unittest.TestCase):
    def test_logarithmic_lift_stops_below_the_top_tier(self) -> None:
        with self.assertRaises(ValueError):
            factor(-1)
        self.assertEqual(factor(0), 1.0)
        cap = CITATION_PRIOR_SATURATION
        self.assertAlmostEqual(factor(1), 1 + CITATION_PRIOR_WEIGHT * math.log(2) / math.log(1 + cap))
        self.assertLess(factor(1), factor(cap - 1))
        self.assertLess(factor(cap - 1), factor(cap))
        self.assertEqual(factor(cap), 1 + CITATION_PRIOR_WEIGHT)
        self.assertEqual(factor(cap * 100), factor(cap))
        config = effective_config(reranker=True)
        assert not isinstance(config, OverrideRefusal)
        weights = config["hierarchy.weights"]
        self.assertLess(weights["circuit_published"] * factor(cap), weights["scotus"] * factor(0))

    def test_imports_keep_the_driver_in_the_reader(self) -> None:
        for module, allowed in ((finalset, {"gideon"}), (citationprior, {"gideon", "anyio", "psycopg"})):
            assert module.__file__ is not None
            path = Path(module.__file__)
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    for target in absolute_targets(node, path):
                        self.assertIn(target.split(".")[0], sys.stdlib_module_names | allowed)
                        if module is finalset:
                            self.assertFalse(target.startswith("gideon.turn.citationprior"))


class TurnCitationPrior(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        password = Path(self.enterContext(tempfile.TemporaryDirectory())) / "password"
        password.write_text("fictitious-record-password\n", encoding="utf-8")
        self.record = RecordCoordinates("record.example.invalid", 6543, "fictitious-db", TURN_READER_ROLE, password)
        self.connection, self.cursor = record_with_rows(())
        self.connect = AsyncMock(return_value=self.connection)

    async def test_one_scoped_read_keeps_the_seed_and_takes_the_largest_sharing_count(self) -> None:
        self.cursor.fetchall.return_value = [_ROW, (_SHARED, 91, True)]
        ticks = iter((3.0, 3.25))
        result = await read_citation_prior(
            self.record, (_OWN, _OTHER, _SHARED, _OWN), _COURTS, _DATES, connect=self.connect, clock=ticks.__next__,
        )
        self.connect.assert_awaited_once_with(
            host=self.record.host, port=self.record.port, dbname=self.record.database_name,
            user=TURN_READER_ROLE, password=self.record.password_file.read_text(encoding="utf-8").strip(), autocommit=True,
        )
        self.cursor.execute.assert_awaited_once()
        sql, params = self.cursor.execute.await_args.args
        self.assertEqual(params, (sorted(_COURTS), sorted(_DATES), [_OWN, _OTHER, _SHARED]))
        self.assertIn("FROM public.opinions o CROSS JOIN LATERAL", sql)
        self.assertIn("WHERE o.doc_id = ANY(%s)", sql)
        self.assertIn("FROM public.opinions s JOIN public.documents d ON d.doc_id = s.doc_id", sql)
        self.assertIn("s.reporter_cites && o.reporter_cites AND s.cluster_id <> o.cluster_id", sql)
        self.assertIn("s.court = ANY(%s) AND d.source_snapshot = ANY(%s::date[])", sql)
        self.assertNotIn("status", sql)
        self.assertIn("coalesce(max(s.citation_count), 0) AS best", sql)
        self.assertIn("greatest(coalesce(o.citation_count, 0), sharing.best)", sql)
        self.assertIn("sharing.best > coalesce(o.citation_count, 0)", sql)
        self.cursor.fetchall.assert_awaited_once()
        self.connection.close.assert_awaited_once()
        self.assertEqual(result.span, RequestSpan(3.0, 3.25))
        self.assertEqual(result.rows, {_OWN: CitationCount(37, False), _SHARED: CitationCount(91, True)})
        for doc_id in (_OWN, _SHARED, _OTHER):
            self.assertNotIn(doc_id, repr(result))

        passages = tuple(
            Passage(f"fixture-{rank}", rank, "majority", "Fictitious text.", doc_id, "fixture-section", 2)
            for rank, doc_id in enumerate((_OWN, _SHARED, _SHARED, _OTHER), 1)
        )
        factors, counts = chunk_factors(passages, result.rows)
        self.assertEqual(counts, {"read": 3, "counted": 2, "shared": 1})
        self.assertEqual(factors, {
            "fixture-1": factor(37), "fixture-2": factor(91), "fixture-3": factor(91), "fixture-4": 1.0,
        })
        self.assertGreater(factors["fixture-2"], factors["fixture-1"])

    async def test_no_opinion_and_zero_count_both_leave_the_chunk_at_one(self) -> None:
        passage = Passage("fixture", 1, "majority", "Fictitious text.", _OWN, "fixture-section", 2)
        for reply in ([], [(_OWN, 0, False)]):
            with self.subTest(reply=reply):
                self.cursor.fetchall.return_value = reply
                result = await read_citation_prior(self.record, (_OWN,), _COURTS, _DATES, connect=self.connect)
                self.assertEqual(chunk_factors((passage,), result.rows), (
                    {"fixture": 1.0}, {"read": 1, "counted": 0, "shared": 0},
                ))

    def assert_refusal(self, failure: TurnFailure, state: State, status: HTTPStatus) -> None:
        self.assertEqual((failure.state, failure.word, failure.status), (state, "citation_prior", status))
        self.assertEqual(failure.to_body()["error"]["param"], "citation_prior")
        for value in (_OWN, _SHARED, _OTHER):
            self.assertNotIn(value, str(failure.to_body()))

    async def test_unrequested_duplicate_and_malformed_rows_refuse(self) -> None:
        cases = (
            [(_OTHER, 1, False)], [_ROW, _ROW], [_ROW[:2]], [list(_ROW)], None,
            [(1, 1, False)], [(_OWN, -1, False)], [(_OWN, True, False)], [(_OWN, 1.0, False)],
            [(_OWN, None, False)], [(_OWN, 1, 1)], [(_OWN, 1, "true")],
        )
        for reply in cases:
            with self.subTest(reply=reply):
                self.cursor.fetchall.return_value = reply
                self.connection.close.reset_mock()
                with self.assertRaises(TurnFailure) as caught:
                    await read_citation_prior(self.record, (_OWN,), _COURTS, _DATES, connect=self.connect)
                self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID, HTTPStatus.BAD_GATEWAY)
                self.connection.close.assert_awaited_once()

    async def test_connect_execute_and_fetch_errors_omit_driver_details(self) -> None:
        for operation, connected in ((self.connect, False), (self.cursor.execute, True), (self.cursor.fetchall, True)):
            with self.subTest(connected=connected):
                operation.side_effect = OperationalError(_OWN)
                self.connection.close.reset_mock()
                with self.assertRaises(TurnFailure) as caught:
                    await read_citation_prior(self.record, (_OWN,), _COURTS, _DATES, connect=self.connect)
                self.assert_refusal(caught.exception, State.RECORD_UNAVAILABLE, HTTPStatus.SERVICE_UNAVAILABLE)
                self.assertEqual(self.connection.close.await_count, int(connected))
                operation.side_effect = None

    async def test_unreadable_or_empty_password_refuses_before_connect(self) -> None:
        self.record.password_file.write_text(" \n", encoding="utf-8")
        for present in (True, False):
            with self.subTest(present=present):
                if not present:
                    self.record.password_file.unlink()
                with self.assertRaises(TurnFailure) as caught:
                    await read_citation_prior(self.record, (_OWN,), _COURTS, _DATES, connect=self.connect)
                self.assert_refusal(caught.exception, State.RECORD_UNAVAILABLE, HTTPStatus.SERVICE_UNAVAILABLE)
        self.connect.assert_not_awaited()

    async def test_undecodable_row_is_an_invalid_reply(self) -> None:
        self.cursor.fetchall.side_effect = DataError(_SHARED)
        with self.assertRaises(TurnFailure) as caught:
            await read_citation_prior(self.record, (_OWN,), _COURTS, _DATES, connect=self.connect)
        self.assert_refusal(caught.exception, State.RECORD_REPLY_INVALID, HTTPStatus.BAD_GATEWAY)
        self.connection.close.assert_awaited_once()

    async def test_deadline_covers_connect_execute_and_fetch(self) -> None:
        closed_before_cancellation: list[bool] = []

        async def stall(*_args: object, **_kwargs: object) -> None:
            try:
                await asyncio.Future()
            finally:
                closed_before_cancellation.append(self.connection.close.await_count == 1)

        for stage, operation, connected in (
            ("connect", self.connect, False),
            ("execute", self.cursor.execute, True),
            ("fetch", self.cursor.fetchall, True),
        ):
            with self.subTest(stage=stage):
                operation.side_effect = stall
                self.connection.close.reset_mock()
                with self.assertRaises(TurnFailure) as caught:
                    await read_citation_prior(self.record, (_OWN,), _COURTS, _DATES, connect=self.connect, timeout=0)
                self.assert_refusal(caught.exception, State.RETRIEVAL_TIMEOUT, HTTPStatus.GATEWAY_TIMEOUT)
                self.assertEqual(closed_before_cancellation.pop(), connected)
                self.assertEqual(self.connection.close.await_count, int(connected))
                operation.side_effect = None

    async def test_caller_disconnect_closes_before_waiting_for_driver_cancellation(self) -> None:
        reading, closed, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def stall(*_args: object) -> None:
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
            group.start_soon(partial(read_citation_prior, self.record, (_OWN,), _COURTS, _DATES, connect=self.connect))
            await reading.wait()
            group.cancel_scope.cancel()

        self.connection.close.assert_awaited_once()
        self.assertTrue(closed.is_set())
        self.assertTrue(cancelled.is_set())
