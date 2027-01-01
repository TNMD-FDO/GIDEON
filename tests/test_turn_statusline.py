"""The recorded wording and refusals for the research turn's status lines."""

import unittest

from test_turn_legs import turn_fixture

from gideon.turn import statusline


class StatusLines(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = turn_fixture("status-line.json")

    def test_retrieve_matches_the_recorded_pieces_in_order(self) -> None:
        defaults = self.fixture["retrieve_defaults"]
        for form, entry in self.fixture["retrieve"].items():
            with self.subTest(form=form):
                self.assertEqual(statusline.retrieve(**(defaults | entry["facts"])), entry["expected"])

    def test_generate_and_repair_match_the_recorded_singular_and_plural(self) -> None:
        for builder in (statusline.generate, statusline.repair):
            for form, entry in self.fixture[builder.__name__].items():
                with self.subTest(phase=builder.__name__, form=form):
                    self.assertEqual(builder(entry["count"]), entry["expected"])

    def test_retrieve_refuses_missing_labels_blank_names_and_negative_counts(self) -> None:
        defaults = self.fixture["retrieve_defaults"]
        for field, value, message in (
            ("lockfiles", [], "at least one lockfile label is required"),
            ("lockfiles", [""], "empty status line name"),
            ("named_courts", [""], "empty status line name"),
            ("out_of_corpus_courts", [" "], "empty status line name"),
            ("out_of_corpus_object_count", -1, "negative status line count"),
            ("not_searched_count", -1, "negative status line count"),
            ("unseated_count", -1, "negative status line count"),
            ("passage_count", -1, "negative status line count"),
            ("carried_count", -1, "negative status line count"),
            ("cited_case_count", -1, "negative status line count"),
        ):
            with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, f"^{message}$"):
                statusline.retrieve(**(defaults | {field: value}))

    def test_carried_count_requires_own_passages(self) -> None:
        with self.assertRaisesRegex(ValueError, "^carried passages require a positive passage count$"):
            statusline.retrieve(**(self.fixture["retrieve_defaults"] | {"passage_count": 0, "carried_count": 1}))

    def test_cited_case_count_requires_own_passages(self) -> None:
        with self.assertRaisesRegex(ValueError, "^cited-case passages require a positive passage count$"):
            statusline.retrieve(**(self.fixture["retrieve_defaults"] | {"passage_count": 0, "cited_case_count": 1}))

    def test_generate_and_repair_refuse_negative_counts(self) -> None:
        for builder in (statusline.generate, statusline.repair):
            with self.subTest(phase=builder.__name__), self.assertRaisesRegex(ValueError, "^negative status line count$"):
                builder(-1)

    def test_retrieve_refuses_scope_emptied_with_passages_or_without_an_outside_court(self) -> None:
        defaults = self.fixture["retrieve_defaults"]
        facts = self.fixture["retrieve"]["the scope rule emptied the final set"]["facts"]
        for field, value, message in (
            ("passage_count", 1, "scope-emptied status line requires zero passages"),
            ("out_of_corpus_courts", [], "scope-emptied status line requires an out-of-corpus court"),
        ):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, f"^{message}$"):
                statusline.retrieve(**(defaults | facts | {field: value}))
