"""Contracts for turn-shape figures: ratings split by their logged turn, ids and text kept out of every row."""

import json
import re
import subprocess
import sys
import unittest
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import cast, get_args
from unittest.mock import Mock

from test_improvement_feedback import SITE_TEXT

from gideon.evaluation import pool_coordinates
from gideon.guardrail import writer
from gideon.host.render.owui import LEGAL_PIPE_ID
from gideon.host.report import Problem
from gideon.host.sysio import Host
from gideon.improvement.feedback import (
    FeedbackRecord,
    Rating,
    RatingsSource,
    SectionRatings,
)
from gideon.improvement.sections import (
    Context,
    SectionReport,
    read_fix,
    shape,
    window_cutoff,
)
from gideon.improvement.triggers import TriggerRegistry
from gideon.turn import citation, finalset, freeform, hold, kinds, plan, turnlog

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2099, 4, 15, 12, tzinfo=UTC).timestamp()
DAYS = 14
CUTOFF = int(window_cutoff(NOW, DAYS))
KEPT_SITE_TEXT = f"{SITE_TEXT.rstrip()}\nretention:\n  kept_turns: 1y\n  chats: 7d\n"
FIXTURE_LINES = (ROOT / "tests/fixtures/improvement/shape-rows.jsonl").read_text(encoding="utf-8").splitlines()
FIXTURE_ROWS = tuple((json.loads(line), line) for line in FIXTURE_LINES)
UNPATTERNED_ID = "fictional message id with spaces"
SENTINEL = "Fictitious question text about the violet harbor gate"
ROW_NAMES = (
    "route/lookup", "route/doctrinal", "route/standard", "route/existence", "route/unrouted",
    "support/none", "support/thin", "support/ok", "support/unset",
    "abstention/floor", "abstention/scope", "removed", "citations",
)


def _fixture_lines(*cases: str) -> tuple[str, ...]:
    ids = {f"shape-fixture-{case}" for case in cases}
    return tuple(line for row, line in FIXTURE_ROWS if row["message_id"] in ids)


def shape_reply_line(message_id: str, chat_id: str) -> str:
    """Give the command fakes the lookup reply for their rated message and chat."""

    (line,) = _fixture_lines("lookup")
    return json.dumps(dict(json.loads(line), message_id=message_id, chat_id=chat_id))


def _rating(
    message_id: str, direction: Rating, *, chat_id: str = "fictional-chat", stamp: int = CUTOFF,
) -> FeedbackRecord:
    return FeedbackRecord(direction, chat_id, message_id, LEGAL_PIPE_ID, stamp)


def _fixture_rating(case: str, direction: Rating) -> FeedbackRecord:
    row = json.loads(_fixture_lines(case)[0])
    return _rating(row["message_id"], direction, chat_id=row["chat_id"] or "fictional-chat")


def _reading(
    records: tuple[FeedbackRecord, ...], *, source: RatingsSource = "kept", skipped: int = 0,
) -> SectionRatings:
    return SectionRatings(records, skipped, len(records) + skipped, source, DAYS)


def _context(
    reading: SectionRatings | Problem, query: Callable[[str], tuple[str, ...] | Problem],
) -> Context:
    return Context(
        host=cast(Host, object()), checkout_root=ROOT, rendered_dir=Path("/tmp/fictional-rendered"),
        registry=TriggerRegistry(version=1, triggers=(), by_id={}, watching=()), build_box=False,
        query=query, feedback=lambda: reading, now=lambda: NOW,
        candidates=dict,
        kept_turns=lambda: "off",
    )


def _printed_counts(detail: str) -> tuple[int, int, int | None]:
    match = re.search(r"up (\d+), down (\d+), down share (\d+%|-)", detail)
    assert match is not None
    share = None if match[3] == "-" else int(match[3].removesuffix("%"))
    return int(match[1]), int(match[2]), share


class TurnShape(unittest.TestCase):
    def _render(self, reading: SectionRatings, query: Mock) -> SectionReport:
        report = shape.SHAPE_SECTION.render(_context(reading, query))
        assert isinstance(report, SectionReport)
        self.assertEqual(tuple(row.name for row in report.rows), ROW_NAMES)
        self.assertEqual({row.state for row in report.rows}, {"counted"})
        for row in report.rows:
            with self.subTest(row=row.name):
                up, down, share = _printed_counts(row.detail)
                self.assertEqual(shape.down_share(up, down), share)
        printed = repr(report)
        for record in reading.records:
            self.assertNotIn(record.message_id, printed)
            self.assertNotIn(record.chat_id, printed)
        self.assertNotIn(SENTINEL, printed)
        return report

    def _assert_zero_figures(self, report: SectionReport) -> None:
        self.assertEqual({row.name: row.detail for row in report.rows}, {
            **dict.fromkeys(ROW_NAMES[:-2], "up 0, down 0, down share -"),
            "removed": "up 0, down 0, down share -; sentences up 0, down 0",
            "citations": "citing none up 0, down 0, down share -; citations up 0, down 0",
        })

    def test_statement_projects_only_ids_categories_flags_and_counts_for_user_turns(self) -> None:
        script = shape.statement({"fictional-message"})
        binding, sql = script.split("\n", 1)
        self.assertEqual(binding, r"""\set v_ids '["fictional-message"]'""")
        self.assertEqual(
            " ".join(sql.split()),
            "SELECT json_build_object( 'message_id', message_id, 'chat_id', chat_id, "
            "'outcome', outcome, 'route', provenance->>'route', 'support_level', support_level, "
            "'scope', provenance -> 'support' -> 'out_of_corpus_scope', "
            "'has_report', gate_report IS NOT NULL AND gate_report <> 'null'::jsonb, "
            "'removed', gate_report -> 'hold' -> 'sentences' -> 'removed', "
            "'full', gate_report -> 'citations' -> 'full', 'short', gate_report -> 'citations' -> 'short' "
            f")::text FROM public.{turnlog.TURN_LOG_TABLE} "
            "WHERE message_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb)) "
            f"AND source = '{writer.USER_SOURCE}';",
        )

    def test_unreadable_lines_refuse_by_count_without_quoting_the_reply(self) -> None:
        unreadable_ids = {UNPATTERNED_ID, "shape-fixture-null-report", "shape-fixture-unasked"}
        bad_lines = {
            row["message_id"]: line for row, line in FIXTURE_ROWS
            if row["message_id"] in unreadable_ids or row["message_id"].startswith("shape-fixture-bad-")
        }
        (valid_line,) = _fixture_lines("lookup")
        valid_row = json.loads(valid_line)
        bad_lines.update({
            "invalid JSON": "{" + SENTINEL,
            "not an object": json.dumps([SENTINEL]),
            "missing key": json.dumps({key: value for key, value in valid_row.items() if key != "scope"}),
            "extra key": json.dumps(dict(valid_row, text=SENTINEL)),
        })
        requested_ids = {row["message_id"] for row, _ in FIXTURE_ROWS} - {"shape-fixture-unasked"}
        for case, line in bad_lines.items():
            with self.subTest(case=case):
                self.assertEqual(shape.parse_rows((line,), requested_ids), Problem(
                    "metrics reader returned 1 unreadable shape rows", read_fix(),
                ))
        self.assertEqual(shape.parse_rows((valid_line, *bad_lines.values()), requested_ids), Problem(
            f"metrics reader returned {len(bad_lines)} unreadable shape rows", read_fix(),
        ))
        query = Mock(return_value=(json.dumps(dict(valid_row, text=SENTINEL)),))
        context = _context(_reading((_fixture_rating("lookup", "down"),)), query)
        self.assertEqual(shape.SHAPE_SECTION.render(context), Problem(
            "metrics reader returned 1 unreadable shape rows", read_fix(),
        ))

    def test_turn_shape_figures_match_for_both_rating_sources(self) -> None:
        cases: dict[str, Rating] = {
            "lookup": "down", "scope": "down", "floor": "up", "existence": "down",
            "pre-count": "up", "no-cites": "up", "cites-only": "up", "reply": "up",
        }
        ratings = tuple(_fixture_rating(case, direction) for case, direction in cases.items())
        sources: tuple[RatingsSource, ...] = ("kept", "listed")
        self.assertEqual((shape.SHAPE_SECTION.name, shape.SHAPE_SECTION.scope), ("shape", "office"))
        self.assertEqual(shape.ROW_NAMES, ROW_NAMES)
        for source, words in zip(sources, ("kept turns", "frontend rows"), strict=True):
            with self.subTest(source=source):
                query = Mock(return_value=_fixture_lines(*cases))
                report = self._render(_reading(ratings, source=source, skipped=2), query)
                query.assert_called_once_with(shape.statement({rating.message_id for rating in ratings}))
                self.assertEqual(
                    report.detail,
                    f"8 ratings in the last {DAYS} days from {words}, "
                    "8 joined to one turn (up 5, down 3), 0 with no turn_log row, "
                    "0 with two or more, 5 without gate counts, 2 unreadable",
                )
                self.assertEqual({row.name: row.detail for row in report.rows}, {
                    "route/lookup": "up 0, down 1, down share 100%",
                    "route/doctrinal": "up 2, down 1, down share 33%",
                    "route/standard": "up 2, down 0, down share 0%",
                    "route/existence": "up 0, down 1, down share 100%",
                    "route/unrouted": "up 1, down 0, down share 0%",
                    "support/none": "up 1, down 2, down share 67%",
                    "support/thin": "up 0, down 1, down share 100%",
                    "support/ok": "up 3, down 0, down share 0%",
                    "support/unset": "up 1, down 0, down share 0%",
                    "abstention/floor": "up 1, down 0, down share 0%",
                    "abstention/scope": "up 0, down 1, down share 100%",
                    "removed": "up 0, down 1, down share 100%; sentences up 0, down 2",
                    "citations": "citing none up 1, down 0, down share 0%; citations up 2, down 4",
                })

    def test_down_share_rounds_half_up_and_empty_figures_have_no_share(self) -> None:
        ratings = (_fixture_rating("lookup", "up"),) * 7 + (_fixture_rating("lookup", "down"),)
        report = self._render(_reading(ratings), Mock(return_value=_fixture_lines("lookup")))
        details = {row.name: row.detail for row in report.rows}
        for name in ("route/lookup", "support/thin"):
            self.assertEqual(details[name], "up 7, down 1, down share 13%")
        self.assertEqual(details["route/doctrinal"], "up 0, down 0, down share -")
        self.assertEqual(details["removed"], "up 7, down 1, down share 13%; sentences up 14, down 2")
        self.assertEqual(details["citations"], "citing none up 0, down 0, down share -; citations up 28, down 4")

    def test_unjoined_ratings_do_not_contribute_to_any_figure(self) -> None:
        cases = (
            ("no row", _rating("fictional-missing-message", "up"), (), 1, 0),
            ("different chats", _rating("shape-fixture-chat-mismatch", "down"), _fixture_lines("chat-mismatch"), 1, 0),
            ("unpatterned id", _rating(UNPATTERNED_ID, "down"), (), 1, 0),
            ("multiple rows", _fixture_rating("duplicate", "up"), _fixture_lines("duplicate"), 0, 1),
        )
        for case, rating, lines, no_row, many in cases:
            with self.subTest(case=case):
                query = Mock(return_value=lines)
                report = self._render(_reading((rating,)), query)
                self.assertEqual(
                    report.detail,
                    f"1 ratings in the last {DAYS} days from kept turns, "
                    f"0 joined to one turn (up 0, down 0), {no_row} with no turn_log row, "
                    f"{many} with two or more, 0 without gate counts",
                )
                self._assert_zero_figures(report)
                if case == "unpatterned id":
                    query.assert_not_called()
                else:
                    query.assert_called_once_with(shape.statement({rating.message_id}))

    def test_batch_boundary_binds_a_shared_id_once_and_joins_both_ratings(self) -> None:
        filler_ids = tuple(f"fictional-batch-id-{index:06d}" for index in range(shape.BATCH_SIZE))
        up = _fixture_rating("lookup", "up")
        down = _fixture_rating("lookup", "down")
        ratings = (
            *(_rating(message_id, "up") for message_id in filler_ids[:-1]),
            up, down, _rating(filler_ids[-1], "up"), _rating(UNPATTERNED_ID, "up"),
            _rating("fictional-old-message", "up", stamp=CUTOFF - 1),
        )
        query = Mock(return_value=_fixture_lines("lookup"))
        report = self._render(_reading(ratings), query)
        query.assert_called_once()
        (script,) = query.call_args.args
        self.assertEqual(tuple(map(json.loads, re.findall(r"^\\set v_ids '(.*)'$", script, re.MULTILINE))), (
            list(filler_ids), [up.message_id],
        ))
        self.assertEqual(script.count(shape.SHAPE_STATEMENT), 2)
        self.assertNotIn(UNPATTERNED_ID, script)
        self.assertNotIn("fictional-old-message", script)
        self.assertEqual(
            report.detail,
            f"{len(filler_ids) + 3} ratings in the last {DAYS} days from kept turns, "
            f"2 joined to one turn (up 1, down 1), {len(filler_ids) + 1} with no turn_log row, "
            "0 with two or more, 0 without gate counts",
        )
        self.assertEqual(report.rows[0].detail, "up 1, down 1, down share 50%")

    def test_no_query_when_no_patterned_id_is_in_window(self) -> None:
        for records in ((), (_rating("fictional-old-message", "down", stamp=CUTOFF - 1),)):
            with self.subTest(records=records):
                query = Mock(side_effect=AssertionError("empty window queried turn_log"))
                report = self._render(_reading(records), query)
                query.assert_not_called()
                self.assertEqual(
                    report.detail,
                    f"0 ratings in the last {DAYS} days from kept turns, "
                    "0 joined to one turn (up 0, down 0), 0 with no turn_log row, "
                    "0 with two or more, 0 without gate counts",
                )
                self._assert_zero_figures(report)

    def test_section_passes_through_feedback_and_query_refusals(self) -> None:
        feedback_problem = Problem("fictional feedback failure", "Restore the fictional feedback reader.")
        query = Mock(side_effect=AssertionError("refused feedback queried turn_log"))
        self.assertIs(shape.SHAPE_SECTION.render(_context(feedback_problem, query)), feedback_problem)
        query.assert_not_called()

        query_problem = Problem("fictional turn read failure", "Restore the fictional metrics reader.")
        query = Mock(return_value=query_problem)
        rating = _fixture_rating("lookup", "up")
        self.assertIs(shape.SHAPE_SECTION.render(_context(_reading((rating,)), query)), query_problem)
        query.assert_called_once_with(shape.statement({rating.message_id}))

    def test_vocabulary_and_batch_size_match_their_owners(self) -> None:
        self.assertEqual(shape.TURN_LOG_TABLE, turnlog.TURN_LOG_TABLE)
        self.assertEqual(shape.ROUTES, plan.PLAN_INTENTS)
        self.assertEqual(shape.SUPPORT_LEVELS, finalset.SUPPORT_LEVELS)
        self.assertEqual(shape.OUTCOMES, get_args(turnlog.Outcome))
        self.assertEqual(shape.BATCH_SIZE, pool_coordinates.BATCH_SIZE)

    def test_importing_shape_leaves_turn_and_pool_reader_unloaded(self) -> None:
        result = subprocess.run(
            [sys.executable, "-E", "-B", "-c", """
import json
import sys

import gideon.improvement.sections.shape

roots = {'gideon.turn', 'gideon.evaluation.pool_coordinates'}
print(json.dumps(sorted(name for name in sys.modules if any(
    name == root or name.startswith(root + '.') for root in roots
))))
"""],
            cwd=ROOT, capture_output=True, text=True, timeout=30, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [])

    def test_statement_json_paths_read_the_values_projected_by_the_turn_writer(self) -> None:
        citations = citation.GateReport(
            citation_format=citation.CITATION_FORMAT, tags=0, resolved=0, outside_final_set=0,
            malformed=0, full=3, short=2, sections={}, badges={}, footnotes_unnumbered=0,
            docket_form=0, entries=(), entries_truncated=False,
        )
        report = hold.HoldReport(
            sentence_rule=hold.SENTENCE_RULE, kind_rule=kinds.KIND_RULE, freeform_rule=freeform.FREEFORM_RULE,
            release_unit="paragraph", paragraphs_released=1, sentences_checked=4, source_claims=0,
            source_claims_shown=0, kinds={}, checks={}, entries=(), entries_truncated=False,
            citations=citations, sentences=hold.CheckCounts(4, 0, 1),
        )
        turn = turnlog.TurnLog(
            source=writer.USER_SOURCE, chat_id="fictional-chat", message_id="fictional-message",
            stop_after=None, retrieval_config_hash="fictional-config-hash", overrides=None, plan_mode="on",
            provenance={"route": "standard", "support": {"out_of_corpus_scope": False}},
            outcome="complete", support_level="ok", gate_report=report,
        )
        kept = turnlog.kept_values(turn, elapsed_ms=lambda: 1.0)
        projections = dict(re.findall(r"^    '(\w+)', (.+?),?$", shape.SHAPE_STATEMENT, re.MULTILINE))
        projected = {key: kept[projections[key]] for key in ("message_id", "chat_id", "outcome", "support_level")}
        projected["has_report"] = kept["gate_report"] is not None
        for key in ("route", "scope", "removed", "full", "short"):
            column, path = re.split(r"\s*->>?\s*", projections[key], maxsplit=1)
            value = kept[column]
            for part in re.findall(r"'(\w+)'", path):
                assert isinstance(value, dict)
                value = value[part]
            projected[key] = value
        self.assertEqual(projected, {
            "message_id": turn.message_id, "chat_id": turn.chat_id, "outcome": turn.outcome,
            "support_level": turn.support_level, "has_report": True, "route": "standard", "scope": False,
            "removed": report.sentences.removed, "full": citations.full, "short": citations.short,
        })
        self.assertEqual(shape.parse_rows((json.dumps(projected),), {"fictional-message"}), (
            shape.ShapeRow("fictional-message", "fictional-chat", "complete", "standard", "ok", False, 1, 5),
        ))
