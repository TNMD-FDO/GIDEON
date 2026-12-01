"""Fixed turn notices and their no-green-state assertion."""

import ast
import sys
import unittest
from pathlib import Path

from test_host_import_boundary import absolute_targets

from gideon.turn import notice


def assert_no_green_state(case: unittest.TestCase, text: str) -> None:
    """Reject check marks and words that could imply a source is safe."""

    case.assertNotRegex(text, r"[\u2713\u2714\u2611\u2705]")
    case.assertNotRegex(text, r"(?i)\b(?:green|good\s+law|valid|current|still\s+good)\b")


class TurnNotice(unittest.TestCase):
    def _assert_notice_constraints(self, text: str) -> None:
        self.assertNotRegex(text, r"(?i)@|\b(?:contact|call|e-?mail|phone|chat|general|assistant)\b")
        self.assertNotRegex(text, r"(?<!\d)(?:\+?1[ .-]?)?(?:\(\d{3}\)[ .-]?|\d{3}[ .-]?)?\d{3}[ .-]?\d{4}(?!\d)")
        assert_no_green_state(self, text)

    def test_notice_paragraphs_follow_the_supplied_labels_and_courts(self) -> None:
        for lockfiles, courts, expected in (
            (
                ("corpus-2099-01-01",), (),
                "Legal found nothing in GIDEON's corpus that supports an answer to this question.\n\n"
                "Searched: case law as of corpus-2099-01-01.\n\n"
                "Rephrasing may help. A question about a source GIDEON does not hold cannot be answered here.",
            ),
            (
                ("corpus-2099-01-02", "corpus-2099-01-01"), (),
                "Legal found nothing in GIDEON's corpus that supports an answer to this question.\n\n"
                "Searched: case law as of corpus-2099-01-02, corpus-2099-01-01.\n\n"
                "Rephrasing may help. A question about a source GIDEON does not hold cannot be answered here.",
            ),
            (
                ("corpus-2099-01-01",), ("Western Court of Example",),
                "Legal found nothing in GIDEON's corpus that supports an answer to this question.\n\n"
                "Searched: case law as of corpus-2099-01-01.\n\n"
                "The court you named, Western Court of Example, is outside GIDEON's corpus.\n\n"
                "Rephrasing may help. A question about a source GIDEON does not hold cannot be answered here.",
            ),
            (
                ("corpus-2099-01-01",), ("Western Court of Example", "Eastern Court of Example"),
                "Legal found nothing in GIDEON's corpus that supports an answer to this question.\n\n"
                "Searched: case law as of corpus-2099-01-01.\n\n"
                "The court you named, Western Court of Example, is outside GIDEON's corpus.\n\n"
                "The court you named, Eastern Court of Example, is outside GIDEON's corpus.\n\n"
                "Rephrasing may help. A question about a source GIDEON does not hold cannot be answered here.",
            ),
        ):
            with self.subTest(lockfiles=lockfiles, courts=courts):
                text = notice.abstention_notice(lockfiles, courts)
                self.assertEqual(text, expected)
                self._assert_notice_constraints(text)

    def test_empty_result_paragraphs_follow_the_supplied_labels_and_courts(self) -> None:
        for lockfiles, courts, expected in (
            (
                ("corpus-2099-01-01",), (),
                "Legal found no holding on this in GIDEON's corpus.\n\n"
                "Searched: case law as of corpus-2099-01-01.\n\n"
                "Not finding a holding here is not evidence that none exists.",
            ),
            (
                ("corpus-2099-01-02", "corpus-2099-01-01"), (),
                "Legal found no holding on this in GIDEON's corpus.\n\n"
                "Searched: case law as of corpus-2099-01-02, corpus-2099-01-01.\n\n"
                "Not finding a holding here is not evidence that none exists.",
            ),
            (
                ("corpus-2099-01-01",), ("Western Court of Example",),
                "Legal found no holding on this in GIDEON's corpus.\n\n"
                "Searched: case law as of corpus-2099-01-01.\n\n"
                "The court you named, Western Court of Example, is outside GIDEON's corpus.\n\n"
                "Not finding a holding here is not evidence that none exists.",
            ),
            (
                ("corpus-2099-01-01",), ("Western Court of Example", "Eastern Court of Example"),
                "Legal found no holding on this in GIDEON's corpus.\n\n"
                "Searched: case law as of corpus-2099-01-01.\n\n"
                "The court you named, Western Court of Example, is outside GIDEON's corpus.\n\n"
                "The court you named, Eastern Court of Example, is outside GIDEON's corpus.\n\n"
                "Not finding a holding here is not evidence that none exists.",
            ),
        ):
            with self.subTest(lockfiles=lockfiles, courts=courts):
                text = notice.empty_result(lockfiles, courts)
                self.assertEqual(text, expected)
                self._assert_notice_constraints(text)

    def test_notice_requires_a_lockfile_label(self) -> None:
        for builder in (notice.abstention_notice, notice.empty_result):
            with self.subTest(builder=builder.__name__), self.assertRaisesRegex(
                ValueError, "at least one lockfile is required",
            ):
                builder((), ())

    def test_fixed_hold_texts(self) -> None:
        for text, expected in (
            (notice.VERIFYING_PLACEHOLDER, "[verifying…]"),
            (notice.REMOVAL_NOTICE, "[A sentence has been removed. Legal could not confirm it against the passages it found.]"),
            (
                notice.NOTHING_SURVIVES_NOTICE,
                "Legal found passages on this question but could not give an answer it could match to them. "
                "The passages are included with this reply. Asking again or rewording the question may help.",
            ),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(text, expected)
                self._assert_notice_constraints(text)

    def test_analysis_label(self) -> None:
        self.assertEqual(notice.ANALYSIS_LABEL, "[analysis]")
        self._assert_notice_constraints(notice.ANALYSIS_LABEL)

    def test_unpinciteable_line(self) -> None:
        self.assertEqual(notice.UNPINCITEABLE_LINE, "(pincite unavailable — no page data for this text)")
        assert_no_green_state(self, notice.UNPINCITEABLE_LINE)

    def test_notice_imports_only_the_standard_library(self) -> None:
        assert notice.__file__ is not None
        path = Path(notice.__file__)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target in absolute_targets(node, path):
                    with self.subTest(line=node.lineno, target=target):
                        self.assertIn(target.partition(".")[0], sys.stdlib_module_names)
