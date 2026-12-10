"""The metrics reader projects and decodes only the kept rating fields."""

import re
import unittest
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

from gideon.host import keptturns
from gideon.host.report import Problem
from gideon.improvement import keptfeedback, sections
from gideon.improvement.feedback import FeedbackReading, FeedbackRecord

RATINGS_PATH = Path(__file__).resolve().parent / "fixtures" / "improvement" / "kept-ratings.txt"
NOW = datetime(2099, 2, 1, 12, 30, 0, 500_000, tzinfo=UTC)
SENTINEL = "FICTIONAL_PRIVATE_INPUT"


class KeptFeedback(unittest.TestCase):
    def setUp(self) -> None:
        self.lines = tuple(RATINGS_PATH.read_text(encoding="utf-8").splitlines())

    def test_read_keeps_every_decodable_record_in_order(self) -> None:
        query = Mock(return_value=self.lines)
        reading = keptfeedback.read(query, NOW.timestamp())
        self.assertEqual(reading, FeedbackReading((
            FeedbackRecord("up", "invented-chat-1", "invented-message-1", "invented-model-a", 4073558400),
            FeedbackRecord("down", "invented-chat-1", "invented-message-2", "invented-model-a", 4073558401, "not_helpful"),
            FeedbackRecord("down", "invented-chat-2", "invented-message-3", "invented-model-b", 4073558402),
        ), skipped=len(self.lines) - 3))
        self.assertNotIn(SENTINEL, repr(reading))

    def test_each_malformed_line_is_counted_without_quoting_it(self) -> None:
        malformed = self.lines[3:-1]
        self.assertTrue(any(SENTINEL in line for line in malformed))
        for line_number, line in enumerate(malformed, start=4):
            with self.subTest(line_number=line_number):
                reading = keptfeedback.read(Mock(return_value=(line,)), NOW.timestamp())
                self.assertIsInstance(reading, FeedbackReading)
                self.assertNotIn(SENTINEL, repr(reading))
                self.assertNotIn(line, repr(reading))
                self.assertEqual(reading, FeedbackReading((), skipped=1))

    def test_null_time_is_counted(self) -> None:
        line = self.lines[-1]
        self.assertEqual(line.split("|")[4], "")
        self.assertEqual(keptfeedback.read(Mock(return_value=(line,)), NOW.timestamp()), FeedbackReading((), skipped=1))

    def test_query_problem_is_returned_as_is(self) -> None:
        problem = Problem("Fictional read failed.", "Retry the fictional read.")
        self.assertIs(keptfeedback.read(Mock(return_value=problem), NOW.timestamp()), problem)

    def test_statement_projects_exactly_the_six_record_columns(self) -> None:
        sql = " ".join(keptfeedback.statement(NOW.timestamp()).split())
        projection = re.fullmatch(rf"SELECT (.+?) FROM {keptturns.KEPT_TURNS_TABLE} .+", sql)
        assert projection is not None
        expected = tuple("thumb" if field.name == "rating" else field.name for field in fields(FeedbackRecord))
        self.assertEqual(tuple(column.strip() for column in projection[1].split(",")), expected)

    def test_statement_orders_by_time_then_rating_id(self) -> None:
        sql = " ".join(keptfeedback.statement(NOW.timestamp()).split())
        self.assertTrue(sql.endswith("ORDER BY created_at, rating_id;"))

    def test_statement_names_only_granted_columns_and_excludes_question_and_answer(self) -> None:
        sql = keptfeedback.statement(NOW.timestamp()).lower()
        keywords = {"select", "from", "where", "or", "is", "null", "order", "by"}
        columns = set(re.findall(r"\b[a-z_][a-z_0-9]*\b", sql)) - keywords - {keptturns.KEPT_TURNS_TABLE}
        self.assertLessEqual(columns, set(keptfeedback.GRANTED_COLUMNS))
        self.assertTrue(columns.isdisjoint({"question", "answer"}))

    def test_read_queries_the_shared_window_with_an_integer_cutoff(self) -> None:
        query = Mock(return_value=())
        self.assertEqual(keptfeedback.read(query, NOW.timestamp()), FeedbackReading((), skipped=0))
        query.assert_called_once()
        cutoff = int((NOW - timedelta(days=sections.FEEDBACK_WINDOW_DAYS)).timestamp())
        sql = " ".join(query.call_args.args[0].split())
        self.assertIn(f"WHERE created_at >= {cutoff} OR created_at IS NULL ORDER BY", sql)
