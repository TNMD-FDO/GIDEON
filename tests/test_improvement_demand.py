"""Contracts for the demand section: its statement, parser, counts, and rows,
which carry vocabulary words and figures and never a typed citation."""

import json
import unittest
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from unittest.mock import Mock

from gideon.guardrail import writer
from gideon.host.courts import default_courts_path, load_court_map
from gideon.host.report import Problem
from gideon.host.sysio import Host
from gideon.improvement.feedback import SectionRatings
from gideon.improvement.sections import (
    FEEDBACK_WINDOW_DAYS,
    Context,
    SectionReport,
    demand,
    read_fix,
)
from gideon.improvement.triggers import TriggerRegistry
from gideon.turn import finalset, plan, turnlog

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2099, 4, 15, 12, tzinfo=UTC)
FIXTURE_LINES = tuple(
    (ROOT / "tests/fixtures/improvement/demand-rows.jsonl").read_text(encoding="utf-8").splitlines()
)


def _context(query: Callable[[str], tuple[str, ...] | Problem]) -> Context:
    def feedback() -> SectionRatings:
        raise AssertionError("demand unexpectedly read feedback")

    return Context(
        host=cast(Host, object()),
        checkout_root=ROOT,
        rendered_dir=Path("/tmp/fictional-rendered"),
        registry=TriggerRegistry(version=1, triggers=(), by_id={}, watching=()),
        build_box=False,
        query=query,
        feedback=feedback,
        candidates=dict,
        kept_turns=lambda: "off",
        now=NOW.timestamp,
    )


class DemandMap(unittest.TestCase):
    def test_statement_projects_only_group_keys_and_counts_with_fixed_utc_cutoff(self) -> None:
        cutoff = NOW - timedelta(days=FEEDBACK_WINDOW_DAYS)
        utc_literal = cutoff.isoformat(timespec="seconds").replace("+00:00", "Z")
        self.assertEqual(
            " ".join(demand.statement(NOW.timestamp()).split()),
            "SELECT json_build_object('route', provenance->>'route', "
            "'support_level', support_level, 'out_of_corpus_objects', out_of_corpus_objects, "
            f"'turns', count(*))::text FROM {turnlog.TURN_LOG_TABLE} "
            f"WHERE at >= '{utc_literal}' AND source = '{writer.USER_SOURCE}' "
            "GROUP BY provenance->>'route', support_level, out_of_corpus_objects",
        )

    def test_vocabulary_matches_turn_and_pattern_admits_every_committed_court(self) -> None:
        self.assertEqual(demand.TURN_LOG_TABLE, turnlog.TURN_LOG_TABLE)
        self.assertEqual(demand.ROUTES, plan.PLAN_INTENTS)
        self.assertEqual(demand.SUPPORT_LEVELS, finalset.SUPPORT_LEVELS)
        loaded = load_court_map(default_courts_path())
        self.assertEqual(loaded.errors, ())
        assert loaded.court_map is not None
        self.assertTrue(loaded.court_map.courts)
        for identifier in loaded.court_map.courts:
            with self.subTest(court=identifier):
                self.assertIsNotNone(demand.TRIP_CHAT_ID_PATTERN.fullmatch(identifier))

    def test_parser_preserves_fixture_group_fields_and_object_pairs(self) -> None:
        rows = tuple(map(json.loads, FIXTURE_LINES))
        self.assertEqual(
            demand.parse_rows(FIXTURE_LINES),
            tuple(
                demand.DemandGroup(
                    row["route"], row["support_level"],
                    tuple(
                        (entry["type"], entry["resolved"])
                        for entry in row["out_of_corpus_objects"] or ()
                    ),
                    row["turns"],
                )
                for row in rows
            ),
        )

    def test_parser_refuses_malformed_lines_with_only_the_count_and_fix(self) -> None:
        sentinel = "fictitious citation typed in a Legal chat"
        row = {"route": "lookup", "support_level": "thin", "out_of_corpus_objects": [], "turns": 1}
        cases = {
            "invalid JSON": "{" + sentinel,
            "non-mapping row": json.dumps([sentinel]),
            "missing key": json.dumps({key: value for key, value in row.items() if key != "turns"}),
            "extra key": json.dumps(dict(row, text=sentinel)),
            "invalid route": json.dumps(dict(row, route="fictional_route")),
            "invalid support level": json.dumps(dict(row, support_level="fictional_level")),
            "non-list objects": json.dumps(dict(row, out_of_corpus_objects={"text": sentinel})),
            "non-mapping object": json.dumps(dict(row, out_of_corpus_objects=[sentinel])),
            "invalid object type": json.dumps(dict(
                row, out_of_corpus_objects=[{"type": "fictional_type", "resolved": "unresolved"}],
            )),
            "invalid resolved form": json.dumps(dict(
                row, out_of_corpus_objects=[{"type": "case_cite", "resolved": sentinel}],
            )),
            "invalid court id": json.dumps(dict(
                row, out_of_corpus_objects=[{"type": "court", "resolved": sentinel}],
            )),
            "boolean count": json.dumps(dict(row, turns=True)),
            "zero count": json.dumps(dict(row, turns=0)),
        }
        for name, line in cases.items():
            with self.subTest(rule=name):
                result = demand.parse_rows((line,))
                assert isinstance(result, Problem)
                self.assertEqual(result.problem, "metrics reader returned 1 unreadable demand rows")
                self.assertEqual(result.fix, read_fix())
                self.assertNotIn(sentinel, repr(result))

        lines = (*FIXTURE_LINES, *cases.values())
        result = demand.parse_rows(lines)
        assert isinstance(result, Problem)
        self.assertEqual(result.problem, f"metrics reader returned {len(cases)} unreadable demand rows")
        self.assertEqual(result.fix, read_fix())
        self.assertNotIn(sentinel, repr(result))
        self.assertEqual(demand.DEMAND_SECTION.render(_context(lambda _sql: lines)), result)

    def test_summary_counts_distinct_objects_and_repeated_objects_per_group(self) -> None:
        groups = demand.parse_rows(FIXTURE_LINES)
        assert isinstance(groups, tuple)
        mixed, = (
            group for group in groups
            if len(set(group.objects)) == 2 and all(pair[0] != "court" for pair in group.objects)
        )
        repeated, = (group for group in groups if len(group.objects) > len(set(group.objects)))

        summary = demand.summarise((mixed,))
        self.assertEqual((summary.turns, summary.turns_with_objects, summary.objects), (1, 1, 2))
        self.assertEqual(
            tuple((item.objects, item.turns) for item in summary.object_counts), ((1, 1), (1, 1))
        )

        summary = demand.summarise((repeated,))
        self.assertEqual((summary.turns, summary.turns_with_objects, summary.objects), (3, 3, 6))
        self.assertEqual(summary.object_counts, (demand.ObjectCount("statute", "unresolved", "standard", 6, 3),))
        self.assertEqual(summary.support_counts, (demand.SupportCount("thin", "standard", 3),))
        self.assertEqual(summary.thin, 3)

    def test_summary_counts_a_turns_courts_in_turns_apart_from_its_objects(self) -> None:
        groups = demand.parse_rows(FIXTURE_LINES)
        assert isinstance(groups, tuple)
        two_courts, = (
            group for group in groups
            if sum(object_type == "court" for object_type, _resolved in group.objects) == 2
        )
        mixed = demand.DemandGroup(
            "lookup", "thin", (("court", "fictionalCourtA"), ("statute", "unresolved")), 2,
        )

        summary = demand.summarise((two_courts,))
        self.assertEqual(
            (summary.turns, summary.turns_with_objects, summary.objects, summary.court_turns),
            (1, 0, 0, 1),
        )
        self.assertEqual(summary.object_counts, ())
        self.assertEqual(
            tuple((item.name, item.turns) for item in summary.court_counts),
            tuple((f"court/{resolved}/existence", 1) for _type, resolved in sorted(two_courts.objects)),
        )

        summary = demand.summarise((mixed,))
        self.assertEqual(
            (summary.turns, summary.turns_with_objects, summary.objects, summary.court_turns),
            (2, 2, 2, 2),
        )
        self.assertEqual(summary.object_counts, (demand.ObjectCount("statute", "unresolved", "lookup", 2, 2),))
        self.assertEqual(summary.court_counts, (demand.CourtCount("fictionalCourtA", "lookup", 2),))

    def test_section_renders_the_fixture_totals_and_ordered_counted_rows(self) -> None:
        queries: list[str] = []

        def query(sql: str) -> tuple[str, ...]:
            queries.append(sql)
            return FIXTURE_LINES

        court_ids = {
            entry["resolved"]
            for row in map(json.loads, FIXTURE_LINES)
            for entry in row["out_of_corpus_objects"] or ()
            if entry["type"] == "court"
        }
        court_id, = (identifier for identifier in court_ids if identifier != identifier.lower())
        other_court, = court_ids - {court_id}
        section = demand.DEMAND_SECTION
        result = section.render(_context(query))
        assert isinstance(result, SectionReport)
        self.assertEqual((section.name, section.scope), ("demand", "office"))
        self.assertEqual(queries, [demand.statement(NOW.timestamp())])
        self.assertEqual(
            result.detail,
            f"14 turns in the last {FEEDBACK_WINDOW_DAYS} days, "
            "8 turns with out-of-corpus objects, 12 objects, "
            "2 turns naming an out-of-corpus court, 3 at none, 5 at thin, "
            "1 without a support level",
        )
        self.assertEqual(
            tuple((row.name, row.detail) for row in result.rows),
            (
                ("statute/unresolved/standard", "6 objects in 3 turns"),
                ("statute/unresolved/lookup", "2 objects in 2 turns"),
                ("case_cite/unresolved/lookup", "1 objects in 1 turns"),
                ("case_cite/unresolved_in_scope/standard", "1 objects in 1 turns"),
                ("regulation/unresolved/unrouted", "1 objects in 1 turns"),
                ("statute/unresolved/doctrinal", "1 objects in 1 turns"),
                (f"court/{court_id}/existence", "2 turns"),
                (f"court/{other_court}/existence", "1 turns"),
                ("support/thin/standard", "4 turns"),
                ("support/none/doctrinal", "1 turns"),
                ("support/none/standard", "1 turns"),
                ("support/none/unrouted", "1 turns"),
                ("support/thin/lookup", "1 turns"),
            ),
        )
        self.assertEqual({row.state for row in result.rows}, {"counted"})
        for row in result.rows:
            with self.subTest(name=row.name):
                self.assertIsNotNone(demand.ROW_NAME_PATTERN.fullmatch(row.name))

    def test_row_name_pattern_refuses_words_outside_the_vocabulary(self) -> None:
        for name in (
            "statute/unresolved/fictional_route",
            "fictional_type/unresolved/lookup",
            "statute/fictional typed citation/lookup",
            "support/ok/lookup",
            "support/thin",
        ):
            with self.subTest(name=name):
                self.assertIsNone(demand.ROW_NAME_PATTERN.fullmatch(name))

    def test_empty_window_renders_zero_totals_and_no_rows(self) -> None:
        result = demand.DEMAND_SECTION.render(_context(lambda _sql: ()))
        self.assertEqual(result, SectionReport(
            f"0 turns in the last {FEEDBACK_WINDOW_DAYS} days, "
            "0 turns with out-of-corpus objects, 0 objects, "
            "0 turns naming an out-of-corpus court, 0 at none, 0 at thin, "
            "0 without a support level",
            (),
        ))

    def test_section_passes_through_a_read_problem(self) -> None:
        problem = Problem("fictional reader failure", "Run the fictional reader.")
        self.assertIs(demand.DEMAND_SECTION.render(_context(lambda _sql: problem)), problem)

    def test_unresolvable_object_and_typo_cite_keep_type_without_typed_text(self) -> None:
        cases = (
            ("statute", "Fictitious unresolvable statute citation"),
            ("case_cite", "Fictitious typo cite, Exampel v. Exampel"),
        )
        for object_type, sentinel in cases:
            with self.subTest(object_type=object_type):
                turn = turnlog.TurnLog(
                    source=writer.USER_SOURCE,
                    chat_id="fictional-chat",
                    message_id="fictional-message",
                    stop_after=None,
                    retrieval_config_hash="fictional-config-hash",
                    overrides=None,
                    plan_mode="on",
                    provenance={
                        "route": "lookup",
                        "out_of_corpus_objects": [{
                            "index": 0, "type": object_type, "resolved": sentinel,
                            "citing_hits": 0, "text": sentinel,
                        }],
                    },
                    support_level="none",
                )
                kept = turnlog.kept_values(turn, elapsed_ms=lambda: 1.0)
                provenance = kept["provenance"]
                assert isinstance(provenance, dict)
                lines = (json.dumps({
                    "route": provenance["route"],
                    "support_level": kept["support_level"],
                    "out_of_corpus_objects": kept["out_of_corpus_objects"],
                    "turns": 1,
                }),)
                groups = demand.parse_rows(lines)
                assert isinstance(groups, tuple)
                summary = demand.summarise(groups)
                self.assertEqual(
                    summary.object_counts,
                    (demand.ObjectCount(object_type, "unresolved", "lookup", 1, 1),),
                )
                rendered = demand.DEMAND_SECTION.render(_context(Mock(return_value=lines)))
                assert isinstance(rendered, SectionReport)
                self.assertEqual(rendered.rows[0].name, f"{object_type}/unresolved/lookup")
                self.assertNotIn(sentinel, rendered.detail)
                for row in rendered.rows:
                    self.assertNotIn(sentinel, row.name)
                    self.assertNotIn(sentinel, row.detail)
                self.assertNotIn(sentinel, repr((kept, groups, summary, rendered)))
