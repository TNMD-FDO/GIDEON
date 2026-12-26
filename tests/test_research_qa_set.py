"""Contract tests for the committed research-qa harvest and frozen lists."""

from __future__ import annotations

import hashlib
import json
import re
import unittest
from pathlib import Path
from typing import Final, cast

from gideon.evaluation import signoffs, synthetic
from gideon.evaluation.evalset import (
    REWRITE_ORIGIN,
    SET_ROOT,
    LoadedSet,
    case_origin,
    load_set,
)
from gideon.host.courts import load_court_map
from tools.exportboundary import absent_from_export, is_excluded

ROOT: Final[Path] = Path(__file__).resolve().parents[1]
CASES_PATH: Final[Path] = Path("eval/sets/eval-v1/research-qa/harvest.jsonl")
QUERIES_PATH: Final[Path] = Path("eval/sets/eval-v1/judgments/queries.jsonl")
README_PATH: Final[Path] = Path("eval/sets/eval-v1/research-qa/README.md")
PINNED_PREFIXES: Final[tuple[tuple[int, str], ...]] = (
    (38, "5f2844da57a4bac19cef177cc5f362169f9f307234c5169107724c9507c82df7"),
)
SIGNOFFS_PINNED_PREFIXES: Final[tuple[tuple[int, str], ...]] = (
    (14, "1bf02a9cd48ffc08a1acd7d1505eb109763d3c833f59e19d565491225a25fadd"),
    (16, "d4d25d7c38719bf1b3f685ed3a5618ffe67fd0c09837f801f29ab5d8bfecaaff"),
)
SIGNOFFS_COUNTS: Final[dict[str, int]] = {
    "signed_references": 0,
    "disputes": 0,
    "signed_harvest": 14,
    "signed_rewrites": 2,
}
EXPECTED_MAPPING: Final[tuple[tuple[str, str, str], ...]] = (
    ("research-qa-001", "HARV-001", "synthesis"),
    ("research-qa-002", "HARV-007", "edition"),
    ("research-qa-003", "HARV-008", "synthesis"),
    ("research-qa-004", "HARV-009", "synthesis"),
    ("research-qa-005", "HARV-011", "synthesis"),
    ("research-qa-006", "HARV-012", "synthesis"),
    ("research-qa-007", "HARV-015", "lookup"),
    ("research-qa-008", "HARV-016", "retrieval"),
    ("research-qa-009", "HARV-020", "synthesis"),
    ("research-qa-010", "HARV-021", "synthesis"),
    ("research-qa-011", "HARV-022", "retrieval"),
    ("research-qa-012", "HARV-023", "lookup"),
    ("research-qa-013", "HARV-024", "lookup"),
    ("research-qa-014", "HARV-025", "retrieval"),
    ("research-qa-015", "HARV-026", "retrieval"),
    ("research-qa-016", "HARV-027", "lookup"),
    ("research-qa-017", "HARV-028", "retrieval"),
    ("research-qa-018", "HARV-029", "retrieval"),
    ("research-qa-019", "HARV-030", "synthesis"),
    ("research-qa-020", "HARV-031", "retrieval"),
    ("research-qa-021", "HARV-032", "retrieval"),
    ("research-qa-022", "HARV-033", "retrieval"),
    ("research-qa-023", "HARV-034", "retrieval"),
    ("research-qa-024", "HARV-035", "synthesis"),
    ("research-qa-025", "HARV-036", "retrieval"),
    ("research-qa-026", "HARV-037", "synthesis"),
    ("research-qa-027", "HARV-038", "retrieval"),
    ("research-qa-028", "HARV-039", "retrieval"),
    ("research-qa-029", "HARV-040", "retrieval"),
    ("research-qa-030", "HARV-041", "retrieval"),
    ("research-qa-031", "HARV-042", "retrieval"),
    ("research-qa-032", "HARV-043", "retrieval"),
    ("research-qa-033", "HARV-044", "retrieval"),
    ("research-qa-034", "HARV-045", "retrieval"),
    ("research-qa-035", "HARV-046", "synthesis"),
    ("research-qa-036", "HARV-047", "retrieval"),
    ("research-qa-037", "HARV-048", "retrieval"),
    ("research-qa-038", "HARV-049", "retrieval"),
)


def _read_lines(path: Path) -> tuple[dict[str, object], ...]:
    values: list[dict[str, object]] = []
    for raw in path.read_bytes().splitlines():
        value = json.loads(raw)
        if isinstance(value, dict):
            values.append(cast(dict[str, object], value))
    return tuple(values)


def _assert_pinned_prefixes(
    test: unittest.TestCase, data: bytes, prefixes: tuple[tuple[int, str], ...]
) -> None:
    raw_lines = data.splitlines(keepends=True)
    test.assertTrue(prefixes)
    for count, expected_digest in prefixes:
        actual_digest = hashlib.sha256(b"".join(raw_lines[:count])).hexdigest()
        test.assertEqual(actual_digest, expected_digest)
    test.assertEqual(len(raw_lines), prefixes[-1][0])


def _unsigned_harvest_ids(loaded: LoadedSet) -> set[str]:
    return {
        case_id for case_id in loaded.unsigned_ids
        if loaded.cases_by_id[case_id]["suite"] == "research-qa"
        and case_origin(loaded.cases_by_id[case_id]) == "harvest"
    }


class ResearchQAContract(unittest.TestCase):
    """The committed cases remain the reviewed harvest rows, never prose fixtures."""

    def setUp(self) -> None:
        if absent_from_export(CASES_PATH, ROOT):
            self.skipTest("research-qa cases are absent from this exported tree")
        self.case_data = (ROOT / CASES_PATH).read_bytes()
        self.cases = _read_lines(ROOT / CASES_PATH)

    def _queries(self) -> tuple[dict[str, object], ...]:
        """The judgments queries, skipping the calling case where they left."""

        if absent_from_export(QUERIES_PATH, ROOT):
            self.skipTest("judgments queries are absent from this exported tree")
        return _read_lines(ROOT / QUERIES_PATH)

    def test_every_committed_line_is_pinned(self) -> None:
        _assert_pinned_prefixes(self, self.case_data, PINNED_PREFIXES)

    def test_ids_are_one_unbroken_series(self) -> None:
        expected = tuple(f"research-qa-{index:03d}" for index in range(1, 39))
        actual = tuple(value.get("id") for value in self.cases)
        self.assertEqual(actual, expected)

    def test_gold_drop_list_contains_every_committed_id_in_file_order(self) -> None:
        relative = SET_ROOT / "slices/gold-drop/harvest.ids"
        if absent_from_export(relative, ROOT):
            self.skipTest("gold-drop slice ids are absent from this exported tree")
        text = (ROOT / relative).read_text(encoding="utf-8")
        self.assertEqual(text, "".join(f"{value['id']}\n" for value in self.cases))

    def test_harvest_lists_match_their_category_in_file_order(self) -> None:
        for category in ("retrieval", "synthesis", "lookup"):
            with self.subTest(category=category):
                path = ROOT / SET_ROOT / "slices" / f"research-qa-{category}" / "harvest.ids"
                expected = "".join(
                    f"{case['id']}\n" for case in self.cases if case["category"] == category
                )
                self.assertEqual(path.read_bytes(), expected.encode("utf-8"))

    def test_seeds_equal_the_judgments_harvest_seeds_in_order(self) -> None:
        query_seeds: list[object] = []
        for value in self._queries():
            if case_origin(value) == "harvest":
                query_seeds.append(value.get("seed"))
        case_seeds = tuple(value.get("seed") for value in self.cases)
        self.assertEqual(case_seeds, tuple(query_seeds))

    def test_case_id_seed_category_mapping_is_the_plan_table(self) -> None:
        actual = tuple(
            (value.get("id"), value.get("seed"), value.get("category"))
            for value in self.cases
        )
        self.assertEqual(actual, EXPECTED_MAPPING)

    def test_each_case_matches_its_judgment_query_reviewed_fields(self) -> None:
        queries_by_seed = {
            value["seed"]: value
            for value in self._queries()
            if isinstance(value.get("seed"), str)
        }
        cases_by_seed = {
            value["seed"]: value
            for value in self.cases
            if isinstance(value.get("seed"), str)
        }
        fields = ("question", "labels", "jurisdiction", "reference_date", "cluster_id", "notes")
        for _case_id, seed, _category in EXPECTED_MAPPING:
            with self.subTest(seed=seed):
                query = queries_by_seed[seed]
                case = cases_by_seed[seed]
                actual = tuple(case.get(field) for field in fields)
                expected = tuple(query.get(field) for field in fields)
                self.assertTrue(actual == expected, seed)
                query_review = query.get("review")
                case_review = case.get("review")
                self.assertIsInstance(query_review, dict)
                self.assertIsInstance(case_review, dict)
                assert isinstance(query_review, dict) and isinstance(case_review, dict)
                self.assertTrue(
                    case_review.get("accepted_flags") == query_review.get("accepted_flags"),
                    seed,
                )

    def test_reviews_are_the_maintainer_read(self) -> None:
        actual: list[tuple[object, object]] = []
        for value in self.cases:
            review = value.get("review")
            if isinstance(review, dict):
                actual.append((review.get("by"), review.get("on")))
            else:
                actual.append((None, None))
        self.assertEqual(tuple(actual), (("CSA-1", "2026-09-21"),) * 38)

    def test_category_counts_are_derived_from_the_readme(self) -> None:
        counts: dict[str, int] = {}
        for _case_id, _seed, category in EXPECTED_MAPPING:
            counts[category] = counts.get(category, 0) + 1
        readme = (ROOT / README_PATH).read_text(encoding="utf-8")
        stated = {
            category: int(count)
            for category, count in re.findall(r"\| `(retrieval|synthesis|lookup|edition)` \| (\d+) \|", readme)
        }
        self.assertEqual(stated, counts)



class UnsignedResearchCases(unittest.TestCase):
    """Unsigned harvest cases follow the harvest file and its sign-offs."""

    def test_harvest_cases_without_signoffs_are_exactly_the_unsigned_harvest_cases(self) -> None:
        court_map = load_court_map(ROOT / "courts.yaml").court_map
        assert court_map is not None
        result = load_set(ROOT / SET_ROOT, court_map.courts)
        self.assertTrue(result.ok, result.findings)
        assert result.loaded is not None
        assert_unsigned_harvest(self, ROOT, result.loaded)


def assert_unsigned_harvest(test: unittest.TestCase, root: Path, loaded: LoadedSet) -> None:
    """Match the unsigned harvest exactly to the rows carried without sign-offs."""

    harvest = () if absent_from_export(CASES_PATH, root) else _read_lines(root / CASES_PATH)
    harvest_ids = {case["id"] for case in harvest}
    signed_ids = {record.case_id for record in loaded.signoffs}
    test.assertEqual(_unsigned_harvest_ids(loaded), harvest_ids - signed_ids)
    test.assertEqual(loaded.unsigned_reference_ids, frozenset())


class SignoffsContract(unittest.TestCase):
    """The committed sign-offs and unsigned states respect the export boundary."""

    def test_committed_signoffs_match_the_tree(self) -> None:
        court_map = load_court_map(ROOT / "courts.yaml").court_map
        assert court_map is not None
        result = load_set(ROOT / SET_ROOT, court_map.courts)
        self.assertTrue(result.ok, result.findings)
        assert result.loaded is not None
        loaded = result.loaded
        synthesis_cases = loaded.cases_by_file[synthetic.case_path("synthesis")]
        reference_ids = set(loaded.active_ids).intersection(
            case["id"] for case in synthesis_cases
            if case_origin(case) == synthetic.SYNTHETIC_ORIGIN
        )
        rewrite_ids = set(loaded.active_ids).intersection(
            case["id"] for case in synthesis_cases if case_origin(case) == REWRITE_ORIGIN
        )
        unsigned_rewrite_ids = loaded.unsigned_ids & rewrite_ids
        relative = signoffs.path_for(SET_ROOT)
        path = ROOT / relative
        unsigned_harvest_ids = _unsigned_harvest_ids(loaded)
        if absent_from_export(CASES_PATH, ROOT):
            self.assertFalse(path.exists())
            self.assertEqual(len(loaded.signoffs), 0)
            self.assertEqual(len(loaded.disputes), 0)
            self.assertEqual(loaded.disputed_ids, set())
            self.assertEqual(loaded.unsigned_reference_ids, reference_ids)
            self.assertEqual(unsigned_harvest_ids, set())
            self.assertEqual(unsigned_rewrite_ids, rewrite_ids)
            return

        self.assertEqual(path.exists(), bool(SIGNOFFS_PINNED_PREFIXES))
        if SIGNOFFS_PINNED_PREFIXES:
            self.assertTrue(is_excluded(relative.as_posix()))
            prefix_counts = [count for count, _ in SIGNOFFS_PINNED_PREFIXES]
            self.assertGreater(prefix_counts[0], 0)
            self.assertEqual(prefix_counts, sorted(set(prefix_counts)))
            data = path.read_bytes()
            self.assertTrue(data.endswith(b"\n"), "sign-offs file must end with a newline")
            _assert_pinned_prefixes(self, data, SIGNOFFS_PINNED_PREFIXES)

        signed_origins = {
            record.case_id: case_origin(loaded.cases_by_id[record.case_id])
            for record in loaded.signoffs
        }
        signed_reference_ids = {
            case_id for case_id, origin in signed_origins.items() if origin == synthetic.SYNTHETIC_ORIGIN
        }
        signed_harvest_ids = {
            case_id for case_id, origin in signed_origins.items() if origin == "harvest"
        }
        signed_rewrite_ids = {
            case_id for case_id, origin in signed_origins.items() if origin == REWRITE_ORIGIN
        }
        self.assertEqual(
            len(loaded.signoffs), len(signed_reference_ids) + len(signed_harvest_ids) + len(signed_rewrite_ids)
        )
        self.assertEqual(
            {
                "signed_references": len(signed_reference_ids),
                "disputes": len(loaded.disputes),
                "signed_harvest": len(signed_harvest_ids),
                "signed_rewrites": len(signed_rewrite_ids),
            },
            SIGNOFFS_COUNTS,
        )
        self.assertEqual(loaded.disputed_ids, {record.case_id for record in loaded.disputes})
        self.assertCountEqual(
            (*signed_reference_ids, *loaded.disputed_ids, *loaded.unsigned_reference_ids),
            reference_ids,
        )
        self.assertCountEqual((*signed_rewrite_ids, *unsigned_rewrite_ids), rewrite_ids)
        harvest_ids = {
            case["id"] for case in loaded.cases_by_file[CASES_PATH.relative_to(SET_ROOT).as_posix()]
        }
        self.assertEqual(unsigned_harvest_ids, harvest_ids - signed_harvest_ids)


class SyntheticListsContract(unittest.TestCase):
    """The synthetic lists freeze every case in source file order."""

    def test_synthetic_lists_match_their_case_files_in_order(self) -> None:
        court_map = load_court_map(ROOT / "courts.yaml").court_map
        assert court_map is not None
        result = load_set(ROOT / SET_ROOT, court_map.courts)
        self.assertTrue(result.ok, result.findings)
        assert result.loaded is not None
        active_ids = set(result.loaded.active_ids)
        for category in synthetic.PLANNED_COUNTS:
            with self.subTest(category=category):
                cases = result.loaded.cases_by_file[synthetic.case_path(category)]
                path = ROOT / SET_ROOT / "slices" / f"research-qa-{category}" / "synthetic.ids"
                expected = "".join(f"{case['id']}\n" for case in cases)
                self.assertEqual(path.read_bytes(), expected.encode("utf-8"))
                file_ids = {case["id"] for case in cases}
                superseded = {case["supersedes"] for case in cases if "supersedes" in case}
                self.assertEqual(active_ids & file_ids, file_ids - superseded - result.loaded.retired_ids)


if __name__ == "__main__":
    unittest.main()
