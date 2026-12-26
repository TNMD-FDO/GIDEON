"""Contracts for the review section's metrics read, queue counts, and content-free rows."""

import re
import unittest
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import cast
from unittest.mock import Mock

from test_improvement_feedback import SITE_PATH, FakeHost
from test_improvement_ratings import KEPT_SITE_TEXT

from gideon.evaluation import record
from gideon.host import keptturns, stack
from gideon.host.report import Problem
from gideon.host.sysio import Host
from gideon.improvement import keptfeedback, keptreview, ratings
from gideon.improvement.sections import (
    FEEDBACK_WINDOW_DAYS,
    Context,
    Row,
    SectionReport,
    read_rows,
    review,
)
from gideon.improvement.triggers import TriggerRegistry

ROOT = Path(__file__).resolve().parent.parent
RENDERED = Path("/tmp/fictional-rendered")
NOW = 2_000_000_000
DAY = 24 * 60 * 60
FIXTURE_LINES = tuple(
    (ROOT / "tests/fixtures/improvement/review-counts.txt").read_text(encoding="utf-8").splitlines()
)
ACCEPTANCE_LINES = FIXTURE_LINES[:5]
MALFORMED_LINES = FIXTURE_LINES[12:]
SENTINEL = "FICTIONAL_PRIVATE_REVIEW_SENTINEL"


def _context(host: FakeHost) -> Context:
    io = cast(Host, host)
    return Context(
        host=io, checkout_root=ROOT, rendered_dir=RENDERED,
        registry=TriggerRegistry(version=1, triggers=(), by_id={}, watching=()),
        build_box=False, query=partial(read_rows, io, RENDERED),
        feedback=Mock(side_effect=AssertionError("review unexpectedly read ratings")),
        candidates=dict,
        now=lambda: NOW, kept_turns=ratings.keeping(io, SITE_PATH),
    )


class ReviewCounts(unittest.TestCase):
    def test_statement_projects_only_granted_times_verdict_and_null_safe_flag(self) -> None:
        sql = " ".join(review.REVIEW_STATEMENT.split())
        self.assertEqual(
            sql,
            "SELECT kept.created_at, kept.review, floor(extract(epoch FROM kept.reviewed_at))::bigint, "
            "kept.content_changed_at IS DISTINCT FROM kept.reviewed_content_at "
            f"FROM {keptturns.KEPT_TURNS_TABLE} AS kept;",
        )
        columns = set(re.findall(r"\bkept\.(\w+)\b", sql))
        self.assertLessEqual(columns, set(keptfeedback.GRANTED_COLUMNS))
        self.assertTrue(columns.isdisjoint({"rating_id", "chat_id", "message_id", "question", "answer", "review_block"}))

    def test_waiting_conditions_follow_the_queues_own_cases(self) -> None:
        conditions = {}
        for reason in (keptreview.WaitReason.NEVER_REVIEWED, keptreview.WaitReason.CONTENT_CHANGED):
            match = re.search(rf"WHEN ([^\n]+?)\s+THEN '{reason}'", keptreview._QUEUE_STATEMENT)
            assert match is not None
            conditions[reason] = match[1]
        self.assertEqual(conditions[keptreview.WaitReason.NEVER_REVIEWED], "kept.reviewed_at IS NULL")
        flag = re.search(r",\s*([^\n]+)\nFROM ", review.REVIEW_STATEMENT)
        assert flag is not None
        self.assertEqual(flag[1], conditions[keptreview.WaitReason.CONTENT_CHANGED])
        self.assertNotIn("review_block", review.REVIEW_STATEMENT)

        for reviewed in ("", str(NOW)):
            for changed in ("t", "f"):
                with self.subTest(reviewed=reviewed, changed=changed):
                    result = review.summarise((f"{NOW}|accepted|{reviewed}|{changed}",), NOW)
                    waiting = int(not reviewed or changed == "t")
                    self.assertEqual((result.waiting, result.accepted, result.unreadable), (waiting, 1 - waiting, 0))

    def test_line_reader_preserves_empty_fields_and_every_verdict(self) -> None:
        self.assertEqual(review._parse_row("|||f"), review.ReviewTurn(None, None, None, False))
        for verdict in keptreview.VERDICTS:
            with self.subTest(verdict=verdict):
                self.assertEqual(
                    review._parse_row(f"{NOW}|{verdict}|{NOW}|t"),
                    review.ReviewTurn(NOW, verdict, NOW, True),
                )

    def test_fixture_counts_waiting_apart_from_reviewed_and_counts_unreadable(self) -> None:
        result = review.summarise(FIXTURE_LINES, NOW)
        self.assertEqual(result, review.Summary(
            turns=len(FIXTURE_LINES), waiting=3, oldest_waiting_days=9,
            accepted=2, edited=1, rejected=1, unreadable=len(MALFORMED_LINES) + 1,
        ))
        self.assertEqual(result.reviewed, 4)

    def test_inclusive_window_edge_uses_review_time_for_each_verdict(self) -> None:
        cutoff = NOW - FEEDBACK_WINDOW_DAYS * DAY
        for verdict in keptreview.VERDICTS:
            with self.subTest(verdict=verdict):
                lines = (
                    f"{cutoff - DAY}|{verdict}|{cutoff}|f",
                    f"{cutoff - DAY}|{verdict}|{cutoff - 1}|f",
                )
                result = review.summarise(lines, NOW)
                self.assertEqual(result.reviewed, 1)
                self.assertEqual(getattr(result, verdict), 1)
                self.assertEqual((result.waiting, result.unreadable), (0, 0))

    def test_waiting_at_any_age_and_missing_or_future_rating_time(self) -> None:
        old = NOW - (FEEDBACK_WINDOW_DAYS + 1) * DAY - DAY // 2
        result = review.summarise((f"{old}|||f", f"{old}|edited|{old}|t", "|||t"), NOW)
        self.assertEqual((result.waiting, result.oldest_waiting_days, result.reviewed), (3, FEEDBACK_WINDOW_DAYS + 1, 0))

        for line, age in (("|||f", None), (f"{NOW + DAY}|||t", 0), ("0|||f", NOW // DAY)):
            with self.subTest(line=line):
                result = review.summarise((line,), NOW)
                self.assertEqual((result.waiting, result.oldest_waiting_days, result.unreadable), (1, age, 0))

    def test_missing_verdict_is_unreadable_only_for_a_recent_review_that_does_not_wait(self) -> None:
        for line, waiting, unreadable in (
            (f"{NOW}||{NOW}|f", 0, 1),
            (f"{NOW}||{NOW}|t", 1, 0),
            (f"{NOW}|||f", 1, 0),
            (f"{NOW}||{NOW - (FEEDBACK_WINDOW_DAYS + 1) * DAY}|f", 0, 0),
        ):
            with self.subTest(line=line):
                result = review.summarise((line,), NOW)
                self.assertEqual((result.waiting, result.reviewed, result.unreadable), (waiting, 0, unreadable))

    def test_each_malformed_line_is_counted_and_unquoted(self) -> None:
        host = FakeHost(secret=None)
        context = _context(host)
        self.assertTrue(any(SENTINEL in line for line in MALFORMED_LINES))
        for line in MALFORMED_LINES:
            with self.subTest(line=line):
                self.assertIsNone(review._parse_row(line))
                self.assertEqual(review.summarise((line,), NOW), review.Summary(1, 0, None, 0, 0, 0, 1))
                rendered = review.REVIEW_SECTION.render(replace(context, query=Mock(return_value=(line,))))
                assert isinstance(rendered, SectionReport)
                self.assertIn("1 unreadable review rows", rendered.detail)
                self.assertNotIn(line, repr(rendered))
                self.assertNotIn(SENTINEL, repr(rendered))


class ReviewReport(unittest.TestCase):
    def test_acceptance_example_reads_once_as_metrics_role_and_renders_the_two_rows(self) -> None:
        host = FakeHost(secret=None)
        host.files[str(SITE_PATH)] = KEPT_SITE_TEXT
        host.kept_stdout = "\n".join(ACCEPTANCE_LINES)
        result = review.REVIEW_SECTION.render(_context(host))
        self.assertEqual((review.REVIEW_SECTION.name, review.REVIEW_SECTION.scope), ("review", "office"))
        self.assertEqual(host.reads, [str(SITE_PATH)])
        self.assertEqual(host.run_calls, [(
            tuple(stack.exec_argv(
                RENDERED, record.POSTGRES_SERVICE, "psql", "-U", record.METRICS_ROLE,
                "-d", record.EVAL_DATABASE, "-v", "ON_ERROR_STOP=1", "-tA", "-f", "-",
            )),
            review.REVIEW_STATEMENT,
        )])
        self.assertEqual(result, SectionReport(
            f"5 kept turns read, 3 waiting, 2 reviewed in the last {FEEDBACK_WINDOW_DAYS} days",
            (
                Row("waiting", "counted", "3 turns, oldest 9 days"),
                Row("reviewed", "counted", f"accepted 2, edited 0, rejected 0 in the last {FEEDBACK_WINDOW_DAYS} days"),
            ),
            counts={"waiting": 3},
        ))

    def test_off_still_reads_and_counts_the_table_without_quoting_unreadable_lines(self) -> None:
        host = FakeHost(secret=None)
        host.kept_stdout = "\n".join(FIXTURE_LINES)
        result = review.REVIEW_SECTION.render(_context(host))
        self.assertEqual(len(host.run_calls), 1)
        self.assertEqual(result, SectionReport(
            f"{len(FIXTURE_LINES)} kept turns read, 3 waiting, 4 reviewed in the last {FEEDBACK_WINDOW_DAYS} days, "
            f"{len(MALFORMED_LINES) + 1} unreadable review rows, keeping is off",
            (
                Row("waiting", "counted", "3 turns, oldest 9 days"),
                Row("reviewed", "counted", f"accepted 2, edited 1, rejected 1 in the last {FEEDBACK_WINDOW_DAYS} days"),
            ),
            counts={"waiting": 3},
        ))
        self.assertNotIn(SENTINEL, repr(result))
        for line in MALFORMED_LINES:
            self.assertNotIn(line, repr(result))

    def test_waiting_row_omits_age_at_zero_and_reports_unknown_when_no_time_is_known(self) -> None:
        context = _context(FakeHost(secret=None))
        for lines, waiting, detail in (((), 0, "0 turns"), (("|||f",), 1, "1 turns, oldest unknown")):
            with self.subTest(waiting=waiting):
                result = review.REVIEW_SECTION.render(replace(context, query=Mock(return_value=lines)))
                self.assertEqual(result, SectionReport(
                    f"{waiting} kept turns read, {waiting} waiting, 0 reviewed in the last {FEEDBACK_WINDOW_DAYS} days, keeping is off",
                    (
                        Row("waiting", "counted", detail),
                        Row("reviewed", "counted", f"accepted 0, edited 0, rejected 0 in the last {FEEDBACK_WINDOW_DAYS} days"),
                    ),
                    counts={"waiting": waiting},
                ))

    def test_site_and_query_problems_pass_through(self) -> None:
        host = FakeHost(secret=None)
        context = _context(host)
        problem = Problem("fictional site refusal", "Correct the fictional site.")
        self.assertIs(review.REVIEW_SECTION.render(replace(context, kept_turns=lambda: problem)), problem)
        self.assertEqual(host.run_calls, [])

        problem = Problem("fictional query refusal", "Retry the fictional read.")
        query = Mock(return_value=problem)
        self.assertIs(review.REVIEW_SECTION.render(replace(context, query=query)), problem)
        query.assert_called_once_with(review.REVIEW_STATEMENT)
