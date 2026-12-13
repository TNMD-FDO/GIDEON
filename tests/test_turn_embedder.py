"""Embedding-space validation, request failures, and key rotation."""

import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
from test_turn_legs import turn_fixture

from gideon.host import enginesample
from gideon.turn.embedder import (
    EmbeddedQuery,
    EmbeddingSpace,
    WindowExceeded,
    check_space,
    embed_query,
    listing_repository,
    parse_embedding,
)
from gideon.turn.instruction import INSTRUCTED_FORM, RETRIEVAL_INSTRUCTION, instructed
from gideon.turn.states import TurnFailure

MESSAGE = "Fictitious embedding question"


class QueryInstruction(unittest.TestCase):
    def test_instruction_is_the_exact_query_side_form(self) -> None:
        self.assertEqual(instructed(MESSAGE).encode(), f"Instruct: {RETRIEVAL_INSTRUCTION}\nQuery: {MESSAGE}".encode())

    def test_engine_verify_query_takes_the_turn_form(self) -> None:
        task = "Fictitious verify task"
        run_token = "fictitious-run-token"
        expected = INSTRUCTED_FORM.format(task=task, query=f"{run_token} {MESSAGE}")
        self.assertEqual(enginesample.build_embed_query(task, MESSAGE, run_token), expected)


class Embedder(unittest.TestCase):
    def setUp(self) -> None:
        self.listing = turn_fixture("embed-listing.json")
        self.embedding = turn_fixture("embedding.json")
        model = self.listing["data"][0]
        self.vector = tuple(self.embedding["data"][0]["embedding"])
        self.space = EmbeddingSpace(model["id"], model["root"], "fixture-embedding-space", len(self.vector))
        self.key_file = Path(self.enterContext(tempfile.TemporaryDirectory())) / "key"
        self.key_file.write_text("fixture-initial-key\n", encoding="utf-8")

    def test_space_check_names_each_mismatch(self) -> None:
        matching = EmbeddedQuery(self.space.repository, (self.vector,))
        cases = (
            ("generation", "fixture-other-space", matching),
            ("repository", self.space.space_id, replace(matching, repository="fixture-owner/other-model")),
            ("width", self.space.space_id, replace(matching, vectors=(self.vector[:-1],))),
            ("listing", self.space.space_id, replace(matching, repository=None)),
        )
        self.assertIsNone(check_space(self.space, self.space.space_id, matching))
        for reason, space_id, query in cases:
            with self.subTest(reason=reason):
                self.assertEqual(check_space(self.space, space_id, query), reason)

    def test_listing_requires_the_served_name(self) -> None:
        self.assertEqual(listing_repository(self.listing, self.space.served_name), self.space.repository)
        self.assertIsNone(listing_repository(self.listing, "fixture-unlisted-model"))

    def test_maximum_context_refusal_is_distinct_from_an_unrelated_bad_request(self) -> None:
        context_error = "This fictitious model's maximum context length was exceeded."
        for message, exception in (
            (context_error, WindowExceeded),
            ("Fictitious upstream error", TurnFailure),
        ):
            with self.subTest(exception=exception):
                asyncio.run(self._assert_bad_request(message, exception))

    async def _assert_bad_request(self, message: str, exception: type[Exception]) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/models":
                return httpx.Response(200, json=self.listing)
            return httpx.Response(400, json={"error": {"message": message}})

        async with httpx.AsyncClient(
            base_url="http://embedder.example.invalid", transport=httpx.MockTransport(respond),
        ) as client:
            with self.assertRaises(exception) as raised:
                await embed_query(client, self.key_file, self.space, (MESSAGE,))
        failure = raised.exception
        if isinstance(failure, TurnFailure):
            self.assertEqual(failure.state, "embedder_unavailable")
            self.assertNotIn(message, str(failure.to_body()))
        else:
            self.assertEqual(failure.args, ())

    def test_non_finite_vector_components_refuse(self) -> None:
        self.assertEqual(parse_embedding(self.embedding, 1), (self.vector,))
        item, = self.embedding["data"]
        for component in (float("inf"), float("-inf"), float("nan")):
            with self.subTest(component=component):
                with self.assertRaises(TurnFailure) as raised:
                    parse_embedding({"data": [{**item, "embedding": [self.vector[0], component]}]}, 1)
                self.assertEqual(raised.exception.state, "embedder_unavailable")

    def test_embedding_request_keeps_single_input_bytes_and_batches_in_order(self) -> None:
        """The embedder sends every instructed input in one request in input order."""

        batch = turn_fixture("embedding-batch.json")
        batch_texts = tuple(f"Fictitious café question {index}" for index, _ in enumerate(batch["data"]))
        for texts, reply in (((MESSAGE,), self.embedding), (batch_texts, batch)):
            with self.subTest(inputs=len(texts)):
                asyncio.run(self._assert_embedding_request(texts, reply))

    async def _assert_embedding_request(self, texts: tuple[str, ...], reply: dict[str, Any]) -> None:
        vectors = tuple(tuple(item["embedding"]) for item in reply["data"])
        space = replace(self.space, width=len(vectors[0]))
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/models":
                return httpx.Response(200, json=self.listing)
            requests.append(request)
            return httpx.Response(200, json=reply)

        async with httpx.AsyncClient(
            base_url="http://embedder.example.invalid", transport=httpx.MockTransport(respond),
        ) as client:
            result = await embed_query(client, self.key_file, space, texts)

        request, = requests
        self.assertEqual((request.method, request.url.path), ("POST", "/v1/embeddings"))
        expected = {
            "model": space.served_name,
            "input": [INSTRUCTED_FORM.format(task=RETRIEVAL_INSTRUCTION, query=text) for text in texts],
            "dimensions": space.width,
        }
        self.assertEqual(request.content, json.dumps(expected, ensure_ascii=False, separators=(",", ":")).encode())
        self.assertEqual(result, EmbeddedQuery(space.repository, vectors))

    def test_batch_reply_requires_one_vector_per_input_in_index_order(self) -> None:
        """The embedder refuses an incomplete or misaligned embedding batch."""

        batch = turn_fixture("embedding-batch.json")
        items = batch["data"]
        count = len(items)
        for kind, data in (
            ("short", items[:-1]),
            ("long", [*items, {**items[-1], "index": count}]),
            ("reordered", [items[1], items[0], *items[2:]]),
            ("repeated index", [items[0], {**items[1], "index": items[0]["index"]}, *items[2:]]),
        ):
            with self.subTest(kind=kind):
                with self.assertRaises(TurnFailure) as raised:
                    parse_embedding({**batch, "data": data}, count)
                self.assertEqual(raised.exception.state, "embedder_unavailable")

    def test_space_check_holds_every_batch_vector_to_the_width(self) -> None:
        """The space check holds each query vector in the generation's embedding space."""

        vectors = tuple(tuple(item["embedding"]) for item in turn_fixture("embedding-batch.json")["data"])
        space = replace(self.space, width=len(vectors[0]))
        self.assertIsNone(check_space(space, space.space_id, EmbeddedQuery(space.repository, vectors)))
        for index, vector in enumerate(vectors):
            with self.subTest(index=index):
                shortened = (*vectors[:index], vector[:-1], *vectors[index + 1:])
                self.assertEqual(check_space(space, space.space_id, EmbeddedQuery(space.repository, shortened)), "width")

    def test_each_call_reads_the_key_for_both_requests(self) -> None:
        asyncio.run(self._rotate_key())

    async def _rotate_key(self) -> None:
        credentials: list[tuple[str, str]] = []
        replies = {"/v1/models": self.listing, "/v1/embeddings": self.embedding}

        def respond(request: httpx.Request) -> httpx.Response:
            credentials.append((request.url.path, request.headers["Authorization"]))
            return httpx.Response(200, json=replies[request.url.path])

        async with httpx.AsyncClient(
            base_url="http://embedder.example.invalid", transport=httpx.MockTransport(respond),
        ) as client:
            for key in ("fixture-first-key", "fixture-rotated-key"):
                with self.subTest(key=key):
                    credentials.clear()
                    self.key_file.write_text(f"{key}\n", encoding="utf-8")
                    result = await embed_query(client, self.key_file, self.space, (MESSAGE,))
                    self.assertEqual(result, EmbeddedQuery(self.space.repository, (self.vector,)))
                    self.assertCountEqual(credentials, [(path, f"Bearer {key}") for path in replies])

    def test_missing_served_name_outranks_the_embedding_refusal(self) -> None:
        asyncio.run(self._missing_name())

    async def _missing_name(self) -> None:
        other = {**self.listing, "data": [{**self.listing["data"][0], "id": "fixture-other-model"}]}

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/models":
                return httpx.Response(200, json=other)
            return httpx.Response(404, json={"error": {"message": "fixture model not found"}})

        async with httpx.AsyncClient(
            base_url="http://embedder.example.invalid", transport=httpx.MockTransport(respond),
        ) as client:
            result = await embed_query(client, self.key_file, self.space, (MESSAGE,))
        self.assertEqual(result, EmbeddedQuery(None, ()))
        self.assertEqual(check_space(self.space, self.space.space_id, result), "listing")

    def test_a_failed_listing_is_reported_without_waiting_on_a_stalled_embedding(self) -> None:
        asyncio.run(self._failed_listing())

    async def _failed_listing(self) -> None:
        async def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/models":
                return httpx.Response(503)
            await asyncio.Future()
            raise AssertionError("unreachable")

        async with httpx.AsyncClient(
            base_url="http://embedder.example.invalid", transport=httpx.MockTransport(respond),
        ) as client:
            with self.assertRaises(TurnFailure) as raised:
                await embed_query(client, self.key_file, self.space, (MESSAGE,), timeout=30.0)
        self.assertEqual(raised.exception.state, "embedder_unavailable")

    def test_a_matching_listing_keeps_the_embedding_refusal(self) -> None:
        asyncio.run(self._matching_listing())

    async def _matching_listing(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/models":
                return httpx.Response(200, json=self.listing)
            return httpx.Response(503)

        async with httpx.AsyncClient(
            base_url="http://embedder.example.invalid", transport=httpx.MockTransport(respond),
        ) as client:
            with self.assertRaises(TurnFailure) as raised:
                await embed_query(client, self.key_file, self.space, (MESSAGE,))
        self.assertEqual(raised.exception.state, "embedder_unavailable")
