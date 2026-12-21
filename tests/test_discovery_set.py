"""Contracts for the frozen discovery document sample and its draw."""

import hashlib
import shutil
import tempfile
import unittest
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, cast

from gideon.evaluation.evalset import (
    DISCOVERY_COLLECTIONS,
    DISCOVERY_RIGHTS,
    DISCOVERY_SHAPES,
    SET_ROOT,
    Case,
    LoadedSet,
    load_set,
    select_cases,
)
from gideon.host.courts import load_court_map
from tools.exportboundary import absent_from_export, in_export_tree, is_excluded

ROOT: Final[Path] = Path(__file__).resolve().parents[1]
CASES_PATH: Final[Path] = SET_ROOT / "build-gates/discovery-50.jsonl"
IDS_PATH: Final[Path] = SET_ROOT / "slices/discovery-50/sample.ids"
DOCUMENTS_PATH: Final[Path] = CASES_PATH.with_suffix("")
README_PATH: Final[Path] = CASES_PATH.with_name("README.md")
DRAWN: Final[int] = 50
PINNED_PREFIX_BYTES: Final[int] = 31149
PINNED_PREFIX_SHA256: Final[str] = "f045502119ac1b1c5c063349684e4ce39f45c65a24bae50c053fde821d059262"


@dataclass(frozen=True, slots=True)
class DrawTallies:
    documents: int
    pages: int
    largest: int
    collections: Counter[str]
    rights: Counter[str]
    shapes: Counter[str]


def _tallies(cases: tuple[Case, ...]) -> DrawTallies:
    """Count the active sample's documents, pages, collections, rights and shapes."""

    pages = [cast(int, cast(Mapping[str, object], case["file"])["pages"]) for case in cases]
    return DrawTallies(
        documents=len(cases),
        pages=sum(pages),
        largest=max(pages, default=0),
        collections=Counter(cast(str, cast(Mapping[str, object], case["source"])["collection"]) for case in cases),
        rights=Counter(cast(str, case["rights"]) for case in cases),
        shapes=Counter(shape for case in cases for shape in cast(list[str], case["shapes"])),
    )


def _readme_tallies() -> dict[str, dict[str, int]]:
    readme = (ROOT / README_PATH).read_text(encoding="utf-8")
    section = readme.split("# The `discovery-50` cases\n", 1)[1]
    section = section.split("## Tallies\n", 1)[1].split("\n## ", 1)[0]
    rows = [line for line in section.splitlines() if line.startswith("|")]
    if rows[:2] != ["| Measure | Word | Count |", "|---|---|---:|"]:
        raise ValueError("tallies table header")
    counts: dict[str, dict[str, int]] = {}
    for row in rows[2:]:
        parts = tuple(part.strip().strip("`") for part in row.strip("|").split("|"))
        if len(parts) != 3 or not all(parts) or not parts[2].isdecimal():
            raise ValueError("tallies table row")
        measure, word, count = parts
        group = counts.setdefault(measure, {})
        if word in group:
            raise ValueError("duplicate tallies table word")
        group[word] = int(count)
    return counts


class DiscoverySet(unittest.TestCase):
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

    def test_original_cases_are_an_append_only_prefix(self) -> None:
        data = (ROOT / CASES_PATH).read_bytes()
        self.assertGreaterEqual(len(data), PINNED_PREFIX_BYTES)
        prefix = data[:PINNED_PREFIX_BYTES]
        self.assertEqual(hashlib.sha256(prefix).hexdigest(), PINNED_PREFIX_SHA256)
        self.assertEqual(prefix.count(b"\n"), DRAWN)
        self.assertTrue(prefix.endswith(b"\n"))
        self.assertTrue(data.endswith(b"\n"))

    def test_ids_and_vocabularies(self) -> None:
        ids = tuple(case["id"] for case in self.cases)
        self.assertEqual(ids, tuple(f"discovery-{index:03d}" for index in range(1, len(ids) + 1)))
        list_text = (ROOT / IDS_PATH).read_text(encoding="utf-8")
        self.assertTrue(list_text.endswith("\n"))
        self.assertEqual(tuple(list_text.splitlines()), ids)
        for case in self.cases:
            with self.subTest(case_id=case["id"]):
                source = cast(Mapping[str, object], case["source"])
                self.assertTrue(source["collection"] in DISCOVERY_COLLECTIONS, "source.collection vocabulary")
                self.assertTrue(case["rights"] in DISCOVERY_RIGHTS, "rights vocabulary")
                self.assertTrue(all(shape in DISCOVERY_SHAPES for shape in cast(list[str], case["shapes"])),
                                "shapes vocabulary")

    def test_active_sample_meets_the_draw_rule(self) -> None:
        tallies = _tallies(self.active)
        self.assertEqual(tallies.documents, DRAWN)
        self.assertGreaterEqual(tallies.pages, 900)
        self.assertLessEqual(tallies.pages, 1100)
        self.assertLessEqual(tallies.largest, 100)
        page_kinds = [
            shape for shape in DISCOVERY_SHAPES
            if shape != "unstamped" and not shape.startswith(("stamp-", "format-"))
        ]
        self.assertEqual(len(page_kinds), 7)
        for shape in page_kinds:
            with self.subTest(shape=shape):
                self.assertGreaterEqual(tallies.shapes[shape], 3)
        for prefix in ("stamp-", "format-"):
            with self.subTest(prefix=prefix):
                self.assertGreaterEqual(sum(
                    tallies.shapes[shape] >= 3 for shape in DISCOVERY_SHAPES if shape.startswith(prefix)
                ), 3)
        self.assertGreaterEqual(tallies.shapes["unstamped"], 3)
        self.assertEqual(set(tallies.collections), set(DISCOVERY_COLLECTIONS))
        for case in self.active:
            source = cast(Mapping[str, object], case["source"])
            if source["collection"] == "govinfo":
                with self.subTest(case_id=case["id"]):
                    self.assertTrue("unstamped" in cast(list[str], case["shapes"]), "shapes unstamped")

    def test_readme_tallies_match_the_active_sample(self) -> None:
        tallies = _tallies(self.active)
        self.assertEqual(_readme_tallies(), {
            "Sample": {"Documents": tallies.documents, "Pages": tallies.pages, "Largest document (pages)": tallies.largest},
            "Collection": dict(tallies.collections),
            "Rights": dict(tallies.rights),
            "Page kind": {
                shape: tallies.shapes[shape] for shape in DISCOVERY_SHAPES
                if shape != "unstamped" and not shape.startswith(("stamp-", "format-"))
            },
            "Stamp corner": {shape: tallies.shapes[shape] for shape in DISCOVERY_SHAPES if shape.startswith("stamp-")},
            "Stamp format": {shape: tallies.shapes[shape] for shape in DISCOVERY_SHAPES if shape.startswith("format-")},
            "Control": {"unstamped": tallies.shapes["unstamped"]},
        })

    def test_document_directory_and_file_pins(self) -> None:
        exported = in_export_tree(ROOT)
        self.assertEqual(absent_from_export(DOCUMENTS_PATH, ROOT), exported)
        if exported:
            return
        directory = ROOT / DOCUMENTS_PATH
        self.assertTrue(directory.is_dir())
        names = {path.name for path in directory.iterdir()}
        self.assertLessEqual(names, {f"{case['id']}.pdf" for case in self.cases})
        self.assertLessEqual({f"{case['id']}.pdf" for case in self.active}, names)
        for case in self.cases:
            path = directory / f"{case['id']}.pdf"
            if path.name not in names:
                continue
            with self.subTest(case_id=case["id"]):
                self.assertTrue(path.is_file(), "file")
                document = cast(Mapping[str, object], case["file"])
                self.assertTrue(path.stat().st_size == document["bytes"], "file.bytes")
                with path.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                self.assertTrue(digest == document["sha256"], "file.sha256")

    def test_set_loads_and_counts_every_active_document_in_development_and_export(self) -> None:
        for path in (CASES_PATH, IDS_PATH):
            self.assertFalse(is_excluded(path.as_posix()))
        with tempfile.TemporaryDirectory() as directory:
            export_root = Path(directory)
            for source in (ROOT / SET_ROOT).rglob("*"):
                relative = source.relative_to(ROOT)
                if source.is_file() and not is_excluded(relative.as_posix()):
                    destination = export_root / relative
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, destination)
            self.assertTrue(in_export_tree(export_root))
            self.assertTrue(absent_from_export(DOCUMENTS_PATH, export_root))
            for checkout, loaded in ((ROOT, self.loaded), (export_root, self._load(export_root))):
                with self.subTest(checkout=checkout):
                    selection = select_cases(loaded, "discovery-50")
                    self.assertEqual(selection.counted, tuple(str(case["id"]) for case in self.active))
                    self.assertEqual(selection.unsigned, ())
                    self.assertFalse(selection.takes_signoff)
