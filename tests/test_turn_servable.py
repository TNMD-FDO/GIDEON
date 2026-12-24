"""One-member store reads and refusal states for a pinned generation."""

import asyncio
import base64
import json
import tempfile
import unittest
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import httpx
from test_turn_canonical import FICTITIOUS_PIPELINE

from gideon.host.index.serving import StoreNames
from gideon.turn import dense, lexical, servable
from gideon.turn.generation import PinnedGeneration
from gideon.turn.provenance import RequestSpan
from gideon.turn.states import CREDENTIAL_EMPTY, State, TurnFailure, store_failure

_USER = "fixture-turn-reader"
_DIAGNOSTIC = "Fictitious private store diagnostics"
_DENSE_EMPTY = {"status": "ok", "result": {"points": []}}
_DENSE_MEMBER = {**_DENSE_EMPTY, "result": {"points": [{"id": 43}]}}
_LEXICAL_EMPTY = {"timed_out": False, "_shards": {"failed": 0}, "hits": {"total": {"value": 0, "relation": "eq"}}}
_LEXICAL_MEMBER = {**_LEXICAL_EMPTY, "hits": {"total": {"value": 1, "relation": "gte"}}}


def reply_transport(
    status: int, body: object, *, requests: list[httpx.Request] | None = None,
) -> httpx.MockTransport:
    def respond(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request)
        if body is None:
            return httpx.Response(status, content=_DIAGNOSTIC)
        return httpx.Response(status, json=body)

    return httpx.MockTransport(respond)


class Servable(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.credentials = {"dense": root / "key", "lexical": root / "password"}
        for path in self.credentials.values():
            path.write_text("fixture-store-credential\n", encoding="utf-8")
        self.pin = PinnedGeneration(
            "fixture-generation", "fixture-caselaw", "fixture-space", ("fixture-lockfile",), FICTITIOUS_PIPELINE,
            StoreNames("fixture-lexical-index", "fixture-dense-collection"),
        )

    def client(self, transport: httpx.MockTransport) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url="http://store.example.invalid", transport=transport)

    async def read(self, leg: str, client: httpx.AsyncClient) -> tuple[bool, RequestSpan]:
        clock = iter((1.0, 2.5)).__next__
        if leg == "dense":
            return await servable.read_dense(client, self.credentials[leg], self.pin.stores.dense_collection, clock=clock)
        return await servable.read_lexical(client, _USER, self.credentials[leg], self.pin.stores.lexical_index, clock=clock)

    async def check(
        self, dense_transport: httpx.MockTransport, lexical_transport: httpx.MockTransport, *,
        clock: Callable[[], float] = lambda: 0.0,
    ) -> tuple[RequestSpan, RequestSpan]:
        async with self.client(dense_transport) as dense_client, self.client(lexical_transport) as lexical_client:
            return await servable.check(
                dense_client, lexical_client, self.pin, dense_key_file=self.credentials["dense"],
                lexical_user=_USER, lexical_password_file=self.credentials["lexical"], clock=clock,
            )

    async def test_reads_send_the_pinned_store_request_and_reload_credentials(self) -> None:
        for leg, reply, path, body, credential_header in (
            ("dense", _DENSE_MEMBER, f"/collections/{self.pin.stores.dense_collection}/points/scroll",
             {"limit": 1, "with_payload": False, "with_vector": False}, "api-key"),
            ("lexical", _LEXICAL_MEMBER, f"/{self.pin.stores.lexical_index}/_search",
             {"size": 0, "track_total_hits": 1}, "authorization"),
        ):
            requests: list[httpx.Request] = []
            async with self.client(reply_transport(200, reply, requests=requests)) as client:
                for credential in ("fixture-original-secret", "fixture-replacement-secret"):
                    with self.subTest(leg=leg, credential=credential):
                        self.credentials[leg].write_text(f" {credential}\n", encoding="utf-8")
                        reading = await self.read(leg, client)
                        self.assertEqual(reading, (True, RequestSpan(1.0, 2.5)))
                        self.assertNotIn(credential, repr(reading))
                        request, = requests
                        requests.clear()
                        self.assertEqual((request.method, request.url.path, request.url.query), ("POST", path, b""))
                        self.assertEqual(json.loads(request.content), body)
                        expected = credential if leg == "dense" else "Basic " + base64.b64encode(
                            f"{_USER}:{credential}".encode(),
                        ).decode()
                        self.assertEqual(request.headers[credential_header], expected)

    async def test_reads_distinguish_members_absence_and_failed_statuses(self) -> None:
        for leg, member, empty in (("dense", _DENSE_MEMBER, _DENSE_EMPTY), ("lexical", _LEXICAL_MEMBER, _LEXICAL_EMPTY)):
            for status, body, expected in (
                (200, member, True), (200, empty, False), (404, None, False), (503, None, State.STORE_UNAVAILABLE),
            ):
                with self.subTest(leg=leg, status=status, expected=expected):
                    async with self.client(reply_transport(status, body)) as client:
                        if isinstance(expected, State):
                            with self.assertRaises(TurnFailure) as raised:
                                await self.read(leg, client)
                            self.assertEqual((raised.exception.state, raised.exception.word), (expected, leg))
                            self.assertEqual(raised.exception.cause, str(status))
                            self.assertNotIn(_DIAGNOSTIC, repr(raised.exception))
                        else:
                            reading = await self.read(leg, client)
                            self.assertEqual(reading, (expected, RequestSpan(1.0, 2.5)))
                            self.assertNotIn(_DIAGNOSTIC, repr(reading))

    async def test_reads_refuse_invalid_or_partial_replies(self) -> None:
        for leg, invalid_replies in (
            ("dense", ({}, {**_DENSE_MEMBER, "status": "error"}, {**_DENSE_EMPTY, "result": {"points": [None]}})),
            ("lexical", (
                {}, {**_LEXICAL_MEMBER, "timed_out": True}, {**_LEXICAL_MEMBER, "_shards": {"failed": 1}},
                {**_LEXICAL_EMPTY, "hits": {"total": {"value": 0, "relation": "gte"}}},
                {**_LEXICAL_EMPTY, "hits": {"total": {"value": True, "relation": "eq"}}},
            )),
        ):
            for body in (None, *invalid_replies):
                with self.subTest(leg=leg, body=body):
                    reply = None if body is None else {**body, "diagnostics": _DIAGNOSTIC}
                    async with self.client(reply_transport(200, reply)) as client:
                        with self.assertRaises(TurnFailure) as raised:
                            await self.read(leg, client)
                    failure = raised.exception
                    self.assertEqual((failure.state, failure.word), (State.STORE_REPLY_INVALID, leg))
                    self.assertNotIn(_DIAGNOSTIC, repr(failure))
                    self.assertNotIn(_DIAGNOSTIC, repr(failure.to_body()))

    async def test_reads_map_transport_errors(self) -> None:
        for leg in ("dense", "lexical"):
            for error, expected in ((httpx.ConnectError, State.STORE_UNAVAILABLE), (httpx.ReadTimeout, State.RETRIEVAL_TIMEOUT)):
                with self.subTest(leg=leg, error=error):
                    def respond(request: httpx.Request, error: type[httpx.RequestError] = error) -> httpx.Response:
                        raise error(f"{_DIAGNOSTIC} at {request.url}", request=request)

                    async with self.client(httpx.MockTransport(respond)) as client:
                        with self.assertRaises(TurnFailure) as raised:
                            await self.read(leg, client)
                    self.assertEqual((raised.exception.state, raised.exception.word), (expected, leg))
                    self.assertNotIn(_DIAGNOSTIC, repr(raised.exception))
                    failure = raised.exception
                    self.assertEqual(failure.cause, error.__name__ if expected == State.STORE_UNAVAILABLE else None)
                    for value in (failure.cause, repr(failure), repr(failure.to_body())):
                        self.assertNotIn("http://store.example.invalid", value or "")

    async def test_reads_enforce_each_store_bound(self) -> None:
        cancelled = asyncio.Event()

        async def stall(_: httpx.Request) -> httpx.Response:
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
            raise AssertionError("The fixture request should time out.")

        for leg, bound in (("dense", dense.DENSE_TIMEOUT_SECONDS), ("lexical", lexical.LEXICAL_TIMEOUT_SECONDS)):
            with self.subTest(leg=leg, bound=bound):
                cancelled.clear()
                expire = asyncio.timeout(0)
                async with self.client(httpx.MockTransport(stall)) as client:
                    with patch.object(asyncio, "timeout", return_value=expire) as timeout, self.assertRaises(TurnFailure) as raised:
                        await self.read(leg, client)
                timeout.assert_called_once_with(bound)
                self.assertTrue(cancelled.is_set())
                self.assertEqual((raised.exception.state, raised.exception.word), (State.RETRIEVAL_TIMEOUT, leg))

    async def test_missing_blank_and_unreadable_credentials_refuse_before_the_request(self) -> None:
        def unexpected(_: httpx.Request) -> httpx.Response:
            self.fail("The store should not receive an unauthenticated request.")

        async with self.client(httpx.MockTransport(unexpected)) as client:
            for leg in ("dense", "lexical"):
                for content, cause in (
                    (b" \n", CREDENTIAL_EMPTY), (b"\xff", UnicodeDecodeError.__name__), (None, FileNotFoundError.__name__),
                ):
                    with self.subTest(leg=leg, content=content):
                        path = self.credentials[leg]
                        if content is None:
                            path.unlink()
                        else:
                            path.write_bytes(content)
                        with self.assertRaises(TurnFailure) as raised:
                            await self.read(leg, client)
                        self.assertEqual((raised.exception.state, raised.exception.word), (State.STORE_UNAVAILABLE, leg))
                        self.assertEqual(raised.exception.cause, cause)

    async def test_check_overlaps_the_reads_and_returns_dense_span_first(self) -> None:
        lexical_replied = asyncio.Event()

        async def respond_dense(_: httpx.Request) -> httpx.Response:
            await lexical_replied.wait()
            return httpx.Response(200, json=_DENSE_MEMBER)

        def respond_lexical(_: httpx.Request) -> httpx.Response:
            lexical_replied.set()
            return httpx.Response(200, json=_LEXICAL_MEMBER)

        spans = await self.check(
            httpx.MockTransport(respond_dense), httpx.MockTransport(respond_lexical), clock=iter((1, 2, 3, 4)).__next__,
        )
        self.assertEqual(spans, (RequestSpan(1, 4), RequestSpan(2, 3)))

    async def test_check_refuses_absent_or_failed_stores_under_their_words(self) -> None:
        for dense_status, dense_body, lexical_status, lexical_body, state, word in (
            (200, _DENSE_EMPTY, 200, _LEXICAL_MEMBER, State.NO_LIVE_GENERATION, "dense"),
            (404, None, 200, _LEXICAL_MEMBER, State.NO_LIVE_GENERATION, "dense"),
            (200, _DENSE_MEMBER, 200, _LEXICAL_EMPTY, State.NO_LIVE_GENERATION, "lexical"),
            (200, _DENSE_MEMBER, 404, None, State.NO_LIVE_GENERATION, "lexical"),
            (200, _DENSE_EMPTY, 200, _LEXICAL_EMPTY, State.NO_LIVE_GENERATION, "dense"),
            (503, None, 200, _LEXICAL_MEMBER, State.STORE_UNAVAILABLE, "dense"),
            (200, _DENSE_MEMBER, 503, None, State.STORE_UNAVAILABLE, "lexical"),
        ):
            with self.subTest(dense_status=dense_status, lexical_status=lexical_status, state=state, word=word):
                with self.assertRaises(TurnFailure) as raised:
                    await self.check(
                        reply_transport(dense_status, dense_body), reply_transport(lexical_status, lexical_body),
                    )
                self.assertEqual((raised.exception.state, raised.exception.word), (state, word))

    def test_for_pin_remaps_only_absence_of_a_named_generation(self) -> None:
        named = replace(self.pin, named=True)
        for word in (None, "dense", "lexical", "objects", "controlling"):
            with self.subTest(word=word):
                missing = TurnFailure(State.NO_LIVE_GENERATION, word)
                self.assertIs(servable.for_pin(missing, self.pin), missing)
                refusal = servable.for_pin(missing, named)
                self.assertEqual((refusal.state, refusal.word), (State.GENERATION_NOT_READABLE, word))
                self.assertIsNone(refusal.cause)
        unavailable = store_failure("dense", error=httpx.ConnectError(_DIAGNOSTIC))
        self.assertIs(servable.for_pin(unavailable, self.pin), unavailable)
        self.assertIs(servable.for_pin(unavailable, named), unavailable)
        self.assertEqual(servable.for_pin(unavailable, named).cause, httpx.ConnectError.__name__)
