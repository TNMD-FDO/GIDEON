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

from gideon.evaluation.discovery_marks import (
    MARKS_PATH,
    RELEASE_STAMP,
    SAMPLE_KINDS,
    TRANSCRIPTIONS_PATH,
    DiscoveryMarks,
    Transcription,
)
from gideon.evaluation.evalset import (
    DISCOVERY_COLLECTIONS,
    DISCOVERY_CORNERS,
    DISCOVERY_PAGE_KINDS,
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
MARKS_FILE: Final[Path] = SET_ROOT / MARKS_PATH
TRANSCRIPTIONS_FILE: Final[Path] = SET_ROOT / TRANSCRIPTIONS_PATH
MARKS_PREFIX: Final[tuple[int, int, str]] = (
    50, 202879, "bc3af7b5657b7195eb2e4c55731ac33ac90f5cfbfe0284e68fa8a412116f25ea",
)
TRANSCRIPTIONS_PREFIX: Final[tuple[int, int, str]] = (
    48, 78952, "ad68a4387e45c1f71277dee6725923211bd9f1830c056096b7d122a9639c85e8",
)
PER_SAMPLE_KIND: Final[int] = 8
ABSENT: Final[str] = "\u2014"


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


def _readme_rows(heading: str, header: tuple[str, str]) -> list[tuple[str, ...]]:
    """Return one table's cells under a heading of the README's discovery part."""

    readme = (ROOT / README_PATH).read_text(encoding="utf-8")
    section = readme.split("# The `discovery-50` cases\n", 1)[1]
    section = section.split(f"## {heading}\n", 1)[1].split("\n## ", 1)[0]
    rows = [line for line in section.splitlines() if line.startswith("|")]
    if tuple(rows[:2]) != header:
        raise ValueError(f"{heading} table header")
    width = header[0].count("|") - 1
    cells = [tuple(part.strip().strip("`") for part in row.strip("|").split("|")) for row in rows[2:]]
    if any(len(row) != width or not all(row) for row in cells):
        raise ValueError(f"{heading} table row")
    return cells


def _readme_counts(heading: str) -> dict[str, dict[str, int]]:
    counts: dict[str, dict[str, int]] = {}
    for measure, word, count in _readme_rows(heading, ("| Measure | Word | Count |", "|---|---|---:|")):
        if not count.isdecimal():
            raise ValueError(f"{heading} table count")
        group = counts.setdefault(measure, {})
        if word in group:
            raise ValueError(f"duplicate {heading} table word")
        group[word] = int(count)
    return counts


def _check_counts(marks: tuple[DiscoveryMarks, ...], transcriptions: tuple[Transcription, ...]) -> dict[str, dict[str, int]]:
    """Count the checked pages and transcriptions and their corrections from the committed lines."""

    pages = [page for document in marks for page in document.pages]
    corrected = [page.drafted for page in pages if page.drafted is not None]
    return {
        "Pages": {"Checked": len(pages), "Corrected": len(corrected)},
        "Page field corrected": {
            field: sum(getattr(drafted, field) is not None for drafted in corrected)
            for field in ("kinds", "numbers", "expected")
        },
        "Transcriptions": {
            "Checked": len(transcriptions),
            "Corrected": sum(line.drafted is not None for line in transcriptions),
        },
        "Transcription corrected": {
            kind: sum(line.kind == kind and line.drafted is not None for line in transcriptions)
            for kind in SAMPLE_KINDS
        },
    }


def _differences(cases: tuple[Case, ...], marks: tuple[DiscoveryMarks, ...]) -> list[tuple[str, ...]]:
    """List where a document's checked pages and its case's shape words differ."""

    shapes = {str(case["id"]): set(cast(list[str], case["shapes"])) for case in cases}
    rows: list[tuple[str, ...]] = []
    for document in marks:
        case_words = shapes[document.case_id]
        page_words = (
            ("Page kind", DISCOVERY_PAGE_KINDS, {kind for page in document.pages for kind in page.kinds}),
            ("Stamp corner", DISCOVERY_CORNERS,
             {where for page in document.pages for number in page.numbers for where in number.where}),
        )
        for label, vocabulary, on_pages in page_words:
            on_case = case_words.intersection(vocabulary)
            if on_pages != on_case:
                rows.append((document.case_id, label, *(
                    ", ".join(f"`{word}`" for word in sorted(words)) or ABSENT
                    for words in (on_pages - on_case, on_case - on_pages)
                )))
    return rows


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
        self.assertEqual(_readme_counts("Tallies"), {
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

    def test_marks_cover_every_page_of_every_active_case(self) -> None:
        marks = {document.case_id: document for document in self.loaded.discovery_marks}
        self.assertEqual(len(marks), len(self.loaded.discovery_marks))
        self.assertEqual(set(marks), {str(case["id"]) for case in self.active})
        for case in self.active:
            document = cast(Mapping[str, object], case["file"])
            with self.subTest(case_id=case["id"]):
                marked = marks[str(case["id"])]
                self.assertEqual((marked.sha256, marked.page_count), (document["sha256"], document["pages"]))
                self.assertEqual(tuple(page.page for page in marked.pages), tuple(range(1, marked.page_count + 1)))
        self.assertEqual(sum(len(document.pages) for document in marks.values()), _tallies(self.active).pages)

    def test_no_page_expects_a_release_stamp(self) -> None:
        for document in self.loaded.discovery_marks:
            for page in document.pages:
                release = {number.text for number in page.numbers if number.what == RELEASE_STAMP}
                with self.subTest(case_id=document.case_id, page=page.page):
                    self.assertTrue(release.isdisjoint(page.expected.any_of), "expected release stamp")

    def test_transcriptions_hold_eight_pages_to_each_sample_kind(self) -> None:
        if absent_from_export(TRANSCRIPTIONS_FILE, ROOT):
            self.skipTest("the export omits the transcriptions")
        transcriptions = self.loaded.discovery_transcriptions
        self.assertEqual(Counter(line.kind for line in transcriptions), dict.fromkeys(SAMPLE_KINDS, PER_SAMPLE_KIND))
        self.assertEqual(len({(line.case_id, line.page) for line in transcriptions}), PER_SAMPLE_KIND * len(SAMPLE_KINDS))

    def test_marks_and_transcriptions_are_append_only_prefixes(self) -> None:
        pins = [(MARKS_FILE, MARKS_PREFIX)]
        if not absent_from_export(TRANSCRIPTIONS_FILE, ROOT):
            pins.append((TRANSCRIPTIONS_FILE, TRANSCRIPTIONS_PREFIX))
        for path, (lines, size, digest) in pins:
            with self.subTest(path=path.name):
                data = (ROOT / path).read_bytes()
                self.assertGreaterEqual(len(data), size)
                prefix = data[:size]
                self.assertEqual(hashlib.sha256(prefix).hexdigest(), digest)
                self.assertEqual(prefix.count(b"\n"), lines)
                self.assertTrue(prefix.endswith(b"\n"))

    def test_readme_check_table_counts_the_committed_lines(self) -> None:
        readme = _readme_counts("The check")
        computed = _check_counts(self.loaded.discovery_marks, self.loaded.discovery_transcriptions)
        if absent_from_export(TRANSCRIPTIONS_FILE, ROOT):
            for measure in ("Transcriptions", "Transcription corrected"):
                del readme[measure], computed[measure]
        self.assertEqual(readme, computed)

    def test_readme_difference_table_matches_the_committed_marks(self) -> None:
        rows = _readme_rows(
            "Where the pages and the case differ",
            ("| Case | Words | Pages alone | Case alone |", "|---|---|---|---|"),
        )
        expected = _differences(self.active, self.loaded.discovery_marks)
        self.assertEqual(rows, [tuple(cell.strip("`") for cell in row) for row in expected])
        for document in self.loaded.discovery_marks:
            unstamped = "unstamped" in next(
                cast(list[str], case["shapes"]) for case in self.active if case["id"] == document.case_id
            )
            with self.subTest(case_id=document.case_id):
                self.assertTrue(unstamped != any(page.numbers for page in document.pages), "unstamped")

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
        for path in (CASES_PATH, IDS_PATH, MARKS_FILE):
            self.assertFalse(is_excluded(path.as_posix()))
        self.assertTrue(is_excluded(TRANSCRIPTIONS_FILE.as_posix()))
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
            self.assertTrue(absent_from_export(TRANSCRIPTIONS_FILE, export_root))
            exported = self._load(export_root)
            self.assertEqual(exported.discovery_marks, self.loaded.discovery_marks)
            self.assertEqual(exported.discovery_transcriptions, ())
            for checkout, loaded in ((ROOT, self.loaded), (export_root, exported)):
                with self.subTest(checkout=checkout):
                    selection = select_cases(loaded, "discovery-50")
                    self.assertEqual(selection.counted, tuple(str(case["id"]) for case in self.active))
                    self.assertEqual(selection.unsigned, ())
                    self.assertFalse(selection.takes_signoff)
