"""Exact-object multi-search requests, replies, and refusals."""

import asyncio
import base64
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import httpx
from test_turn_legs import invalid_court_metadata, turn_fixture

from gideon.extraction import ExactObject
from gideon.turn import lexical, objectleg
from gideon.turn.config import RETRIEVAL_CONFIG
from gideon.turn.fusion import LegHit
from gideon.turn.objects import TurnExtraction, TurnObject, add_captions, object_leg
from gideon.turn.provenance import RequestSpan
from gideon.turn.states import CREDENTIAL_EMPTY, State, TurnFailure

TYPED = "444 U. S. 987"
INDEXED = "444 U.S. 987"
MESSAGE = f"{TYPED}; {TYPED}; {INDEXED}"
INDEX = "fixture-generation"
USER = "fixture-reader"
RESERVATION = 3


def invalid_msearch_replies(reply: dict[str, Any]) -> dict[str, dict[str, object]]:
    """Corrupt a complete reply so the client must refuse the whole search."""

    held, citing = reply["responses"]
    invalid_items = {
        "short": [held],
        "long": [held, citing, held],
        "error": [held, {**citing, "error": "fixture diagnostic"}],
        "status": [held, {**citing, "status": 503}],
        "missing status": [held, {key: value for key, value in citing.items() if key != "status"}],
        "timeout": [held, {**citing, "timed_out": True}],
        "shard": [held, {**citing, "_shards": {**citing["_shards"], "failed": 1}}],
        "hit": [held, {**citing, "hits": {"hits": [False]}}],
    }
    return {label: {**reply, "responses": items} for label, items in invalid_items.items()}


class ObjectLeg(unittest.TestCase):
    def setUp(self) -> None:
        self.secret = Path(self.enterContext(tempfile.TemporaryDirectory())) / "secret"
        self.secret.write_text("fixture-store-secret", encoding="utf-8")
        self.cite = TurnObject(0, ExactObject("case_cite", 0, len(TYPED), TYPED), INDEXED)
        self.searches = object_leg(self.cite.exact, INDEXED, MESSAGE)
        self.reply = turn_fixture("objects-msearch.json")
        cap = RETRIEVAL_CONFIG["exact_object_cap"]
        assert isinstance(cap, int)
        self.cap = cap

    def search(
        self, transport: httpx.MockTransport, *, objects: tuple[TurnObject, ...] | None = None,
        message: str = MESSAGE, timeout: float = objectleg.OBJECT_LEG_TIMEOUT_SECONDS,
    ) -> objectleg.ObjectLegResult:
        async def run() -> objectleg.ObjectLegResult:
            async with httpx.AsyncClient(base_url="http://store.example.invalid", transport=transport) as client:
                return await objectleg.search(
                    client, USER, self.secret, INDEX, message, (self.cite,) if objects is None else objects,
                    RESERVATION, self.cap, collapse=True, clock=iter((4.0, 5.5)).__next__, timeout=timeout,
                )
        return asyncio.run(run())

    def test_body_sends_each_spelling_as_a_filter_and_the_message_as_optional(self) -> None:
        for collapse, indexed in ((True, INDEXED), (False, None)):
            with self.subTest(collapse=collapse):
                searches = object_leg(self.cite.exact, indexed, MESSAGE)
                body = objectleg.query_body(searches, MESSAGE, RESERVATION, collapse=collapse)
                self.assertTrue(body.endswith(b"\n"))
                head_held, held, head_citing, citing = map(json.loads, body.splitlines())
                self.assertEqual((head_held, head_citing), ({}, {}))
                self.assertEqual(objectleg.query_body(searches, MESSAGE, RESERVATION, collapse=collapse, courts=None), body)
                for search, clauses in (
                    (held, [{"match_phrase": {"caption": value}} for value in searches[0].values]),
                    (citing, [
                        {"term": {"cites": {"value": value, "case_insensitive": True}}}
                        for value in searches[1].values
                    ]),
                ):
                    clause = {"bool": {"should": clauses}} if indexed else clauses[0]
                    self.assertEqual(search, {
                        "query": {"bool": {"filter": [clause], "should": [{"match": {"text": MESSAGE}}]}},
                        "sort": [{"_score": "desc"}, {"doc_id": "asc"}, {"ordinal": "asc"}],
                        "size": RESERVATION,
                        "_source": lexical.query_body(MESSAGE, RESERVATION, collapse=collapse)["_source"],
                        **({"collapse": {"field": "dupe_cluster"}} if collapse else {}),
                    })
                courts = ("fx-court-b", "fx-court-a")
                scoped = objectleg.query_body(searches, MESSAGE, RESERVATION, collapse=collapse, courts=courts)
                for search in (held, citing):
                    search["query"]["bool"]["filter"].append({"terms": {"court": sorted(courts)}})
                self.assertEqual(list(map(json.loads, scoped.splitlines())), [head_held, held, head_citing, citing])

    def test_a_request_past_its_byte_bound_is_refused_before_it_grows(self) -> None:
        whole = objectleg.query_body(self.searches, MESSAGE, RESERVATION, collapse=True)
        self.assertEqual(
            objectleg.query_body(self.searches, MESSAGE, RESERVATION, collapse=True, max_bytes=len(whole)), whole,
        )
        with self.assertRaises(TurnFailure) as raised:
            objectleg.query_body(self.searches, MESSAGE, RESERVATION, collapse=True, max_bytes=len(whole) - 1)
        self.assertEqual((raised.exception.state, raised.exception.word), (State.INVALID_REQUEST, "message"))
        self.assertNotIn(TYPED, json.dumps(raised.exception.to_body()))

    def test_parser_keeps_zero_score_and_store_order_for_each_search(self) -> None:
        for reply in (self.reply, turn_fixture("objects-msearch-empty.json")):
            with self.subTest(reply=reply):
                results = objectleg.parse_reply(reply, self.searches)
                self.assertEqual(tuple(result.search.name for result in results), ("held", "citing"))
                self.assertEqual(tuple(result.hits for result in results), tuple(
                    tuple(
                        LegHit(row["_id"], rank, **row["_source"])
                        for rank, row in enumerate(item["hits"]["hits"], start=1)
                    )
                    for item in reply["responses"]
                ))

    def test_parser_refuses_missing_or_invalid_court_metadata_as_objects(self) -> None:
        row = self.reply["responses"][0]["hits"]["hits"][0]
        for label, bad_fields in invalid_court_metadata(row["_source"]).items():
            with self.subTest(label=label):
                row["_source"] = bad_fields
                with self.assertRaises(TurnFailure) as raised:
                    objectleg.parse_reply(self.reply, self.searches)
                self.assertEqual((raised.exception.state, raised.exception.word), (State.STORE_REPLY_INVALID, "objects"))

    def test_client_shares_equal_legs_and_reads_the_password_each_time(self) -> None:
        requests: list[httpx.Request] = []
        repeated_start = MESSAGE.index(TYPED, len(TYPED))
        repeated = TurnObject(
            1, ExactObject("case_cite", repeated_start, repeated_start + len(TYPED), TYPED), INDEXED,
        )
        distinct = TurnObject(
            2, ExactObject("case_cite", MESSAGE.index(INDEXED), len(MESSAGE), INDEXED), INDEXED,
        )
        empty = turn_fixture("objects-msearch-empty.json")

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={
                **self.reply, "responses": [*self.reply["responses"], *empty["responses"]],
            })

        for secret in ("fixture-store-secret", "fixture-replacement-secret"):
            with self.subTest(secret=secret):
                self.secret.write_text(f"{secret}\n", encoding="utf-8")
                result = self.search(httpx.MockTransport(respond), objects=(self.cite, repeated, distinct))
                hits = result.by_object
                request, = requests
                requests.clear()
                self.assertEqual((request.method, request.url.path), ("POST", f"/{INDEX}/_msearch"))
                self.assertEqual(request.headers["content-type"], "application/x-ndjson")
                self.assertEqual(request.headers["authorization"], "Basic " + base64.b64encode(
                    f"{USER}:{secret}".encode(),
                ).decode())
                self.assertEqual(len(request.content.splitlines()), 2 * (len(self.searches) + len(empty["responses"])))
                self.assertEqual(result.span, RequestSpan(4.0, 5.5))
                self.assertEqual(result.limit, RESERVATION)
                self.assertEqual(result.searches, len(self.reply["responses"]) + len(empty["responses"]))
                self.assertEqual(result.returned, sum(len(item["hits"]["hits"]) for item in self.reply["responses"]))
                self.assertEqual(tuple(hits), (0, 1, 2))
                self.assertEqual(result.owners, {0: 0, 1: 0, 2: 2})
                self.assertEqual(hits[0], objectleg.parse_reply(self.reply, self.searches))
                self.assertEqual(hits[1], hits[0])
                self.assertEqual(hits[2], objectleg.parse_reply(empty, object_leg(distinct.exact, INDEXED, MESSAGE)))

    def test_client_caps_distinct_legs_and_shares_repeated_legs_in_message_order(self) -> None:
        empty = turn_fixture("objects-msearch-empty.json")["responses"][0]
        for order in ("ABCDA", "ABCDEA", "ABCDEFA", "ABCDEFGHAF"):
            with self.subTest(order=order):
                spellings = tuple(f"Fictitious docket {letter}" for letter in order)
                message = "; ".join(spellings)
                objects: list[TurnObject] = []
                end = 0
                for index, spelling in enumerate(spellings):
                    start = message.index(spelling, end)
                    end = start + len(spelling)
                    objects.append(TurnObject(index, ExactObject("docket", start, end, spelling), None))

                distinct = tuple(dict.fromkeys(spellings))
                searched = distinct[:self.cap]
                respond = Mock(return_value=httpx.Response(200, json={"responses": [empty] * len(searched)}))

                result = self.search(httpx.MockTransport(respond), objects=tuple(objects), message=message)

                owners = {index: spellings.index(spelling) for index, spelling in enumerate(spellings) if spelling in searched}
                self.assertEqual(result.cap, self.cap)
                self.assertEqual(result.owners, owners)
                self.assertEqual(tuple(result.by_object), tuple(owners))
                self.assertEqual(result.past_cap, tuple(index for index in range(len(spellings)) if index not in owners))
                self.assertEqual(result.past_cap_legs, len(distinct) - len(searched))
                self.assertEqual(result.searches, len(searched))
                self.assertEqual(result.returned, 0)
                for index, owner in owners.items():
                    self.assertEqual(result.by_object[index], result.by_object[owner])

                respond.assert_called_once()
                request, = respond.call_args.args
                searches = [json.loads(line)["query"]["bool"]["filter"] for line in request.content.splitlines()[1::2]]
                self.assertEqual(searches, [[{"match_phrase": {"caption": spelling}}] for spelling in searched])

    def test_no_leg_needs_no_password_or_request(self) -> None:
        self.secret.unlink()
        typed = "ZZ"
        message = f"Fictitious appeal in {typed}"
        unsupported = TurnObject(0, ExactObject("state_code", message.index(typed), len(message), typed), None)

        def unexpected(_: httpx.Request) -> httpx.Response:
            self.fail("The store should not receive a request.")

        for objects in ((), (unsupported,)):
            with self.subTest(objects=objects):
                self.assertEqual(
                    self.search(httpx.MockTransport(unexpected), message=message, objects=objects),
                    objectleg.ObjectLegResult(
                        {}, None, RESERVATION, returned=0, searches=0, owners={},
                        cap=self.cap, past_cap=(), past_cap_legs=0,
                    ),
                )

    def test_caption_spellings_send_distinct_phrases_under_the_request_byte_bound(self) -> None:
        """The object request preserves each caption spelling and its byte bound."""

        spellings = ("Moonbell v. Paperwharf", "MOONBELL V. PAPERWHARF", "Moonbell\tv. Paperwharf")
        message = "[FICTIONAL TEST ONLY] " + "; ".join(spellings)
        captions = add_captions(message, spellings[:1], TurnExtraction((), ()))
        requests: list[httpx.Request] = []
        empty = turn_fixture("objects-msearch-empty.json")["responses"][0]

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"responses": [empty] * len(spellings)})

        result = self.search(httpx.MockTransport(respond), message=message, objects=captions)

        self.assertEqual(result.searches, len(spellings))
        self.assertEqual(result.owners, {index: index for index in range(len(spellings))})
        request, = requests
        self.assertEqual((request.method, request.url.path), ("POST", f"/{INDEX}/_msearch"))
        lines = list(map(json.loads, request.content.splitlines()))
        self.assertTrue(lines[::2] == [{}] * len(spellings), "Expected one empty header per caption search.")
        for body, typed in zip(lines[1::2], spellings, strict=True):
            query = body["query"]["bool"]
            self.assertTrue(query["filter"] == [{"match_phrase": {"caption": typed}}])
            self.assertTrue(query["should"] == [{"match": {"text": message}}])

        searches = tuple(result.by_object[index][0].search for index in range(len(spellings)))
        bound = len(request.content)
        self.assertTrue(objectleg.query_body(searches, message, RESERVATION, collapse=True, max_bytes=bound) == request.content)
        with self.assertRaises(TurnFailure) as raised:
            objectleg.query_body(searches, message, RESERVATION, collapse=True, max_bytes=bound - 1)
        self.assertEqual((raised.exception.state, raised.exception.word), (State.INVALID_REQUEST, "message"))

    def test_invalid_items_refuse_an_otherwise_successful_reply(self) -> None:
        for label, reply in invalid_msearch_replies(self.reply).items():
            with self.subTest(label=label):
                with self.assertRaises(TurnFailure) as invalid:
                    self.search(httpx.MockTransport(lambda _, body=reply: httpx.Response(200, json=body)))
                self.assertEqual((invalid.exception.state, invalid.exception.word), (State.STORE_REPLY_INVALID, "objects"))

    def test_client_maps_non_ok_json_transport_and_deadline_failures(self) -> None:
        def unavailable(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError(f"fixture diagnostic at {request.url}", request=request)

        def read_timeout(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("fixture diagnostic", request=request)

        async def stalled(_: httpx.Request) -> httpx.Response:
            await asyncio.Future()
            self.fail("The fixture request should have timed out.")

        held, _ = self.reply["responses"]
        missing = {**self.reply, "responses": [held, {"status": 404, "error": "Fictitious missing index"}]}
        status = 503
        for handler, state, timeout, cause in (
            (lambda _: httpx.Response(404), State.NO_LIVE_GENERATION, 2, None),
            (lambda _: httpx.Response(200, json=missing), State.NO_LIVE_GENERATION, 2, None),
            (lambda _: httpx.Response(status), State.STORE_UNAVAILABLE, 2, str(status)),
            (lambda _: httpx.Response(200, content="fixture invalid JSON"), State.STORE_REPLY_INVALID, 2, None),
            (unavailable, State.STORE_UNAVAILABLE, 2, httpx.ConnectError.__name__),
            (read_timeout, State.RETRIEVAL_TIMEOUT, 2, None),
            (stalled, State.RETRIEVAL_TIMEOUT, 0, None),
        ):
            with self.subTest(handler=handler):
                with self.assertRaises(TurnFailure) as failure:
                    self.search(httpx.MockTransport(handler), timeout=timeout)
                self.assertEqual((failure.exception.state, failure.exception.word), (state, "objects"))
                self.assertEqual(failure.exception.cause, cause)
                for value in (failure.exception.cause, repr(failure.exception), repr(failure.exception.to_body())):
                    self.assertNotIn("http://store.example.invalid", value or "")

    def test_client_refuses_missing_or_blank_password(self) -> None:
        def unexpected(_: httpx.Request) -> httpx.Response:
            self.fail("The store should not receive an unauthenticated request.")

        self.secret.write_text(" \n", encoding="utf-8")
        for exists in (True, False):
            with self.subTest(exists=exists):
                if not exists:
                    self.secret.unlink()
                with self.assertRaises(TurnFailure) as failure:
                    self.search(httpx.MockTransport(unexpected))
                self.assertEqual((failure.exception.state, failure.exception.word), (State.STORE_UNAVAILABLE, "objects"))
                self.assertEqual(failure.exception.cause, CREDENTIAL_EMPTY if exists else FileNotFoundError.__name__)
