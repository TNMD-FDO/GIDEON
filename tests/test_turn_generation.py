"""Generation selection, refusals, and connection cleanup for research turns."""

import asyncio
import tempfile
import unittest
from collections.abc import Sequence
from functools import partial
from http import HTTPStatus
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from psycopg import OperationalError

from gideon.api.settings import RecordCoordinates
from gideon.host.index import matters, matterslayout
from gideon.host.index.generations import UPLOAD_COLLECTIONS
from gideon.turn.generation import (
    MATTERS_COLLECTION,
    MATTERS_LAYOUT,
    TURN_COLLECTION,
    matters_generation_name,
    read_generation,
    read_matters_generation,
)
from gideon.turn.states import TurnFailure

type LiveRow = tuple[str, str, str, list[str], str]


def record_with_rows(rows: Sequence[tuple[object, ...]]) -> tuple[MagicMock, AsyncMock]:
    cursor = AsyncMock()
    cursor.__aenter__.return_value = cursor
    cursor.fetchall.return_value = rows
    connection = MagicMock()
    connection.cursor.return_value = cursor
    connection.close = AsyncMock()
    return connection, cursor


class Generation(unittest.TestCase):
    def setUp(self) -> None:
        password = Path(self.enterContext(tempfile.TemporaryDirectory())) / "password"
        password.write_text("fixture-record-password", encoding="utf-8")
        self.record = RecordCoordinates("record.example.invalid", 5432, "fixture-db", "fixture-reader", password)
        self.pipeline = "83.74.65"

    def test_matters_identity_matches_the_host_and_upload_registry(self) -> None:
        self.assertIn(MATTERS_COLLECTION, {collection.name for collection in UPLOAD_COLLECTIONS})
        self.assertEqual(MATTERS_COLLECTION, matterslayout.COLLECTION_NAME)
        self.assertEqual(MATTERS_LAYOUT, matterslayout.LAYOUT_NUMBER)
        for space in ("fixture-space", "other-fixture-42"):
            self.assertEqual(matters_generation_name(space), matters.generation_name(space))

    def test_matters_pins_both_stores_to_the_live_generation(self) -> None:
        space = "fixture-space"
        name = matters.generation_name(space)
        connection, cursor = record_with_rows([(name, MATTERS_COLLECTION, space, [], None)])
        pinned = asyncio.run(read_matters_generation(self.record, connect=AsyncMock(return_value=connection)))
        self.assertEqual((pinned.gen_id, pinned.embedding_space), (name, space))
        self.assertEqual((pinned.stores.lexical_index, pinned.stores.dense_collection), (name, name))
        cursor.execute.assert_awaited_once_with(
            "SELECT gen_id, collection, embedding_space, lockfiles, pipeline "
            "FROM public.index_generations WHERE collection = %s AND state = 'live'",
            (MATTERS_COLLECTION,),
        )
        connection.close.assert_awaited_once()

    def test_matters_refusals_distinguish_record_shape_from_release_identity(self) -> None:
        space = "fixture-space"
        name = matters.generation_name(space)
        live: tuple[object, ...] = (name, MATTERS_COLLECTION, space, [], None)
        other = (matters.generation_name("fixture-other"), *live[1:])
        cases: list[tuple[Sequence[tuple[object, ...]], str]] = [
            ([], "no_live_generation"),
            ([other], "no_live_generation"),
            ([(f"{MATTERS_COLLECTION}__m{MATTERS_LAYOUT + 1}__{space}", *live[1:])], "no_live_generation"),
            ([live, other], "ambiguous_generation"),
            ([(name, TURN_COLLECTION, space, [], None)], "record_unavailable"),
            ([(name, MATTERS_COLLECTION, "", [], None)], "record_unavailable"),
            ([(name, MATTERS_COLLECTION, space, ["fixture-lock"], None)], "record_unavailable"),
            ([(name, MATTERS_COLLECTION, space, None, None)], "record_unavailable"),
            ([(name, MATTERS_COLLECTION, space, [], self.pipeline)], "record_unavailable"),
            ([(None, *live[1:])], "record_unavailable"),
        ]
        for rows, state in cases:
            with self.subTest(rows=rows):
                connection, _ = record_with_rows(rows)
                with self.assertRaises(TurnFailure) as raised:
                    asyncio.run(read_matters_generation(self.record, connect=AsyncMock(return_value=connection)))
                self.assertEqual(raised.exception.state, state)
                connection.close.assert_awaited_once()

    def test_absent_and_ambiguous_live_rows_are_distinct_refusals(self) -> None:
        rows = [
            (f"fixture-generation-{index}", TURN_COLLECTION, "fixture-space", ["fixture-lockfile"], self.pipeline)
            for index in (1, 2)
        ]
        for live_rows, state in (([], "no_live_generation"), (rows, "ambiguous_generation")):
            with self.subTest(state=state):
                connection, cursor = record_with_rows(live_rows)
                with self.assertRaises(TurnFailure) as raised:
                    asyncio.run(read_generation(self.record, connect=AsyncMock(return_value=connection)))
                self.assertEqual(raised.exception.state, state)
                cursor.execute.assert_awaited_once_with(
                    "SELECT gen_id, collection, embedding_space, lockfiles, pipeline "
                    "FROM public.index_generations WHERE collection = %s AND state = 'live'",
                    (TURN_COLLECTION,),
                )
                connection.close.assert_awaited_once()

    def test_live_selection_pins_an_unnamed_generation(self) -> None:
        name = "fixture-live-generation"
        connection, _ = record_with_rows([(name, TURN_COLLECTION, "fixture-space", ["fixture-lockfile"], self.pipeline)])
        pinned = asyncio.run(read_generation(self.record, connect=AsyncMock(return_value=connection)))
        self.assertEqual(pinned.gen_id, name)
        self.assertEqual(pinned.pipeline, self.pipeline)
        self.assertIs(pinned.named, False)

    def test_named_built_and_live_rows_pin_their_own_store_names(self) -> None:
        for state in ("built", "live"):
            with self.subTest(state=state):
                name = f"fixture-{state}-generation"
                space, lockfile = "fixture-space", "fixture-lockfile"
                connection, cursor = record_with_rows([(name, TURN_COLLECTION, space, [lockfile], self.pipeline)])
                pinned = asyncio.run(read_generation(self.record, name=name, connect=AsyncMock(return_value=connection)))
                self.assertEqual((pinned.gen_id, pinned.collection, pinned.embedding_space, pinned.lockfiles), (
                    name, TURN_COLLECTION, space, (lockfile,),
                ))
                self.assertEqual(pinned.pipeline, self.pipeline)
                self.assertEqual((pinned.stores.lexical_index, pinned.stores.dense_collection), (name, name))
                self.assertIs(pinned.named, True)
                cursor.execute.assert_awaited_once_with(
                    "SELECT gen_id, collection, embedding_space, lockfiles, pipeline "
                    "FROM public.index_generations WHERE collection = %s AND gen_id = %s AND state IN ('built', 'live')",
                    (TURN_COLLECTION, name),
                )
                connection.close.assert_awaited_once()

    def test_live_matters_row_is_filtered_before_parsing(self) -> None:
        name = "fixture-live-generation"
        corpus = (name, TURN_COLLECTION, "fixture-space", ["fixture-lockfile"], self.pipeline)
        matter: tuple[str, str, str, list[str], None] = ("matters__m23__fixture-space", "matters", "fixture-space", [], None)
        for requested in (None, name, matter[0]):
            with self.subTest(requested=requested):
                connection, cursor = record_with_rows([])

                async def execute(sql: str, params: tuple[str, ...], cursor: AsyncMock = cursor) -> None:
                    self.assertIn("WHERE collection = %s", sql)
                    self.assertEqual(params[0], TURN_COLLECTION)
                    cursor.fetchall.return_value = [
                        row for row in (corpus, matter)
                        if row[1] == params[0] and (len(params) == 1 or row[0] == params[1])
                    ]

                cursor.execute.side_effect = execute
                connect = AsyncMock(return_value=connection)
                if requested == matter[0]:
                    with self.assertRaises(TurnFailure) as raised:
                        asyncio.run(read_generation(self.record, name=requested, connect=connect))
                    self.assertEqual(raised.exception.state, "generation_not_readable")
                else:
                    pinned = asyncio.run(read_generation(self.record, name=requested, connect=connect))
                    self.assertEqual(pinned.gen_id, name)

    def test_an_absent_filtered_or_foreign_named_row_is_not_readable(self) -> None:
        for reason in ("unknown", "retired", "building", "failed", "other-collection"):
            with self.subTest(reason=reason):
                name = f"fixture-{reason}-generation"
                # The WHERE clause leaves every missing or non-readable state out of the result.
                rows = [
                    (name, "fixture-other-collection", "fixture-space", ["fixture-lockfile"], self.pipeline),
                ] if reason == "other-collection" else []
                connection, _ = record_with_rows(rows)
                with self.assertRaises(TurnFailure) as raised:
                    asyncio.run(read_generation(self.record, name=name, connect=AsyncMock(return_value=connection)))
                self.assertEqual(raised.exception.state, "generation_not_readable")
                self.assertEqual(raised.exception.status, HTTPStatus.CONFLICT)
                self.assertNotIn(name, str(raised.exception.to_body()))
                connection.close.assert_awaited_once()

    def test_bad_pipeline_is_an_unavailable_record(self) -> None:
        for pipeline in (None, True, "", self.pipeline.rsplit(".", 1)[0], f"{self.pipeline}.1", f"{self.pipeline}-fixture"):
            with self.subTest(pipeline=pipeline):
                row = ("fixture-generation", TURN_COLLECTION, "fixture-space", ["fixture-lockfile"], pipeline)
                connection, _ = record_with_rows([row])
                with self.assertRaises(TurnFailure) as raised:
                    asyncio.run(read_generation(self.record, connect=AsyncMock(return_value=connection)))
                self.assertEqual(raised.exception.state, "record_unavailable")
                connection.close.assert_awaited_once()

    def test_failed_connect_refuses_without_exposing_driver_detail(self) -> None:
        detail = "Fictitious driver diagnostics"
        connect = AsyncMock(side_effect=OperationalError(detail))
        with self.assertRaises(TurnFailure) as raised:
            asyncio.run(read_generation(self.record, connect=connect))
        self.assertEqual(raised.exception.state, "record_unavailable")
        self.assertNotIn(detail, str(raised.exception.to_body()))

    def test_expired_statement_closes_the_connected_record(self) -> None:
        async def stalled_statement(connection: MagicMock, cancelled: list[bool], *_: object) -> None:
            try:
                await asyncio.Future()
            finally:
                cancelled.append(connection.close.await_count == 1)

        for reader in (read_generation, partial(read_generation, name="fixture-named-generation"), read_matters_generation):
            with self.subTest(reader=reader):
                connection, cursor = record_with_rows([])
                cancelled: list[bool] = []
                cursor.execute.side_effect = partial(stalled_statement, connection, cancelled)
                with self.assertRaises(TurnFailure) as raised:
                    asyncio.run(reader(self.record, connect=AsyncMock(return_value=connection), timeout=0))
                self.assertEqual((raised.exception.state, raised.exception.word), ("retrieval_timeout", "record"))
                connection.close.assert_awaited_once()
                self.assertEqual(cancelled, [True])
