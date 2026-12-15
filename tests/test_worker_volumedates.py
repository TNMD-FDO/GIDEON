"""Federal reporter volume checks over fictitious opinion rows."""

import ast
import sys
import unittest
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

from gideon.worker import caselaw, volumedates

FICTITIOUS_DATE = date(2070, 6, 1)
FAR_DATE = FICTITIOUS_DATE + timedelta(days=volumedates.NEAR_DAYS + 1)


def _row(cluster_id: int, decided_date: date, *cites: str) -> volumedates.VolumeDateRow:
    return volumedates.VolumeDateRow(f"fictitious-opinion-{cluster_id}", cluster_id, decided_date, cites)


class VolumeDates(unittest.TestCase):
    def test_checks_both_sides_of_the_median_at_the_volume_floor(self) -> None:
        cite = "98765 F.2d 1"
        near, edge, late, early = (
            _row(cluster_id, FICTITIOUS_DATE + timedelta(days=offset), cite)
            for cluster_id, offset in enumerate(
                (volumedates.NEAR_DAYS - 1, volumedates.NEAR_DAYS,
                 volumedates.NEAR_DAYS + 1, -volumedates.NEAR_DAYS - 1)
            )
        )
        baseline = [_row(i, FICTITIOUS_DATE, cite) for i in range(4, volumedates.VOLUME_FLOOR)]
        rows = [near, edge, late, early, *baseline]

        result = volumedates.check_dates(iter(rows))

        self.assertEqual(result.by_doc, {row.doc_id: row in (late, early) for row in rows})
        self.assertEqual(result.by_reporter, {volumedates.REPORTERS["F.2d"]: 2})

    def test_ignores_sparse_volumes_even_with_repeated_cites_and_opinions(self) -> None:
        dense_cite = "98765 F.2d 1"
        sparse_cite = "98766 F.2d 1"
        dense = [_row(i, FICTITIOUS_DATE, dense_cite) for i in range(volumedates.VOLUME_FLOOR)]
        sparse = [
            _row(len(dense) + i, FICTITIOUS_DATE, sparse_cite) for i in range(volumedates.VOLUME_FLOOR - 2)
        ]
        late = _row(len(dense) + len(sparse), FAR_DATE, sparse_cite, sparse_cite)
        concurrence = replace(late, doc_id="fictitious-concurrence")
        rows = [*dense, *sparse, late, concurrence]

        result = volumedates.check_dates(rows)

        self.assertEqual(result.by_doc, {row.doc_id: False for row in rows})
        self.assertEqual(result.by_reporter, {})

    def test_ignores_other_reporters_and_cites_missing_a_page(self) -> None:
        for cite in ("98765 U.S. 1", "98765 F.3d"):
            with self.subTest(cite=cite):
                rows = [_row(i, FICTITIOUS_DATE, cite) for i in range(volumedates.VOLUME_FLOOR)]
                rows.append(_row(len(rows), FAR_DATE, cite))

                result = volumedates.check_dates(rows)

                self.assertEqual(result.by_doc, {row.doc_id: False for row in rows})
                self.assertEqual(result.by_reporter, {})

    def test_uses_the_earliest_cluster_date_and_the_lower_median(self) -> None:
        cite = "98765 F.3d 1"
        member_count = volumedates.VOLUME_FLOOR + volumedates.VOLUME_FLOOR % 2
        middle = member_count // 2
        older = [_row(i, FICTITIOUS_DATE, cite) for i in range(middle)]
        newer = [_row(i, FAR_DATE, cite) for i in range(middle, member_count)]
        concurrence = replace(older[0], doc_id="fictitious-concurrence", decided_date=FAR_DATE)
        rows = [*older, *newer, concurrence]
        expected = {row.doc_id: row in newer or row == concurrence for row in rows}

        for ordered in (rows, list(reversed(rows))):
            result = volumedates.check_dates(ordered)
            self.assertEqual(result.by_doc, expected)
            self.assertEqual(result.by_reporter, {volumedates.REPORTERS["F.3d"]: len(newer) + 1})

    def test_counts_each_cluster_once_for_each_reporter_that_contradicts_it(self) -> None:
        f2d_cites = ("98765 F.2d 1", "98766 F.2d 1")
        f3d_cite = "98765 F.3d 1"
        f4th_cite = "98765 F.4th 1"
        baseline = [_row(i, FICTITIOUS_DATE, *f2d_cites, f3d_cite) for i in range(volumedates.VOLUME_FLOOR)]
        other_volume = [_row(i, FAR_DATE, f4th_cite) for i in range(len(baseline), 2 * len(baseline))]
        late = _row(2 * len(baseline), FAR_DATE, *f2d_cites, f3d_cite, f4th_cite)
        concurrence = replace(late, doc_id="fictitious-concurrence")
        uncited = replace(late, doc_id="fictitious-uncited", reporter_cites=())
        rows = [*baseline, *other_volume, late, concurrence, uncited]

        result = volumedates.check_dates(rows)

        self.assertEqual(result.by_doc, {row.doc_id: row in (late, concurrence) for row in rows})
        self.assertEqual(result.by_reporter, {volumedates.REPORTERS["F.2d"]: 1, volumedates.REPORTERS["F.3d"]: 1})

    def test_appendix_spellings_share_a_volume(self) -> None:
        spellings = sorted(caselaw._FEDERAL_APPENDIX)
        rows = [
            _row(i, FICTITIOUS_DATE, f"98765 {spellings[i % len(spellings)]} 1")
            for i in range(volumedates.VOLUME_FLOOR - 1)
        ]
        late = _row(len(rows), FAR_DATE, f"98765 {spellings[-1]} 2")
        rows.append(late)

        result = volumedates.check_dates(rows)

        self.assertEqual(result.by_doc, {row.doc_id: row == late for row in rows})
        self.assertEqual(result.by_reporter, {volumedates.REPORTERS[spellings[0]]: 1})


class VolumeDateContract(unittest.TestCase):
    def test_reports_the_ingests_federal_reporter_spellings(self) -> None:
        self.assertEqual(volumedates.REPORTERS.keys(), caselaw._FEDERAL_REPORTER | caselaw._FEDERAL_APPENDIX | {"F."})
        for spelling, word in volumedates.REPORTERS.items():
            with self.subTest(spelling=spelling):
                self.assertEqual(volumedates.parse_volume(f"98765 {spelling} 2"), (word, "98765"))

    def test_unparseable_cites_have_no_volume(self) -> None:
        for cite in ("", "F.2d", "98765 F.2d", " F.2d 1", "98765 F.2d ", "98765 U.S. 1"):
            with self.subTest(cite=cite):
                self.assertIsNone(volumedates.parse_volume(cite))

    def test_module_imports_only_the_standard_library(self) -> None:
        source = Path(volumedates.__file__)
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
