"""Generation treatment reads, deterministic selection, and connection cleanup."""

import asyncio
import tempfile
import unittest
from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import date
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import anyio
import test_turn_citation
from psycopg import DataError, OperationalError
from test_turn_generation import record_with_rows
from test_turn_legs import FIXTURES, turn_fixture

from gideon.api.settings import RecordCoordinates
from gideon.host.index import treatment
from gideon.turn import citation, panel, risk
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
        self.current_rows: list[dict[str, Any]] = fixture["current_rows"]
        self.counts: dict[int, int] = dict(fixture["citing_counts"])
        self.findings = [
            (row["cluster_id"], row["reason"], row["signal"], row["qualifier"], row["section"],
             row["citation_id"], row["doc_id"])
            for row in fixture["findings"]
        ]
        self.opinions = {
            row["doc_id"]: (row["doc_id"], row["case_name"], row["court"], date.fromisoformat(row["decided_date"]),
                            row["decided_date_is_approximate"], row["decided_date_contradicted"], None)
            for row in fixture["opinions"]
        }
        self.actor_opinions = {
            row["cluster_id"]: (row["cluster_id"], row["case_name"], row["court"], date.fromisoformat(row["decided_date"]),
                                row["decided_date_is_approximate"], row["decided_date_contradicted"], None)
            for row in fixture["actor_opinions"]
        }
        self.generation_replies: dict[str, Sequence[object]] = {
            risk._PIPELINE_SQL: [(self.pipeline,)], risk._PATTERN_SET_SQL: [(True, self.pattern_set, True, None)],
            risk._TREATMENT_SQL: list(self.rows.values()),
        }
        self.corpus_replies: dict[str, Sequence[object]] = {
            risk._COUNTS_SQL: [(cluster, count) for cluster, count in self.counts.items() if cluster in self.clusters.values()],
            risk._FINDINGS_SQL: self.findings,
            risk._SOURCES_SQL: list(self.opinions.values()),
        }
        for cursor, replies in ((self.cursor, self.generation_replies), (self.source_cursor, self.corpus_replies)):
            cursor.execute.side_effect = partial(self.reply, cursor, replies)

    async def reply(self, cursor: AsyncMock, replies: dict[str, Sequence[object]], query: str, _: object) -> None:
        cursor.fetchall.return_value = replies[query]

    def use_current_rows(self, rows: Sequence[dict[str, Any]]) -> list[int]:
        ids = [row["cluster_id"] for row in rows]
        documents = {element["doc_id"] for row in rows for element in row["signals"] if element["source"] == "pattern"}
        self.generation_replies[risk._TREATMENT_SQL] = [(row["cluster_id"], row["state"], row["signals"]) for row in rows]
        self.corpus_replies[risk._COUNTS_SQL] = [(cluster, self.counts[cluster]) for cluster in ids]
        self.corpus_replies[risk._FINDINGS_SQL] = [finding for finding in self.findings if finding[0] in ids]
        self.corpus_replies[risk._SOURCES_SQL] = [self.opinions[doc_id] for doc_id in sorted(documents)]
        return ids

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

    async def assert_refused(
        self, state: State, *, clusters: Iterable[int] | None = None, timeout: float = risk.RISK_TIMEOUT_SECONDS,
    ) -> None:
        with self.assertRaises(TurnFailure) as caught:
            await self.read(clusters, timeout=timeout)
        failure = caught.exception
        self.assertEqual((failure.state, failure.word), (state, "treatment"))
        self.assertEqual(failure.to_body()["error"]["param"], "treatment")
        for opinion in self.opinions.values():
            self.assertNotIn(opinion[1], repr(failure.to_body()))

    async def test_case_risk_follows_severity_then_rendered_cluster_then_lowest_id(self) -> None:
        treatment = await self.read()
        pattern = self.clusters["pattern"]
        listed = self.clusters["list"]
        caution = self.clusters["caution"]
        unchecked = self.clusters["unchecked"]
        uncited = self.clusters["uncited"]
        for members, rendered, expected in (
            ((listed, caution), caution, listed),
            ((pattern, listed), pattern, pattern),
            ((pattern, listed), listed, listed),
            ((listed, pattern, caution), caution, min(pattern, listed)),
            ((unchecked, caution), unchecked, caution),
            ((unchecked, uncited), uncited, uncited),
        ):
            with self.subTest(members=members, rendered=rendered):
                self.assertEqual(risk.risk_cluster(treatment, members, rendered), expected)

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
            _, name, court, decided, approximate, contradicted, _ = self.opinions[doc_id]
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
            _, name, court, decided, approximate, contradicted, _ = self.opinions[doc_id]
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

    async def test_recorded_rule_reads_own_and_picked_opinions_together(self) -> None:
        rule = "fictitious/map@42"
        self.generation_replies[risk._PATTERN_SET_SQL] = [(True, self.pattern_set, True, rule)]
        cluster = self.clusters["pattern"]
        row = self.rows[cluster]
        self.generation_replies[risk._TREATMENT_SQL] = [row]
        picked_doc = row[2][0]["doc_id"]
        picked_finding = next(item for item in self.findings if item[0] == cluster)
        own_doc = next(doc for doc in self.opinions if doc != picked_doc)
        own_finding = (*picked_finding[:-2], "fictitious-own-edge", own_doc)
        documents = sorted([own_doc, picked_doc])
        self.corpus_replies[risk._PICKED_COUNTS_SQL] = [(cluster, len(documents))]
        self.corpus_replies[risk._PICKED_FINDINGS_SQL] = [picked_finding, own_finding]
        self.corpus_replies[risk._PICKED_SOURCES_SQL] = [self.opinions[doc] for doc in documents]

        ids = [cluster]
        result = await self.read(ids)
        universe = (self.pipeline, ids, self.pipeline, rule, ids,
                    sorted(self.binding.snapshot_dates), sorted(self.binding.court_ids))
        self.assertEqual(self.source_cursor.execute.await_args_list, [
            call(risk._PICKED_COUNTS_SQL, universe),
            call(risk._PICKED_FINDINGS_SQL, (*universe, self.pattern_set, list(risk.NO_STATE_REASONS))),
            call(risk._PICKED_SOURCES_SQL, (documents, *universe)),
        ])
        facts = result.facts[cluster]
        self.assertEqual(facts.citing_count, len(documents))
        signal, = facts.signals
        assert signal.opinion is not None
        self.assertEqual(signal.opinion.doc_id, picked_doc)
        self.assertEqual(result.named_signals[cluster].name, self.opinions[picked_doc][1])
        self.assertEqual([finding.opinion.doc_id for finding in facts.findings], [picked_doc, own_doc])
        self.assertEqual(facts.findings[0].opinion, signal.opinion)
        inputs = panel.PanelInputs(facts.state, facts.citing_count, (), ())
        rendered = panel.build_panel(inputs, "2099-01-02")
        self.assertEqual(rendered.paragraphs[0], (
            f"{len(documents)} opinions in GIDEON's corpus as of January 2, 2099 cite this case."
        ))

        self.corpus_replies[risk._PICKED_COUNTS_SQL] = [(cluster, 1)]
        self.source_cursor.execute.reset_mock()
        await self.assert_refused(State.RECORD_REPLY_INVALID, clusters=ids)
        self.assertEqual([statement.args[0] for statement in self.source_cursor.execute.await_args_list], [
            risk._PICKED_COUNTS_SQL, risk._PICKED_FINDINGS_SQL,
        ])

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
            "o.decided_date_contradicted, o.caption_family_names FROM public.opinions AS o "
        ))
        self.assertIn("o.doc_id = ANY(%s)", risk._SOURCES_SQL)
        for condition in (
            "s.citation_id = c.citation_id", "s.pipeline = c.pipeline", "s.doc_id = c.doc_id",
            "s.pattern_set = %s", "s.signal_source = 'pattern'", "s.state IS NULL", "s.no_state_reason = ANY(%s)",
        ):
            self.assertIn(condition, risk._FINDINGS_SQL)
        self.assertIn("WHERE gen_id = %s ORDER BY written_at DESC LIMIT 1", risk._PATTERN_SET_SQL)
        for condition in (
            "SELECT DISTINCT ON (o.cluster_id)", "JOIN public.documents AS d ON d.doc_id = o.doc_id",
            "o.decided_date, o.decided_date_is_approximate, o.decided_date_contradicted, o.caption_family_names",
            "o.cluster_id = ANY(%s::bigint[])", "d.status = 'ready'", "d.source_snapshot = ANY(%s::date[])",
            "o.court = ANY(%s)", "ORDER BY o.cluster_id, o.doc_id",
        ):
            self.assertIn(condition, risk._ACTORS_SQL)

    def test_picked_queries_keep_both_indexed_arms_in_the_same_opinion_scope(self) -> None:
        for query in (risk._PICKED_COUNTS_SQL, risk._PICKED_FINDINGS_SQL, risk._PICKED_SOURCES_SQL):
            with self.subTest(query=query):
                sql = " ".join(query.split())
                self.assertIn(
                    "SELECT c.to_cluster, c.citation_id, c.doc_id, c.pipeline FROM public.citations AS c "
                    "WHERE c.pipeline = %s AND c.to_cluster = ANY(%s::bigint[]) UNION ALL "
                    "SELECT pick.to_cluster, c.citation_id, c.doc_id, c.pipeline FROM public.citation_picks AS pick "
                    "JOIN public.citations AS c ON c.citation_id = pick.citation_id AND c.pipeline = pick.pipeline "
                    "WHERE pick.pipeline = %s AND pick.rule = %s AND pick.to_cluster = ANY(%s::bigint[]) "
                    "AND c.to_cluster IS NULL", sql,
                )
                self.assertIn(risk.OPINION_SCOPE, sql)
        self.assertIn("count(DISTINCT c.doc_id)", risk._PICKED_COUNTS_SQL)
        self.assertIn("GROUP BY c.to_cluster", risk._PICKED_COUNTS_SQL)
        for query in (risk._PICKED_COUNTS_SQL, risk._PICKED_FINDINGS_SQL):
            self.assertIn(risk._CITING_OPINIONS_JOIN, query)
        for condition in (
            "JOIN public.citation_signals AS s",
            "s.citation_id = c.citation_id AND s.doc_id = c.doc_id AND s.pipeline = c.pipeline",
            "s.pattern_set = %s AND s.signal_source = 'pattern' AND s.state IS NULL", "s.no_state_reason = ANY(%s)",
            "ORDER BY c.to_cluster, s.citation_id",
        ):
            self.assertIn(condition, risk._PICKED_FINDINGS_SQL)
        select = risk._SOURCES_SQL.partition("WHERE")[0]
        self.assertTrue(risk._PICKED_SOURCES_SQL.startswith(select))
        self.assertIn("o.doc_id = ANY(%s) AND EXISTS", " ".join(risk._PICKED_SOURCES_SQL.split()))
        self.assertIn("WHERE c.doc_id = o.doc_id", risk._PICKED_SOURCES_SQL)
        self.assertIn("treatment->'pick_rule'", risk._PATTERN_SET_SQL)

    async def test_first_list_element_in_stored_order_wins_over_patterns_and_other_list_entries(self) -> None:
        cluster_id, state, (first, pattern) = self.rows[self.clusters["list"]]
        second = {**first, "row_id": "a" * 64, "overruling_name": "Fictitious Second v. Beacon",
                  "overruling_year": first["overruling_year"] + 1}
        self.assertLess(second["row_id"], first["row_id"])
        actor_cluster = self.current_rows[0]["signals"][0]["actor_cluster"]
        pattern = {**pattern, "actor_cluster": actor_cluster}
        self.corpus_replies[risk._ACTORS_SQL] = [self.actor_opinions[actor_cluster]]
        self.generation_replies[risk._TREATMENT_SQL] = [
            (cluster_id, state, [pattern, first, second]) if row[0] == cluster_id else row for row in self.rows.values()
        ]
        result = await self.read()
        self.assertEqual(result.named_signals[cluster_id].name, first["overruling_name"])
        self.assertFalse(result.named_signals[cluster_id].actor)
        self.assertEqual([item.overruling_name for item in result.facts[cluster_id].signals], [
            None, first["overruling_name"], second["overruling_name"],
        ])
        self.assertNotIn(risk._ACTORS_SQL, [statement.args[0] for statement in self.source_cursor.execute.await_args_list])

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

    async def test_current_rows_name_the_latest_act_and_prefer_actors_on_ties(self) -> None:
        single, absent, newer, tied, nameless, approximate, caution, contradicted = self.current_rows
        ids = self.use_current_rows(self.current_rows[::-1])
        actor_clusters = {
            single["signals"][0]["actor_cluster"], absent["signals"][0]["actor_cluster"],
            newer["signals"][0]["actor_cluster"], tied["signals"][1]["actor_cluster"],
            nameless["signals"][0]["actor_cluster"], approximate["signals"][0]["actor_cluster"],
            contradicted["signals"][0]["actor_cluster"],
        }
        actor_rows = [opinion for cluster, opinion in self.actor_opinions.items() if cluster in actor_clusters]
        self.corpus_replies[risk._ACTORS_SQL] = actor_rows

        result = await self.read(ids)

        actor_calls = [statement for statement in self.source_cursor.execute.await_args_list
                       if statement.args[0] == risk._ACTORS_SQL]
        self.assertEqual(actor_calls, [call(risk._ACTORS_SQL, (
            sorted(actor_clusters), sorted(self.binding.snapshot_dates), sorted(self.binding.court_ids),
        ))])
        self.assertEqual(result.named_signals.keys(), set(ids))
        for row, winning_index, actor in (
            (single, 0, True), (absent, 0, False), (newer, 1, False), (tied, 1, True),
            (nameless, 0, False), (approximate, 0, True), (caution, 0, False), (contradicted, 0, True),
        ):
            with self.subTest(cluster=row["cluster_id"], actor=actor):
                element = row["signals"][winning_index]
                opinion = self.actor_opinions[element["actor_cluster"]] if actor else self.opinions[element["doc_id"]]
                _, name, court, decided, approximate_date, contradicted_date, _ = opinion
                self.assertEqual(result.named_signals[row["cluster_id"]], risk.TreatmentSignal(
                    row["state"], element["source"], element["signal"], element["qualifier"],
                    name, court, None if approximate_date or contradicted_date else decided.year, actor=actor,
                ))

        read_actors = risk._actor_opinions(actor_rows, actor_clusters)
        for _, name, *_ in actor_rows:
            if name is not None:
                self.assertNotIn(name, repr(read_actors))
                self.assertNotIn(name, repr(result))

    async def test_current_caution_with_an_actor_skips_the_actor_read(self) -> None:
        row = next(row for row in self.current_rows if row["state"] == "caution")
        ids = self.use_current_rows((row,))
        element, = row["signals"]
        self.corpus_replies[risk._ACTORS_SQL] = [self.actor_opinions[element["actor_cluster"]]]

        result = await self.read(ids)

        self.assertEqual([statement.args[0] for statement in self.source_cursor.execute.await_args_list], [
            risk._COUNTS_SQL, risk._FINDINGS_SQL, risk._SOURCES_SQL,
        ])
        self.assertFalse(result.named_signals[row["cluster_id"]].actor)

    async def test_named_family_names_follow_the_citing_or_acting_opinion(self) -> None:
        single = self.current_rows[0]
        element, = single["signals"]
        doc_id, actor_cluster = element["doc_id"], element["actor_cluster"]
        source = self.opinions[doc_id]
        actor = self.actor_opinions[actor_cluster]
        citing = (source[0], "Fictitious Quillwhistle v. Fictitious Frostwick", *source[2:6], ["Quillwhistle", None])
        acting = (actor[0], "United States v. John Bureau", *actor[2:6], [None, "Bureau"])
        ids = self.use_current_rows((single,))
        self.corpus_replies[risk._SOURCES_SQL] = [citing]
        self.corpus_replies[risk._ACTORS_SQL] = [acting]
        result = await self.read(ids)
        selected = result.named_signals[single["cluster_id"]]
        self.assertTrue(selected.actor)
        self.assertEqual(selected.family_names, (None, "Bureau"))
        panel_signal, = result.facts[single["cluster_id"]].signals
        assert panel_signal.opinion is not None
        self.assertEqual(panel_signal.opinion.family_names, ("Quillwhistle", None))
        for value in ("Bureau", "Quillwhistle", "family_names"):
            self.assertNotIn(value, repr(result))
            self.assertNotIn(value, repr(risk._actor_opinions([acting], {actor_cluster})))

        self.corpus_replies[risk._ACTORS_SQL] = []
        result = await self.read(ids)
        selected = result.named_signals[single["cluster_id"]]
        self.assertFalse(selected.actor)
        self.assertEqual(selected.family_names, ("Quillwhistle", None))

        listed_cluster = self.clusters["list"]
        listed_row = self.rows[listed_cluster]
        self.generation_replies[risk._TREATMENT_SQL] = [listed_row]
        self.corpus_replies[risk._COUNTS_SQL] = [(listed_cluster, self.counts[listed_cluster])]
        self.corpus_replies[risk._FINDINGS_SQL] = []
        listed_doc, = (signal["doc_id"] for signal in listed_row[2] if signal["source"] == "pattern")
        self.corpus_replies[risk._SOURCES_SQL] = [(listed_doc, *citing[1:])]
        result = await self.read((listed_cluster,))
        self.assertIsNone(result.named_signals[listed_cluster].family_names)

    async def test_two_clusters_can_share_one_unnamed_source_opinion(self) -> None:
        cluster_id, state, (pattern,) = self.rows[self.clusters["pattern"]]
        other = self.clusters["unchecked"]
        doc_id = pattern["doc_id"]
        _, _, court, day, approximate, contradicted, _ = self.opinions[doc_id]
        other_pattern = {**pattern, "citation_id": "a" * 64}
        self.generation_replies[risk._TREATMENT_SQL] = [(cluster_id, state, [pattern]), (other, state, [other_pattern])]
        self.corpus_replies[risk._COUNTS_SQL] = [(cluster_id, 1), (other, 1)]
        self.corpus_replies[risk._FINDINGS_SQL] = []
        self.corpus_replies[risk._SOURCES_SQL] = [(doc_id, None, court, day, approximate, contradicted, None)]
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
                    (*row[:4], approximate, mark, row[6]) if row[0] == doc_id else row for row in self.opinions.values()
                ]
                result = await self.read()
                self.assertEqual(result.named_signals[cluster_id].year, expected)
                signal, = result.facts[cluster_id].signals
                assert signal.opinion is not None
                self.assertEqual(signal.opinion.year, expected)

    async def test_no_recorded_treatment_uses_only_the_generation_record(self) -> None:
        for rows in ([(False, None, None, None)], []):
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
        self.generation_replies[risk._PATTERN_SET_SQL] = [(True, self.pattern_set, False, None)]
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
        self.generation_replies[risk._PATTERN_SET_SQL] = [(True, self.pattern_set, False, None)]
        await self.assert_refused(State.RECORD_REPLY_INVALID)
        self.source_cursor.execute.assert_not_awaited()

    def test_signal_keys_match_the_materialized_arms(self) -> None:
        keys = {"pattern": treatment.PATTERN_ELEMENT_KEYS, "list": treatment.LIST_ELEMENT_KEYS}
        self.assertEqual(risk.PATTERN_ELEMENT_KEYS, keys["pattern"])
        self.assertEqual(risk.LIST_ELEMENT_KEYS, keys["list"])
        self.assertEqual(risk.EARLIER_PATTERN_ELEMENT_KEYS, keys["pattern"] - {"actor_cluster"})
        fixture = turn_fixture("cluster-treatment.json")
        shapes = (
            (fixture["rows"], {"pattern": risk.EARLIER_PATTERN_ELEMENT_KEYS, "list": keys["list"]}),
            (fixture["current_rows"], keys),
        )
        for rows, shape in shapes:
            for row in rows:
                for element in row["signals"]:
                    self.assertEqual(element.keys(), shape[element["source"]])

    def test_worker_and_report_vocabularies(self) -> None:
        self.assertEqual(risk.NO_STATE_REASONS, tuple(reason for reason in worker_treatment.NO_STATE_REASONS
                                                      if reason != "unresolved"))
        self.assertEqual(risk._HOLDING_SECTIONS, worker_treatment.HOLDING_SECTIONS)
        self.assertEqual(set(citation.SECTION_LABELS), set(SECTION_TYPES))
        self.assertEqual(set(citation.SIGNAL_WORDS), set(worker_treatment.TREATMENT_SIGNALS))
        self.assertEqual(set(citation.QUALIFIER_WORDS), set(worker_treatment.QUALIFIERS))
        self.assertEqual(risk._PATTERN_SET.pattern, treatment.PATTERN_SET_PATTERN)
        self.assertEqual(risk._PICK_RULE.pattern, treatment.PICK_RULE_PATTERN)

    async def test_missing_or_malformed_generation_pipeline_refuses(self) -> None:
        for rows in ([], [(self.pipeline,), (self.pipeline,)], [[self.pipeline]], [()], [(True,)], [("fictitious",)]):
            with self.subTest(rows=rows):
                self.generation_replies[risk._PIPELINE_SQL] = rows
                await self.assert_refused(State.RECORD_REPLY_INVALID)
        self.source_cursor.execute.assert_not_awaited()

    async def test_malformed_pick_rule_refuses_before_the_corpus_read(self) -> None:
        rule: object
        for rule in (False, 1, [], {}, "", "Fake@1", "fake@0", "fake@01", "fake@1\n"):
            with self.subTest(rule=rule):
                self.generation_replies[risk._PATTERN_SET_SQL] = [(True, self.pattern_set, True, rule)]
                await self.assert_refused(State.RECORD_REPLY_INVALID)
        self.source_cursor.execute.assert_not_awaited()

    async def test_missing_or_malformed_pattern_set_in_recorded_treatment_refuses(self) -> None:
        for rows in (
            [(True, self.pattern_set, True)], [(False, None, None, "fictitious/map@42")],
            [(True, None, True, None)], [(True, 999, True, None)], [(True, "treatment/patterns@0", True, None)],
            [(True, "treatment/patterns@01", True, None)], [(True, self.pattern_set + " ", True, None)],
            [(1, self.pattern_set, True, None)], [(False, self.pattern_set, True, None)], [(False, None, False, None)],
            [(True, self.pattern_set, None, None)], [(True, self.pattern_set, 1, None)], [(True, self.pattern_set)],
            [(True,)], [[True, self.pattern_set, True, None]],
            [(True, self.pattern_set, True, None), (True, self.pattern_set, True, None)],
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
            [listed, {**pattern, "actor_cluster": True}], [listed, {**pattern, "actor_cluster": "fictitious cluster"}],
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
        row_sets: tuple[Sequence[object], ...] = (
            [], other_opinions, [pattern, pattern, *other_opinions],
            [pattern, *other_opinions, ("fictitious-extra", *pattern[1:])],
            [pattern[:-1], *other_opinions], [list(pattern), *other_opinions],
            [(pattern[0], 3, *pattern[2:]), *other_opinions],
            [(pattern[0], pattern[1], None, *pattern[3:]), *other_opinions],
            [(*pattern[:3], pattern[3].isoformat(), *pattern[4:]), *other_opinions],
            [(*pattern[:4], 1, *pattern[5:]), *other_opinions], [(*pattern[:5], 1, pattern[6]), *other_opinions],
            *([(*pattern[:-1], value), *other_opinions] for value in test_turn_citation.INVALID_FAMILY_NAMES),
        )
        for rows in row_sets:
            with self.subTest(rows=rows):
                self.corpus_replies[risk._SOURCES_SQL] = rows
                await self.assert_refused(State.RECORD_REPLY_INVALID)

    async def test_unexpected_duplicate_and_malformed_actor_opinions_refuse(self) -> None:
        single = self.current_rows[0]
        ids = self.use_current_rows((single,))
        actor = self.actor_opinions[single["signals"][0]["actor_cluster"]]
        unexpected = next(opinion for opinion in self.actor_opinions.values() if opinion[0] != actor[0])
        malformed = (
            (True, *actor[1:]), (actor[0], 1, *actor[2:]), (*actor[:2], " ", *actor[3:]),
            (*actor[:3], actor[3].isoformat(), *actor[4:]), (*actor[:4], 1, *actor[5:]), (*actor[:5], 1, actor[6]),
            *((*actor[:-1], value) for value in test_turn_citation.INVALID_FAMILY_NAMES),
        )
        replies: list[Sequence[object]] = [[unexpected], [actor, actor], [actor[:-1]], [list(actor)]]
        replies.extend([row] for row in malformed)
        for rows in replies:
            with self.subTest(rows=rows):
                self.corpus_replies[risk._ACTORS_SQL] = rows
                await self.assert_refused(State.RECORD_REPLY_INVALID, clusters=ids)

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
