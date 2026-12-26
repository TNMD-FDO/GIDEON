"""Contracts for the content-free guardrail review section."""

import re
import unittest
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, cast

from gideon.guardrail import writer
from gideon.host.render.owui import LEGAL_PIPE_ID
from gideon.host.report import Problem
from gideon.host.sysio import Host
from gideon.improvement.feedback import FeedbackRecord, SectionRatings
from gideon.improvement.sections import (
    FEEDBACK_WINDOW_DAYS,
    RATED_STATE,
    TIME_FORMAT,
    Context,
    SectionReport,
    guardrail,
    read_fix,
)
from gideon.improvement.triggers import TriggerRegistry

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2099, 4, 15, 12, tzinfo=UTC).timestamp()
TRIP_LINES = (
    "fictional-family|fictional-pattern-a|fictional-chat-a|2",
    "fictional-family|fictional-pattern-b||4",
)
TRIPS = (
    guardrail.TripCount("fictional-family", "fictional-pattern-a", "fictional-chat-a", 2),
    guardrail.TripCount("fictional-family", "fictional-pattern-b", "fictional-chat-a", 1),
    guardrail.TripCount("fictional-family", "fictional-pattern-c", "fictional-chat-b", 3),
    guardrail.TripCount("fictional-family", "fictional-pattern-d", None, 4),
    guardrail.TripCount("fictional-family", "fictional-pattern-e", "fictional-chat-e", 1),
)


def _record(
    rating: Literal["up", "down"], chat_id: str, message_id: str, created_at: int
) -> FeedbackRecord:
    return FeedbackRecord(
        rating,
        chat_id,
        message_id,
        LEGAL_PIPE_ID,
        created_at,
    )


def _reading() -> SectionRatings:
    cutoff = NOW - FEEDBACK_WINDOW_DAYS * 24 * 60 * 60
    records = (
        _record("down", "fictional-chat-a", "fictional-message-b", int(NOW - 10)),
        _record("down", "fictional-chat-c", "fictional-message-c", int(NOW - 2)),
        _record("down", "fictional-chat-a", "fictional-message-a", int(NOW - 20)),
        _record("down", "fictional-chat-a", "fictional-message-old", int(cutoff - 1)),
        _record("up", "fictional-chat-a", "fictional-message-up", int(NOW - 1)),
    )
    return SectionRatings(records, skipped=2, read=len(records) + 2, source="kept", days=FEEDBACK_WINDOW_DAYS)


def _context(
    query: Callable[[str], object],
    feedback: Callable[[], object],
    *,
    now: float = NOW,
) -> Context:
    return Context(
        host=cast(Host, object()),
        checkout_root=ROOT,
        rendered_dir=Path("/tmp/fictional-rendered"),
        registry=cast(TriggerRegistry, None),
        build_box=False,
        query=cast(Callable[[str], tuple[str, ...] | Problem], query),
        feedback=cast(Callable[[], SectionRatings | Problem], feedback),
        candidates=dict,
        kept_turns=lambda: "off",
        now=lambda: now,
    )


class GuardrailTrips(unittest.TestCase):
    def test_statement_uses_fixed_utc_cutoff_and_reads_only_legal_user_trips(self) -> None:
        fixed_clock = datetime.fromtimestamp(NOW, UTC)
        cutoff = (fixed_clock - timedelta(days=FEEDBACK_WINDOW_DAYS)).strftime(
            TIME_FORMAT
        )
        query = guardrail.statement(NOW)

        self.assertEqual(
            query,
            f"SELECT family, pattern_id, chat_id, count(*) FROM {writer.GUARDRAIL_TRIPS_TABLE} "
            f"WHERE at >= '{cutoff}' AND source = '{writer.SOURCE_VOCABULARY[0]}' "
            f"AND branch = '{LEGAL_PIPE_ID}' "
            "GROUP BY family, pattern_id, chat_id ORDER BY family, pattern_id, chat_id",
        )

    def test_parser_reads_group_columns_and_empty_chat_id(self) -> None:
        parsed = guardrail.parse_rows(TRIP_LINES)

        self.assertEqual(
            parsed,
            (
                guardrail.TripCount(
                    "fictional-family", "fictional-pattern-a", "fictional-chat-a", 2
                ),
                guardrail.TripCount("fictional-family", "fictional-pattern-b", None, 4),
            ),
        )

    def test_parser_counts_malformed_rows_without_quoting_them(self) -> None:
        malformed = "FICTIONAL_READER_SENTINEL|not-a-row"
        result = guardrail.parse_rows(
            (TRIP_LINES[0], malformed, "fictional-family|fictional-pattern|fictional-chat|x")
        )

        self.assertIsInstance(result, Problem)
        assert isinstance(result, Problem)
        self.assertEqual(result.problem, guardrail.PARSE_PROBLEM.format(count=2))
        self.assertEqual(result.fix, read_fix())
        self.assertNotIn(malformed, result.problem)
        self.assertNotIn(malformed, result.fix)

    def test_review_joins_recent_down_ratings_by_chat_id(self) -> None:
        result = guardrail.review(TRIPS, _reading(), NOW)

        self.assertEqual(
            result.patterns,
            (
                guardrail.PatternTrips("fictional-pattern-a", 2, 2),
                guardrail.PatternTrips("fictional-pattern-b", 1, 2),
                guardrail.PatternTrips("fictional-pattern-c", 3, 0),
                guardrail.PatternTrips("fictional-pattern-d", 4, 0),
                guardrail.PatternTrips("fictional-pattern-e", 1, 0),
            ),
        )
        self.assertEqual(
            result.reports,
            (
                guardrail.Report(
                    "fictional-chat-a",
                    "fictional-message-a",
                    int(NOW - 20),
                    ("fictional-pattern-a", "fictional-pattern-b"),
                ),
                guardrail.Report(
                    "fictional-chat-a",
                    "fictional-message-b",
                    int(NOW - 10),
                    ("fictional-pattern-a", "fictional-pattern-b"),
                ),
            ),
        )
        self.assertEqual((result.trips, result.elsewhere, result.unkeyed), (11, 1, 4))

    def test_section_renders_ordered_content_free_rows(self) -> None:
        context = _context(lambda _sql: TRIP_LINES, _reading)
        rendered = guardrail.GUARDRAIL_SECTION.render(context)

        self.assertIsInstance(rendered, SectionReport)
        assert isinstance(rendered, SectionReport)
        self.assertEqual(guardrail.GUARDRAIL_SECTION.name, "guardrail")
        self.assertEqual(guardrail.GUARDRAIL_SECTION.scope, "office")
        self.assertEqual(
            rendered.detail,
            f"6 trips in the last {FEEDBACK_WINDOW_DAYS} days, "
            "2 rated down in tripped chats, "
            "1 rated down in other chats, 4 trips without a chat id; "
            f"down ratings from kept turns over the last {FEEDBACK_WINDOW_DAYS} days, 2 unreadable",
        )
        self.assertEqual(tuple(row.name for row in rendered.rows), (
            "fictional-pattern-a",
            "fictional-pattern-b",
            "fictional-chat-a",
            "fictional-chat-a",
        ))
        self.assertEqual(
            tuple(row.state for row in rendered.rows),
            ("rated", "not fired", "rated", "rated"),
        )

    def test_review_rows_have_expected_names_details_and_states(self) -> None:
        query_rows = tuple(
            f"{item.family}|{item.pattern_id}|{item.chat_id or ''}|{item.trips}"
            for item in TRIPS
        )
        reading = _reading()
        context = _context(lambda _sql: query_rows, lambda: reading)
        rendered = guardrail.GUARDRAIL_SECTION.render(context)

        self.assertIsInstance(rendered, SectionReport)
        assert isinstance(rendered, SectionReport)
        self.assertEqual(
            tuple((row.name, row.state, row.detail) for row in rendered.rows),
            (
                ("fictional-pattern-a", "rated", "2 trips, 2 rated down"),
                ("fictional-pattern-b", "rated", "1 trips, 2 rated down"),
                ("fictional-pattern-c", "not fired", "3 trips, 0 rated down"),
                ("fictional-pattern-d", "not fired", "4 trips, 0 rated down"),
                ("fictional-pattern-e", "not fired", "1 trips, 0 rated down"),
                (
                    "fictional-chat-a",
                    "rated",
                    "message fictional-message-a, down "
                    f"{datetime.fromtimestamp(NOW - 20, UTC).strftime(TIME_FORMAT)}, "
                    "fictional-pattern-a, fictional-pattern-b",
                ),
                (
                    "fictional-chat-a",
                    "rated",
                    "message fictional-message-b, down "
                    f"{datetime.fromtimestamp(NOW - 10, UTC).strftime(TIME_FORMAT)}, "
                    "fictional-pattern-a, fictional-pattern-b",
                ),
            ),
        )
        self.assertEqual(
            {row.state for row in rendered.rows},
            {RATED_STATE, guardrail.NOT_FIRED_STATE},
        )

    def test_rows_and_statement_never_include_reading_text(self) -> None:
        rows = tuple(
            f"{item.family}|{item.pattern_id}|{item.chat_id or ''}|{item.trips}"
            for item in TRIPS
        )
        reading = SectionRatings(
            (
                _record(
                    "down",
                    "fictional-chat-a",
                    "fictional-reading-sentinel-4d8a",
                    int(NOW - 3),
                ),
            ),
            skipped=0,
            read=1,
            source="listed",
            days=FEEDBACK_WINDOW_DAYS,
        )
        context = _context(lambda _sql: rows, lambda: reading)
        rendered = guardrail.GUARDRAIL_SECTION.render(context)
        self.assertIsInstance(rendered, SectionReport)
        assert isinstance(rendered, SectionReport)

        name_pattern = re.compile(r"[A-Za-z0-9_./@-]+")
        pattern_detail = re.compile(r"[0-9]+ trips, [0-9]+ rated down")
        report_detail = re.compile(
            r"message [A-Za-z0-9_-]+, down [0-9]{4}-[0-9]{2}-[0-9]{2}T"
            r"[0-9]{2}:[0-9]{2}:[0-9]{2}Z, [A-Za-z0-9_./@-]+(?:, [A-Za-z0-9_./@-]+)*"
        )
        header_detail = re.compile(
            r"[0-9]+ trips in the last [0-9]+ days, [0-9]+ rated down in tripped chats, "
            r"[0-9]+ rated down in other chats, [0-9]+ trips without a chat id; "
            r"down ratings from frontend rows over the last [0-9]+ days"
        )
        self.assertIsNotNone(header_detail.fullmatch(rendered.detail))
        for row in rendered.rows:
            self.assertIsNotNone(name_pattern.fullmatch(row.name), row.name)
            detail = report_detail if row.name.startswith("fictional-chat") else pattern_detail
            self.assertIsNotNone(detail.fullmatch(row.detail), row.detail)
        query = guardrail.statement(NOW)
        self.assertNotIn("fictional-reading-sentinel-4d8a", query)
        self.assertNotIn("fictional-chat-a", query)

    def test_section_returns_each_read_problem_and_skips_feedback_after_query_failure(self) -> None:
        query_problem = Problem("metrics reader failed with exit code 1", "Fix the fictional reader.")
        query_calls = 0
        feedback_calls = 0

        def refused_query(_sql: str) -> tuple[str, ...] | Problem:
            nonlocal query_calls
            query_calls += 1
            return query_problem

        def feedback_after_query_refusal() -> SectionRatings | Problem:
            nonlocal feedback_calls
            feedback_calls += 1
            return _reading()

        result = guardrail.GUARDRAIL_SECTION.render(
            _context(refused_query, feedback_after_query_refusal)
        )
        self.assertIs(result, query_problem)
        self.assertEqual(query_calls, 1)
        self.assertEqual(feedback_calls, 0)

        feedback_problem = Problem("frontend is unavailable", "Fix the fictional frontend.")
        query_calls = 0
        feedback_calls = 0

        def successful_query(_sql: str) -> tuple[str, ...]:
            nonlocal query_calls
            query_calls += 1
            return ()

        def refused_feedback() -> SectionRatings | Problem:
            nonlocal feedback_calls
            feedback_calls += 1
            return feedback_problem

        result = guardrail.GUARDRAIL_SECTION.render(
            _context(successful_query, refused_feedback)
        )
        self.assertIs(result, feedback_problem)
        self.assertEqual(query_calls, 1)
        self.assertEqual(feedback_calls, 1)


if __name__ == "__main__":
    unittest.main()
