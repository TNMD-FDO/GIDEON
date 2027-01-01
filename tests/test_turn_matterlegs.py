"""Per-grant retrieval, reserved seats and filtered passage reads."""

import asyncio
import inspect
import json
import tempfile
import unittest
from collections.abc import Iterator
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx
from test_turn_generation import record_with_rows
from test_turn_legs import LIMIT, MESSAGE, VECTOR, turn_fixture
from test_turn_readycount import ReadyRecord

from gideon.api.settings import RecordCoordinates
from gideon.parse import encoding, textwire
from gideon.turn import matterlegs, matterquery
from gideon.turn.embedder import EmbeddedQuery, EmbeddingSpace
from gideon.turn.fusion import PoolEntry
from gideon.turn.generation import MATTERS_COLLECTION, matters_generation_name
from gideon.turn.matterquery import Tenants
from gideon.turn.passagevalue import MatterPassage
from gideon.turn.provenance import MatterCopies, RequestSpan
from gideon.turn.states import CREDENTIAL_EMPTY, StageWord, State, TurnFailure
from gideon.worker import pdflayout, sheets, upload

SPACE = EmbeddingSpace("fixture-embed", "fixture-repository", "fixture-space", len(VECTOR))
QUERY = EmbeddedQuery(SPACE.repository, (tuple(VECTOR), (0.7, 0.8)))
INDEX = matters_generation_name(SPACE.space_id)
A, B = "fixture-a", "fixture-b"
CHAT = "session:fixture-chat"
BOTH = Tenants.of((B, A))
SINGLE = Tenants.of([A])
USER = "fixture-reader"
SCROLL = f"/collections/{INDEX}/points/scroll"


def _entry(chunk_id: str, pool_rank: int) -> PoolEntry:
    return PoolEntry(chunk_id, pool_rank, 0.0, (), f"cluster-{chunk_id}", False, "matter")


ENTRIES = (_entry("shared", 5), _entry("beta", 9))


def singleton_reply(body: dict[str, Any]) -> dict[str, Any]:
    """Serve one ungrouped fixture chunk per requested name for the ordering cases."""
    buckets = []
    for clause in body["query"]["bool"]["should"]:
        tenant, groups = clause["bool"]["filter"]
        kb = tenant["term"]["kb_id"]
        clusters = []
        for name in groups["terms"]["dupe_cluster"]:
            chunk = "shared" if name == "invented-singleton" else name.removeprefix("hash-")
            source = {"chunk_id": chunk, "doc_id": f"doc-{chunk}", "kb_id": kb, "dupe_cluster": name}
            clusters.append({
                "key": name, "doc_count": 1, "seats": {"buckets": [{"key": chunk, "doc_count": 1}]},
                "members": {"hits": {"hits": [{"_source": source}]}},
            })
        buckets.append({"key": kb, "doc_count": len(clusters), "clusters": {"buckets": clusters}})
    return {"timed_out": False, "_shards": {"failed": 0}, "hits": {"hits": []},
            "aggregations": {"by_kb": {"buckets": buckets}}}


class MatterLegs(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.secret = Path(self.enterContext(tempfile.TemporaryDirectory())) / "secret"
        self.secret.write_text("fixture-private-password", encoding="utf-8")
        self.record = RecordCoordinates("record.example.invalid", 5432, "fixture-db", USER, self.secret)
        self.connection, self.cursor = record_with_rows([(INDEX, MATTERS_COLLECTION, SPACE.space_id, [], None)])
        self.ready = ReadyRecord()
        self.connect = AsyncMock(return_value=self.connection)
        self.requests: list[httpx.Request] = []
        self.replies: dict[str, Any] = {
            "matter_dense": turn_fixture("matter-dense.json"),
            "matter_lexical": turn_fixture("matter-lexical.json"),
            "scroll": {"status": "ok", "result": {"next_page_offset": None, "points": [
                {"payload": {"kb_id": A, "chunk_id": "beta", "dupe_cluster": "hash-beta"}},
            ]}},
            "passages": turn_fixture("matter-passages.json"),
        }
        self.failures: dict[str, httpx.Response | Exception] = {}
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            base_url="https://fixture.example.invalid", transport=httpx.MockTransport(self.respond),
        ))

    async def respond(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content)
        if request.url.path == SCROLL:
            word = "scroll"
        elif request.url.path == f"/collections/{INDEX}/points/query":
            word = "matter_dense"
        elif "collapse" in body:
            word = "passages"
        elif "aggs" in body:
            word = "matter_copies"
        else:
            word = "matter_lexical"
        failure = self.failures.get(word)
        if isinstance(failure, Exception):
            raise failure
        if failure is not None:
            return failure
        if word == "matter_copies":
            reply = self.replies[word] if word in self.replies else singleton_reply(body)
            return httpx.Response(200, json=reply)
        reply = self.replies[word]
        if word not in ("passages", "scroll"):
            kb = (body["filter"]["must"][0]["match"]["any"] if word == "matter_dense"
                  else body["query"]["bool"]["filter"][0]["terms"]["kb_id"])
            if kb in ([B], [CHAT]):
                if word == "matter_dense" and "second_dense" in self.replies:
                    return httpx.Response(200, json=self.replies["second_dense"])
                if word == "matter_lexical" and "second_lexical" in self.replies:
                    return httpx.Response(200, json=self.replies["second_lexical"])
                # A second binding of the shared chunk and another chunk with its content hash.
                reply = json.loads(json.dumps(reply))
                if word == "matter_dense":
                    points = reply["result"]["points"]
                    points[:] = [points[1], points[0], points[2]]
                    for point, chunk in zip(points, ("shared", "copy", "delta"), strict=True):
                        point["payload"].update(kb_id=B, chunk_id=chunk, doc_id=f"doc-{chunk}")
                    points[0]["payload"]["dupe_cluster"] = points[1]["payload"]["dupe_cluster"] = "hash-shared"
                    points[2]["payload"]["dupe_cluster"] = "hash-delta"
                else:
                    reply["hits"]["hits"] = []
        return httpx.Response(200, json=reply)

    def rename_shared_in_a(self, name: str) -> None:
        """Give the shared chunk one name in both of the first grant's stores."""
        for row in (*self.replies["matter_dense"]["result"]["points"], *self.replies["matter_lexical"]["hits"]["hits"]):
            source = row.get("payload", row.get("_source"))
            if source["chunk_id"] == "shared":
                source["dupe_cluster"] = name

    async def test_a_chunk_the_two_stores_name_apart_refuses_before_the_copies_read(self) -> None:
        self.replies["matter_lexical"]["hits"]["hits"][0]["_source"]["dupe_cluster"] = "invented-mid-write"
        with self.assertRaises(TurnFailure) as raised:
            await self.search(tenants=BOTH, collapse=True, reservation=1)
        self.assertEqual((raised.exception.state, raised.exception.word), (State.STORE_REPLY_INVALID, "matter_copies"))
        self.assertEqual(len(self.requests), 4)
        self.ready.connections[-1].close.assert_awaited_once()
        self.requests.clear()
        self.assertTrue((await self.search(tenants=BOTH, collapse=False, reservation=1)).seats)

    async def search(
        self, *, tenants: Tenants = SINGLE, collapse: bool = False, reservation: int = 9,
        rescore: bool = False, embedded: EmbeddedQuery = QUERY, timeout: float = 2, rrf_k: int = 11,
    ) -> matterlegs.MatterSearch:
        def records() -> Iterator[MagicMock]:
            yield self.connection
            yield self.ready.snapshot()[0]

        self.connect.side_effect = records()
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

    async def test_one_binding_is_processing_and_the_other_wins_the_first_seat(self) -> None:
        self.ready.processing.add((A, "doc-shared"))
        self.ready.counts = [(A, 3, 1, 0), (B, 3, 0, 0), (None, 5, 1, 0)]
        result = await self.search(tenants=BOTH, reservation=2)
        self.assertEqual([(seat.chunk_id, seat.kb_ids) for seat in result.seats], [("alpha", (A,)), ("shared", (B,))])
        self.assertEqual(result.counts[A], {"dense": 2, "lexical": 1})
        self.assertEqual(result.counts[B], {"dense": 3, "lexical": 0})
        self.assertEqual(result.provenance(2).documents, {
            A: {"ready": 3, "processing": 1, "failed": 0, "total": 4},
            B: {"ready": 3, "processing": 0, "failed": 0, "total": 3},
        })
        self.assertEqual(result.provenance(2).seats["shared"], (B,))
        self.assertEqual(self.ready.asked, [{(A, "doc-alpha"), (A, "doc-shared"), (A, "doc-last"),
                                             (A, "doc-beta"), (B, "doc-shared"), (B, "doc-copy"), (B, "doc-delta")}])
        self.ready.connections[-1].close.assert_awaited_once()

    async def test_last_chunk_bound_after_the_snapshot_waits_for_the_next_search(self) -> None:
        self.ready.processing.add((A, "doc-last"))
        self.ready.counts = [(key, 0, 1, 0) for key in (A, None)]
        self.replies["matter_dense"]["result"]["points"] = self.replies["matter_dense"]["result"]["points"][-1:]
        self.replies["matter_lexical"]["hits"]["hits"] = []

        async def finish(request: httpx.Request) -> httpx.Response:
            self.assertEqual(self.ready.grants, [A])
            self.ready.connections[-1].close.assert_not_awaited()
            self.ready.processing.clear()
            return await self.respond(request)

        async with httpx.AsyncClient(base_url="https://store.example.invalid", transport=httpx.MockTransport(finish)) as client:
            self.client = client
            result = await self.search()
            self.assertEqual(result.seats, ())
            self.assertEqual(result.counts[A], {"dense": 0, "lexical": 0})
            self.assertEqual(self.ready.asked, [{(A, "doc-last")}])
            self.assertEqual(result.provenance(1).documents[A], {"ready": 0, "processing": 1, "failed": 0, "total": 1})
            self.assertIsNotNone(result.facts)
            self.ready.connections[-1].close.assert_awaited_once()
            self.ready.counts = None
            later = await self.search()
            self.assertEqual([seat.doc_id for seat in later.seats], ["doc-last"])
            self.assertEqual(later.provenance(1).documents[A]["ready"], 1)

    async def test_processing_copy_does_not_inflate_the_seats_group(self) -> None:
        self.ready.processing.add((B, "doc-copy"))
        self.replies["matter_copies"] = turn_fixture("matter-copies.json")
        self.rename_shared_in_a("invented-singleton")
        result = await self.search(tenants=BOTH, collapse=True, reservation=1)
        seat, = result.seats
        self.assertEqual(seat.copies[B], MatterCopies(0, (), 0))
        self.assertEqual(seat.copies[A], MatterCopies(0, (), 0))
        self.assertEqual(self.ready.asked[-1], {(B, "doc-copy")})
        self.assertEqual(result.provenance(1).copies, {seat.chunk_id: seat.copies})
        self.ready.connections[-1].close.assert_awaited_once()

    async def test_a_chat_alone_searches_its_grant_without_document_figures(self) -> None:
        item = "ad" * 32
        self.replies["second_dense"] = {"status": "ok", "result": {"points": []}}
        reply = turn_fixture("matter-lexical.json")
        hits = reply["hits"]["hits"]
        hits[:] = hits[:1]
        hits[0]["_source"].update(kb_id=CHAT, doc_id=item)
        self.replies["second_lexical"] = reply
        result = await self.search(tenants=Tenants.of([CHAT], restriction=(CHAT, (item,))))
        self.assertEqual([seat.doc_id for seat in result.seats], [item])
        self.assertEqual(result.counts, {CHAT: {"dense": 0, "lexical": 1}})
        self.assertIsNone(result.facts)
        self.assertEqual(result.provenance(1).documents, {})
        self.assertEqual(self.ready.grants, [])
        self.assertEqual(self.ready.connections, [])
        self.assertEqual(self.ready.asked, [])
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.connect.await_count, 1)

    async def test_record_failure_closes_the_read_before_any_leg(self) -> None:
        self.ready.error = OSError(MESSAGE)
        with self.assertRaises(TurnFailure) as raised:
            await self.search(tenants=BOTH)
        self.assertEqual((raised.exception.state, raised.exception.word), (State.RECORD_UNAVAILABLE, "ready_count"))
        self.assertEqual(self.requests, [])
        self.assertEqual(len(self.ready.connections), 1)
        self.ready.connections[0].close.assert_awaited_once()
        self.assertNotIn(MESSAGE, repr(raised.exception.to_body()))

    async def test_per_tenant_rrf_shared_chunk_collapse_and_round_robin(self) -> None:
        for collapse, order in (
            (False, ["shared", "copy", "alpha", "delta", "beta", "last"]),
            (True, ["shared", "delta", "alpha", "beta", "last"]),
        ):
            for reservation in (0, 1, 3, 9):
                with self.subTest(collapse=collapse, reservation=reservation):
                    self.requests.clear()
                    result = await self.search(tenants=BOTH, collapse=collapse, reservation=reservation)
                    scroll = collapse and "beta" in order[:reservation]
                    self.assertEqual(len(self.requests), 4 + int(collapse and bool(result.seats)) + int(scroll))
                    self.assertEqual(sum(request.url.path == SCROLL for request in self.requests), int(scroll))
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

    async def test_lexical_only_seat_keeps_its_copies_when_the_dense_name_agrees(self) -> None:
        # The shared chunk ranks in B's dense leg alone and A's lexical leg alone.
        points = self.replies["matter_dense"]["result"]["points"]
        shared = points[1]
        points.clear()
        shared["payload"]["kb_id"] = B
        self.replies["second_dense"] = {"status": "ok", "result": {"points": [shared]}}
        self.replies["matter_lexical"]["hits"]["hits"].pop()
        self.rename_shared_in_a("invented-singleton")
        self.replies["matter_copies"] = turn_fixture("matter-copies.json")
        self.replies["scroll"]["result"]["points"] = [
            {"payload": {"kb_id": A, "chunk_id": "shared", "dupe_cluster": "invented-singleton"}},
        ]
        result = await self.search(tenants=BOTH, collapse=True, reservation=1)
        seat, = result.seats
        self.assertEqual(seat.copies, {A: MatterCopies(0, ()), B: MatterCopies(1, (("copy", "doc-copy"),))})
        self.assertEqual(len(self.requests), 6)
        request = self.requests[-1]
        self.assertEqual((request.method, request.url.path), ("POST", SCROLL))
        self.assertEqual(request.headers["api-key"], self.secret.read_text())
        self.assertEqual(json.loads(request.content), matterquery.seat_names_body({A: {"shared"}}, tenants=BOTH))
        self.assertEqual(result.spans[-2:], (RequestSpan(8, 9), RequestSpan(10, 11)))

    async def test_restricted_chat_checks_the_other_member_and_the_dense_seat_beside_a_whole_matter(self) -> None:
        shared, copy, outside = "cafefeed" * 8, "feedface" * 8, "badc0ffe" * 8
        tenants = Tenants.of((A, CHAT), restriction=(CHAT, (shared, copy)))
        points = self.replies["matter_dense"]["result"]["points"]
        points[:] = [points[1]]
        self.replies["matter_lexical"]["hits"]["hits"].clear()
        self.rename_shared_in_a("invented-singleton")
        self.replies["second_dense"] = {"status": "ok", "result": {"points": []}}
        lexical = turn_fixture("matter-lexical.json")
        hits = lexical["hits"]["hits"]
        hits.pop()
        hits[0]["_source"].update(kb_id=CHAT, doc_id=shared)
        self.replies["second_lexical"] = lexical
        reply = turn_fixture("matter-copies.json")
        self.replies["matter_copies"] = reply
        chat, whole = reply["aggregations"]["by_kb"]["buckets"]
        chat["key"] = CHAT
        members = chat["clusters"]["buckets"][0]["members"]["hits"]["hits"]
        members[0]["_source"].update(kb_id=CHAT, doc_id=copy)
        members[1]["_source"].update(kb_id=CHAT, doc_id=shared)
        whole["clusters"]["buckets"][0]["members"]["hits"]["hits"][0]["_source"]["doc_id"] = shared
        points[0]["payload"]["doc_id"] = shared
        payload = {"kb_id": CHAT, "chunk_id": "shared", "dupe_cluster": "hash-shared", "doc_id": shared}
        self.replies["scroll"]["result"]["points"] = [{"payload": payload}]

        seat, = (await self.search(tenants=tenants, collapse=True)).seats
        self.assertEqual(self.ready.grants, [A])
        self.assertTrue(self.ready.asked)
        self.assertTrue(all(kb == A for batch in self.ready.asked for kb, _ in batch))
        self.assertEqual(seat.copies, {A: MatterCopies(0, ()), CHAT: MatterCopies(1, (("copy", copy),))})
        for label, row, value in (
            ("unconfirmed member", members[0]["_source"], outside),
            ("unconfirmed dense name", payload, outside),
            ("missing dense document", payload, None),
        ):
            with self.subTest(label=label), patch.dict(row, {"doc_id": value}):
                with self.assertRaises(TurnFailure) as raised:
                    await self.search(tenants=tenants, collapse=True)
                self.assertEqual((raised.exception.state, raised.exception.word), (State.STORE_REPLY_INVALID, "matter_copies"))

    async def test_one_scroll_checks_both_tenants_even_when_their_chunks_overlap(self) -> None:
        self.replies["matter_dense"]["result"]["points"].clear()
        self.replies["second_dense"] = {"status": "ok", "result": {"points": []}}
        second = turn_fixture("matter-lexical.json")
        second["hits"]["hits"].pop()
        second["hits"]["hits"][0]["_source"]["kb_id"] = B
        self.replies["second_lexical"] = second
        rows = self.replies["scroll"]["result"]["points"]
        for kb in BOTH.ids:
            rows.append({"payload": {"kb_id": kb, "chunk_id": "shared", "dupe_cluster": "hash-shared"}})
        result = await self.search(tenants=BOTH, collapse=True)
        self.assertEqual([seat.chunk_id for seat in result.seats], ["shared", "beta"])
        scroll, = [request for request in self.requests if request.url.path == SCROLL]
        self.assertEqual(json.loads(scroll.content), matterquery.seat_names_body(
            {A: {"shared", "beta"}, B: {"shared"}}, tenants=BOTH,
        ))

    async def test_either_invalid_copies_reply_cancels_the_other_read_before_returning(self) -> None:
        for fail_scroll in (False, True):
            with self.subTest(fail_scroll=fail_scroll):
                await self.check_copy_cancellation(fail_scroll)

    async def check_copy_cancellation(self, fail_scroll: bool) -> None:
        waiting = asyncio.Event()
        cancelled = asyncio.Event()

        async def overlap(request: httpx.Request) -> httpx.Response:
            scroll = request.url.path == SCROLL
            if not scroll and "aggs" not in json.loads(request.content):
                return await self.respond(request)
            if scroll == fail_scroll:
                await waiting.wait()
                return httpx.Response(200, json={})
            waiting.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
            raise AssertionError("The other store never answered.")

        async with httpx.AsyncClient(base_url="https://store.example.invalid", transport=httpx.MockTransport(overlap)) as client:
            self.client = client
            with self.assertRaises(TurnFailure) as raised:
                await self.search(collapse=True)
            self.assertEqual((raised.exception.state, raised.exception.word), (State.STORE_REPLY_INVALID, "matter_copies"))
            self.assertTrue(cancelled.is_set())

    async def test_dense_seat_names_refuse_stale_missing_extra_duplicate_and_partial_rows(self) -> None:
        reply = self.replies["scroll"]
        result = reply["result"]
        rows = result["points"]
        source = rows[0]["payload"]
        for label, target, key, bad in (
            ("name differs", source, "dupe_cluster", "invented-mid-write"),
            ("foreign tenant", source, "kb_id", "invented-foreign"),
            ("wrong tenant", source, "kb_id", B),
            ("missing", result, "points", []),
            ("extra", result, "points", rows + [{"payload": {**source, "chunk_id": "alpha"}}]),
            ("duplicate", result, "points", rows * 2),
            ("no payload", result, "points", [{}]),
            ("more pages", result, "next_page_offset", 0),
            ("status", reply, "status", "error"),
            ("no points", result, "points", {}),
        ):
            with self.subTest(label=label), patch.dict(target, {key: bad}):
                self.requests.clear()
                with self.assertRaises(TurnFailure) as raised:
                    await self.search(tenants=BOTH, collapse=True)
                self.assertEqual((raised.exception.state, raised.exception.word), (State.STORE_REPLY_INVALID, "matter_copies"))
                self.assertEqual(len(self.requests), 6)

    async def test_shared_seat_covers_the_second_tenants_group_before_its_first_pick(self) -> None:
        # Only the second tenant groups the copy; the first names the shared chunk by its own text.
        self.rename_shared_in_a("invented-singleton")
        shared = self.replies["matter_lexical"]["hits"]["hits"][0]["_source"]
        for collapse, second in ((True, "delta"), (False, "copy")):
            with self.subTest(collapse=collapse):
                result = await self.search(tenants=BOTH, collapse=collapse, reservation=2)
                self.assertEqual([seat.chunk_id for seat in result.seats], ["shared", second])
                first = result.seats[0]
                self.assertEqual(first.dupe_cluster, shared["dupe_cluster"])
                other_name = result.legs[B].dense[0].dupe_cluster
                self.assertNotEqual(other_name, first.dupe_cluster)
                self.assertEqual(first.clusters_by_kb, {A: shared["dupe_cluster"], B: other_name})
                for name in first.clusters_by_kb.values():
                    self.assertNotIn(name, repr(first))

    async def test_copies_use_each_grants_name_for_one_shared_seat_and_add_one_span(self) -> None:
        reply = turn_fixture("matter-copies.json")
        self.replies["matter_copies"] = reply
        self.rename_shared_in_a("invented-singleton")
        result = await self.search(tenants=BOTH, collapse=True, reservation=1)
        shared, = result.seats
        self.assertEqual(shared.copies, {A: MatterCopies(0, ()), B: MatterCopies(1, (("copy", "doc-copy"),))})
        self.assertEqual(result.provenance(1).copies, {shared.chunk_id: shared.copies})
        self.assertEqual(len(self.requests), 5)
        self.assertEqual(len(result.spans), len(self.requests))
        self.assertEqual(result.spans[-1], RequestSpan(8, 9))
        request = self.requests[-1]
        self.assertEqual((request.method, request.url.path), ("POST", f"/{INDEX}/_search"))
        self.assertTrue(request.headers["authorization"].startswith("Basic "))
        self.assertEqual(json.loads(request.content), matterquery.copies_body({
            A: {"invented-singleton": shared.chunk_id}, B: {"hash-shared": shared.chunk_id},
        }, tenants=BOTH))
        for secret in ("doc-copy", "invented-singleton", "hash-shared"):
            self.assertNotIn(secret, repr(shared))
        # A file seated through one grant may also be grouped under this seat's name in the other.
        group = reply["aggregations"]["by_kb"]["buckets"][0]["clusters"]["buckets"][0]
        group["seats"]["buckets"].append({"key": "invented-other-seat", "doc_count": 1})
        again, = (await self.search(tenants=BOTH, collapse=True, reservation=1)).seats
        self.assertEqual(again.copies, shared.copies)

    async def test_one_group_takes_one_seat_and_collapse_off_skips_the_read(self) -> None:
        points = self.replies["matter_dense"]["result"]["points"]
        points[0]["payload"]["dupe_cluster"] = points[1]["payload"]["dupe_cluster"]
        points.pop()
        self.replies["matter_lexical"]["hits"]["hits"].pop()
        grouped = turn_fixture("matter-copies.json")
        buckets = grouped["aggregations"]["by_kb"]["buckets"]
        buckets[:] = [buckets[0]]
        buckets[0]["key"] = A
        rows = buckets[0]["clusters"]["buckets"][0]["members"]["hits"]["hits"]
        for row, point in zip(rows, points, strict=True):
            row["_source"] = point["payload"]
        self.replies["matter_copies"] = grouped
        result = await self.search(collapse=True)
        first, = result.seats
        self.assertEqual(first.chunk_id, "shared")
        self.assertEqual(first.copies, {A: MatterCopies(1, (("alpha", "doc-alpha"),))})
        self.requests.clear()
        ungrouped = await self.search(collapse=False)
        self.assertEqual([seat.chunk_id for seat in ungrouped.seats], ["shared", "alpha"])
        self.assertTrue(all(not seat.copies for seat in ungrouped.seats))
        self.assertEqual(ungrouped.provenance(2).copies, {})
        self.assertEqual(len(self.requests), 2)

    async def test_different_chunks_under_separate_grants_have_no_copies(self) -> None:
        # The two similar chunks now live in disjoint grants, each under its own name.
        self.replies["matter_lexical"]["hits"]["hits"] = []
        points = self.replies["matter_dense"]["result"]["points"]
        first, second = points[:2]
        second["payload"]["kb_id"] = B
        points[:] = [first]
        self.replies["second_dense"] = {"status": "ok", "result": {"points": [second]}}
        result = await self.search(tenants=BOTH, collapse=True)
        self.assertEqual([(seat.chunk_id, seat.kb_ids) for seat in result.seats], [("alpha", (A,)), ("shared", (B,))])
        self.assertEqual([seat.copies for seat in result.seats], [{A: MatterCopies(0, ())}, {B: MatterCopies(0, ())}])

    async def test_a_large_group_checks_the_seat_outside_the_bounded_member_list(self) -> None:
        reply = turn_fixture("matter-copies.json")
        self.replies["matter_copies"] = reply
        self.rename_shared_in_a("invented-singleton")
        tenant = reply["aggregations"]["by_kb"]["buckets"][0]
        cluster = tenant["clusters"]["buckets"][0]
        total = matterquery.COPY_LIMIT + 4
        tenant["doc_count"] = cluster["doc_count"] = total
        rows = cluster["members"]["hits"]["hits"]
        source = rows[0]["_source"]
        rows[:] = [{"_source": {**source, "chunk_id": f"invented-{i}", "doc_id": f"doc-{i}"}}
                   for i in range(matterquery.COPY_LIMIT + 1)]
        result = await self.search(tenants=BOTH, collapse=True, reservation=1)
        copies = result.seats[0].copies[B]
        self.assertEqual(copies.count, total - 1)
        self.assertEqual(copies.unchecked, total - 1 - len(copies.members))
        self.assertEqual(copies.members, tuple((f"invented-{i}", f"doc-{i}") for i in range(matterquery.COPY_LIMIT)))
        self.ready.processing.add((B, copies.members[0][1]))
        filtered = await self.search(tenants=BOTH, collapse=True, reservation=1)
        actual = filtered.seats[0].copies[B]
        self.assertEqual(actual.members, copies.members[1:])
        self.assertEqual(actual.count, copies.count - 1)
        self.assertEqual(actual.unchecked, copies.unchecked)
        self.assertEqual(actual.count, len(actual.members) + actual.unchecked)
        cluster["seats"]["buckets"].clear()
        await self.invalid_copies()

    async def invalid_copies(self) -> None:
        self.requests.clear()
        with self.assertRaises(TurnFailure) as raised:
            await self.search(tenants=BOTH, collapse=True, reservation=1)
        self.assertEqual((raised.exception.state, raised.exception.word), (State.STORE_REPLY_INVALID, "matter_copies"))
        self.assertEqual(len(self.requests), 5)

    async def test_copies_refuse_partial_foreign_stale_and_malformed_groups(self) -> None:
        self.rename_shared_in_a("invented-singleton")
        reply = turn_fixture("matter-copies.json")
        tenants = reply["aggregations"]["by_kb"]["buckets"]
        tenant = tenants[0]
        groups = tenant["clusters"]["buckets"]
        group = groups[0]
        seats = group["seats"]["buckets"]
        members = group["members"]["hits"]["hits"]
        source = members[0]["_source"]
        self.replies["matter_copies"] = reply
        for aggregation in (reply["aggregations"]["by_kb"], tenant["clusters"], group["seats"]):
            for key in ("sum_other_doc_count", "doc_count_error_upper_bound"):
                with self.subTest(partial=key), patch.dict(aggregation, {key: 1}):
                    await self.invalid_copies()
        for label, target, key, bad in (
            ("timeout", reply, "timed_out", True), ("failed", reply["_shards"], "failed", 1),
            ("absent aggregations", reply, "aggregations", None), ("missing tenant", reply["aggregations"]["by_kb"], "buckets", tenants[:1]),
            ("foreign tenant", tenant, "key", "invented-foreign"), ("duplicate tenant", tenant, "key", A),
            ("wrong name", group, "key", "invented-singleton"), ("missing group", tenant["clusters"], "buckets", []),
            ("duplicate group", tenant["clusters"], "buckets", groups * 2), ("fraction", group, "doc_count", 1.5),
            ("boolean", group, "doc_count", True), ("no members", group, "doc_count", 0),
            ("wrong sum", tenant, "doc_count", tenant["doc_count"] + 1),
            ("seat missing", group["seats"], "buckets", []), ("other seat", seats[0], "key", "copy"),
            ("seat repeated", seats[0], "doc_count", 2), ("missing list", group, "members", {}),
            ("short list", group["members"]["hits"], "hits", members[:1]),
            ("duplicate hit", group["members"]["hits"], "hits", [members[0], members[0]]),
            ("foreign member", source, "kb_id", "invented-foreign"), ("wrong grant", source, "kb_id", A),
            ("wrong group", source, "dupe_cluster", "invented-singleton"), ("missing chunk", source, "chunk_id", ""),
            ("missing document", source, "doc_id", None), ("wrong seat document", members[1]["_source"], "doc_id", "other"),
            ("seat absent from complete list", members[1]["_source"], "chunk_id", "other"),
        ):
            with self.subTest(label=label), patch.dict(target, {key: bad}):
                await self.invalid_copies()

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
        for collapse in (False, True):
            self.requests.clear()
            result = await self.search(collapse=collapse)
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
        for word in ("matter_dense", "matter_lexical", "passages", "matter_copies", "scroll"):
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
                            await self.search(collapse=word in ("matter_copies", "scroll"))
                    error = raised.exception
                    expected = "matter_copies" if word == "scroll" else word
                    self.assertEqual((error.state, error.word, error.cause), (state, expected, cause))
                    self.assertNotIn(MESSAGE, repr(error))
                    self.assertEqual(len(self.requests), {"passages": 1, "matter_copies": 4, "scroll": 4}.get(word, 2))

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
        note = self.secret.with_name("note")
        note.write_bytes(textwire.write_text(encoding.settle(b"Invented note.")))
        sections = upload._text_output(note, None, Mock(), Mock())[1]
        self.assertEqual(matterlegs.UPLOAD_SECTION_TYPES, {
            *sheets.UPLOAD_SECTION_TYPES, *(s.section_type for s in sections), *pdflayout.PDF_SECTION_TYPES,
        })

    def test_entries_require_a_keyword_only_tenant_set(self) -> None:
        for entry in (matterlegs.search, matterlegs.fetch, matterlegs.fetch_by_id):
            parameter = inspect.signature(entry).parameters["tenants"]
            self.assertIs(parameter.kind, inspect.Parameter.KEYWORD_ONLY)
            self.assertIs(parameter.default, inspect.Parameter.empty)
