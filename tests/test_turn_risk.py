"""Generation treatment reads, deterministic selection, and connection cleanup."""

import asyncio
import tempfile
import unittest
from collections.abc import Iterable, Sequence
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
from gideon.worker import treatment as worker_treatment
from gideon.worker.sections import SECTION_TYPES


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
        self.binding = risk.TreatmentBinding(
            fixture["gen_id"], frozenset(fixture["court_ids"]), frozenset(fixture["snapshot_dates"]),
        )
        self.pipeline: str = fixture["pipeline"]
        self.pattern_set: str = fixture["pattern_set"]
        self.clusters: dict[str, int] = fixture["clusters"]
        self.rows = {row["cluster_id"]: (row["cluster_id"], row["state"], row["signals"]) for row in fixture["rows"]}
        self.counts = dict(fixture["citing_counts"])
        self.findings = [
            (row["cluster_id"], row["reason"], row["signal"], row["qualifier"], row["section"],
             row["citation_id"], row["doc_id"])
            for row in fixture["findings"]
        ]
        self.opinions = {
            row["doc_id"]: (row["doc_id"], row["case_name"], row["court"], date.fromisoformat(row["decided_date"]),
                            row["decided_date_is_approximate"], row["decided_date_contradicted"])
            for row in fixture["opinions"]
        }
        self.generation_replies: dict[str, Sequence[object]] = {
            risk._PIPELINE_SQL: [(self.pipeline,)], risk._PATTERN_SET_SQL: [(True, self.pattern_set, True)],
            risk._TREATMENT_SQL: list(self.rows.values()),
        }
        self.corpus_replies: dict[str, Sequence[object]] = {
            risk._COUNTS_SQL: list(self.counts.items()), risk._FINDINGS_SQL: self.findings,
            risk._SOURCES_SQL: list(self.opinions.values()),
        }
        for cursor, replies in ((self.cursor, self.generation_replies), (self.source_cursor, self.corpus_replies)):
            cursor.execute.side_effect = partial(self.reply, cursor, replies)

    async def reply(self, cursor: AsyncMock, replies: dict[str, Sequence[object]], query: str, _: object) -> None:
        cursor.fetchall.return_value = replies[query]

    def connect_record(self, *, dbname: str, **_: object) -> MagicMock:
        if dbname == self.record.database_name:
            return self.connection
        self.assertEqual(dbname, self.corpus.database_name)
        return self.source_connection

    async def read(
        self, clusters: Iterable[int] | None = None, *, timeout: float = risk.RISK_TIMEOUT_SECONDS,
    ) -> risk.TreatmentRead:
        return await risk.read_treatment(
            self.record, self.corpus, self.binding, self.clusters.values() if clusters is None else clusters,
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
        result = await self.read([*ids, ids[0]])
        signals = result.named_signals
        self.assertEqual(set(signals), set(self.rows))
        self.assertEqual(self.connect.await_args_list, [
            call(
                host=record.host, port=record.port, dbname=record.database_name, user=record.role,
                password=record.password_file.read_text(encoding="utf-8").strip(), autocommit=True,
            )
            for record in (self.record, self.corpus)
        ])
        self.assertEqual(self.cursor.execute.await_args_list, [
            call(risk._PIPELINE_SQL, (self.binding.gen_id,)), call(risk._PATTERN_SET_SQL, (self.binding.gen_id,)),
            call(risk._TREATMENT_SQL, (self.binding.gen_id, ids)),
        ])
        universe = (self.pipeline, ids, sorted(self.binding.snapshot_dates), sorted(self.binding.court_ids))
        self.assertEqual(self.source_cursor.execute.await_args_list, [
            call(risk._COUNTS_SQL, universe),
            call(risk._FINDINGS_SQL, (*universe, self.pattern_set, list(risk.NO_STATE_REASONS))),
            call(risk._SOURCES_SQL, (sorted(self.opinions), *universe)),
        ])
        documents = [self.rows[self.clusters[form]][2][0]["doc_id"] for form in ("pattern", "caution")]
        self.connection.close.assert_awaited_once()
        self.source_connection.close.assert_awaited_once()

        for form, doc_id in zip(("pattern", "caution"), documents, strict=True):
            cluster_id = self.clusters[form]
            _, name, court, decided, approximate, contradicted = self.opinions[doc_id]
            element = self.rows[cluster_id][2][0]
            self.assertEqual(signals[cluster_id], risk.TreatmentSignal(
                element["state"], element["source"], element["signal"], element["qualifier"],
                name, court, None if approximate or contradicted else decided.year,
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
            ("pattern", "(overruled in part — see Lantern, 11th Cir. 2097)"),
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

    async def test_facts_keep_all_signals_and_findings_for_every_requested_case(self) -> None:
        result = await self.read()
        self.assertTrue(result.recorded)
        self.assertEqual(result.facts.keys(), set(self.clusters.values()))

        def citing_opinion(doc_id: str) -> risk.CitingOpinion:
            _, name, court, decided, approximate, contradicted = self.opinions[doc_id]
            return risk.CitingOpinion(doc_id, name, court, None if approximate or contradicted else decided.year)

        for form, cluster in self.clusters.items():
            with self.subTest(form=form):
                _, state, elements = self.rows.get(cluster, (cluster, "unchecked", []))
                panel_signals = []
                for element in elements:
                    args = (element["source"], element["state"], element["signal"], element["qualifier"])
                    if element["source"] == "pattern":
                        panel_signals.append(risk.PanelSignal(
                            *args, section=element["section"], citation_id=element["citation_id"],
                            opinion=citing_opinion(element["doc_id"]),
                        ))
                    else:
                        panel_signals.append(risk.PanelSignal(
                            *args, overruling_name=element["overruling_name"], overruling_year=element["overruling_year"],
                        ))
                findings = tuple(
                    risk.NoStateFinding(reason, signal, qualifier, section, citation_id, citing_opinion(doc_id))
                    for target, reason, signal, qualifier, section, citation_id, doc_id in self.findings
                    if target == cluster
                )
                self.assertEqual(result.facts[cluster], risk.TreatmentFacts(
                    state, self.counts.get(cluster, 0), tuple(panel_signals), findings,
                ))
                for element in elements:
                    if element["source"] == "list":
                        self.assertNotIn(element["overruling_name"], repr(result))
        for _, name, *_ in self.opinions.values():
            self.assertNotIn(name, repr(result))

        # One opinion in the cited case supplies both a signal and a finding.
        cluster = self.clusters["pattern"]
        element, = self.rows[cluster][2]
        self.assertEqual(element["citing_cluster"], cluster)
        facts = result.facts[cluster]
        self.assertEqual(facts.citing_count, 1)
        self.assertIs(facts.signals[0].opinion, facts.findings[0].opinion)

    async def test_distinct_documents_across_signals_and_findings_cannot_exceed_the_count(self) -> None:
        cluster = self.clusters["pattern"]
        finding = next(row for row in self.findings if row[0] == cluster)
        other_doc = next(doc_id for doc_id in self.opinions if doc_id != finding[-1])
        self.corpus_replies[risk._FINDINGS_SQL] = [(*finding[:-1], other_doc)]
        await self.assert_refused(State.RECORD_REPLY_INVALID)
        self.assertEqual([statement.args[0] for statement in self.source_cursor.execute.await_args_list], [
            risk._COUNTS_SQL, risk._FINDINGS_SQL,
        ])

    def test_corpus_queries_follow_ready_citing_edges_in_the_pinned_universe(self) -> None:
        for query in (risk._COUNTS_SQL, risk._FINDINGS_SQL, risk._SOURCES_SQL):
            with self.subTest(query=query):
                for condition in (
                    "c.pipeline = %s", "c.to_cluster = ANY(%s::bigint[])", "d.status = 'ready'",
                    "d.source_snapshot = ANY(%s::date[])", "o.court = ANY(%s)",
                    "public.documents", "public.opinions", "public.citations",
                ):
                    self.assertIn(condition, query)
                self.assertRegex(query, r"(?:d\.doc_id = c\.doc_id|c\.doc_id = o\.doc_id)")
        self.assertIn("count(DISTINCT c.doc_id)", risk._COUNTS_SQL)
        self.assertIn("GROUP BY c.to_cluster", risk._COUNTS_SQL)
        self.assertNotIn("o.cluster_id", risk._COUNTS_SQL)
        self.assertTrue(risk._SOURCES_SQL.startswith(
            "SELECT o.doc_id, o.case_name, o.court, o.decided_date, o.decided_date_is_approximate, "
            "o.decided_date_contradicted FROM public.opinions AS o "
        ))
        self.assertIn("o.doc_id = ANY(%s)", risk._SOURCES_SQL)
        for condition in (
            "s.citation_id = c.citation_id", "s.pipeline = c.pipeline", "s.doc_id = c.doc_id",
            "s.pattern_set = %s", "s.signal_source = 'pattern'", "s.state IS NULL", "s.no_state_reason = ANY(%s)",
        ):
            self.assertIn(condition, risk._FINDINGS_SQL)
        self.assertIn("WHERE gen_id = %s ORDER BY written_at DESC LIMIT 1", risk._PATTERN_SET_SQL)

    async def test_first_list_element_in_stored_order_wins_over_patterns_and_other_list_entries(self) -> None:
        cluster_id, state, (first, pattern) = self.rows[self.clusters["list"]]
        second = {**first, "row_id": "a" * 64, "overruling_name": "Fictitious Second v. Beacon",
                  "overruling_year": first["overruling_year"] + 1}
        self.assertLess(second["row_id"], first["row_id"])
        self.generation_replies[risk._TREATMENT_SQL] = [
            (cluster_id, state, [pattern, first, second]) if row[0] == cluster_id else row for row in self.rows.values()
        ]
        result = await self.read()
        self.assertEqual(result.named_signals[cluster_id].name, first["overruling_name"])
        self.assertEqual([item.overruling_name for item in result.facts[cluster_id].signals], [
            None, first["overruling_name"], second["overruling_name"],
        ])

    async def test_patterns_match_the_cluster_state_then_latest_year_and_citation_id(self) -> None:
        cluster_id, state, (chosen,) = self.rows[self.clusters["pattern"]]
        others = (
            {**chosen, "citation_id": "a" * 64, "doc_id": "4" * 64, "year": chosen["year"] - 1},
            {**chosen, "citation_id": "c" * 64, "doc_id": "5" * 64},
            {**chosen, "citation_id": "d" * 64, "doc_id": "6" * 64, "year": chosen["year"] + 1, "state": "caution"},
        )
        doc_id = chosen["doc_id"]
        self.generation_replies[risk._TREATMENT_SQL] = [(cluster_id, state, [*others, chosen])]
        self.corpus_replies[risk._COUNTS_SQL] = [(cluster_id, len(others) + 1)]
        self.corpus_replies[risk._FINDINGS_SQL] = []
        self.corpus_replies[risk._SOURCES_SQL] = [
            (item["doc_id"], f"Fictitious choice {index}", *self.opinions[doc_id][2:])
            for index, item in enumerate(others)
        ] + [self.opinions[doc_id]]
        result = await self.read((cluster_id,))
        self.assertEqual(result.named_signals[cluster_id].name, self.opinions[doc_id][1])
        self.assertEqual([signal.citation_id for signal in result.facts[cluster_id].signals], [
            item["citation_id"] for item in (*others, chosen)
        ])

    async def test_two_clusters_can_share_one_unnamed_source_opinion(self) -> None:
        cluster_id, state, (pattern,) = self.rows[self.clusters["pattern"]]
        other = self.clusters["unchecked"]
        doc_id = pattern["doc_id"]
        _, _, court, day, approximate, contradicted = self.opinions[doc_id]
        other_pattern = {**pattern, "citation_id": "a" * 64}
        self.generation_replies[risk._TREATMENT_SQL] = [(cluster_id, state, [pattern]), (other, state, [other_pattern])]
        self.corpus_replies[risk._COUNTS_SQL] = [(cluster_id, 1), (other, 1)]
        self.corpus_replies[risk._FINDINGS_SQL] = []
        self.corpus_replies[risk._SOURCES_SQL] = [(doc_id, None, court, day, approximate, contradicted)]
        result = await self.read((cluster_id, other))
        self.assertEqual(result.named_signals[cluster_id], result.named_signals[other])
        self.assertIsNone(result.named_signals[cluster_id].name)
        self.assertEqual(self.source_cursor.execute.await_args_list[-1].args[1][0], [doc_id])

    async def test_citing_opinion_year_follows_the_recorded_date_flags(self) -> None:
        cluster_id = self.clusters["pattern"]
        element, = self.rows[cluster_id][2]
        doc_id = element["doc_id"]
        year = self.opinions[doc_id][3].year
        for approximate, mark, expected in (
            (False, True, None), (False, False, year), (False, None, year), (True, False, None),
        ):
            with self.subTest(approximate=approximate, mark=mark):
                self.corpus_replies[risk._SOURCES_SQL] = [
                    (*row[:4], approximate, mark) if row[0] == doc_id else row for row in self.opinions.values()
                ]
                result = await self.read()
                self.assertEqual(result.named_signals[cluster_id].year, expected)
                signal, = result.facts[cluster_id].signals
                assert signal.opinion is not None
                self.assertEqual(signal.opinion.year, expected)

    async def test_no_recorded_treatment_uses_only_the_generation_record(self) -> None:
        for rows in ([(False, None, None)], []):
            with self.subTest(rows=rows):
                self.generation_replies[risk._PATTERN_SET_SQL] = rows
                self.connect.reset_mock()
                self.cursor.execute.reset_mock()
                self.connection.close.reset_mock()
                self.assertEqual(await self.read(), risk.TreatmentRead(False, {}, {}))
                self.connect.assert_awaited_once()
                self.assertEqual(self.cursor.execute.await_args_list, [
                    call(risk._PIPELINE_SQL, (self.binding.gen_id,)), call(risk._PATTERN_SET_SQL, (self.binding.gen_id,)),
                ])
                self.connection.close.assert_awaited_once()
                self.source_cursor.execute.assert_not_awaited()
                self.source_connection.close.assert_not_awaited()

    async def test_a_report_without_pattern_signals_names_list_signals_and_reads_no_panel_facts(self) -> None:
        self.generation_replies[risk._PATTERN_SET_SQL] = [(True, self.pattern_set, False)]
        listed = self.clusters["list"]
        state, signals = self.rows[listed][1], [
            element for element in self.rows[listed][2] if element["source"] == "list"
        ]
        self.generation_replies[risk._TREATMENT_SQL] = [(listed, state, signals)]
        result = await self.read()
        self.assertTrue(result.recorded)
        self.assertEqual(set(result.named_signals), {listed})
        self.assertEqual(result.named_signals[listed].source, "list")
        self.assertEqual(result.facts, {})
        self.source_cursor.execute.assert_not_awaited()

    async def test_a_report_without_pattern_signals_refuses_a_pattern_element(self) -> None:
        self.generation_replies[risk._PATTERN_SET_SQL] = [(True, self.pattern_set, False)]
        await self.assert_refused(State.RECORD_REPLY_INVALID)
        self.source_cursor.execute.assert_not_awaited()

    def test_signal_keys_match_the_materialized_arms(self) -> None:
        keys = {"pattern": treatment.PATTERN_ELEMENT_KEYS, "list": treatment.LIST_ELEMENT_KEYS}
        self.assertEqual(risk.PATTERN_ELEMENT_KEYS, keys["pattern"])
        self.assertEqual(risk.LIST_ELEMENT_KEYS, keys["list"])
        for _, _, signals in self.rows.values():
            for element in signals:
                self.assertEqual(element.keys(), keys[element["source"]])

    def test_worker_and_report_vocabularies(self) -> None:
        self.assertEqual(risk.NO_STATE_REASONS, tuple(reason for reason in worker_treatment.NO_STATE_REASONS
                                                      if reason != "unresolved"))
        self.assertEqual(risk._HOLDING_SECTIONS, worker_treatment.HOLDING_SECTIONS)
        self.assertEqual(set(citation.SECTION_LABELS), set(SECTION_TYPES))
        self.assertEqual(set(citation.SIGNAL_WORDS), set(worker_treatment.TREATMENT_SIGNALS))
        self.assertEqual(set(citation.QUALIFIER_WORDS), set(worker_treatment.QUALIFIERS))
        self.assertEqual(risk._PATTERN_SET.pattern, treatment.PATTERN_SET_PATTERN)

    async def test_missing_or_malformed_generation_pipeline_refuses(self) -> None:
        for rows in ([], [(self.pipeline,), (self.pipeline,)], [[self.pipeline]], [()], [(True,)], [("fictitious",)]):
            with self.subTest(rows=rows):
                self.generation_replies[risk._PIPELINE_SQL] = rows
                await self.assert_refused(State.RECORD_REPLY_INVALID)
        self.source_cursor.execute.assert_not_awaited()

    async def test_missing_or_malformed_pattern_set_in_recorded_treatment_refuses(self) -> None:
        for rows in (
            [(True, None, True)], [(True, 999, True)], [(True, "treatment/patterns@0", True)],
            [(True, "treatment/patterns@01", True)], [(True, self.pattern_set + " ", True)],
            [(1, self.pattern_set, True)], [(False, self.pattern_set, True)], [(False, None, False)],
            [(True, self.pattern_set, None)], [(True, self.pattern_set, 1)], [(True, self.pattern_set)],
            [(True,)], [[True, self.pattern_set, True]],
            [(True, self.pattern_set, True), (True, self.pattern_set, True)],
        ):
            with self.subTest(rows=rows):
                self.generation_replies[risk._PATTERN_SET_SQL] = rows
                await self.assert_refused(State.RECORD_REPLY_INVALID)
        self.source_cursor.execute.assert_not_awaited()

    async def test_duplicate_unexpected_and_malformed_citing_counts_refuse(self) -> None:
        cluster = self.clusters["pattern"]
        row = (cluster, self.counts[cluster])
        for rows in (
            [row, row], [(max(self.clusters.values()) + 1, row[1])], [(True, row[1])],
            [(cluster, -1)], [(cluster, True)], [(cluster, str(row[1]))], [(cluster,)], [list(row)],
        ):
            with self.subTest(rows=rows):
                self.corpus_replies[risk._COUNTS_SQL] = rows
                await self.assert_refused(State.RECORD_REPLY_INVALID)

    async def test_duplicate_unexpected_and_malformed_no_state_findings_refuse(self) -> None:
        row = self.findings[0]
        invalid_rows = [
            (*row[:index], value, *row[index + 1:])
            for index, value in (
                (0, max(self.clusters.values()) + 1), (0, True), (1, "unresolved"), (1, "fictitious reason"),
                (2, "fictitious signal"), (3, "fictitious qualifier"), (4, "fictitious section"), (4, "majority"),
                (5, ""), (6, None),
            )
        ]
        replies: list[Sequence[object]] = [[row, row], [row[:-1]], [list(row)]]
        replies.extend([invalid] for invalid in invalid_rows)
        for rows in replies:
            with self.subTest(rows=rows):
                self.corpus_replies[risk._FINDINGS_SQL] = rows
                await self.assert_refused(State.RECORD_REPLY_INVALID)

    async def test_unexpected_duplicate_and_invalid_treatment_rows_refuse(self) -> None:
        row = self.rows[self.clusters["pattern"]]
        cluster, state, signals = row
        for rows in (
            (row, row), ((max(self.clusters.values()) + 1, state, signals),), ((True, state, signals),),
            ((cluster, "unchecked", signals),), ((cluster, state),), ([cluster, state, signals],),
        ):
            with self.subTest(rows=rows):
                self.generation_replies[risk._TREATMENT_SQL] = rows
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
            [listed, {**pattern, "pattern_set": "treatment/patterns@1000"}], [listed, {**pattern, "section": "dissent"}],
            [listed, {**pattern, "citing_cluster": True}], [listed, {**pattern, "court": []}],
            [listed, {**pattern, "year": True}], [listed, {**pattern, "year": str(pattern["year"])}],
            [listed, {key: value for key, value in pattern.items() if key != "citation_id"}],
            [{key: value for key, value in listed.items() if key != "overruling_name"}],
            [{**listed, "overruling_year": None}], [{**listed, "overruling_name": 3}],
            [{**listed, "row_id": None}], [{**listed, "overruling_resolution": "fictitious resolution"}],
            [{**listed, "overruling_cite": True}], [{**listed, "overruling_docket": 5}],
            [{**listed, "overruling_cluster": False}],
            [{**listed, "state": "caution"}], [{**pattern, "state": "caution"}],
        )
        for signals in invalid:
            with self.subTest(signals=signals):
                self.generation_replies[risk._TREATMENT_SQL] = [(cluster, state, signals)]
                await self.assert_refused(State.RECORD_REPLY_INVALID)
        self.generation_replies[risk._TREATMENT_SQL] = [(cluster, "caution", [listed, {**pattern, "state": "caution"}])]
        await self.assert_refused(State.RECORD_REPLY_INVALID)
        self.source_cursor.execute.assert_not_awaited()

    async def test_missing_unexpected_duplicate_and_malformed_opinions_refuse(self) -> None:
        pattern, *other_opinions = self.opinions.values()
        for rows in (
            [], other_opinions, [pattern, pattern, *other_opinions],
            [pattern, *other_opinions, ("fictitious-extra", *pattern[1:])],
            [pattern[:-1], *other_opinions], [list(pattern), *other_opinions],
            [(pattern[0], 3, *pattern[2:]), *other_opinions],
            [(pattern[0], pattern[1], None, *pattern[3:]), *other_opinions],
            [(*pattern[:3], pattern[3].isoformat(), *pattern[4:]), *other_opinions],
            [(*pattern[:4], 1, pattern[5]), *other_opinions], [(*pattern[:-1], 1), *other_opinions],
        ):
            with self.subTest(rows=rows):
                self.corpus_replies[risk._SOURCES_SQL] = rows
                await self.assert_refused(State.RECORD_REPLY_INVALID)

    async def test_record_failures_and_decoding_errors_map_on_both_connections(self) -> None:
        sentinel = next(iter(self.opinions.values()))[1]
        for operation, error, state in (
            (self.cursor.execute, OperationalError, State.RECORD_UNAVAILABLE),
            (self.source_cursor.execute, OperationalError, State.RECORD_UNAVAILABLE),
            (self.cursor.fetchall, DataError, State.RECORD_REPLY_INVALID),
            (self.source_cursor.fetchall, DataError, State.RECORD_REPLY_INVALID),
        ):
            original = operation.side_effect
            operation.side_effect = error(sentinel)
            with self.subTest(operation=operation):
                await self.assert_refused(state)
            operation.side_effect = original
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

    async def test_one_deadline_covers_both_connections_and_every_statement(self) -> None:
        async def connect(*, dbname: str, **kwargs: object) -> MagicMock:
            if dbname == operation:
                await asyncio.Future()
            return self.connect_record(dbname=dbname, **kwargs)

        async def execute(cursor: AsyncMock, replies: dict[str, Sequence[object]], query: str, params: object) -> None:
            if query == operation:
                await asyncio.Future()
            await self.reply(cursor, replies, query, params)

        self.connect.side_effect = connect
        self.cursor.execute.side_effect = partial(execute, self.cursor, self.generation_replies)
        self.source_cursor.execute.side_effect = partial(execute, self.source_cursor, self.corpus_replies)
        for operation in (self.record.database_name, *self.generation_replies,
                          self.corpus.database_name, *self.corpus_replies):
            with self.subTest(operation=operation), patch.object(asyncio, "wait", wraps=asyncio.wait) as deadline:
                self.connection.close.reset_mock()
                self.source_connection.close.reset_mock()
                await self.assert_refused(State.RETRIEVAL_TIMEOUT, timeout=0)
                deadline.assert_awaited_once()
                self.assertEqual(self.connection.close.await_count, int(operation != self.record.database_name))
                self.assertEqual(self.source_connection.close.await_count, int(operation in self.corpus_replies))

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
            original = cursor.execute.side_effect
            cursor.execute.side_effect = partial(stall, reading, closed, cancelled)
            connection.close.side_effect = partial(close, closed)
            with self.subTest(corpus=cursor is self.source_cursor):
                self.connection.close.reset_mock()
                self.source_connection.close.reset_mock()
                async with anyio.create_task_group() as group:
                    group.start_soon(partial(
                        risk.read_treatment, self.record, self.corpus, self.binding, self.clusters.values(),
                        connect=self.connect,
                    ))
                    with anyio.fail_after(1):
                        await reading.wait()
                    group.cancel_scope.cancel()
                connection.close.assert_awaited_once()
                self.connection.close.assert_awaited_once()
                self.assertTrue(closed.is_set())
                self.assertTrue(cancelled.is_set())
            cursor.execute.side_effect = original
            connection.close.side_effect = None
