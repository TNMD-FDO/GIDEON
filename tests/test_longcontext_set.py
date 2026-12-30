"""Contracts for the committed long-context cases and the four slices' lists."""

import hashlib
import shutil
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from typing import Final

from gideon.evaluation import longcontext_slice
from gideon.evaluation.evalset import SET_ROOT, LoadedSet, load_set, select_cases
from gideon.host.courts import load_court_map
from tools.exportboundary import in_export_tree, is_excluded

ROOT: Final[Path] = Path(__file__).resolve().parents[1]
CASES_PATH: Final[Path] = SET_ROOT / "long-context/find.jsonl"
SLICES_PATH: Final[Path] = SET_ROOT / "slices"
DRAWN: Final[int] = 20
PINNED_PREFIX_BYTES: Final[int] = 1071655
PINNED_PREFIX_SHA256: Final[str] = "55970d65f81a657a889e8375be4c7e1c04555785f9ffdd2d781dc45db283a4d1"
KIND_SPLIT: Final[dict[str, int]] = {"statute": 7, "date": 7, "source": 6}
SCREEN_SPLIT: Final[dict[str, int]] = {"statute": 4, "date": 3, "source": 3}


class LongContextSet(unittest.TestCase):
    def setUp(self) -> None:
        court_result = load_court_map(ROOT / "courts.yaml")
        self.assertTrue(court_result.ok, court_result.errors)
        assert court_result.court_map is not None
        self.court_ids = court_result.court_map.courts
        self.loaded = self._load(ROOT)
        self.cases = self.loaded.cases_by_file[CASES_PATH.relative_to(SET_ROOT).as_posix()]
        active_ids = set(self.loaded.active_ids)
        self.active = tuple(case for case in self.cases if case["id"] in active_ids)

    def _load(self, checkout: Path) -> LoadedSet:
        result = load_set(checkout / SET_ROOT, self.court_ids)
        self.assertTrue(result.ok, result.findings)
        assert result.loaded is not None
        return result.loaded

    def _list(self, slice_name: str, name: str) -> bytes:
        return (ROOT / SLICES_PATH / slice_name / f"{name}.ids").read_bytes()

    def test_drawn_cases_are_an_append_only_prefix(self) -> None:
        data = (ROOT / CASES_PATH).read_bytes()
        self.assertGreaterEqual(len(data), PINNED_PREFIX_BYTES)
        prefix = data[:PINNED_PREFIX_BYTES]
        self.assertEqual(hashlib.sha256(prefix).hexdigest(), PINNED_PREFIX_SHA256)
        self.assertEqual(prefix.count(b"\n"), DRAWN)
        self.assertTrue(data.endswith(b"\n"))

    def test_active_cases_hold_the_kind_split_and_distinct_answer_clusters(self) -> None:
        self.assertEqual(len(self.active), DRAWN)
        self.assertEqual(Counter(str(case["kind"]) for case in self.active), Counter(KIND_SPLIT))
        clusters = [str(case["cluster_id"]) for case in self.active]
        self.assertEqual(len(set(clusters)), len(clusters))
        self.assertTrue(all(case["cluster_id"] != case["id"] for case in self.active))

    def test_the_four_slices_share_one_screen_and_rest_list(self) -> None:
        self.assertEqual(len(longcontext_slice.SLICE_NAMES), 4)
        for name in ("screen", "rest"):
            lists = {slice_name: self._list(slice_name, name) for slice_name in longcontext_slice.SLICE_NAMES}
            with self.subTest(name=name):
                self.assertEqual(len(set(lists.values())), 1)

    def test_the_screen_list_is_the_first_cases_of_each_kind_in_id_order(self) -> None:
        by_id = sorted(self.active, key=lambda case: str(case["id"]))
        taken: Counter[str] = Counter()
        expected = []
        for case in by_id:
            kind = str(case["kind"])
            if taken[kind] < SCREEN_SPLIT[kind]:
                taken[kind] += 1
                expected.append(str(case["id"]))
        screen = self._list("long-context", "screen").decode("ascii").splitlines()
        rest = self._list("long-context", "rest").decode("ascii").splitlines()
        self.assertEqual(screen, expected)
        self.assertEqual(sorted(screen + rest), [str(case["id"]) for case in by_id])

    def test_set_loads_and_counts_every_active_case_in_development_and_export(self) -> None:
        self.assertFalse(is_excluded(CASES_PATH.as_posix()))
        for slice_name in longcontext_slice.SLICE_NAMES:
            for name in ("screen", "rest"):
                self.assertFalse(is_excluded((SLICES_PATH / slice_name / f"{name}.ids").as_posix()))
        with tempfile.TemporaryDirectory() as directory:
            export_root = Path(directory)
            for source in (ROOT / SET_ROOT).rglob("*"):
                relative = source.relative_to(ROOT)
                if source.is_file() and not is_excluded(relative.as_posix()):
                    destination = export_root / relative
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, destination)
            self.assertTrue(in_export_tree(export_root))
            active = sorted(str(case["id"]) for case in self.active)
            for checkout, loaded in ((ROOT, self.loaded), (export_root, self._load(export_root))):
                for slice_name in longcontext_slice.SLICE_NAMES:
                    with self.subTest(checkout=checkout, slice_name=slice_name):
                        selection = select_cases(loaded, slice_name)
                        self.assertEqual(sorted(selection.counted), active)
                        self.assertEqual(selection.unsigned, ())


if __name__ == "__main__":
    unittest.main()
