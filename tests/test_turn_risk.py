"""Generation treatment reads, deterministic selection, and connection cleanup."""

import asyncio
import tempfile
import unittest
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import date
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call, patch

import anyio
import test_turn_citation
from psycopg import DataError, OperationalError
from test_turn_generation import record_with_rows
from test_turn_legs import FIXTURES, turn_fixture

from gideon.api.settings import RecordCoordinates
from gideon.host.index import treatment
from gideon.turn import citation, risk
from gideon.turn.scope import read_court_file
from gideon.turn.states import State, TurnFailure

TREATMENT_QUERY = (
    "SELECT cluster_id, state, signals FROM public.cluster_treatment "
    "WHERE gen_id = %s AND cluster_id = ANY(%s)"
)
SOURCE_QUERY = (
    "SELECT doc_id, case_name, court, decided_date, decided_date_is_approximate "
    "FROM public.opinions WHERE doc_id = ANY(%s)"
)


class TurnRisk(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        generation_password = directory / "generation-password"
        generation_password.write_text("fictitious generation credential\n", encoding="utf-8")
        corpus_password = directory / "corpus-password"
        corpus_password.write_text("fictitious corpus credential\n", encoding="utf-8")
        self.record = RecordCoordinates("record.example.invalid", 6543, "fictitious-generation-db", "reader", generation_password)
        self.corpus = RecordCoordinates("corpus.example.invalid", 6544, "fictitious-corpus-db", "reader", corpus_password)
        self.connection, self.cursor = record_with_rows(())
        self.source_connection, self.source_cursor = record_with_rows(())
        self.connect = AsyncMock(side_effect=self.connect_record)

        fixture = turn_fixture("cluster-treatment.json")
        self.gen_id: str = fixture["gen_id"]
        self.clusters: dict[str, int] = fixture["clusters"]
        self.rows = {row["cluster_id"]: (row["cluster_id"], row["state"], row["signals"]) for row in fixture["rows"]}
        self.opinions = {
            row["doc_id"]: (row["doc_id"], row["case_name"], row["court"], date.fromisoformat(row["decided_date"]),
                            row["decided_date_is_approximate"])
            for row in fixture["opinions"]
        }
        self.cursor.fetchall.return_value = list(self.rows.values())
        self.source_cursor.fetchall.return_value = [
            self.opinions[self.rows[self.clusters[form]][2][0]["doc_id"]] for form in ("pattern", "caution")
        ]

    def connect_record(self, *, dbname: str, **_: object) -> MagicMock:
        if dbname == self.record.database_name:
            return self.connection
        self.assertEqual(dbname, self.corpus.database_name)
        return self.source_connection

    async def read(
        self, clusters: Iterable[int] | None = None, *, timeout: float = risk.RISK_TIMEOUT_SECONDS,
    ) -> Mapping[int, risk.TreatmentSignal]:
        return await risk.read_treatment(
            self.record, self.corpus, self.gen_id, self.clusters.values() if clusters is None else clusters,
            connect=self.connect, timeout=timeout,
        )

    async def assert_refused(self, state: State, *, timeout: float = risk.RISK_TIMEOUT_SECONDS) -> None:
        with self.assertRaises(TurnFailure) as caught:
            await self.read(timeout=timeout)
        failure = caught.exception
        self.assertEqual((failure.state, failure.word), (state, "treatment"))
        self.assertEqual(failure.to_body()["error"]["param"], "treatment")
        for opinion in self.opinions.values():
            self.assertNotIn(opinion[1], repr(failure.to_body()))

    async def test_generation_rows_render_their_chosen_sources(self) -> None:
        ids = list(self.clusters.values())
        signals = await self.read([*ids, ids[0]])
        self.assertEqual(set(signals), set(self.rows))
        self.assertEqual(self.connect.await_args_list, [
            call(
                host=record.host, port=record.port, dbname=record.database_name, user=record.role,
                password=record.password_file.read_text(encoding="utf-8").strip(), autocommit=True,
            )
            for record in (self.record, self.corpus)
        ])
        self.cursor.execute.assert_awaited_once_with(TREATMENT_QUERY, (self.gen_id, ids))
        documents = [self.rows[self.clusters[form]][2][0]["doc_id"] for form in ("pattern", "caution")]
        self.source_cursor.execute.assert_awaited_once_with(SOURCE_QUERY, (documents,))
        self.connection.close.assert_awaited_once()
        self.source_connection.close.assert_awaited_once()

        for form, doc_id in zip(("pattern", "caution"), documents, strict=True):
            cluster_id = self.clusters[form]
            _, name, court, decided, approximate = self.opinions[doc_id]
            element = self.rows[cluster_id][2][0]
            self.assertEqual(signals[cluster_id], risk.TreatmentSignal(
                element["state"], element["source"], element["signal"], element["qualifier"],
                name, court, None if approximate else decided.year,
            ))
        listed_cluster = self.clusters["list"]
        listed = self.rows[listed_cluster][2][0]
        self.assertEqual(signals[listed_cluster], risk.TreatmentSignal(
            listed["state"], listed["source"], listed["signal"], listed["qualifier"],
            listed["overruling_name"], None, listed["overruling_year"],
        ))
        for selected in signals.values():
            assert selected.name is not None
            self.assertNotIn(selected.name, repr(selected))
            self.assertNotIn(selected.name, repr(signals))

        fixture = test_turn_citation.RenderedCitation()
        fixture.setUp()
        base = fixture.hit("per curiam")
        baseline = fixture.fixture["examples"]["per curiam"]["expected"]
        courts = read_court_file(FIXTURES / "courts.json")
        for form, parenthetical in (
            ("pattern", "(overruled in part — see Fictitious Lantern, 11th Cir. 2097)"),
            ("list", "(overruled by Fictitious Quartz, 2098)"),
            ("caution", "(negative cite: Fictitious Kestrel, 1st Cir. — check)"),
            ("unchecked", ""),
        ):
            with self.subTest(form=form):
                signal = signals.get(self.clusters[form])
                rendered_risk = None
                if signal is not None:
                    court_form = courts.find_citation_form(signal.court_id) if signal.court_id is not None else None
                    rendered_risk = citation.RiskSignal(
                        signal.state, signal.source, signal.signal, signal.qualifier, signal.name, court_form, signal.year,
                    )
                expected = baseline.replace(" (per curiam)", f" {parenthetical} (per curiam)") if parenthetical else baseline
                self.assertEqual(citation.render_citation(replace(base, risk=rendered_risk)), expected)

    async def test_first_list_element_in_stored_order_wins_over_patterns_and_other_list_entries(self) -> None:
        cluster_id, state, (first, pattern) = self.rows[self.clusters["list"]]
        second = {**first, "row_id": "a" * 64, "overruling_name": "Fictitious Second v. Beacon",
                  "overruling_year": first["overruling_year"] + 1}
        self.assertLess(second["row_id"], first["row_id"])
        self.cursor.fetchall.return_value = [(cluster_id, state, [pattern, first, second])]
        signals = await self.read((cluster_id,))
        self.assertEqual(signals[cluster_id].name, first["overruling_name"])
        self.connect.assert_awaited_once()
        self.source_cursor.execute.assert_not_awaited()

    async def test_patterns_match_the_cluster_state_then_latest_year_and_citation_id(self) -> None:
        cluster_id, state, (chosen,) = self.rows[self.clusters["pattern"]]
        others = (
            {**chosen, "citation_id": "a" * 64, "doc_id": "4" * 64, "year": chosen["year"] - 1},
            {**chosen, "citation_id": "c" * 64, "doc_id": "5" * 64},
            {**chosen, "citation_id": "d" * 64, "doc_id": "6" * 64, "year": chosen["year"] + 1, "state": "caution"},
        )
        doc_id = chosen["doc_id"]
        self.cursor.fetchall.return_value = [(cluster_id, state, [*others, chosen])]
        self.source_cursor.fetchall.return_value = [self.opinions[doc_id]]
        self.assertEqual((await self.read((cluster_id,)))[cluster_id].name, self.opinions[doc_id][1])
        self.source_cursor.execute.assert_awaited_once_with(SOURCE_QUERY, ([doc_id],))

    async def test_two_clusters_can_share_one_unnamed_source_opinion(self) -> None:
        cluster_id, state, (pattern,) = self.rows[self.clusters["pattern"]]
        other = self.clusters["unchecked"]
        doc_id = pattern["doc_id"]
        _, _, court, day, approximate = self.opinions[doc_id]
        self.cursor.fetchall.return_value = [(cluster_id, state, [pattern]), (other, state, [pattern])]
        self.source_cursor.fetchall.return_value = [(doc_id, None, court, day, approximate)]
        signals = await self.read((cluster_id, other))
        self.assertEqual(signals[cluster_id], signals[other])
        self.assertIsNone(signals[cluster_id].name)
        self.source_cursor.execute.assert_awaited_once_with(SOURCE_QUERY, ([doc_id],))

    async def test_a_set_with_no_row_uses_only_the_generation_record(self) -> None:
        self.cursor.fetchall.return_value = []
        cluster_id = self.clusters["unchecked"]
        self.assertEqual(await self.read((cluster_id,)), {})
        self.connect.assert_awaited_once()
        self.cursor.execute.assert_awaited_once_with(TREATMENT_QUERY, (self.gen_id, [cluster_id]))
        self.connection.close.assert_awaited_once()
        self.source_connection.close.assert_not_awaited()

    def test_signal_keys_match_the_materialized_arms(self) -> None:
        keys = {"pattern": treatment.PATTERN_ELEMENT_KEYS, "list": treatment.LIST_ELEMENT_KEYS}
        self.assertEqual(risk.PATTERN_ELEMENT_KEYS, keys["pattern"])
        self.assertEqual(risk.LIST_ELEMENT_KEYS, keys["list"])
        for _, _, signals in self.rows.values():
            for element in signals:
                self.assertEqual(element.keys(), keys[element["source"]])

    async def test_unexpected_duplicate_and_invalid_treatment_rows_refuse(self) -> None:
        row = self.rows[self.clusters["pattern"]]
        cluster, state, signals = row
        for rows in (
            (row, row), ((max(self.clusters.values()) + 1, state, signals),), ((True, state, signals),),
            ((cluster, "unchecked", signals),), ((cluster, state),), ([cluster, state, signals],),
        ):
            with self.subTest(rows=rows):
                self.cursor.fetchall.return_value = rows
                await self.assert_refused(State.RECORD_REPLY_INVALID)
        self.source_cursor.execute.assert_not_awaited()

    async def test_empty_or_malformed_signal_elements_refuse_even_in_an_unselected_arm(self) -> None:
        cluster, state, (listed, pattern) = self.rows[self.clusters["list"]]
        invalid: tuple[object, ...] = (
            None, [],
            [listed, None], [listed, {**pattern, "source": "llm"}],
            [listed, {**pattern, "state": "unchecked"}], [listed, {**pattern, "signal": "fictitious signal"}],
            [listed, {**pattern, "qualifier": ["fictitious qualifier"]}],
            [listed, {**pattern, "doc_id": ""}], [listed, {**pattern, "citation_id": None}],
            [listed, {**pattern, "year": True}], [listed, {**pattern, "year": str(pattern["year"])}],
            [listed, {key: value for key, value in pattern.items() if key != "citation_id"}],
            [{key: value for key, value in listed.items() if key != "overruling_name"}],
            [{**listed, "overruling_year": None}], [{**listed, "overruling_name": 3}],
            [{**listed, "state": "caution"}], [{**pattern, "state": "caution"}],
        )
        for signals in invalid:
            with self.subTest(signals=signals):
                self.cursor.fetchall.return_value = [(cluster, state, signals)]
                await self.assert_refused(State.RECORD_REPLY_INVALID)
        self.cursor.fetchall.return_value = [(cluster, "caution", [listed, {**pattern, "state": "caution"}])]
        await self.assert_refused(State.RECORD_REPLY_INVALID)
        self.source_cursor.execute.assert_not_awaited()

    async def test_missing_unexpected_duplicate_and_malformed_opinions_refuse(self) -> None:
        pattern, caution = self.source_cursor.fetchall.return_value
        for rows in (
            [], [pattern], [pattern, pattern, caution], [pattern, caution, ("fictitious-extra", *pattern[1:])],
            [pattern[:-1], caution], [list(pattern), caution], [(pattern[0], 3, *pattern[2:]), caution],
            [(pattern[0], pattern[1], None, *pattern[3:]), caution],
            [(*pattern[:3], pattern[3].isoformat(), pattern[4]), caution], [(*pattern[:-1], 1), caution],
        ):
            with self.subTest(rows=rows):
                self.source_cursor.fetchall.return_value = rows
                await self.assert_refused(State.RECORD_REPLY_INVALID)

    async def test_record_failures_and_decoding_errors_map_on_both_connections(self) -> None:
        sentinel = next(iter(self.opinions.values()))[1]
        for operation, error, state in (
            (self.cursor.execute, OperationalError, State.RECORD_UNAVAILABLE),
            (self.source_cursor.execute, OperationalError, State.RECORD_UNAVAILABLE),
            (self.cursor.fetchall, DataError, State.RECORD_REPLY_INVALID),
            (self.source_cursor.fetchall, DataError, State.RECORD_REPLY_INVALID),
        ):
            operation.side_effect = error(sentinel)
            with self.subTest(operation=operation):
                await self.assert_refused(state)
            operation.side_effect = None
        def unreachable(failed_record: RecordCoordinates, *, dbname: str, **kwargs: object) -> MagicMock:
            if dbname == failed_record.database_name:
                raise OperationalError(sentinel)
            return self.connect_record(dbname=dbname, **kwargs)

        for failed_record in (self.record, self.corpus):
            self.connect.side_effect = partial(unreachable, failed_record)
            with self.subTest(record=failed_record.database_name):
                await self.assert_refused(State.RECORD_UNAVAILABLE)

    async def test_missing_or_empty_credentials_refuse_under_treatment(self) -> None:
        for record in (self.record, self.corpus):
            path = record.password_file
            original = path.read_text(encoding="utf-8")
            with self.subTest(record=record.database_name):
                path.unlink()
                await self.assert_refused(State.RECORD_UNAVAILABLE)
                path.write_text(" \n", encoding="utf-8")
                await self.assert_refused(State.RECORD_UNAVAILABLE)
                path.write_text(original, encoding="utf-8")

    async def test_one_deadline_covers_both_connections_and_statements(self) -> None:
        async def stall(*_: object, **__: object) -> MagicMock:
            return await asyncio.Future()

        async def connect(operation: str, *, dbname: str, **kwargs: object) -> MagicMock:
            side = "generation" if dbname == self.record.database_name else "corpus"
            if operation == f"{side} connect":
                return await stall()
            return self.connect_record(dbname=dbname, **kwargs)

        wait = asyncio.wait
        for operation in ("generation connect", "generation execute", "corpus connect", "corpus execute"):
            self.connect.side_effect = partial(connect, operation)
            self.cursor.execute.side_effect = stall if operation == "generation execute" else None
            self.source_cursor.execute.side_effect = stall if operation == "corpus execute" else None
            with self.subTest(operation=operation), patch.object(asyncio, "wait", wraps=wait) as deadline:
                self.connection.close.reset_mock()
                self.source_connection.close.reset_mock()
                await self.assert_refused(State.RETRIEVAL_TIMEOUT, timeout=0)
                deadline.assert_awaited_once()
                self.assertEqual(self.connection.close.await_count, int(operation != "generation connect"))
                self.assertEqual(self.source_connection.close.await_count, int(operation == "corpus execute"))

    async def test_hang_up_closes_the_active_socket_before_waiting_for_the_driver(self) -> None:
        async def stall(reading: asyncio.Event, closed: asyncio.Event, cancelled: asyncio.Event, *_: object) -> None:
            reading.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.wait_for(closed.wait(), timeout=1)
                cancelled.set()

        async def close(closed: asyncio.Event) -> None:
            await asyncio.sleep(0)
            closed.set()

        for cursor, connection in ((self.cursor, self.connection), (self.source_cursor, self.source_connection)):
            reading, closed, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
            cursor.execute.side_effect = partial(stall, reading, closed, cancelled)
            connection.close.side_effect = partial(close, closed)
            with self.subTest(corpus=cursor is self.source_cursor):
                self.connection.close.reset_mock()
                self.source_connection.close.reset_mock()
                async with anyio.create_task_group() as group:
                    group.start_soon(partial(
                        risk.read_treatment, self.record, self.corpus, self.gen_id, self.clusters.values(),
                        connect=self.connect,
                    ))
                    with anyio.fail_after(1):
                        await reading.wait()
                    group.cancel_scope.cancel()
                connection.close.assert_awaited_once()
                self.connection.close.assert_awaited_once()
                self.assertTrue(closed.is_set())
                self.assertTrue(cancelled.is_set())
            cursor.execute.side_effect = None
            connection.close.side_effect = None
