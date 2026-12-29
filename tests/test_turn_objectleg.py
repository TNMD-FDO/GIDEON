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
from gideon.turn import casenames, lexical, objectleg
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

    def test_matched_name_leg_uses_one_cap_place_and_numeric_terms(self) -> None:
        fixture = turn_fixture("names-msearch.json")
        case_ids = tuple(row["fields"]["cluster_id"][0] for row in fixture["responses"][1]["hits"]["hits"])
        name = "Velquill v. Dusklark"
        dockets = tuple(f"Fictitious docket {index}" for index in range(self.cap))
        spellings = (name, *dockets, name)
        message = "; ".join(spellings)
        objects = []
        end = 0
        for index, spelling in enumerate(spellings):
            start = message.index(spelling, end)
            end = start + len(spelling)
            exact = ExactObject("caption" if spelling == name else "docket", start, end, spelling)
            objects.append(TurnObject(index, exact, None, case_ids=case_ids if spelling == name else ()))

        searches = len(case_ids) + self.cap - 1
        empty = turn_fixture("objects-msearch-empty.json")["responses"][0]
        respond = Mock(return_value=httpx.Response(200, json={"responses": [empty] * searches}))
        result = self.search(httpx.MockTransport(respond), message=message, objects=tuple(objects))

        self.assertEqual(result.cap, self.cap)
        self.assertEqual(result.searches, searches)
        self.assertEqual(result.owners, {**dict(enumerate(range(self.cap))), len(spellings) - 1: 0})
        self.assertEqual(result.past_cap, (self.cap,))
        self.assertEqual(result.past_cap_legs, 1)
        self.assertEqual(result.by_object[0], result.by_object[len(spellings) - 1])
        respond.assert_called_once()
        request, = respond.call_args.args
        filters = [json.loads(line)["query"]["bool"]["filter"] for line in request.content.splitlines()[1::2]]
        self.assertEqual(filters, [
            *([{"term": {"cluster_id": case_id}}] for case_id in sorted(case_ids)),
            *([{"match_phrase": {"caption": docket}}] for docket in dockets[:-1]),
        ])

    def test_pin_order_for_other_objects_is_each_search_in_turn(self) -> None:
        results = objectleg.parse_reply(self.reply, self.searches)
        self.assertEqual(objectleg.pin_order(self.cite, results), tuple(hit for result in results for hit in result.hits))

    def test_matched_name_pin_order_interleaves_cases_by_rank(self) -> None:
        fixture = turn_fixture("names-msearch.json")
        case_ids = tuple(sorted(row["fields"]["cluster_id"][0] for row in fixture["responses"][1]["hits"]["hits"]))[:3]
        name = "Velquill v. Dusklark"
        obj = TurnObject(0, ExactObject("caption", 0, len(name), name), None, case_ids=case_ids)
        searches = object_leg(obj.exact, obj.indexed_spelling, name, case_ids=obj.case_ids)
        results = tuple(
            objectleg.SearchResult(search, tuple(
                LegHit(f"fixture-chunk-{case_id}-{rank}", rank, f"fixture-dupe-{case_id}", False, "fx-court", "published")
                for rank in range(1, count + 1)
            ))
            for search, case_id, count in zip(searches, case_ids, (3, 1, 2), strict=True)
        )
        first, second, third = (result.hits for result in results)
        expected = (first[0], second[0], third[0], first[1], third[1], first[2])
        self.assertEqual(objectleg.pin_order(obj, tuple(reversed(results))), expected)
        self.assertEqual(objectleg.pin_order(obj, ()), ())


class NameCandidates(unittest.TestCase):
    """Candidate forms are searched and counted on the pinned lexical index."""

    def setUp(self) -> None:
        self.secret = Path(self.enterContext(tempfile.TemporaryDirectory())) / "secret"
        self.secret.write_text("fixture-store-secret", encoding="utf-8")
        self.reply = turn_fixture("names-msearch.json")
        reader = {row["id"]: row for row in turn_fixture("case-names.json")["reader"]}
        self.forms = tuple(
            casenames.CaseNameForm(**form)
            for case in ("opening-question", "suffixes", "initials")
            for name in reader[case]["names"] for occurrence in name for form in occurrence
        )

    def search(
        self, transport: httpx.MockTransport, *, forms: tuple[casenames.CaseNameForm, ...] | None = None,
        courts: tuple[str, ...] | None = None, timeout: float = objectleg.OBJECT_LEG_TIMEOUT_SECONDS,
    ) -> objectleg.CandidateResult:
        async def run() -> objectleg.CandidateResult:
            async with httpx.AsyncClient(base_url="http://store.example.invalid", transport=transport) as client:
                return await objectleg.search_candidates(
                    client, USER, self.secret, INDEX, self.forms if forms is None else forms,
                    courts=courts, clock=iter((4.0, 5.5)).__next__, timeout=timeout,
                )
        return asyncio.run(run())

    def test_body_searches_each_form_in_order_and_collapses_by_case(self) -> None:
        for courts in (None, ("fx-court-b", "fx-court-a")):
            with self.subTest(courts=courts):
                body = objectleg.candidates_body(self.forms, courts=courts)
                actual = list(map(json.loads, body.splitlines()))
                self.assertTrue(body.endswith(b"\n"))
                self.assertEqual(actual[::2], [{}] * len(self.forms))
                for form, request in zip(self.forms, actual[1::2], strict=True):
                    clause = {"intervals": {"caption": {"all_of": {
                        "ordered": True,
                        "max_gaps": objectleg.CASE_NAME_MAX_GAPS,
                        "intervals": [
                            {"match": {"query": form.left, "ordered": True}},
                            {"any_of": {"intervals": [{"match": {"query": "v"}}, {"match": {"query": "vs"}}]}},
                            {"match": {"query": form.right, "ordered": True}},
                        ],
                    }}}}
                    filters = [clause] if courts is None else [clause, {"terms": {"court": sorted(courts)}}]
                    self.assertEqual(request, {
                        "query": {"bool": {"filter": filters}},
                        "collapse": {"field": "cluster_id"},
                        "sort": [{"cluster_id": "asc"}],
                        "size": objectleg.CASE_NAME_MAX_CANDIDATES + 1,
                        "track_total_hits": False,
                        "_source": ["doc_id"],
                    })

    def test_candidate_body_is_held_to_its_byte_bound(self) -> None:
        body = objectleg.candidates_body(self.forms)
        self.assertEqual(objectleg.candidates_body(self.forms, max_bytes=len(body)), body)
        with self.assertRaises(TurnFailure) as raised:
            objectleg.candidates_body(self.forms, max_bytes=len(body) - 1)
        self.assertEqual((raised.exception.state, raised.exception.word), (State.INVALID_REQUEST, "message"))

    def test_parser_returns_ordered_pairs_no_cases_and_the_full_list_fact(self) -> None:
        lists = [item["hits"]["hits"] for item in self.reply["responses"]]
        self.assertEqual([len(rows) for rows in lists], [1, casenames.CASE_NAME_MAX_CASES, objectleg.CASE_NAME_MAX_CANDIDATES + 1, 0])
        one, five, full, none = objectleg.parse_candidates(self.reply, self.forms)
        for result, rows in ((one, lists[0]), (five, lists[1])):
            self.assertEqual(result, tuple(sorted(
                (row["fields"]["cluster_id"][0], row["_source"]["doc_id"]) for row in rows
            )))
        self.assertIsNone(full)
        self.assertEqual(none, ())

    def assert_invalid(self, reply: object) -> None:
        with self.assertRaises(TurnFailure) as raised:
            objectleg.parse_candidates(reply, self.forms)
        self.assertEqual((raised.exception.state, raised.exception.word), (State.STORE_REPLY_INVALID, "objects"))

    def test_parser_refuses_an_invalid_envelope_or_item(self) -> None:
        first, *rest = self.reply["responses"]
        bad_replies: tuple[object, ...] = (None, {}, {"responses": {}}, {"responses": rest}, {"responses": [first, first, *rest]})
        for bad_reply in bad_replies:
            with self.subTest(reply=bad_reply):
                self.assert_invalid(bad_reply)
        for label, item in {
            "item type": None,
            "error": {**first, "error": None},
            "status": {**first, "status": 503},
            "status type": {**first, "status": 200.0},
            "missing status": {key: value for key, value in first.items() if key != "status"},
            "timed out": {**first, "timed_out": True},
            "timeout type": {**first, "timed_out": 0},
            "missing timeout": {key: value for key, value in first.items() if key != "timed_out"},
            "failed shard": {**first, "_shards": {"failed": 1}},
            "failed type": {**first, "_shards": {"failed": False}},
            "missing shards": {**first, "_shards": {}},
            "invalid hits": {**first, "hits": {"hits": {}}},
            "missing hits": {**first, "hits": {}},
        }.items():
            with self.subTest(case=label):
                self.assert_invalid({"responses": [item, *rest]})

    def test_parser_refuses_bad_hit_shapes_and_repeated_case_ids(self) -> None:
        first, *rest = self.reply["responses"]
        row, = first["hits"]["hits"]
        source, fields = row["_source"], row["fields"]
        case_id, = fields["cluster_id"]
        invalid_rows = {
            "hit type": [False],
            "source type": [{**row, "_source": []}],
            "missing doc": [{**row, "_source": {}}],
            "doc type": [{**row, "_source": {"doc_id": case_id}}],
            "blank doc": [{**row, "_source": {"doc_id": ""}}],
            "fields type": [{**row, "fields": None}],
            "missing case": [{**row, "fields": {}}],
            "case array type": [{**row, "fields": {"cluster_id": case_id}}],
            "empty case array": [{**row, "fields": {"cluster_id": []}}],
            "multiple cases": [{**row, "fields": {"cluster_id": [case_id, case_id + 1]}}],
            "case string": [{**row, "fields": {"cluster_id": [str(case_id)]}}],
            "case float": [{**row, "fields": {"cluster_id": [float(case_id)]}}],
            "case bool": [{**row, "fields": {"cluster_id": [True]}}],
            "duplicate case": [row, {**row, "_source": {"doc_id": source["doc_id"] + "-duplicate"}}],
        }
        for label, rows in invalid_rows.items():
            with self.subTest(case=label):
                self.assert_invalid({"responses": [{**first, "hits": {"hits": rows}}, *rest]})

    def test_full_candidate_list_still_requires_every_hit_to_be_valid(self) -> None:
        one, five, full, none = self.reply["responses"]
        rows = full["hits"]["hits"]
        for invalid in ([*rows[:-1], rows[0]], [*rows[:-1], {}], [*rows, one["hits"]["hits"][0]]):
            with self.subTest(length=len(invalid)):
                self.assert_invalid({"responses": [one, five, {**full, "hits": {"hits": invalid}}, none]})

    def test_client_reads_password_per_request_and_returns_request_span(self) -> None:
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json=self.reply)

        courts = ("fx-court-b", "fx-court-a")
        for secret in ("fixture-store-secret", "fixture-replacement-secret"):
            with self.subTest(secret=secret):
                self.secret.write_text(f"{secret}\n", encoding="utf-8")
                result = self.search(httpx.MockTransport(respond), courts=courts)
                request, = requests
                requests.clear()
                self.assertEqual((request.method, request.url.path), ("POST", f"/{INDEX}/_msearch"))
                self.assertEqual(request.headers["content-type"], "application/x-ndjson")
                self.assertEqual(request.headers["authorization"], "Basic " + base64.b64encode(f"{USER}:{secret}".encode()).decode())
                self.assertEqual(request.content, objectleg.candidates_body(self.forms, courts=courts))
                self.assertEqual(result.by_form, objectleg.parse_candidates(self.reply, self.forms))
                self.assertEqual(result.span, RequestSpan(4.0, 5.5))

    def test_client_failure_states_are_all_under_objects(self) -> None:
        def unavailable(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("fixture diagnostic", request=request)

        def read_timeout(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("fixture diagnostic", request=request)

        async def stalled(_: httpx.Request) -> httpx.Response:
            await asyncio.Future()
            self.fail("The fixture request should have timed out.")

        _, *rest = self.reply["responses"]
        missing = {"responses": [{"status": 404, "error": "fixture missing index"}, *rest]}
        for handler, state, timeout in (
            (lambda _: httpx.Response(404), State.NO_LIVE_GENERATION, 2),
            (lambda _: httpx.Response(200, json=missing), State.NO_LIVE_GENERATION, 2),
            (lambda _: httpx.Response(503), State.STORE_UNAVAILABLE, 2),
            (lambda _: httpx.Response(200, content="fixture invalid JSON"), State.STORE_REPLY_INVALID, 2),
            (lambda _: httpx.Response(200, json={"responses": rest}), State.STORE_REPLY_INVALID, 2),
            (unavailable, State.STORE_UNAVAILABLE, 2),
            (read_timeout, State.RETRIEVAL_TIMEOUT, 2),
            (stalled, State.RETRIEVAL_TIMEOUT, 0),
        ):
            with self.subTest(handler=handler):
                with self.assertRaises(TurnFailure) as caught:
                    self.search(httpx.MockTransport(handler), timeout=timeout)
                self.assertEqual((caught.exception.state, caught.exception.word), (state, "objects"))

    def test_missing_or_blank_key_refuses_and_no_forms_need_no_request(self) -> None:
        def unexpected(_: httpx.Request) -> httpx.Response:
            self.fail("The store should not receive a request.")

        self.secret.write_text(" \n", encoding="utf-8")
        for exists in (True, False):
            with self.subTest(exists=exists):
                if not exists:
                    self.secret.unlink()
                with self.assertRaises(TurnFailure) as caught:
                    self.search(httpx.MockTransport(unexpected))
                self.assertEqual((caught.exception.state, caught.exception.word), (State.STORE_UNAVAILABLE, "objects"))
                self.assertEqual(caught.exception.cause, CREDENTIAL_EMPTY if exists else FileNotFoundError.__name__)
        self.assertEqual(self.search(httpx.MockTransport(unexpected), forms=()), objectleg.CandidateResult((), None))
