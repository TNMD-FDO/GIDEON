"""Per-grant retrieval, reserved seats and filtered passage reads."""

import asyncio
import inspect
import json
import tempfile
import unittest
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import httpx
from test_turn_generation import record_with_rows
from test_turn_legs import LIMIT, MESSAGE, VECTOR, turn_fixture

from gideon.api.settings import RecordCoordinates
from gideon.turn import matterlegs, matterquery
from gideon.turn.embedder import EmbeddedQuery, EmbeddingSpace
from gideon.turn.fusion import PoolEntry
from gideon.turn.generation import MATTERS_COLLECTION, matters_generation_name
from gideon.turn.matterquery import Tenants
from gideon.turn.passagevalue import MatterPassage
from gideon.turn.states import CREDENTIAL_EMPTY, StageWord, State, TurnFailure
from gideon.worker import pdflayout, sheets, upload

SPACE = EmbeddingSpace("fixture-embed", "fixture-repository", "fixture-space", len(VECTOR))
QUERY = EmbeddedQuery(SPACE.repository, (tuple(VECTOR), (0.7, 0.8)))
INDEX = matters_generation_name(SPACE.space_id)
A, B = "fixture-a", "fixture-b"
BOTH = Tenants.of((B, A))
SINGLE = Tenants.of([A])
USER = "fixture-reader"


def _entry(chunk_id: str, pool_rank: int) -> PoolEntry:
    return PoolEntry(chunk_id, pool_rank, 0.0, (), f"cluster-{chunk_id}", False, "matter")


ENTRIES = (_entry("shared", 5), _entry("beta", 9))


class MatterLegs(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.secret = Path(self.enterContext(tempfile.TemporaryDirectory())) / "secret"
        self.secret.write_text("fixture-private-password", encoding="utf-8")
        self.record = RecordCoordinates("record.example.invalid", 5432, "fixture-db", USER, self.secret)
        self.connection, self.cursor = record_with_rows([(INDEX, MATTERS_COLLECTION, SPACE.space_id, [], None)])
        self.connect = AsyncMock(return_value=self.connection)
        self.requests: list[httpx.Request] = []
        self.replies: dict[str, Any] = {
            "matter_dense": turn_fixture("matter-dense.json"),
            "matter_lexical": turn_fixture("matter-lexical.json"),
            "passages": turn_fixture("matter-passages.json"),
        }
        self.failures: dict[str, httpx.Response | Exception] = {}
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            base_url="https://fixture.example.invalid", transport=httpx.MockTransport(self.respond),
        ))

    async def respond(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content)
        if "query" in body and "filter" in body:
            word = "matter_dense"
        elif "collapse" in body:
            word = "passages"
        else:
            word = "matter_lexical"
        failure = self.failures.get(word)
        if isinstance(failure, Exception):
            raise failure
        if failure is not None:
            return failure
        reply = self.replies[word]
        if word != "passages":
            kb = (body["filter"]["must"][0]["match"]["any"] if word == "matter_dense"
                  else body["query"]["bool"]["filter"][0]["terms"]["kb_id"])
            if kb == [B]:
                # A second binding of the shared chunk and another chunk with its content hash.
                reply = json.loads(json.dumps(reply))
                if word == "matter_dense":
                    points = reply["result"]["points"]
                    points[:] = [points[1], points[0], points[2]]
                    for point, chunk in zip(points, ("shared", "copy", "delta"), strict=True):
                        point["payload"].update(kb_id=B, chunk_id=chunk, doc_id=f"doc-{chunk}")
                    points[1]["payload"]["dupe_cluster"] = "hash-shared"
                    points[2]["payload"]["dupe_cluster"] = "hash-delta"
                else:
                    reply["hits"]["hits"] = []
        return httpx.Response(200, json=reply)

    async def search(
        self, *, tenants: Tenants = SINGLE, collapse: bool = False, reservation: int = 9,
        rescore: bool = False, embedded: EmbeddedQuery = QUERY, timeout: float = 2, rrf_k: int = 11,
    ) -> matterlegs.MatterSearch:
        return await matterlegs.search(
            self.client, self.client, self.record, dense_key_file=self.secret, lexical_user=USER,
            lexical_password_file=self.secret, tenants=tenants, message=MESSAGE, embedded=embedded, space=SPACE,
            leg_limit=LIMIT, rrf_k=rrf_k, rescore=rescore, oversampling=2.5, collapse=collapse, reservation=reservation,
            clock=iter(range(20)).__next__, connect=self.connect, dense_timeout=timeout, lexical_timeout=timeout,
        )

    async def fetch(self, *, word: StageWord = "passages", tenants: Tenants = BOTH) -> dict[str, MatterPassage]:
        return await matterlegs.fetch(self.client, USER, self.secret, INDEX, ENTRIES, word=word, tenants=tenants)

    async def test_one_pair_per_grant_overlaps_and_uses_the_original_message_and_vector(self) -> None:
        arrived = asyncio.Event()

        async def together(request: httpx.Request) -> httpx.Response:
            response = await self.respond(request)
            if len(self.requests) == 4:
                arrived.set()
            await arrived.wait()
            return response

        for rescore in (False, True):
            self.requests.clear()
            arrived.clear()
            async with httpx.AsyncClient(base_url="https://store.example.invalid", transport=httpx.MockTransport(together)) as client:
                self.client = client
                result = await self.search(tenants=BOTH, rescore=rescore)
            self.assertEqual(result.generation.gen_id, INDEX)
            self.assertEqual([span.start for span in result.spans], list(range(4)))
            self.assertEqual(sorted(span.end for span in result.spans), list(range(4, 8)))
            self.assertEqual(len(self.requests), 4)
            for tenant, dense, lexical in zip(BOTH.singles(), self.requests[::2], self.requests[1::2], strict=True):
                self.assertEqual((dense.method, dense.url.path), ("POST", f"/collections/{INDEX}/points/query"))
                self.assertEqual(dense.headers["api-key"], self.secret.read_text(encoding="utf-8"))
                expected = matterquery.dense_body(VECTOR, LIMIT, tenants=tenant)
                if rescore:
                    expected["params"] = {"quantization": {"rescore": True, "oversampling": 2.5}}
                self.assertEqual(json.loads(dense.content), expected)
                self.assertEqual((lexical.method, lexical.url.path), ("POST", f"/{INDEX}/_search"))
                self.assertTrue(lexical.headers["authorization"].startswith("Basic "))
                self.assertEqual(json.loads(lexical.content), matterquery.lexical_body(MESSAGE, LIMIT, tenants=tenant))

    async def test_per_tenant_rrf_shared_chunk_collapse_and_round_robin(self) -> None:
        for collapse, order in (
            (False, ["shared", "copy", "alpha", "delta", "beta", "last"]),
            (True, ["shared", "delta", "alpha", "beta", "last"]),
        ):
            for reservation in (0, 1, 3, 9):
                with self.subTest(collapse=collapse, reservation=reservation):
                    result = await self.search(tenants=BOTH, collapse=collapse, reservation=reservation)
                    self.assertEqual(result.counts, {A: {"dense": 3, "lexical": 2}, B: {"dense": 3, "lexical": 0}})
                    self.assertEqual([seat.chunk_id for seat in result.seats], order[:reservation])
                    self.assertEqual([seat.matter_rank for seat in result.seats], list(range(1, len(result.seats) + 1)))
                    self.assertEqual([(hit.chunk_id, hit.rank) for hit in result.legs[A].lexical], [("shared", 1), ("beta", 2)])
                    if result.seats:
                        first = result.seats[0]
                        self.assertEqual(first.kb_ids, BOTH.ids)
                        self.assertEqual((first.doc_id, first.section_type, first.dupe_cluster),
                                         ("doc-shared", "heading", "hash-shared"))
                    for private in (MESSAGE, "heading", "hash-shared", self.secret.read_text()):
                        self.assertNotIn(private, repr(result))

    async def test_rrf_k_decides_when_two_lower_ranks_beat_a_first_place(self) -> None:
        hits = self.replies["matter_lexical"]["hits"]["hits"]
        hits.reverse()
        hits.insert(1, {"_source": {**hits[0]["_source"], "chunk_id": "extra"}})
        dense = self.replies["matter_dense"]["result"]["points"]
        dense[1], dense[2] = dense[2], dense[1]
        # The shared chunk now ranks third in both legs.
        for k, first in ((1, "alpha"), (11, "shared")):
            with self.subTest(k=k):
                result = await self.search(rrf_k=k, reservation=1)
                self.assertEqual(result.seats[0].chunk_id, first)

    async def test_empty_indexes_return_no_seats_and_start_no_other_read(self) -> None:
        self.replies["matter_dense"]["result"]["points"] = []
        self.replies["matter_lexical"]["hits"]["hits"] = []
        result = await self.search()
        self.assertEqual(result.seats, ())
        self.assertEqual(result.counts, {A: {"dense": 0, "lexical": 0}})
        self.assertEqual(len(self.requests), 2)

    async def test_record_and_space_refusals_precede_every_store_request(self) -> None:
        self.cursor.fetchall.return_value = []
        with self.assertRaises(TurnFailure) as raised:
            await self.search()
        self.assertEqual((raised.exception.state, raised.exception.word), ("no_live_generation", None))
        for reason, space, embedded in (
            ("generation", "different-fixture", QUERY),
            ("repository", SPACE.space_id, replace(QUERY, repository="other-fixture")),
            ("width", SPACE.space_id, replace(QUERY, vectors=((0.1,),))),
            ("listing", SPACE.space_id, replace(QUERY, repository=None)),
        ):
            self.cursor.fetchall.return_value = [(matters_generation_name(space), MATTERS_COLLECTION, space, [], None)]
            with self.subTest(reason=reason), self.assertRaises(TurnFailure) as raised:
                await self.search(embedded=embedded)
            self.assertEqual((raised.exception.state, raised.exception.word), ("embedder_outside_space", reason))
        self.assertFalse(self.requests)

    async def test_each_search_leg_refuses_an_unconfirmed_document_under_the_right_tenant(self) -> None:
        allowed = "cafefeed" * 8
        tenants = Tenants.of((A,), restriction=(A, (allowed,)))
        dense = [row["payload"] for row in self.replies["matter_dense"]["result"]["points"]]
        lexical = [row["_source"] for row in self.replies["matter_lexical"]["hits"]["hits"]]
        for source in (*dense, *lexical):
            source["doc_id"] = allowed
        result = await self.search(tenants=tenants)
        self.assertTrue(result.seats)
        for leg, rows in (("matter_dense", dense), ("matter_lexical", lexical)):
            rows[-1]["doc_id"] = "badc0ffe" * 8
            with self.subTest(leg=leg), self.assertRaises(TurnFailure) as raised:
                await self.search(tenants=tenants)
            self.assertEqual((raised.exception.state, raised.exception.word), (State.STORE_REPLY_INVALID, leg))
            rows[-1]["doc_id"] = allowed

    async def test_fetch_checks_the_document_only_under_its_restricted_grant_at_both_stages(self) -> None:
        allowed = "cafefeed" * 8
        tenants = Tenants.of((A, B), restriction=(A, (allowed,)))
        first, second = self.replies["passages"]["hits"]["hits"]
        first["_source"]["doc_id"] = allowed
        second["_source"]["doc_id"] = "badc0ffe" * 8
        self.assertEqual(set(await self.fetch(tenants=tenants)), {entry.chunk_id for entry in ENTRIES})
        first["_source"]["doc_id"] = second["_source"]["doc_id"]
        for word in ("passages", "rerank"):
            with self.subTest(word=word), self.assertRaises(TurnFailure) as raised:
                await self.fetch(tenants=tenants, word=word)
            self.assertEqual((raised.exception.state, raised.exception.word), (State.STORE_REPLY_INVALID, word))

    async def test_leg_replies_require_complete_fields_unique_chunks_and_the_single_grant(self) -> None:
        for leg in ("matter_dense", "matter_lexical"):
            reply = self.replies[leg]
            dense = leg == "matter_dense"
            rows = reply["result"]["points"] if dense else reply["hits"]["hits"]
            key = "payload" if dense else "_source"
            fields = rows[0][key]
            for name in matterquery.FIELDS:
                with self.subTest(leg=leg, missing=name):
                    rows[0][key] = {k: v for k, v in fields.items() if k != name}
                    await self.invalid_leg(leg)
            for name, bad in (("kb_id", B), ("chunk_id", ""), ("doc_id", []), ("section_type", []),
                              ("dupe_cluster", None), ("boilerplate", 1)):
                with self.subTest(leg=leg, field=name):
                    rows[0][key] = {**fields, name: bad}
                    await self.invalid_leg(leg)
            rows[0][key] = fields
            rows.append(rows[0])
            await self.invalid_leg(leg)
            rows.pop()
            bad_envelopes = [None, {}, {**reply, "result": {"groups": []}, "hits": {}}]
            if dense:
                bad_envelopes.append({**reply, "status": "error"})
            else:
                bad_envelopes.extend([{**reply, "timed_out": True}, {**reply, "_shards": {"failed": 1}}])
            for bad_reply in bad_envelopes:
                self.replies[leg] = bad_reply
                await self.invalid_leg(leg)
            self.replies[leg] = reply

    async def invalid_leg(self, leg: str) -> None:
        with self.assertRaises(TurnFailure) as raised:
            await self.search(tenants=BOTH)
        self.assertEqual((raised.exception.state, raised.exception.word), ("store_reply_invalid", leg))

    async def test_each_store_failure_aborts_without_retry_and_keeps_only_the_cause(self) -> None:
        for word in ("matter_dense", "matter_lexical", "passages"):
            for failure, state, cause in (
                (httpx.Response(404), State.NO_LIVE_GENERATION, None),
                (httpx.Response(503, text=MESSAGE), State.STORE_UNAVAILABLE, "503"),
                (httpx.Response(200, text=MESSAGE), State.STORE_REPLY_INVALID, None),
                (httpx.ReadTimeout(MESSAGE), State.RETRIEVAL_TIMEOUT, None),
                (httpx.ConnectError(MESSAGE), State.STORE_UNAVAILABLE, "ConnectError"),
            ):
                with self.subTest(word=word, state=state):
                    self.requests.clear()
                    self.failures = {word: failure}
                    with self.assertRaises(TurnFailure) as raised:
                        if word == "passages":
                            await self.fetch()
                        else:
                            await self.search()
                    error = raised.exception
                    self.assertEqual((error.state, error.word, error.cause), (state, word, cause))
                    self.assertNotIn(MESSAGE, repr(error))
                    self.assertEqual(len(self.requests), 1 if word == "passages" else 2)

    async def test_deadline_cancels_outstanding_requests_before_returning(self) -> None:
        completed: list[str] = []

        async def stall(request: httpx.Request) -> httpx.Response:
            try:
                await asyncio.Future()
            finally:
                completed.append(request.url.path)
            raise AssertionError("A stalled store unexpectedly resumed.")

        async with httpx.AsyncClient(base_url="https://store.example.invalid", transport=httpx.MockTransport(stall)) as client:
            self.client = client
            with self.assertRaises(TurnFailure) as raised:
                await self.search(tenants=BOTH, timeout=0)
            self.assertEqual(raised.exception.state, State.RETRIEVAL_TIMEOUT)
            self.assertIn(raised.exception.word, ("matter_dense", "matter_lexical"))
            self.assertEqual(len(completed), 4)

    async def test_empty_store_secret_refuses_without_transmission(self) -> None:
        self.secret.write_text(" ", encoding="utf-8")
        with self.assertRaises(TurnFailure) as raised:
            await self.fetch(word="rerank")
        error = raised.exception
        self.assertEqual((error.state, error.word, error.cause), (State.STORE_UNAVAILABLE, "rerank", CREDENTIAL_EMPTY))
        self.assertFalse(self.requests)

    async def test_a_value_not_built_as_tenants_is_refused_before_the_record_or_stores(self) -> None:
        for value in (None, A, BOTH.ids):
            with self.subTest(value=value), self.assertRaises(matterquery.TenantsRefused):
                await self.search(tenants=cast(Tenants, value))
            with self.assertRaises(matterquery.TenantsRefused):
                await self.fetch(tenants=cast(Tenants, value))
            with self.assertRaises(matterquery.TenantsRefused):
                await matterlegs.fetch_by_id(self.client, USER, self.secret, INDEX, [], tenants=cast(Tenants, value))
        self.connect.assert_not_called()
        self.assertFalse(self.requests)

    async def test_passages_filter_every_grant_and_only_the_selected_chunks(self) -> None:
        found = await self.fetch()
        request, = self.requests
        self.assertEqual((request.method, request.url.path), ("POST", f"/{INDEX}/_search"))
        self.assertEqual(json.loads(request.content), matterquery.passages_body([e.chunk_id for e in ENTRIES], tenants=BOTH))
        for row in self.replies["passages"]["hits"]["hits"]:
            source = row["_source"]
            chunk = source["chunk_id"]
            self.assertEqual(found[chunk], MatterPassage(
                chunk, next(e.pool_rank for e in ENTRIES if e.chunk_id == chunk), source["section_type"],
                source["text"], source["doc_id"], source["token_count"],
            ))
            self.assertNotIn(source["text"], repr(found))
        self.assertEqual(await matterlegs.fetch(self.client, USER, self.secret, INDEX, [], tenants=BOTH), {})
        self.assertEqual(len(self.requests), 1)

    async def test_passages_refuse_partial_foreign_and_malformed_sources_under_both_stages(self) -> None:
        reply = self.replies["passages"]
        rows = reply["hits"]["hits"]
        fields = rows[0]["_source"]
        invalid = [{k: v for k, v in fields.items() if k != name} for name in fields]
        invalid.extend({**fields, key: value} for key, value in (
            ("kb_id", "fixture-outside"), ("section_type", "fixture-opinion"), ("section_type", []),
            ("chunk_id", "extra"), ("token_count", True), ("token_count", 0), ("text", ""), ("doc_id", None),
        ))
        for word in ("rerank", "passages"):
            for source in invalid:
                rows[0]["_source"] = source
                with self.subTest(word=word, source=source), self.assertRaises(TurnFailure) as raised:
                    await self.fetch(word=word)
                self.assertEqual((raised.exception.state, raised.exception.word), ("store_reply_invalid", word))
            rows[0]["_source"] = fields
            for incomplete in ([], rows[:1], [rows[0], rows[0]], [{"_id": "beta"}, rows[1]]):
                reply["hits"]["hits"] = incomplete
                with self.subTest(word=word, rows=incomplete), self.assertRaises(TurnFailure) as raised:
                    await self.fetch(word=word)
                self.assertEqual((raised.exception.state, raised.exception.word), ("store_reply_invalid", word))

    async def test_carry_search_accepts_missing_chunks_and_keeps_metadata_private(self) -> None:
        rows = self.replies["passages"]["hits"]["hits"]
        source = rows[0]["_source"]
        source.update(dupe_cluster="fixture-private-hash", boilerplate=True)
        ids = [entry.chunk_id for entry in ENTRIES]
        self.replies["passages"]["hits"]["hits"] = rows[:1]
        read = partial(matterlegs.fetch_by_id, self.client, USER, self.secret, INDEX, tenants=BOTH)
        self.assertEqual(await read([]), {})
        self.assertFalse(self.requests)
        found = await read(ids)
        request, = self.requests
        self.assertEqual((request.method, request.url.path), ("POST", f"/{INDEX}/_search"))
        self.assertEqual(json.loads(request.content), matterquery.carry_body(ids, tenants=BOTH))
        chunk = source["chunk_id"]
        self.assertEqual(set(found), {chunk})
        value = found[chunk]
        self.assertEqual(value.passage, MatterPassage(
            chunk, 0, source["section_type"], source["text"], source["doc_id"], source["token_count"],
        ))
        self.assertEqual(value.dupe_cluster, source["dupe_cluster"])
        self.assertIs(value.boilerplate, source["boilerplate"])
        for private in (source["text"], source["dupe_cluster"], source["kb_id"]):
            self.assertNotIn(private, repr(found))
        self.replies["passages"]["hits"]["hits"] = []
        self.assertEqual(await read(ids), {})

    async def test_carry_refuses_foreign_duplicate_and_malformed_chunks(self) -> None:
        reply = self.replies["passages"]
        source = dict(reply["hits"]["hits"][0]["_source"], dupe_cluster="fixture-cluster", boilerplate=False)
        invalid = [{k: v for k, v in source.items() if k != name} for name in source]
        invalid.extend({**source, key: value} for key, value in (
            ("kb_id", "fixture-foreign"), ("chunk_id", "unasked"), ("section_type", "opinion"),
            ("token_count", True), ("token_count", 0), ("text", ""), ("doc_id", None),
            ("dupe_cluster", ""), ("dupe_cluster", 1), ("boilerplate", 0),
        ))
        row = {"_source": source}
        for rows in ([row, row], [{}], *([{"_source": bad}] for bad in invalid)):
            reply["hits"]["hits"] = rows
            with self.subTest(rows=rows), self.assertRaises(TurnFailure) as caught:
                await matterlegs.fetch_by_id(self.client, USER, self.secret, INDEX, [source["chunk_id"]], tenants=BOTH)
            self.assertEqual((caught.exception.state, caught.exception.word), (State.STORE_REPLY_INVALID, "carry"))

    def test_section_vocabulary_matches_both_upload_builders(self) -> None:
        _, sections, _, _, _ = upload._text_output(self.secret, None, Mock(), Mock())
        self.assertEqual(matterlegs.UPLOAD_SECTION_TYPES, {
            *sheets.UPLOAD_SECTION_TYPES, *(s.section_type for s in sections), *pdflayout.PDF_SECTION_TYPES,
        })

    def test_entries_require_a_keyword_only_tenant_set(self) -> None:
        for entry in (matterlegs.search, matterlegs.fetch, matterlegs.fetch_by_id):
            parameter = inspect.signature(entry).parameters["tenants"]
            self.assertIs(parameter.kind, inspect.Parameter.KEYWORD_ONLY)
            self.assertIs(parameter.default, inspect.Parameter.empty)
