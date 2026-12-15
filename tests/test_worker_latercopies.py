"""Docket readings and later-copy rows over fictitious cluster members."""

import ast
import sys
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path

from gideon.evaluation import report_readings
from gideon.worker import latercopies

APRIL = latercopies.Member(
    "fictitious-april", "fictitious-april-opinion", 0, "fictitiouscourt",
    "No. 99-1804", date(2099, 4, 7), False, "unpublished",
)
OCTOBER = latercopies.Member(
    "fictitious-october", "fictitious-october-opinion", 0, APRIL.court,
    "Nos. 99-1804, 99-1805", date(2099, 10, 25), False, "published",
)


def expected_row(earlier: latercopies.Member, later: latercopies.Member) -> latercopies.LaterCopy:
    return latercopies.LaterCopy(earlier.chunk_id, later.chunk_id, later.precedential)


class DocketReadings(unittest.TestCase):
    def test_digits_and_numbers(self) -> None:
        cases: tuple[tuple[str | None, str, set[str]], ...] = (
            ("No. 99-1804", "991804", {"99-1804"}),
            ("Nos. 99-1804, 99-1805", "991804991805", {"99-1804", "99-1805"}),
            ("No. 99-1804-02", "99180402", {"99-1804-02"}),
            ("No. 99--1804", "991804", {"99--1804"}),
            ("No. 991804", "991804", set()),
            ("No. 99-CV", "99", set()),
            ("No. 99-1804/1805", "9918041805", {"99-1804"}),
            ("No. 99–1804", "991804", set()),
            ("No. 99-01804", "9901804", {"99-01804"}),
            ("", "", set()),
            ("No number", "", set()),
            (None, "", set()),
        )
        for docket, digits, numbers in cases:
            with self.subTest(docket=docket):
                self.assertEqual(latercopies.docket_digits(docket), digits)
                self.assertEqual(latercopies.docket_numbers(docket), numbers)

    def test_same_docket(self) -> None:
        cases = (
            ("99-1804", "No. 991804", True),
            ("99-1804, 99-1805", "99-1805", True),
            ("99-1804/1805", "99-1804", True),
            ("99-1804/1805", "99-1805", False),
            ("99-1804/1805", "1805", False),
            ("99-1804", "99-01804", False),
            ("99-1804-02", "99-1804", False),
            ("99-1804", None, False),
            ("99-1804", "No number", False),
            (None, "", False),
            ("No number", "No number", False),
        )
        for left, right, expected in cases:
            with self.subTest(left=left, right=right):
                self.assertEqual(latercopies.same_docket(left, right), expected)
                self.assertEqual(latercopies.same_docket(right, left), expected)


class GatesDocketClause(unittest.TestCase):
    """The worker's docket clause reads every docket as the gates' decision key does."""

    DOCKETS: tuple[str | None, ...] = (
        "No. 99-1804", "Nos. 99-1804, 99-1805", "No. 99-1805", "No. 99-1804-02", "No. 99--1804",
        "No. 991804", "No. 99-CV", "No. 99-1804/1805", "No. 99–1804", "No. 99-01804", "1:99-cv-1804",
        "", "No number", None,
    )
    COURT = "fictitiouscourt"
    CITES = ("1 F.4th 1",)

    def test_digits_and_numbers_equal_the_gates_key(self) -> None:
        for docket in self.DOCKETS:
            with self.subTest(docket=docket):
                key = report_readings.decision_key(self.COURT, docket, self.CITES)
                if key is None:
                    self.assertEqual(latercopies.docket_digits(docket), "")
                    continue
                self.assertEqual(latercopies.docket_digits(docket), key.docket_digits)
                self.assertEqual(latercopies.docket_numbers(docket), key.docket_numbers)

    def test_one_docket_equals_the_gates_docket_clause(self) -> None:
        for left in self.DOCKETS:
            for right in self.DOCKETS:
                with self.subTest(left=left, right=right):
                    self.assertEqual(
                        latercopies.same_docket(left, right),
                        report_readings.same_decision(
                            report_readings.decision_key(self.COURT, left, self.CITES),
                            report_readings.decision_key(self.COURT, right, self.CITES),
                        ),
                    )


class LaterCopies(unittest.TestCase):
    def test_april_copy_points_to_october(self) -> None:
        self.assertEqual(latercopies.later_copies((APRIL, OCTOBER)), (expected_row(APRIL, OCTOBER),))

    def test_three_decisions_point_directly_to_the_latest_copy(self) -> None:
        june = replace(
            APRIL, chunk_id="fictitious-june", doc_id="fictitious-june-opinion",
            docket="No. 991804", decided_date=date(2099, 6, 1),
        )
        october = replace(OCTOBER, docket=APRIL.docket)
        self.assertCountEqual(
            latercopies.later_copies((june, APRIL, october)),
            (expected_row(APRIL, october), expected_row(june, october)),
        )

    def test_members_without_an_eligible_later_copy(self) -> None:
        cases = (
            ("approximate earlier", replace(APRIL, decided_date_is_approximate=True), OCTOBER),
            ("approximate later", APRIL, replace(OCTOBER, decided_date_is_approximate=True)),
            ("equal exact dates", APRIL, replace(OCTOBER, decided_date=APRIL.decided_date)),
            ("different courts", APRIL, replace(OCTOBER, court="fictitiousothercourt")),
            ("null docket", replace(APRIL, docket=None), OCTOBER),
            ("no digits", APRIL, replace(OCTOBER, docket="No number")),
            ("same document", APRIL, replace(APRIL, chunk_id="fictitious-april-second", ordinal=1)),
        )
        for reason, earlier, other in cases:
            with self.subTest(reason=reason):
                self.assertEqual(latercopies.later_copies((earlier, other)), ())

    def test_equal_dates_prefer_lower_document_id_then_lower_ordinal(self) -> None:
        lower_document = replace(
            OCTOBER, chunk_id="fictitious-second-copy", doc_id="fictitious-a-opinion",
            ordinal=2, docket="No. 991804", precedential="unknown",
        )
        lower_ordinal = replace(lower_document, chunk_id="fictitious-first-copy", ordinal=1)
        members = (lower_document, OCTOBER, APRIL, lower_ordinal)
        expected = (expected_row(APRIL, lower_ordinal),)
        self.assertEqual(latercopies.later_copies(members), expected)
        self.assertEqual(latercopies.later_copies(reversed(members)), expected)

    def test_a_docket_match_does_not_follow_a_chain(self) -> None:
        december = replace(
            OCTOBER, chunk_id="fictitious-december", doc_id="fictitious-december-opinion",
            docket="No. 99-1805", decided_date=date(2099, 12, 1),
        )
        self.assertCountEqual(
            latercopies.later_copies((APRIL, OCTOBER, december)),
            (expected_row(APRIL, OCTOBER), expected_row(OCTOBER, december)),
        )


class RuleContract(unittest.TestCase):
    def test_reprs_exclude_docket_text(self) -> None:
        docket = "FICTITIOUS_DOCKET_SENTINEL 99-1804"
        earlier = replace(APRIL, docket=docket)
        (row,) = latercopies.later_copies((earlier, OCTOBER))
        for item in (earlier, row):
            self.assertNotIn(docket, repr(item))

    def test_module_imports_only_the_standard_library(self) -> None:
        source = Path(latercopies.__file__)
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [entry.name for entry in node.names]
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, f"{source}:{node.lineno}")
                modules = [node.module or ""]
            else:
                continue
            for module in modules:
                self.assertIn(module.partition(".")[0], sys.stdlib_module_names, f"{source}:{node.lineno}")
