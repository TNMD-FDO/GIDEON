"""Rating measures over whole windows of invented turn shapes."""

import json
import unittest
from dataclasses import replace
from unittest.mock import Mock

from test_improvement_shape import (
    NOW,
    SENTINEL,
    UNPATTERNED_ID,
    _context,
    _fixture_lines,
    _fixture_rating,
    _printed_counts,
    _rating,
)

from gideon.host.report import Problem
from gideon.improvement import ratingwindows, triggers
from gideon.improvement.feedback import (
    FeedbackRecord,
    Rating,
    RatingsSource,
    SectionRatings,
)
from gideon.improvement.sections import (
    FEEDBACK_WINDOW_DAYS,
    Context,
    SectionReport,
    read_fix,
    shape,
    window_cutoff,
)


def _reading(
    records: tuple[FeedbackRecord, ...], *, source: RatingsSource = "kept", covered_days: int = 2 * FEEDBACK_WINDOW_DAYS,
    skipped: int = 0,
) -> SectionRatings:
    days = FEEDBACK_WINDOW_DAYS if source == "kept" else min(FEEDBACK_WINDOW_DAYS, covered_days)
    count = len(records) if source == "listed" else sum(r.created_at >= window_cutoff(NOW, days) for r in records)
    return SectionRatings(records, skipped, count + skipped, source, days, covered_days)


def _turn(case: str, direction: Rating, stamp: int, suffix: str) -> tuple[FeedbackRecord, str]:
    rating = _fixture_rating(case, direction)
    rating = replace(rating, message_id=f"{rating.message_id}-{suffix}", created_at=stamp)
    (line,) = _fixture_lines(case)
    return rating, json.dumps(dict(json.loads(line), message_id=rating.message_id))


def _registry(*entries: triggers.Trigger) -> triggers.TriggerRegistry:
    return triggers.TriggerRegistry(1, entries, {entry.id: entry for entry in entries}, entries)


def _trigger(name: str, *clauses: triggers.Clause) -> triggers.Trigger:
    return triggers.Trigger(
        id=name, reopens="§99.9", register="E99", measure="ratings", state="watching",
        condition=triggers.Condition(clauses), says="Fictitious rating trigger.", ruled=None, baseline=None,
    )


class RatingWindows(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = _registry(_trigger(
            "fictional-floor", triggers.Clause("abstention_floor_rated", "at-least", 7, runs=2),
        ))

    def context(
        self, reading: SectionRatings | Problem, query: Mock, registry: triggers.TriggerRegistry | None = None,
    ) -> Context:
        return replace(_context(reading, query), registry=self.registry if registry is None else registry)

    def test_two_whole_windows_measure_six_floor_ratings_and_sixty_seven_percent_down(self) -> None:
        directions: tuple[Rating, ...] = ("up", "up", "down", "down", "down", "down")
        turns = tuple(
            _turn("floor", direction, int(window_cutoff(NOW, window * FEEDBACK_WINDOW_DAYS)) - 10, f"{window}-{index}")
            for window in range(2) for index, direction in enumerate(directions)
        )
        records = tuple(record for record, _ in turns)
        lines = tuple(line for _, line in turns)
        sources: tuple[RatingsSource, ...] = ("kept", "listed")
        for source in sources:
            with self.subTest(source=source):
                query = Mock(return_value=lines)
                figures = ratingwindows.read(self.context(_reading(records, source=source), query))
                self.assertEqual(figures, {
                    "route_standard_rated": (6, 6), "route_standard_down_pct": (67, 67),
                    "support_none_rated": (6, 6), "support_none_down_pct": (67, 67),
                    "abstention_floor_rated": (6, 6), "abstention_floor_down_pct": (67, 67),
                })
                query.assert_called_once_with(shape.statement({record.message_id for record in records}))

    def test_boundary_ratings_belong_to_one_window_and_future_ratings_to_the_newest(self) -> None:
        edge = int(window_cutoff(NOW))
        oldest = int(window_cutoff(NOW, 2 * FEEDBACK_WINDOW_DAYS))
        turns = (
            _turn("floor", "up", int(NOW) + 1, "future"),
            _turn("floor", "down", edge, "edge"),
            _turn("floor", "up", edge - 1, "previous"),
            _turn("floor", "up", oldest, "oldest-edge"),
        )
        records = tuple(record for record, _ in turns)
        lines = tuple(line for _, line in turns)
        outside, _ = _turn("floor", "down", oldest - 1, "outside")
        query = Mock(return_value=lines)
        figures = ratingwindows.read(self.context(_reading((*records, outside)), query))
        assert not isinstance(figures, Problem)
        self.assertEqual(figures["abstention_floor_rated"], (2, 2))
        self.assertEqual(figures["abstention_floor_down_pct"], (50, 0))
        query.assert_called_once_with(shape.statement({record.message_id for record in records}))

    def test_coverage_limits_whole_windows_and_no_whole_window_reads_nothing(self) -> None:
        newest, line = _turn("floor", "down", int(NOW), "newest")
        previous, _ = _turn("floor", "up", int(window_cutoff(NOW)) - 1, "previous")
        for days in (0, FEEDBACK_WINDOW_DAYS - 1, FEEDBACK_WINDOW_DAYS, 2 * FEEDBACK_WINDOW_DAYS - 1):
            with self.subTest(covered_days=days):
                query = Mock(return_value=(line,))
                reading = _reading((newest, previous), source="listed", covered_days=days)
                figures = ratingwindows.read(self.context(reading, query))
                if days < FEEDBACK_WINDOW_DAYS:
                    self.assertEqual(figures, {})
                    query.assert_not_called()
                else:
                    assert not isinstance(figures, Problem)
                    self.assertEqual(figures["abstention_floor_rated"], (1,))
                    self.assertEqual(figures["abstention_floor_down_pct"], (100,))
                    query.assert_called_once_with(shape.statement({newest.message_id}))

    def test_a_gap_ends_only_that_rows_series_and_older_only_rows_are_omitted(self) -> None:
        turns = (
            _turn("floor", "down", int(NOW), "newest"),
            _turn("existence", "up", int(window_cutoff(NOW)) - 1, "previous"),
            _turn("floor", "up", int(window_cutoff(NOW, 2 * FEEDBACK_WINDOW_DAYS)) - 1, "oldest"),
        )
        records = tuple(record for record, _ in turns)
        lines = tuple(line for _, line in turns)
        registry = _registry(_trigger(
            "fictional-support", triggers.Clause("support_none_rated", "at-least", 7, runs=3),
        ))
        query = Mock(return_value=lines)
        figures = ratingwindows.read(self.context(_reading(records, covered_days=3 * FEEDBACK_WINDOW_DAYS), query, registry))
        self.assertEqual(figures, {
            "route_standard_rated": (1,), "route_standard_down_pct": (100,),
            "support_none_rated": (1, 1, 1), "support_none_down_pct": (100, 0, 0),
            "abstention_floor_rated": (1,), "abstention_floor_down_pct": (100,),
        })
        query.assert_called_once_with(shape.statement({record.message_id for record in records}))

    def test_depth_is_the_largest_ratings_clause_and_defaults_to_one(self) -> None:
        entries = (
            *self.registry.triggers,
            _trigger(
                "fictional-deeper",
                triggers.Clause("route_standard_rated", "at-least", 7, runs=1),
                triggers.Clause("support_none_down_pct", "above", 80, runs=3),
            ),
        )
        unrelated = replace(
            _trigger("fictional-unrelated", triggers.Clause("post_snapshot_case_cites", "above", 9, runs=4)),
            measure="demand-map",
        )
        turns = tuple(
            _turn("floor", "up", int(window_cutoff(NOW, window * FEEDBACK_WINDOW_DAYS)) - 1, str(window))
            for window in range(4)
        )
        records = tuple(record for record, _ in turns)
        lines = tuple(line for _, line in turns)
        reading = _reading(records, covered_days=4 * FEEDBACK_WINDOW_DAYS)
        for registry, depth in ((_registry(*entries, unrelated), 3), (_registry(unrelated), 1)):
            with self.subTest(depth=depth):
                query = Mock(return_value=lines[:depth])
                figures = ratingwindows.read(self.context(reading, query, registry))
                assert not isinstance(figures, Problem)
                self.assertEqual(figures["abstention_floor_rated"], (1,) * depth)
                self.assertEqual(figures["abstention_floor_down_pct"], (0,) * depth)
                query.assert_called_once_with(shape.statement({record.message_id for record in records[:depth]}))

    def test_no_bounded_message_id_means_no_statement(self) -> None:
        invalid = _rating(UNPATTERNED_ID, "down", stamp=int(NOW))
        outside = _rating("fictional-outside", "up", stamp=int(window_cutoff(NOW, 2 * FEEDBACK_WINDOW_DAYS)) - 1)
        for records in ((), (invalid, outside)):
            with self.subTest(records=records):
                query = Mock(side_effect=AssertionError("no bounded id"))
                self.assertEqual(ratingwindows.read(self.context(_reading(records), query)), {})
                query.assert_not_called()

    def test_feedback_and_query_problems_pass_through_unchanged(self) -> None:
        problem = Problem("Fictional feedback read failed.", "Restore the fictional feedback reader.")
        query = Mock(side_effect=AssertionError("refused feedback queried turn_log"))
        self.assertIs(ratingwindows.read(self.context(problem, query)), problem)
        query.assert_not_called()

        problem = Problem("Fictional turn read failed.", "Restore the fictional metrics reader.")
        rating = replace(_fixture_rating("floor", "down"), created_at=int(NOW))
        query = Mock(return_value=problem)
        self.assertIs(ratingwindows.read(self.context(_reading((rating,)), query)), problem)
        query.assert_called_once_with(shape.statement({rating.message_id}))

    def test_parse_problem_passes_through_without_ids_or_text(self) -> None:
        rating = replace(_fixture_rating("floor", "down"), created_at=int(NOW))
        (line,) = _fixture_lines("floor")
        lines = (json.dumps(dict(json.loads(line), text=SENTINEL)),)
        query = Mock(return_value=lines)
        result = ratingwindows.read(self.context(_reading((rating,)), query))
        self.assertEqual(result, shape.parse_rows(lines, {rating.message_id}))
        self.assertEqual(result, Problem("metrics reader returned 1 unreadable shape rows", read_fix()))
        query.assert_called_once_with(shape.statement({rating.message_id}))
        for private in (rating.message_id, rating.chat_id, SENTINEL):
            self.assertNotIn(private, repr(result))

    def test_newest_values_match_every_rendered_shape_row_without_ids_or_text(self) -> None:
        cases: dict[str, Rating] = {
            "lookup": "down", "scope": "down", "floor": "up", "existence": "down",
            "pre-count": "up", "no-cites": "up", "cites-only": "up", "reply": "up", "duplicate": "down",
        }
        records = tuple(replace(_fixture_rating(case, direction), created_at=int(NOW)) for case, direction in cases.items())
        older = replace(_fixture_rating("floor", "down"), created_at=int(window_cutoff(NOW)) - 1)
        unjoined = _rating("fictional-missing-message", "down", stamp=int(NOW))
        invalid = _rating(SENTINEL, "down", stamp=int(NOW))
        lines = _fixture_lines(*cases)
        sources: tuple[RatingsSource, ...] = ("kept", "listed")
        for source in sources:
            with self.subTest(source=source):
                reading = _reading((*records, older, unjoined, invalid), source=source, skipped=2)
                query = Mock(return_value=lines)
                context = self.context(reading, query)
                figures = ratingwindows.read(context)
                report = shape.SHAPE_SECTION.render(context)
                assert not isinstance(figures, Problem)
                assert isinstance(report, SectionReport)
                expected = {}
                for row in report.rows:
                    up, down, share = _printed_counts(row.detail)
                    if share is not None:
                        prefix = row.name.replace("/", "_")
                        expected[f"{prefix}_rated"] = up + down
                        expected[f"{prefix}_down_pct"] = share
                self.assertEqual({name: values[0] for name, values in figures.items()}, expected)
                for record in reading.records:
                    self.assertNotIn(record.message_id, repr(figures))
                    self.assertNotIn(record.chat_id, repr(figures))
                self.assertNotIn(SENTINEL, repr(figures))
