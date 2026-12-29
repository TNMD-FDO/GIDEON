"""Discovery drafts, deterministic page draws, exact input pins and workbook exports."""

import io
import json
import random
import shutil
import tempfile
import unittest
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from test_discovery_marks import TRANSCRIBED_TEXT, discovery_case, marks_value

from gideon.evaluation import discovery_marks, evalset
from tools import kits
from tools import workbook as workbook_layer
from tools.discovery import drafts, sample, supplement
from tools.discovery import workbook as discovery_workbook

SEED = 314159


def _jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records), encoding="utf-8")


def _fixture(root: Path, population: tuple[tuple[tuple[str, ...], ...], ...] | None = None) -> tuple[Path, Path]:
    checkout = root / "checkout"
    directory = root / "draft"
    if population is None:
        population = ((("scan-text-layer",), ("table",)), (("fax", "scan-no-text-layer"), ()))
    cases, records = [], []
    for ordinal, kinds in enumerate(population, 901):
        case_id = f"discovery-{ordinal:03d}"
        case = discovery_case(case_id)
        case["file"]["pages"] = len(kinds)
        record = {
            "case_id": case_id,
            "file": {key: case["file"][key] for key in discovery_marks.FILE_KEYS},
            "pages": [
                {"page": index, "kinds": sorted(page_kinds), "numbers": [], "expected": {"state": "none", "any_of": []}}
                for index, page_kinds in enumerate(kinds, 1)
            ],
        }
        cases.append(case)
        records.append(record)
    _jsonl(checkout / evalset.SET_ROOT / drafts.CASE_PATH, cases)
    _jsonl(directory / drafts.MARKS_DRAFT_PATH, records)
    return checkout, directory


def _complete(checkout: Path, directory: Path) -> drafts.Sample:
    documents = drafts.read_marks(directory, root=checkout)
    drawn = sample.draw(documents.page_kinds, SEED)
    (directory / drafts.SAMPLE_PATH).write_bytes(drafts.sample_bytes(drawn))
    _jsonl(directory / drafts.TRANSCRIPTIONS_DRAFT_PATH, [
        {"case_id": page.case_id, "page": page.page, "kind": page.kind, "text": TRANSCRIBED_TEXT}
        for page in drawn.pages
    ])
    return drawn


def _run(checkout: Path, directory: Path, *args: str, seed: int = SEED) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    code = sample.main([str(directory), "--seed", str(seed), *args], root=checkout, stdout=output, stderr=errors)
    return code, output.getvalue(), errors.getvalue()


def _refs(count: int) -> tuple[str, ...]:
    return tuple(f"discovery-{ordinal:03d}" for ordinal in range(901, 901 + count))


class Draw(unittest.TestCase):
    """A seeded draw spreads each kind, with the scarce kinds first."""

    def test_deterministic_spread_and_short_kind(self) -> None:
        ids = _refs(drafts.PER_KIND + 3)
        pages: dict[drafts.PageRef, tuple[str, ...]] = {(case_id, page): ("scan-text-layer",) for case_id in ids for page in range(1, 4)}
        pages[(ids[0], 4)] = ("fax", "scan-text-layer")
        drawn = sample.draw(pages, SEED)
        self.assertEqual(drawn, sample.draw(dict(reversed(tuple(pages.items()))), SEED))
        self.assertEqual(drafts.sample_bytes(drawn), drafts.sample_bytes(sample.draw(pages, SEED)))
        self.assertNotEqual(drawn.pages, sample.draw(pages, SEED + 1).pages)
        self.assertEqual(len({page.ref for page in drawn.pages}), len(drawn.pages))
        typed = [page for page in drawn.pages if page.kind == "typed-scan"]
        self.assertEqual(len(typed), drafts.PER_KIND)
        self.assertEqual(len({page.case_id for page in typed}), drafts.PER_KIND)
        self.assertTrue(all(page.page == 1 for page in typed))
        self.assertEqual([page.ref for page in drawn.pages if page.kind == "fax"], [(ids[0], 4)])
        self.assertEqual(drawn.pages[0].kind, "fax")
        self.assertTrue(all(page.kind in discovery_marks.sample_kinds(pages[page.ref]) for page in drawn.pages))

    def test_scarce_kind_and_name_tie_keep_a_page_for_one_kind(self) -> None:
        case_id = _refs(1)[0]
        pages = {
            (case_id, 1): ("fax", "rotated-page", "scan-text-layer"),
            (case_id, 2): ("rotated-page", "scan-text-layer"),
            (case_id, 3): ("handwriting", "table", "scan-text-layer"),
        }
        drawn = sample.draw(pages, SEED)
        self.assertEqual([(page.page, page.kind) for page in drawn.pages], [(1, "fax"), (3, "handwriting"), (2, "rotated-page")])
        self.assertEqual(len({page.ref for page in drawn.pages}), len(drawn.pages))

    def test_rounds_skip_other_kinds_before_allocating_and_prefer_unmixed_pages(self) -> None:
        case_id = _refs(1)[0]
        mixed = drafts.PER_KIND + 1
        pages: dict[drafts.PageRef, tuple[str, ...]] = {
            (case_id, index): ("fax", "handwriting", "scan-text-layer") for index in range(1, mixed + 1)
        }
        plain = mixed + 1
        pages[case_id, plain] = ("fax", "scan-text-layer")
        for index in range(plain + 1, plain + drafts.PER_KIND + 1):
            pages[case_id, index] = ("handwriting", "scan-text-layer")
        drawn = sample.draw(pages, SEED)
        fax = [page.page for page in drawn.pages if page.kind == "fax"]
        self.assertEqual(fax, [plain, *range(1, drafts.PER_KIND)])
        self.assertTrue(all(page.page > plain for page in drawn.pages if page.kind == "handwriting"))
        digital: dict[drafts.PageRef, tuple[str, ...]] = {(case_id, index): ("handwriting",) for index in range(1, mixed + 1)}
        digital[case_id, plain] = ()
        digital.update({(case_id, index): ("handwriting", "scan-text-layer") for index in range(plain + 1, plain + 5)})
        born = [page.page for page in sample.draw(digital, SEED).pages if page.kind == "born-digital"]
        self.assertEqual(born, [plain, *range(1, drafts.PER_KIND)])

    def test_rounds_spread_after_a_scarcer_kind_takes_a_documents_first_page(self) -> None:
        ids = _refs(drafts.PER_KIND)
        pages: dict[drafts.PageRef, tuple[str, ...]] = {(case_id, page): ("table", "scan-text-layer") for case_id in ids for page in (1, 2)}
        pages[ids[0], 1] = ("fax", "table", "scan-text-layer")
        drawn = sample.draw(pages, SEED)
        tables = [page for page in drawn.pages if page.kind == "table"]
        self.assertEqual({page.case_id for page in tables}, set(ids))
        self.assertEqual(next(page.page for page in tables if page.case_id == ids[0]), 2)

    def test_pass_keeps_every_other_slot_and_uses_the_next_seeded_round(self) -> None:
        ids = list(_refs(drafts.PER_KIND + 3))
        pages = {(case_id, page): ("scan-text-layer",) for case_id in ids for page in (1, 2)}
        drawn = sample.draw(pages, SEED)
        random.Random(SEED).shuffle(ids)
        self.assertEqual([page.case_id for page in drawn.pages], ids[:drafts.PER_KIND])
        first = drawn.pages[2].ref
        passed = sample.pass_pages(pages, drawn, (first,))
        self.assertEqual(passed.passed, (first,))
        self.assertEqual(passed.pages[2].ref, (ids[drafts.PER_KIND], 1))
        self.assertEqual(passed.pages[:2] + passed.pages[3:], drawn.pages[:2] + drawn.pages[3:])
        second = passed.pages[2].ref
        again = sample.pass_pages(pages, passed, (second,))
        self.assertEqual(again.passed, (first, second))
        self.assertEqual(again.pages[2].ref, (ids[drafts.PER_KIND + 1], 1))
        self.assertEqual(again.pages[:2] + again.pages[3:], passed.pages[:2] + passed.pages[3:])
        self.assertEqual(sample.draw(pages, SEED, (first,)), passed)
        simultaneous = sample.pass_pages(pages, drawn, (drawn.pages[4].ref, first))
        self.assertEqual(simultaneous.pages[2].ref, (ids[drafts.PER_KIND], 1))
        self.assertEqual(simultaneous.pages[4].ref, (ids[drafts.PER_KIND + 1], 1))
        self.assertEqual(simultaneous.pages[:2] + simultaneous.pages[3:4] + simultaneous.pages[5:],
                         drawn.pages[:2] + drawn.pages[3:4] + drawn.pages[5:])
        for invalid in ((first,), (drawn.pages[0].ref, drawn.pages[0].ref)):
            with self.subTest(invalid=invalid), self.assertRaises(kits.DraftError):
                sample.pass_pages(pages, passed, invalid)

    def test_pass_does_not_take_a_page_held_by_another_kind(self) -> None:
        case_id = _refs(1)[0]
        pages: dict[drafts.PageRef, tuple[str, ...]] = {
            (case_id, index): ("fax", "scan-text-layer") for index in range(1, drafts.PER_KIND + 1)
        }
        shared = (case_id, drafts.PER_KIND + 1)
        pages[shared] = ("fax", "handwriting", "scan-text-layer")
        for index in range(drafts.PER_KIND + 2, 2 * drafts.PER_KIND + 1):
            pages[case_id, index] = ("handwriting", "scan-text-layer")
        drawn = sample.draw(pages, SEED)
        self.assertIn(drafts.SamplePage(*shared, "handwriting"), drawn.pages)
        fax = next(index for index, page in enumerate(drawn.pages) if page.kind == "fax")
        passed = sample.pass_pages(pages, drawn, (drawn.pages[fax].ref,))
        self.assertEqual(passed.pages, drawn.pages[:fax] + drawn.pages[fax + 1:])
        self.assertEqual(Counter(page.kind for page in passed.pages)["fax"], drafts.PER_KIND - 1)


class DraftReader(unittest.TestCase):
    """All active marks and the exact sampled transcriptions are required."""

    def test_complete_draft_freezes_and_reads_exact_pins_with_extra_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory = _fixture(Path(temporary))
            drawn = _complete(checkout, directory)
            (directory / "pages").mkdir()
            (directory / "reports.json").write_text("Fictitious report", encoding="utf-8")
            frozen = drafts.freeze(directory, root=checkout)
            self.assertEqual(frozen.sample, drawn)
            self.assertEqual(frozen, drafts.read(directory, root=checkout))
            manifest_path = directory / drafts.MANIFEST_PATH
            before = manifest_path.read_bytes()
            self.assertEqual(frozen, drafts.freeze(directory, root=checkout))
            self.assertEqual(manifest_path.read_bytes(), before)
            value = json.loads(before)
            paths = {drafts.CASE_PATH: checkout / evalset.SET_ROOT / drafts.CASE_PATH}
            paths.update({path: directory / path for path in (drafts.MARKS_DRAFT_PATH, drafts.SAMPLE_PATH, drafts.TRANSCRIPTIONS_DRAFT_PATH)})
            self.assertEqual(value["format"], drafts.MANIFEST_FORMAT)
            self.assertEqual(value["pins"], {name.as_posix(): list(kits.pin_file(path) or ()) for name, path in paths.items()})
            self.assertNotIn(TRANSCRIBED_TEXT.split("\n")[0], repr(frozen))
            for name, path in paths.items():
                with self.subTest(path=name):
                    original = path.read_bytes()
                    path.write_bytes(original + b"\n")
                    for read in (drafts.read, drafts.read_marks, drafts.freeze):
                        with self.assertRaises(kits.DraftError) as caught:
                            read(directory, root=checkout)
                        self.assertIn(f"{name.as_posix()} differs from pin", caught.exception.problem)
                    with self.assertRaises(kits.DraftError) as caught:
                        drafts.read_sample(directory, frozen.documents, root=checkout)
                    self.assertIn(f"{name.as_posix()} differs from pin", caught.exception.problem)
                    path.write_bytes(original)
                    self.assertEqual(manifest_path.read_bytes(), before)
            self.assertEqual(frozen, drafts.read(directory, root=checkout))

    def test_marks_refusals_and_active_case_order(self) -> None:
        for rule, change in (
            ("line count differs", lambda rows: rows.pop()),
            ("case_id differs from active case order", lambda rows: rows.reverse()),
            ("case_id differs from active case order", lambda rows: rows.__setitem__(1, deepcopy(rows[0]))),
            ("file differs from case", lambda rows: rows[0]["file"].update(sha256="b" * 64)),
            ("file differs from case", lambda rows: rows[0]["file"].update(pages=True)),
            ("pages count differs from case", lambda rows: rows[0]["pages"].pop()),
            ("pages[1].page sequence", lambda rows: rows[0]["pages"][0].update(page=2)),
            ("pages[1].kinds vocabulary", lambda rows: rows[0]["pages"][0].update(kinds=[TRANSCRIBED_TEXT])),
            ("pages[1].expected release-stamp", lambda rows: rows[0]["pages"].__setitem__(0, {
                **marks_value()["pages"][0], "expected": {"state": "number", "any_of": [marks_value()["pages"][0]["numbers"][0]["text"]]},
            })),
            ("drafted forbidden", lambda rows: rows[0]["pages"][0].update(drafted={"kinds": []})),
            ("keys or order", lambda rows: rows[0].update(signed={"by": "CSA-1", "on": "2099-01-04"})),
        ):
            with self.subTest(rule=rule), tempfile.TemporaryDirectory() as temporary:
                checkout, directory = _fixture(Path(temporary))
                path = directory / drafts.MARKS_DRAFT_PATH
                rows = [json.loads(line) for line in path.read_bytes().split(b"\n") if line]
                change(rows)
                _jsonl(path, rows)
                with self.assertRaises(kits.DraftError) as caught:
                    drafts.read_marks(directory, root=checkout)
                self.assertIn(rule, caught.exception.problem)
                self.assertEqual(caught.exception.stage, drafts.MARKS_DRAFT_PATH.name)
                self.assertNotIn(TRANSCRIBED_TEXT, caught.exception.problem)
                self.assertFalse((directory / drafts.SAMPLE_PATH).exists())

    def test_superseded_documents_are_omitted_but_case_file_order_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory = _fixture(Path(temporary))
            path = checkout / evalset.SET_ROOT / drafts.CASE_PATH
            cases = [json.loads(line) for line in path.read_bytes().split(b"\n") if line]
            successor = discovery_case("discovery-903")
            successor["supersedes"] = cases[0]["id"]
            _jsonl(path, [*cases, successor])
            path = directory / drafts.MARKS_DRAFT_PATH
            rows = [json.loads(line) for line in path.read_bytes().split(b"\n") if line]
            rows[0]["case_id"] = successor["id"]
            _jsonl(path, [rows[1], rows[0]])
            documents = drafts.read_marks(directory, root=checkout)
            self.assertEqual(tuple(case["id"] for case in documents.cases), (cases[1]["id"], successor["id"]))

    def test_transcription_draft_refusals_prevent_manifest(self) -> None:
        for rule, change in (
            ("line count differs", lambda rows: rows.pop()),
            ("line count differs", lambda rows: rows.append(deepcopy(rows[0]))),
            ("differs from sample order", lambda rows: rows.reverse()),
            ("differs from sample order", lambda rows: rows[0].update(case_id="discovery-999")),
            ("differs from sample order", lambda rows: rows[0].update(page=True)),
            ("differs from sample order", lambda rows: rows[0].update(kind="handwriting")),
            ("text blank line", lambda rows: rows[0].update(text=TRANSCRIBED_TEXT + "\n\nExtra line")),
            ("text NFC", lambda rows: rows[0].update(text="Fictitious E\u0301")),
            ("keys or order", lambda rows: rows[0].update(drafted=TRANSCRIBED_TEXT)),
        ):
            with self.subTest(rule=rule), tempfile.TemporaryDirectory() as temporary:
                checkout, directory = _fixture(Path(temporary))
                _complete(checkout, directory)
                path = directory / drafts.TRANSCRIPTIONS_DRAFT_PATH
                rows = [json.loads(line) for line in path.read_bytes().split(b"\n") if line]
                change(rows)
                _jsonl(path, rows)
                with self.assertRaises(kits.DraftError) as caught:
                    drafts.freeze(directory, root=checkout)
                self.assertIn(rule, caught.exception.problem)
                self.assertNotIn(TRANSCRIBED_TEXT.split("\n")[0], caught.exception.problem)
                self.assertFalse((directory / drafts.MANIFEST_PATH).exists())

    def test_sample_refusals(self) -> None:
        for rule, change in (
            ("sample keys or fields", lambda value: value.update(seed=True)),
            ("unknown, passed or repeated page", lambda value: value["pages"].append(value["pages"][0])),
            ("unknown, passed or repeated page", lambda value: value["passed"].append({key: value["pages"][0][key] for key in drafts.PAGE_REF_KEYS})),
            ("page mark does not admit kind", lambda value: value["pages"][0].update(kind="handwriting")),
            ("case_id or page", lambda value: value["pages"][0].update(page=True)),
        ):
            with self.subTest(rule=rule), tempfile.TemporaryDirectory() as temporary:
                checkout, directory = _fixture(Path(temporary))
                _complete(checkout, directory)
                path = directory / drafts.SAMPLE_PATH
                value = json.loads(path.read_bytes())
                change(value)
                path.write_text(json.dumps(value), encoding="utf-8")
                with self.assertRaises(kits.DraftError) as caught:
                    drafts.freeze(directory, root=checkout)
                self.assertIn(rule, caught.exception.problem)
                self.assertFalse((directory / drafts.MANIFEST_PATH).exists())

    def test_file_grammar_directory_and_manifest_refusals(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory = _fixture(Path(temporary))
            inside = checkout / "draft"
            inside.mkdir()
            link = directory / "link"
            link.symlink_to(inside, target_is_directory=True)
            for path in (inside, link):
                with self.assertRaises(kits.DraftError) as caught:
                    drafts.read_marks(path, root=checkout)
                self.assertIn("inside the checkout", caught.exception.problem)
            mark_path = directory / drafts.MARKS_DRAFT_PATH
            before = mark_path.read_bytes()
            for data in (before.rstrip(b"\n"), b"\xff\n", b"null\n", before + b"\n", before.replace(b'"page": 1', b'"page": 1, "page": 1')):
                with self.assertRaises(kits.DraftError):
                    mark_path.write_bytes(data)
                    drafts.read_marks(directory, root=checkout)
            mark_path.write_bytes(before)
            _complete(checkout, directory)
            with self.assertRaises(kits.DraftError):
                drafts.read(directory, root=checkout)
            drafts.freeze(directory, root=checkout)
            path = directory / drafts.MANIFEST_PATH
            before = path.read_bytes()
            for bad in (b"invalid", b"null", b'{"format": 999, "pins": {}}', b'{"format": 1, "pins": {}}'):
                with self.subTest(bad=bad), self.assertRaises(kits.DraftError):
                    path.write_bytes(bad)
                    drafts.read(directory, root=checkout)
            path.write_bytes(before)
            self.assertIsNotNone(drafts.read(directory, root=checkout))


class Command(unittest.TestCase):
    """The draw command writes atomically and refuses to redraw or change a frozen sample."""

    def test_initial_draw_pass_and_refusals(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory = _fixture(Path(temporary), tuple((("scan-text-layer",),) for _ in _refs(drafts.PER_KIND + 2)))
            code, output, errors = _run(checkout, directory)
            self.assertEqual((code, errors), (0, ""))
            self.assertIn(f"typed-scan: {drafts.PER_KIND}/{drafts.PER_KIND}", output)
            self.assertIn(f"fax: 0/{drafts.PER_KIND} short", output)
            path = directory / drafts.SAMPLE_PATH
            before = path.read_bytes()
            documents = drafts.read_marks(directory, root=checkout)
            existing = drafts.read_sample(directory, documents, root=checkout)
            passed = existing.pages[0]
            for args, seed, status, rule in (
                ((), SEED, 1, "sample already exists"),
                (("--pass", "discovery-999:1"), SEED, 1, "is not drawn"),
                (("--pass", f"{passed.case_id}:{passed.page}"), SEED + 1, 1, "seed differs"),
                (("--pass", TRANSCRIBED_TEXT), SEED, 2, "invalid arguments"),
            ):
                with self.subTest(rule=rule):
                    code, output, errors = _run(checkout, directory, *args, seed=seed)
                    self.assertEqual(code, status)
                    self.assertIn(rule, errors)
                    self.assertIn("Fix:", errors)
                    self.assertEqual(output, "")
                    self.assertEqual(path.read_bytes(), before)
                    self.assertNotIn(TRANSCRIBED_TEXT, errors)
            with patch.object(kits, "write_atomic", side_effect=OSError(TRANSCRIBED_TEXT)):
                code, output, errors = _run(checkout, directory, "--pass", f"{passed.case_id}:{passed.page}")
            self.assertEqual(code, 1)
            self.assertIn("cannot be written", errors)
            self.assertEqual(path.read_bytes(), before)
            self.assertNotIn(TRANSCRIBED_TEXT, errors)
            code, output, errors = _run(checkout, directory, "--pass", f"{passed.case_id}:{passed.page}")
            self.assertEqual((code, errors), (0, ""))
            self.assertIn(f"passed {passed.case_id}:{passed.page}", output)
            changed = drafts.read_sample(directory, documents, root=checkout)
            self.assertEqual(changed, sample.pass_pages(documents.page_kinds, existing, (passed.ref,)))
            self.assertEqual(changed.pages[1:], existing.pages[1:])
            _jsonl(directory / drafts.TRANSCRIPTIONS_DRAFT_PATH, [
                {"case_id": page.case_id, "page": page.page, "kind": page.kind, "text": TRANSCRIBED_TEXT}
                for page in changed.pages
            ])
            drafts.freeze(directory, root=checkout)
            before = path.read_bytes()
            page = changed.pages[0]
            code, output, errors = _run(checkout, directory, "--pass", f"{page.case_id}:{page.page}")
            self.assertEqual(code, 1)
            self.assertIn("frozen", errors)
            self.assertEqual(path.read_bytes(), before)


def _export(checkout: Path, directory: Path, path: Path) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    code = discovery_workbook.main(["export", str(directory), str(path)], root=checkout, stdout=output, stderr=errors)
    return code, output.getvalue(), errors.getvalue()


class CellGrammar(unittest.TestCase):
    """Workbook cell grammar round trips the drafted values and normalizes edits."""

    def test_marks_and_text_grammar(self) -> None:
        page = marks_value()["pages"][0]
        for value, write, read in (
            (page["kinds"], discovery_workbook.format_kinds, discovery_workbook.parse_kinds),
            (page["numbers"], discovery_workbook.format_numbers, discovery_workbook.parse_numbers),
            (page["expected"], discovery_workbook.format_expected, discovery_workbook.parse_expected),
        ):
            with self.subTest(value=value):
                self.assertEqual(read(write(value)), value)
        self.assertEqual(discovery_workbook.parse_kinds(" table,  fax "), ["fax", "table"])
        self.assertEqual(discovery_workbook.parse_kinds(""), [])
        self.assertEqual(discovery_workbook.parse_numbers(""), [])
        self.assertEqual(discovery_workbook.parse_numbers(
            "  FICTITIOUS  000123  |  production-stamp  |  stamp-top, stamp-bottom-left  \n"
            " 000002 | release-stamp | stamp-bottom-right "
        ), [
            {"text": "000002", "what": "release-stamp", "where": ["stamp-bottom-right"]},
            {"text": "FICTITIOUS 000123", "what": "production-stamp", "where": ["stamp-bottom-left", "stamp-top"]},
        ])
        self.assertEqual(discovery_workbook.parse_expected(" 000002\n  000001  "),
                         {"state": "number", "any_of": ["000001", "000002"]})
        for state in ("none", "unreadable"):
            expected: dict[str, object] = {"state": state, "any_of": []}
            self.assertEqual(discovery_workbook.parse_expected(discovery_workbook.format_expected(expected)), expected)
        self.assertEqual(discovery_workbook.format_text(TRANSCRIBED_TEXT), tuple(TRANSCRIBED_TEXT.split("\n")))
        self.assertEqual(discovery_workbook.parse_text(" 000001  \n\n  Second  line  \n "), ("000001", "Second line"))
        self.assertEqual(discovery_workbook.parse_text(""), ())
        for read, value in (
            (discovery_workbook.parse_kinds, "fax,"),
            (discovery_workbook.parse_numbers, "000123 | production-stamp"),
            (discovery_workbook.parse_numbers, "000123 | production-stamp | stamp-top | extra"),
            (discovery_workbook.parse_numbers, "000123 | production-stamp | stamp-top\n\n000124 | production-stamp | stamp-top"),
            (discovery_workbook.parse_expected, ""),
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                read(value)


class WorkbookExport(unittest.TestCase):
    """A frozen draft exports the book declaration for a person's document check."""

    def test_export_tabs_links_rows_flags_and_literal_cells(self) -> None:
        numbers = (
            ("FICTITIOUS-001",), ("FICTITIOUS-002",), ("FICTITIOUS-004",), ("FICTITIOUS-05",),
            ("FICTITIOUSX-06",), ("FICTITIOUSX-07", "FICTITIOUSX-08"), ("FICTITIOUSX-09",),
            (), ("FICTITIOUSX-10",), (), ("000123",), ("000124",), ("000124",),
        )
        kinds = tuple(("scan-text-layer", "table") if page == 6 else ("scan-text-layer",)
                      for page in range(1, len(numbers) + 1))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout, directory = _fixture(root, (kinds, *((("scan-text-layer",),) for _ in _refs(drafts.PER_KIND + 2))))
            marks_path = directory / drafts.MARKS_DRAFT_PATH
            documents = [json.loads(line) for line in marks_path.read_bytes().split(b"\n") if line]
            first = documents[0]
            for page, texts in zip(first["pages"], numbers, strict=True):
                page["numbers"] = [
                    {"text": text, "what": "production-stamp", "where": ["stamp-bottom-left", "stamp-bottom-right"]}
                    for text in texts
                ]
                page["expected"] = {"state": "number" if texts else "none", "any_of": list(texts)}
            first["pages"][5]["numbers"].insert(0, {"text": "FICTITIOUS RELEASE", "what": "release-stamp", "where": ["stamp-top"]})
            first["pages"][7]["expected"]["state"] = "unreadable"
            _jsonl(marks_path, documents)
            drawn = _complete(checkout, directory)
            path = directory / drafts.TRANSCRIPTIONS_DRAFT_PATH
            transcriptions = [json.loads(line) for line in path.read_bytes().split(b"\n") if line]
            transcriptions[0]["text"] = f"=Fictitious literal\n000123\n{discovery_marks.UNREADABLE_WORD}"
            _jsonl(path, transcriptions)
            out = root / "review.xlsx"
            code, output, errors = _export(checkout, directory, out)
            self.assertEqual((code, errors), (0, ""))
            frozen = drafts.read(directory, root=checkout)
            self.assertEqual(frozen.sample, drawn)
            self.assertTrue((directory / drafts.MANIFEST_PATH).is_file())
            shape = discovery_workbook.book(frozen)
            self.assertEqual(output.strip(), f"exported {len(shape.tabs) + 2} tabs, {sum(len(tab.rows) for tab in shape.tabs)} review rows, {len(documents)} index rows")
            book = workbook_layer.openpyxl.load_workbook(out)
            self.addCleanup(book.close)
            self.assertEqual(book.sheetnames, [shape.guide_title, shape.index.title, *(tab.title for tab in shape.tabs)])
            self.assertTrue(all(len(name) <= 31 for name in book.sheetnames))
            self.assertGreater(len(documents), len({page.case_id for page in drawn.pages}))
            guide = [cell.value for cell in book[shape.guide_title]["A"] if cell.value]
            for word in (*discovery_marks.DISCOVERY_PAGE_KINDS, *discovery_marks.SAMPLE_KINDS,
                         *discovery_marks.DISCOVERY_CORNERS, *discovery_marks.NUMBER_KINDS):
                self.assertTrue(any(line == word or line.startswith(f"{word} —") for line in guide), word)
            self.assertTrue(any((evalset.SET_ROOT / drafts.CASE_PATH.parent / "README.md").as_posix() in line for line in guide))
            self.assertTrue(any(discovery_marks.UNREADABLE_WORD in line for line in guide))
            self.assertTrue(any("FICTITIOUS 000123 | production-stamp |" in line for line in guide))
            self.assertTrue(any("return the workbook in parts" in line for line in guide))
            index = book[shape.index.title]
            self.assertEqual(tuple(cell.value for cell in index[1]), tuple(column.name for column in shape.index.columns))
            verdict_rules = index.data_validations.dataValidation
            self.assertEqual(len(verdict_rules), 1)
            self.assertEqual(verdict_rules[0].formula1, '"checked"')
            self.assertTrue(verdict_rules[0].allow_blank)
            for row, case in enumerate(frozen.documents.cases, 2):
                case_id = case["id"]
                sampled = sorted(page.page for page in drawn.pages if page.case_id == case_id)
                self.assertEqual(index.cell(row, 1).value, case_id)
                self.assertEqual(index.cell(row, 1).hyperlink.target, f"#'{case_id}'!A1")
                self.assertEqual(index.cell(row, 2).hyperlink.target, cast(dict[str, object], case["source"])["url"])
                self.assertEqual(index.cell(row, 3).value, cast(dict[str, object], case["file"])["pages"])
                self.assertEqual(index.cell(row, 4).value or "", ", ".join(map(str, sampled)))
                self.assertEqual(index.cell(row, 5).value or "", f"{case_id}-text" if sampled else "")
                self.assertEqual(f"{case_id}-text" in book.sheetnames, bool(sampled))
                self.assertIsNone(index.cell(row, 6).value)
            tab = book[first["case_id"]]
            start = shape.header_row + 1
            self.assertEqual([tab.cell(start + index, 2).value or "" for index in range(len(numbers))],
                             ["", "", "break", "break", "break", "", "", "unreadable", "", "", "", "", "break"])
            for index, page in enumerate(first["pages"], start):
                self.assertEqual(tab.cell(index, 1).value, page["page"])
                for column, expected in (
                    (3, discovery_workbook.format_kinds(page["kinds"])),
                    (5, discovery_workbook.format_numbers(page["numbers"])),
                    (7, discovery_workbook.format_expected(page["expected"])),
                ):
                    cell = tab.cell(index, column)
                    self.assertEqual(cell.value or "", expected)
                    self.assertEqual(tab.cell(index, column + 1).value, cell.value)
                    self.assertTrue(cell.alignment.wrap_text)
                    self.assertEqual(cell.number_format, "@")
                    self.assertEqual(tab.column_dimensions[cell.column_letter].number_format, "@")
            self.assertEqual(tab.cell(start + 10, 7).value, "000123")
            self.assertEqual(tab.cell(start + 10, 7).data_type, "s")
            self.assertGreaterEqual(tab.row_dimensions[start + 5].height, 47)
            for case_id in {record["case_id"] for record in transcriptions}:
                text_tab = book[f"{case_id}-text"]
                expected_rows: list[tuple[object, ...]] = []
                for record in sorted((record for record in transcriptions if record["case_id"] == case_id), key=lambda record: record["page"]):
                    expected_rows.extend((record["page"], ordinal, record["kind"] if ordinal == 1 else None, line, line)
                                         for ordinal, line in enumerate(record["text"].split("\n"), 1))
                self.assertEqual(list(text_tab.iter_rows(min_row=start, values_only=True)), expected_rows)
                self.assertEqual(text_tab.column_dimensions["D"].number_format, "@")
                for row in range(start, start + len(expected_rows)):
                    cell = text_tab.cell(row, 4)
                    self.assertEqual(cell.data_type, "s")
                    self.assertTrue(cell.alignment.wrap_text)
                    self.assertEqual(cell.number_format, "@")
            untouched = workbook_layer.import_(out, shape)
            self.assertEqual(untouched.findings, ())
            for index, page in enumerate(first["pages"], start):
                values = untouched.tab_rows[first["case_id"]][index]
                self.assertEqual(discovery_workbook.parse_kinds(cast(str, values["Kinds"])), page["kinds"])
                self.assertEqual(discovery_workbook.parse_numbers(cast(str, values["Numbers"])), page["numbers"])
                self.assertEqual(discovery_workbook.parse_expected(cast(str, values["Expected"])), page["expected"])

    def test_export_refusals_are_content_free_and_keep_existing_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout, directory = _fixture(root)
            _complete(checkout, directory)
            out = root / "review.xlsx"
            path = directory / drafts.TRANSCRIPTIONS_DRAFT_PATH
            original = path.read_bytes()
            records = [json.loads(line) for line in original.split(b"\n") if line]
            records[0]["text"] += "\n\nFictitious forbidden blank line"
            _jsonl(path, records)
            code, output, errors = _export(checkout, directory, out)
            self.assertEqual((code, output), (1, ""))
            self.assertIn("blank line", errors)
            self.assertNotIn(TRANSCRIBED_TEXT.split("\n")[0], errors)
            self.assertFalse((directory / drafts.MANIFEST_PATH).exists())
            self.assertFalse(out.exists())
            path.write_bytes(original)
            out.write_bytes(b"Fictitious checked workbook")
            for destination, reason in ((out, "output exists"), (checkout / "review.xlsx", "inside the checkout")):
                code, output, errors = _export(checkout, directory, destination)
                self.assertEqual((code, output), (1, ""))
                self.assertIn(reason, errors)
                self.assertIn("Fix:", errors)
            self.assertEqual(out.read_bytes(), b"Fictitious checked workbook")
            self.assertFalse((checkout / "review.xlsx").exists())
            manifest = (directory / drafts.MANIFEST_PATH).read_bytes()
            path.write_bytes(original + b"\n")
            destination = root / "later.xlsx"
            code, output, errors = _export(checkout, directory, destination)
            self.assertEqual((code, output), (1, ""))
            self.assertIn("differs from pin", errors)
            self.assertEqual((directory / drafts.MANIFEST_PATH).read_bytes(), manifest)
            self.assertFalse(destination.exists())

    def test_export_refuses_a_reserved_separator_in_number(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout, directory = _fixture(root)
            path = directory / drafts.MARKS_DRAFT_PATH
            rows = [json.loads(line) for line in path.read_bytes().split(b"\n") if line]
            number = "FICTITIOUS | 000123"
            page = rows[0]["pages"][0]
            page["numbers"] = [{"text": number, "what": "production-stamp", "where": ["stamp-top"]}]
            page["expected"] = {"state": "number", "any_of": [number]}
            _jsonl(path, rows)
            _complete(checkout, directory)
            out = root / "review.xlsx"
            code, output, errors = _export(checkout, directory, out)
            self.assertEqual((code, output), (1, ""))
            self.assertIn("reserved separator", errors)
            self.assertIn(f"{rows[0]['case_id']} row {workbook_layer.HEADER_ROW + 1} Numbers", errors)
            self.assertNotIn(number, errors)
            self.assertFalse(out.exists())


def _review_fixture(root: Path) -> tuple[Path, Path, Path]:
    population = ((("fax", "scan-text-layer"), ("table",)), (("scan-text-layer",), ()))
    checkout, directory = _fixture(root, population)
    marks_path = directory / drafts.MARKS_DRAFT_PATH
    documents = [json.loads(line) for line in marks_path.read_bytes().split(b"\n") if line]
    page = documents[0]["pages"][0]
    page["numbers"] = [
        {"text": "000123", "what": "production-stamp", "where": ["stamp-bottom-left", "stamp-top"]},
        {"text": "000124", "what": "production-stamp", "where": ["stamp-top"]},
    ]
    page["expected"] = {"state": "number", "any_of": ["000123", "000124"]}
    _jsonl(marks_path, documents)
    _complete(checkout, directory)
    path = root / "review.xlsx"
    code, output, errors = _export(checkout, directory, path)
    if code != 0:
        raise AssertionError((code, output, errors))
    return checkout, directory, path


def _import(checkout: Path, directory: Path, path: Path, *args: str,
            signer: str = "CSA-2", on: str = "2099-01-05") -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    code = discovery_workbook.main(["import", str(path), str(directory), "--signer", signer, "--on", on, *args],
                                   root=checkout, stdout=output, stderr=errors)
    return code, output.getvalue(), errors.getvalue()


@contextmanager
def _checked(path: Path, ids: tuple[str, ...] = ("discovery-901", "discovery-902")):
    book = workbook_layer.openpyxl.load_workbook(path)
    index = book["Cases"]
    headings = {cell.value: cell.column for cell in index[1]}
    for row in range(2, index.max_row + 1):
        index.cell(row, headings["Verdict"]).value = "checked" if index.cell(row, headings["Case"]).value in ids else None
    try:
        yield book
    finally:
        book.close()


def _cell(book, tab: str, row: int, column: str):
    sheet = book[tab]
    header = 1 if tab == "Cases" else workbook_layer.HEADER_ROW
    position = next(cell.column for cell in sheet[header] if cell.value == column)
    return sheet.cell(row, position)


def _committed(checkout: Path) -> tuple[Path, Path]:
    root = checkout / evalset.SET_ROOT
    return discovery_marks.path_for(root), discovery_marks.transcription_path_for(root)


def _records(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_bytes().split(b"\n") if line]


class WorkbookImport(unittest.TestCase):
    """A returned workbook takes only checked documents, with an all-or-nothing append."""

    def assertNoWrites(self, checkout: Path) -> None:
        self.assertTrue(all(not path.exists() for path in _committed(checkout)))

    def test_source_link_formulas_do_not_affect_the_checked_answers(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory, path = _review_fixture(Path(temporary))
            with _checked(path) as book:
                for row in range(2, book["Cases"].max_row + 1):
                    _cell(book, "Cases", row, "Source").value = '=HYPERLINK("https://example.test/fictional.pdf","open PDF")'
                book.save(path)
            code, output, errors = _import(checkout, directory, path)
            self.assertEqual((code, errors), (0, ""))
            self.assertIn("documents taken: 2", output)

    def test_untouched_round_trip_dry_run_and_second_return(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory, path = _review_fixture(Path(temporary))
            with _checked(path) as book:
                book.save(path)
            draft = drafts.read(directory, root=checkout)
            workbook_bytes = path.read_bytes()
            with patch.object(kits, "write_atomic", wraps=kits.write_atomic) as writer:
                code, output, errors = _import(checkout, directory, path, "--dry-run")
                self.assertEqual((code, errors), (0, ""))
                self.assertIn("dry run: nothing written", output)
                self.assertNoWrites(checkout)
                writer.assert_not_called()
            code, output, errors = _import(checkout, directory, path)
            self.assertEqual((code, errors), (0, ""))
            signed = {"by": "CSA-2", "on": "2099-01-05"}
            marks_path, text_path = _committed(checkout)
            self.assertEqual(_records(marks_path), [{**record, "signed": signed} for record in draft.documents.marks])
            expected_texts = sorted(draft.transcriptions, key=lambda record: (record["case_id"], record["page"]))
            self.assertEqual(_records(text_path), [{**record, "signed": signed} for record in expected_texts])
            self.assertIn("documents taken: 2 discovery-901, discovery-902", output)
            self.assertIn("pages corrected expected: 0", output)
            self.assertIn("transcriptions corrected fax: 0", output)
            self.assertNotIn(TRANSCRIBED_TEXT.split("\n")[0], output)
            self.assertEqual(path.read_bytes(), workbook_bytes)
            before = marks_path.read_bytes(), text_path.read_bytes()
            with patch.object(kits, "write_atomic", wraps=kits.write_atomic) as writer:
                code, output, errors = _import(checkout, directory, path, signer="CSA-3", on="2099-01-06")
                self.assertEqual((code, errors), (0, ""))
                self.assertIn("documents taken before: 2 discovery-901, discovery-902", output)
                self.assertIn("documents taken: 0", output)
                self.assertIn("transcriptions taken: 0", output)
                writer.assert_not_called()
            self.assertEqual((marks_path.read_bytes(), text_path.read_bytes()), before)

    def test_corrected_values_only_and_normalized_edits(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory, path = _review_fixture(Path(temporary))
            draft = drafts.read(directory, root=checkout)
            original = draft.documents.marks[0]["pages"][0]
            first = workbook_layer.HEADER_ROW + 1
            with _checked(path) as book:
                _cell(book, "discovery-901", first, "Kinds").value = "scan-text-layer, handwriting, fax"
                _cell(book, "discovery-901", first, "Numbers").value = "000007 | production-stamp | stamp-top"
                _cell(book, "discovery-901", first, "Expected").value = "000007"
                _cell(book, "discovery-901", first + 1, "Numbers").value = "000008 | production-stamp | stamp-top"
                _cell(book, "discovery-901", first + 1, "Expected").value = "000008"
                _cell(book, "discovery-901-text", first, "Text").value = " 000007\u00a0\u00a0Fictitious  edited\r\n Next  line "
                _cell(book, "discovery-901-text", first + 1, "Text").value = None
                book.save(path)
            code, output, errors = _import(checkout, directory, path)
            self.assertEqual((code, errors), (0, ""))
            marks_path, text_path = _committed(checkout)
            pages = _records(marks_path)[0]["pages"]
            self.assertEqual(pages[0]["kinds"], ["fax", "handwriting", "scan-text-layer"])
            self.assertEqual(pages[0]["numbers"], [{"text": "000007", "what": "production-stamp", "where": ["stamp-top"]}])
            self.assertEqual(pages[0]["expected"], {"state": "number", "any_of": ["000007"]})
            self.assertEqual(pages[0]["drafted"], {key: original[key] for key in discovery_marks.DRAFTED_KEYS})
            self.assertEqual(tuple(pages[1]["drafted"]), ("numbers", "expected"))
            text = _records(text_path)[0]
            self.assertEqual(text["text"], "000007 Fictitious edited\nNext line")
            self.assertEqual(text["drafted"], TRANSCRIBED_TEXT)
            self.assertIn("pages corrected kinds: 1", output)
            self.assertIn("pages corrected numbers: 2", output)
            self.assertIn("transcriptions corrected fax: 1", output)
            self.assertNotIn("Fictitious edited", output + errors)

    def test_reordered_values_mean_the_same_and_empty_numbers_remove_marks(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory, path = _review_fixture(Path(temporary))
            first = workbook_layer.HEADER_ROW + 1
            with _checked(path) as book:
                _cell(book, "discovery-901", first, "Kinds").value = "scan-text-layer, fax"
                _cell(book, "discovery-901", first, "Numbers").value = (
                    "000124 | production-stamp | stamp-top\r000123 | production-stamp | stamp-top, stamp-bottom-left"
                )
                _cell(book, "discovery-901", first, "Expected").value = "000124\r\n000123"
                draft_numbers = _cell(book, "discovery-901", first, "Draft numbers")
                draft_numbers.value = draft_numbers.value.replace("\n", "\r").replace(" ", "\u00a0")
                book.save(path)
            self.assertEqual(_import(checkout, directory, path)[0], 0)
            pages = _records(_committed(checkout)[0])[0]["pages"]
            self.assertNotIn("drafted", pages[0])
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory, path = _review_fixture(Path(temporary))
            with _checked(path, ("discovery-901",)) as book:
                _cell(book, "discovery-901", first, "Numbers").value = None
                _cell(book, "discovery-901", first, "Expected").value = "none"
                book.save(path)
            self.assertEqual(_import(checkout, directory, path)[0], 0)
            page = _records(_committed(checkout)[0])[0]["pages"][0]
            self.assertEqual(page["numbers"], [])
            self.assertEqual(page["expected"], {"state": "none", "any_of": []})
            self.assertEqual(tuple(page["drafted"]), ("numbers", "expected"))

    def test_all_located_findings_from_cells_and_validators(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory, path = _review_fixture(Path(temporary))
            first = workbook_layer.HEADER_ROW + 1
            sentinel = "FICTITIOUS UNTRUSTED WORKBOOK CONTENT"
            with _checked(path) as book:
                _cell(book, "Cases", 2, "Pages").value = 999
                _cell(book, "Cases", 2, "Sampled pages").value = sentinel
                _cell(book, "discovery-901", first, "Flag").value = sentinel
                _cell(book, "discovery-901", first, "Draft numbers").value = sentinel
                _cell(book, "discovery-901", first, "Expected").value = 123
                _cell(book, "discovery-901", first + 1, "Kinds").value = sentinel
                _cell(book, "discovery-901", first + 1, "Numbers").value = "invalid separator"
                _cell(book, "discovery-902", first, "Numbers").value = "000007 | release-stamp | stamp-top"
                _cell(book, "discovery-902", first, "Expected").value = "000007"
                _cell(book, "discovery-901-text", first, "Line").value = 999
                _cell(book, "discovery-901-text", first + 1, "Draft text").value = sentinel
                _cell(book, "discovery-902-text", first, "Kind").value = sentinel
                _cell(book, "discovery-902-text", first, "Text").value = "Fictitious E\u0301"
                book.save(path)
            with patch.object(kits, "write_atomic", wraps=kits.write_atomic) as writer:
                code, output, errors = _import(checkout, directory, path)
                self.assertEqual((code, output), (1, ""))
                writer.assert_not_called()
            for finding in (
                "Cases row 2 Pages: fixed-cell-changed",
                "Cases row 2 Sampled pages: fixed-cell-changed",
                f"discovery-901 row {first} Flag: fixed-cell-changed",
                f"discovery-901 row {first} Draft numbers: fixed-cell-changed",
                f"discovery-901 row {first} Expected: not-literal-text",
                f"discovery-901 row {first + 1} Kinds: pages[2].kinds vocabulary",
                f"discovery-901 row {first + 1} Numbers: number line grammar",
                f"discovery-902 row {first} Expected: pages[1].expected release-stamp",
                f"discovery-901-text row {first} Line: fixed-cell-changed",
                f"discovery-901-text row {first + 1} Draft text: fixed-cell-changed",
                f"discovery-902-text row {first} Kind: fixed-cell-changed",
                f"discovery-902-text row {first} Text: text NFC",
            ):
                self.assertIn(finding, errors)
            self.assertNotIn(sentinel, errors)
            self.assertNotIn(TRANSCRIBED_TEXT.split("\n")[0], errors)
            self.assertNoWrites(checkout)

    def test_missing_added_reordered_rows_and_missing_fixed_header(self) -> None:
        first = workbook_layer.HEADER_ROW + 1
        for reason, edit in (
            (f"discovery-901 row {first + 1} Page: row-missing", lambda book: book["discovery-901"].delete_rows(first + 1)),
            (f"discovery-901 row {first + 2} Page: row-added", lambda book: book["discovery-901"].append((3,))),
            (f"discovery-901 row {first} Page: fixed-cell-changed", lambda book: setattr(_cell(book, "discovery-901", first, "Page"), "value", 2)),
            (f"discovery-901 row {first - 1} Draft kinds: column-missing", lambda book: setattr(book["discovery-901"]["D4"], "value", "Fictional")),
            ("discovery-901-text row 0 Page: tab-missing", lambda book: book.remove(book["discovery-901-text"])),
        ):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as temporary:
                checkout, directory, path = _review_fixture(Path(temporary))
                with _checked(path) as book:
                    edit(book)
                    book.save(path)
                code, output, errors = _import(checkout, directory, path)
                self.assertEqual((code, output), (1, ""))
                self.assertIn(reason, errors)
                self.assertNoWrites(checkout)

    def test_parts_waiting_faults_and_interrupted_append(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory, path = _review_fixture(Path(temporary))
            original = path.read_bytes()
            first = workbook_layer.HEADER_ROW + 1
            with _checked(path, ("discovery-901",)) as book:
                _cell(book, "discovery-902", first, "Numbers").value = 123
                del book["discovery-902-text"]
                book.save(path)
            code, output, errors = _import(checkout, directory, path)
            self.assertEqual((code, errors), (0, ""))
            self.assertIn("documents waiting: 1 discovery-902", output)
            marks_path, text_path = _committed(checkout)
            first_text = text_path.read_bytes()
            first_marks = b"".join((json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                                   for record in _records(marks_path))
            marks_path.write_bytes(first_marks)
            self.assertEqual([record["case_id"] for record in _records(marks_path)], ["discovery-901"])
            # A stopped run may have written marks but no transcriptions yet.
            text_path.unlink()
            with patch.object(kits, "write_atomic", wraps=kits.write_atomic) as writer:
                code, output, errors = _import(checkout, directory, path)
                self.assertEqual((code, errors), (0, ""))
                self.assertIn("documents taken before: 1 discovery-901", output)
                self.assertEqual([call.args[0] for call in writer.call_args_list], [text_path])
            self.assertEqual(marks_path.read_bytes(), first_marks)
            self.assertEqual(text_path.read_bytes(), first_text)
            first_text = b"".join((json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                                  for record in _records(text_path))
            text_path.write_bytes(first_text)
            path.write_bytes(original)
            with _checked(path) as book:
                book.save(path)
            code, output, errors = _import(checkout, directory, path)
            self.assertEqual((code, errors), (0, ""))
            self.assertIn("documents taken: 1 discovery-902", output)
            self.assertIn("documents taken before: 1 discovery-901", output)
            self.assertTrue(marks_path.read_bytes().startswith(first_marks))
            self.assertTrue(text_path.read_bytes().startswith(first_text))
            self.assertEqual([record["case_id"] for record in _records(marks_path)], ["discovery-901", "discovery-902"])

    def test_changed_taken_document_and_transcription_refuse(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory, path = _review_fixture(Path(temporary))
            with _checked(path) as book:
                book.save(path)
            self.assertEqual(_import(checkout, directory, path)[0], 0)
            marks_path, text_path = _committed(checkout)
            before = marks_path.read_bytes(), text_path.read_bytes()
            first = workbook_layer.HEADER_ROW + 1
            with _checked(path) as book:
                _cell(book, "discovery-901", first, "Expected").value = "000123"
                _cell(book, "discovery-902-text", first, "Text").value = "Fictitious changed transcription"
                book.save(path)
            code, output, errors = _import(checkout, directory, path)
            self.assertEqual((code, output), (1, ""))
            self.assertIn(f"discovery-901 row {first} Expected: taken-document-changed", errors)
            self.assertIn(f"discovery-902-text row {first} Text: taken-transcription-changed", errors)
            self.assertNotIn("Fictitious changed transcription", errors)
            self.assertEqual((marks_path.read_bytes(), text_path.read_bytes()), before)

    def test_second_write_failure_restores_marks_with_and_without_prefix(self) -> None:
        for existing in (False, True):
            with self.subTest(existing=existing), tempfile.TemporaryDirectory() as temporary:
                checkout, directory, path = _review_fixture(Path(temporary))
                marks_path, text_path = _committed(checkout)
                if existing:
                    with _checked(path, ("discovery-901",)) as book:
                        book.save(path)
                    self.assertEqual(_import(checkout, directory, path)[0], 0)
                before = tuple(item.read_bytes() if item.exists() else None for item in (marks_path, text_path))
                with _checked(path) as book:
                    book.save(path)
                write = kits.write_atomic

                def fail_second(target: Path, payload: bytes, *, failed_path: Path = text_path,
                                atomic_write=write, **kwargs: Any) -> None:
                    if target == failed_path:
                        raise OSError(TRANSCRIBED_TEXT)
                    atomic_write(target, payload, **kwargs)

                with patch.object(kits, "write_atomic", side_effect=fail_second) as writer:
                    code, output, errors = _import(checkout, directory, path)
                self.assertEqual((code, output), (1, ""))
                self.assertIn("could not be appended", errors)
                self.assertNotIn(TRANSCRIBED_TEXT, errors)
                self.assertEqual([call.args[0] for call in writer.call_args_list], [marks_path, text_path] + ([marks_path] if existing else []))
                self.assertEqual(tuple(item.read_bytes() if item.exists() else None for item in (marks_path, text_path)), before)
                self.assertEqual(_import(checkout, directory, path)[0], 0)

    def test_set_aside_page_is_reported_on_every_return(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory, path = _review_fixture(Path(temporary))
            first = workbook_layer.HEADER_ROW + 1
            with _checked(path) as book:
                _cell(book, "discovery-901", first, "Kinds").value = "scan-text-layer"
                _cell(book, "discovery-901-text", first, "Text").value = None
                _cell(book, "discovery-901-text", first + 1, "Text").value = None
                book.save(path)
            marks_path, text_path = _committed(checkout)
            for rerun in (False, True):
                with patch.object(kits, "write_atomic", wraps=kits.write_atomic) as writer:
                    code, output, errors = _import(checkout, directory, path)
                    self.assertEqual((code, errors), (0, ""))
                    self.assertIn("set aside discovery-901:1 fax", output)
                    self.assertIn(f"next: python3 -m tools.discovery.sample replace {directory} --set {checkout / evalset.SET_ROOT} --pass discovery-901:1", output)
                    if rerun:
                        writer.assert_not_called()
                self.assertEqual(_records(marks_path)[0]["pages"][0]["kinds"], ["scan-text-layer"])
                self.assertNotIn(("discovery-901", 1), {(record["case_id"], record["page"]) for record in _records(text_path)})

    def test_signer_date_open_and_manifest_refusals(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory, path = _review_fixture(Path(temporary))
            for signer, on in ((TRANSCRIBED_TEXT, "2099-01-05"), ("CSA-2", "2099-02-30")):
                with self.subTest(signer=signer, on=on), patch.object(workbook_layer, "import_") as reader:
                    code, output, errors = _import(checkout, directory, path, signer=signer, on=on)
                    self.assertEqual((code, output), (1, ""))
                    self.assertIn("signer or date is invalid", errors)
                    self.assertNotIn(TRANSCRIBED_TEXT, errors)
                    reader.assert_not_called()
            code, output, errors = _import(checkout, directory, path.with_name("missing.xlsx"))
            self.assertEqual((code, output), (1, ""))
            self.assertIn("workbook cannot be opened", errors)
            self.assertIn("Fix:", errors)
            with _checked(path) as book:
                _cell(book, "discovery-901", workbook_layer.HEADER_ROW + 1, "Expected").value = 123
                book.save(path)
            draft_path = directory / drafts.TRANSCRIPTIONS_DRAFT_PATH
            draft_path.write_bytes(draft_path.read_bytes() + b"\n")
            sample_path = directory / drafts.SAMPLE_PATH
            sample_path.write_bytes(sample_path.read_bytes() + b"\n")
            code, output, errors = _import(checkout, directory, path)
            self.assertEqual((code, output), (1, ""))
            self.assertIn(f"{drafts.TRANSCRIPTIONS_DRAFT_PATH} differs from pin", errors)
            self.assertIn(f"{drafts.SAMPLE_PATH} differs from pin", errors)
            self.assertIn("not-literal-text", errors)
            self.assertNoWrites(checkout)

    def test_proposed_set_is_loaded_in_copy_and_changed_files_refuse(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory, path = _review_fixture(Path(temporary))
            with _checked(path) as book:
                book.save(path)
            marks_path, text_path = _committed(checkout)
            original_load = evalset.load_set
            observed = []

            def load(root, *args, **kwargs):
                self.assertFalse(marks_path.exists())
                self.assertFalse(text_path.exists())
                self.assertNotEqual(Path(root), checkout / evalset.SET_ROOT)
                if discovery_marks.path_for(root).exists():
                    observed.append(Path(root))
                    self.assertTrue(discovery_marks.transcription_path_for(root).exists())
                return original_load(root, *args, **kwargs)

            with patch.object(evalset, "load_set", side_effect=load):
                code, output, errors = _import(checkout, directory, path, "--dry-run")
            self.assertEqual((code, errors), (0, ""))
            self.assertEqual(len(observed), 1)
            self.assertNoWrites(checkout)
            validate = discovery_workbook._validate_set

            def move(*args, **kwargs):
                validate(*args, **kwargs)
                marks_path.write_bytes(b"Fictitious concurrent change\n")

            with patch.object(discovery_workbook, "_validate_set", side_effect=move), patch.object(kits, "write_atomic", wraps=kits.write_atomic) as writer:
                code, output, errors = _import(checkout, directory, path)
                self.assertEqual((code, output), (1, ""))
                self.assertIn("moved during import", errors)
                writer.assert_not_called()
            self.assertEqual(marks_path.read_bytes(), b"Fictitious concurrent change\n")
            self.assertFalse(text_path.exists())

    def test_set_override_uses_same_case_pin_and_keeps_default_set_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout, directory, path = _review_fixture(root)
            selected = root / "eval-v9"
            shutil.copytree(checkout / evalset.SET_ROOT, selected)
            with _checked(path) as book:
                book.save(path)
            code, output, errors = _import(checkout, directory, path, "--set", str(selected))
            self.assertEqual((code, errors), (0, ""))
            self.assertIn("documents taken: 2", output)
            self.assertTrue(discovery_marks.path_for(selected).is_file())
            self.assertTrue(discovery_marks.transcription_path_for(selected).is_file())
            self.assertNoWrites(checkout)

    def test_bad_existing_transcription_is_a_set_finding_before_writing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory, path = _review_fixture(Path(temporary))
            marks_path, text_path = _committed(checkout)
            _jsonl(text_path, [{"case_id": "discovery-901", "page": 999, "kind": "fax", "text": TRANSCRIBED_TEXT,
                               "signed": {"by": "CSA-1", "on": "2099-01-04"}}])
            before = text_path.read_bytes()
            with _checked(path) as book:
                book.save(path)
            code, output, errors = _import(checkout, directory, path)
            self.assertEqual((code, output), (1, ""))
            self.assertIn("discovery-901-text", errors)
            self.assertIn("page exceeds case file.pages", errors)
            self.assertNotIn(TRANSCRIBED_TEXT.split("\n")[0], errors)
            self.assertFalse(marks_path.exists())
            self.assertEqual(text_path.read_bytes(), before)

    def test_unexpected_second_write_error_keeps_text_out_of_streams(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory, path = _review_fixture(Path(temporary))
            _, text_path = _committed(checkout)
            with _checked(path) as book:
                book.save(path)
            write = kits.write_atomic

            def fail(target: Path, payload: bytes, **kwargs: Any) -> None:
                if target == text_path:
                    raise RuntimeError(TRANSCRIBED_TEXT)
                write(target, payload, **kwargs)

            with patch.object(kits, "write_atomic", side_effect=fail):
                code, output, errors = _import(checkout, directory, path)
            self.assertEqual((code, output), (1, ""))
            self.assertIn("internal error (RuntimeError)", errors)
            self.assertNotIn(TRANSCRIBED_TEXT, errors)
            self.assertNoWrites(checkout)


def _replace(checkout: Path, directory: Path, *refs: drafts.PageRef) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    args = ["replace", str(directory), "--set", str(checkout / evalset.SET_ROOT)]
    for case_id, page in refs:
        args.extend(("--pass", f"{case_id}:{page}"))
    code = sample.main(args, root=checkout, stdout=output, stderr=errors)
    return code, output.getvalue(), errors.getvalue()


def _supplements(checkout: Path, directory: Path) -> tuple[supplement.Supplement, ...]:
    original = drafts.read(directory, root=checkout)
    return supplement.history(directory, original.sample)


def _replacement_fixture(root: Path) -> tuple[Path, Path, Path, tuple[int, int, int]]:
    population = ((("fax", "scan-text-layer"), ("scan-text-layer", "table"), *(("scan-text-layer",),) * 18),
                  (("scan-text-layer",), ("scan-text-layer",)), (("scan-text-layer",),))
    checkout, directory = _fixture(root, population)
    drawn = _complete(checkout, directory)
    path = root / "review.xlsx"
    code, output, errors = _export(checkout, directory, path)
    if code != 0:
        raise AssertionError((code, output, errors))
    first = workbook_layer.HEADER_ROW
    held = {page.ref for page in drawn.pages} | set(drawn.passed)
    unheld = [page for page in range(3, len(population[0]) + 1) if ("discovery-901", page) not in held]
    multi, fax, spare = unheld[:3]
    with _checked(path, ("discovery-901",)) as book:
        for page in (1, 2):
            _cell(book, "discovery-901", first + page, "Kinds").value = "scan-text-layer"
        _cell(book, "discovery-901", first + multi, "Kinds").value = "fax, scan-text-layer, table"
        for page in (fax, spare):
            _cell(book, "discovery-901", first + page, "Kinds").value = "fax, scan-text-layer"
        book.save(path)
    code, output, errors = _import(checkout, directory, path)
    if code != 0:
        raise AssertionError((code, output, errors))
    return checkout, directory, path, (multi, fax, spare)


def _supplement_text(draw: supplement.Supplement) -> None:
    _jsonl(draw.directory / drafts.TRANSCRIPTIONS_DRAFT_PATH, [
        {"case_id": page.case_id, "page": page.page, "kind": page.kind, "text": TRANSCRIBED_TEXT}
        for page in draw.pages
    ])


@contextmanager
def _checked_pages(path: Path, refs: tuple[drafts.PageRef, ...]):
    book = workbook_layer.openpyxl.load_workbook(path)
    index = book["Cases"]
    positions = {cell.value: cell.column for cell in index[1]}
    for row in range(2, index.max_row + 1):
        ref = (index.cell(row, positions["Case"]).value, index.cell(row, positions["Page"]).value)
        index.cell(row, positions["Verdict"]).value = "checked" if ref in refs else None
    try:
        yield book
    finally:
        book.close()


class Replacement(unittest.TestCase):
    """A checked replacement fills one vacated slot and never displaces another."""

    def test_draw_pass_idempotence_and_original_files_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory, _, (multi, fax, spare) = _replacement_fixture(Path(temporary))
            paths = (drafts.MARKS_DRAFT_PATH, drafts.SAMPLE_PATH, drafts.TRANSCRIPTIONS_DRAFT_PATH, drafts.MANIFEST_PATH)
            original = {name: (directory / name).read_bytes() for name in paths}
            marks_path, _ = _committed(checkout)
            code, output, errors = _replace(checkout, directory, ("discovery-901", 1), ("discovery-901", 2))
            self.assertEqual((code, errors), (0, ""))
            draw, = _supplements(checkout, directory)
            self.assertEqual(draw.marks_pin, kits.pin_file(marks_path))
            self.assertEqual(draw.original_pin, kits.pin_file(directory / drafts.MANIFEST_PATH))
            self.assertEqual(draw.pages, (drafts.SamplePage("discovery-901", fax, "fax"), drafts.SamplePage("discovery-901", multi, "table")))
            self.assertIn(f"supplement 001: discovery-901:1 fax -> discovery-901:{fax}", output)
            first = draw.directory / drafts.SAMPLE_PATH
            before = first.read_bytes()
            with patch.object(kits, "write_atomic", wraps=kits.write_atomic) as writer:
                code, output, errors = _replace(checkout, directory, ("discovery-901", 1))
                self.assertEqual((code, errors), (0, ""))
                writer.assert_not_called()
                self.assertIn(f"discovery-901:{fax}", output)
            self.assertEqual(first.read_bytes(), before)
            code, output, errors = _replace(checkout, draw.directory, ("discovery-901", fax))
            self.assertEqual((code, errors), (0, ""))
            changed, = _supplements(checkout, directory)
            self.assertEqual(changed.directory, draw.directory)
            self.assertEqual(changed.slots[0].passed, (("discovery-901", fax),))
            self.assertEqual(changed.slots[0].replacement, drafts.SamplePage("discovery-901", spare, "fax"))
            self.assertEqual(changed.slots[1], draw.slots[1])
            with patch.object(kits, "write_atomic", wraps=kits.write_atomic) as writer:
                code, output, errors = _replace(checkout, directory, ("discovery-901", fax))
                self.assertEqual((code, errors), (0, ""))
                self.assertIn(f"discovery-901:{spare}", output)
                writer.assert_not_called()
            self.assertEqual({name: (directory / name).read_bytes() for name in paths}, original)
            self.assertFalse((draw.directory / drafts.MANIFEST_PATH).exists())

    def test_later_supplement_uses_no_page_held_by_an_earlier_one(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory, _, (multi, fax, _) = _replacement_fixture(Path(temporary))
            self.assertEqual(_replace(checkout, directory, ("discovery-901", 1))[0], 0)
            first, = _supplements(checkout, directory)
            before = (first.directory / drafts.SAMPLE_PATH).read_bytes()
            self.assertEqual(_replace(checkout, directory, ("discovery-901", 2))[0], 0)
            one, two = _supplements(checkout, directory)
            self.assertEqual(one, first)
            self.assertEqual((one.directory / drafts.SAMPLE_PATH).read_bytes(), before)
            self.assertEqual(one.pages[0].ref, ("discovery-901", fax))
            self.assertEqual(two.pages[0].ref, ("discovery-901", multi))
            self.assertEqual(two.directory.name, "002")

    def test_candidate_already_in_transcriptions_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory, _, (_, fax, spare) = _replacement_fixture(Path(temporary))
            _, text_path = _committed(checkout)
            records = _records(text_path)
            records.append({"case_id": "discovery-901", "page": fax, "kind": "fax", "text": TRANSCRIBED_TEXT,
                            "signed": {"by": "CSA-1", "on": "2099-01-04"}})
            _jsonl(text_path, records)
            self.assertEqual(_replace(checkout, directory, ("discovery-901", 1))[0], 0)
            draw, = _supplements(checkout, directory)
            self.assertEqual(draw.pages[0].ref, ("discovery-901", spare))

    def test_no_candidate_waits_then_closes_slot_when_all_documents_taken(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory, path = _review_fixture(Path(temporary))
            first = workbook_layer.HEADER_ROW + 1
            with _checked(path, ("discovery-901",)) as book:
                _cell(book, "discovery-901", first, "Kinds").value = "scan-text-layer"
                book.save(path)
            self.assertEqual(_import(checkout, directory, path)[0], 0)
            code, output, errors = _replace(checkout, directory, ("discovery-901", 1))
            self.assertEqual((code, output), (1, ""))
            self.assertIn("Import the next return", errors)
            self.assertFalse((directory / supplement.SUPPLEMENTS).exists())
            with _checked(path) as book:
                book.save(path)
            self.assertEqual(_import(checkout, directory, path)[0], 0)
            code, output, errors = _replace(checkout, directory, ("discovery-901", 1))
            self.assertEqual((code, errors), (0, ""))
            self.assertIn("fax -> unfilled", output)
            draw, = _supplements(checkout, directory)
            self.assertIsNone(draw.slots[0].replacement)
            self.assertEqual(draw.pages, ())
            with patch.object(kits, "write_atomic", wraps=kits.write_atomic) as writer:
                code, output, errors = _replace(checkout, directory, ("discovery-901", 1))
                self.assertEqual((code, errors), (0, ""))
                self.assertIn("fax -> unfilled", output)
                writer.assert_not_called()
            code, output, errors = _import(checkout, directory, path)
            self.assertEqual((code, errors), (0, ""))
            self.assertIn("fax -> unfilled", output)
            self.assertNotIn("next:", output)

    def test_wrong_pass_and_exported_replacement_still_admitted_refuse(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout, directory, _, (_, fax, spare) = _replacement_fixture(root)
            for ref in (("discovery-999", 1), ("discovery-901", spare)):
                with self.subTest(ref=ref):
                    code, output, errors = _replace(checkout, directory, ref)
                    self.assertEqual((code, output), (1, ""))
                    self.assertIn("not sampled", errors)
            self.assertEqual(_replace(checkout, directory, ("discovery-901", 1))[0], 0)
            draw, = _supplements(checkout, directory)
            _supplement_text(draw)
            self.assertEqual(_export(checkout, draw.directory, root / "supplement.xlsx")[0], 0)
            code, output, errors = _replace(checkout, directory, ("discovery-901", fax))
            self.assertEqual((code, output), (1, ""))
            self.assertIn("not set aside", errors)
            self.assertEqual(_supplements(checkout, directory), (draw,))
            # A pre-land correction to the checked marks can invalidate an
            # earlier sampled replacement before its text has been taken.
            marks_path, _ = _committed(checkout)
            records = _records(marks_path)
            page = records[0]["pages"][fax - 1]
            page["kinds"] = ["scan-text-layer"]
            page["drafted"].pop("kinds")
            if not page["drafted"]:
                page.pop("drafted")
            _jsonl(marks_path, records)
            code, output, errors = _replace(checkout, directory, ("discovery-901", fax))
            self.assertEqual((code, errors), (0, ""))
            one, two = _supplements(checkout, directory)
            self.assertEqual(one, draw)
            self.assertEqual(two.slots[0].vacated.ref, ("discovery-901", fax))
            self.assertEqual(two.pages[0].ref, ("discovery-901", spare))

    def test_unexported_replacement_that_loses_its_kind_refills_its_slot(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout, directory, _, (_, fax, spare) = _replacement_fixture(Path(temporary))
            self.assertEqual(_replace(checkout, directory, ("discovery-901", 1))[0], 0)
            draw, = _supplements(checkout, directory)
            marks_path, _ = _committed(checkout)
            records = _records(marks_path)
            page = records[0]["pages"][fax - 1]
            page["kinds"] = ["scan-text-layer"]
            page.pop("drafted")
            _jsonl(marks_path, records)
            code, output, errors = _replace(checkout, directory, ("discovery-901", fax))
            self.assertEqual((code, errors), (0, ""))
            changed, = _supplements(checkout, directory)
            self.assertEqual(changed.directory, draw.directory)
            self.assertEqual(changed.pages[0].ref, ("discovery-901", spare))
            self.assertEqual(changed.marks_pin, kits.pin_file(marks_path))


class SupplementWorkbook(unittest.TestCase):
    """Supplement returns check individual replacement pages against their pinned marks."""

    def test_partial_supplement_and_further_original_return_hold_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout, directory, original_book, (multi, fax, _) = _replacement_fixture(root)
            original_manifest = (directory / drafts.MANIFEST_PATH).read_bytes()
            self.assertEqual(_replace(checkout, directory, ("discovery-901", 1), ("discovery-901", 2))[0], 0)
            draw, = _supplements(checkout, directory)
            _supplement_text(draw)
            # Freeze later than the draw, after a further return extends the marks.
            with _checked(original_book, ("discovery-901", "discovery-902")) as book:
                book.save(original_book)
            code, output, errors = _import(checkout, directory, original_book)
            self.assertEqual((code, errors), (0, ""))
            self.assertIn("documents taken: 1 discovery-902", output)
            self.assertNotEqual(kits.pin_file(_committed(checkout)[0]), draw.marks_pin)
            path = root / "supplement.xlsx"
            code, output, errors = _export(checkout, draw.directory, path)
            self.assertEqual((code, errors), (0, ""))
            manifest_bytes = (draw.directory / drafts.MANIFEST_PATH).read_bytes()
            manifest = json.loads(manifest_bytes)
            self.assertEqual(tuple(manifest["pins"]["marks"]), draw.marks_pin)
            self.assertEqual(tuple(manifest["pins"]["original_manifest"]), draw.original_pin)
            before_book = path.read_bytes()
            first = workbook_layer.HEADER_ROW + 1
            with _checked_pages(path, (("discovery-901", multi),)) as book:
                self.assertEqual(book.sheetnames, ["Start here", "Cases", "discovery-901-text"])
                index = book["Cases"]
                self.assertEqual([_cell(book, "Cases", row, "Page").value for row in (2, 3)], [multi, fax])
                self.assertTrue(index.data_validations.dataValidation[0].allow_blank)
                self.assertEqual(index.data_validations.dataValidation[0].formula1, '"checked"')
                _cell(book, "Cases", 2, "Source").value = '=HYPERLINK("https://example.test/document.pdf","open")'
                _cell(book, "discovery-901-text", first, "Text").value = "  000007  Fictitious  edit\rSecond line "
                _cell(book, "discovery-901-text", first + 1, "Text").value = None
                _cell(book, "discovery-901-text", first + 2, "Text").value = 123
                _cell(book, "discovery-901-text", first + 3, "Draft text").value = "Fictitious waiting fault"
                book.save(path)
            marks_path, text_path = _committed(checkout)
            before_marks, before_texts = marks_path.read_bytes(), text_path.read_bytes()
            code, output, errors = _import(checkout, draw.directory, path, "--dry-run")
            self.assertEqual((code, errors), (0, ""))
            self.assertIn("dry run: nothing written", output)
            self.assertEqual(text_path.read_bytes(), before_texts)
            with patch.object(kits, "write_atomic", wraps=kits.write_atomic) as writer:
                code, output, errors = _import(checkout, draw.directory, path)
                self.assertEqual((code, errors), (0, ""))
                self.assertEqual([call.args[0] for call in writer.call_args_list], [text_path])
            self.assertIn(f"pages waiting: 1 discovery-901:{fax}", output)
            self.assertIn(f"pages taken: 1 discovery-901:{multi}", output)
            self.assertEqual(marks_path.read_bytes(), before_marks)
            self.assertTrue(text_path.read_bytes().startswith(before_texts))
            self.assertEqual(_records(text_path)[-1]["text"], "000007 Fictitious edit\nSecond line")
            self.assertEqual(_records(text_path)[-1]["drafted"], TRANSCRIBED_TEXT)
            self.assertNotIn("Fictitious edit", output + errors)
            # A further original return takes waiting documents and names the
            # supplement rather than asking for the same replacement again.
            with _checked(original_book, ("discovery-901", "discovery-902", "discovery-903")) as book:
                book.save(original_book)
            code, output, errors = _import(checkout, directory, original_book)
            self.assertEqual((code, errors), (0, ""))
            self.assertIn("documents taken: 1 discovery-903", output)
            self.assertIn("supplement 001: discovery-901:1 fax", output)
            self.assertNotIn("next:", output)
            self.assertTrue(kits.hold_file(marks_path, draw.marks_pin))
            self.assertNotEqual(kits.pin_file(marks_path), draw.marks_pin)
            self.assertEqual((directory / drafts.MANIFEST_PATH).read_bytes(), original_manifest)
            self.assertEqual((draw.directory / drafts.MANIFEST_PATH).read_bytes(), manifest_bytes)
            path.write_bytes(before_book)
            with _checked_pages(path, tuple(page.ref for page in draw.pages)) as book:
                _cell(book, "discovery-901-text", first, "Text").value = "000007 Fictitious edit\nSecond line"
                _cell(book, "discovery-901-text", first + 1, "Text").value = None
                book.save(path)
            code, output, errors = _import(checkout, draw.directory, path, "--set", str(checkout / evalset.SET_ROOT))
            self.assertEqual((code, errors), (0, ""))
            self.assertIn(f"pages taken before: 1 discovery-901:{multi}", output)
            self.assertIn(f"pages taken: 1 discovery-901:{fax}", output)
            before = marks_path.read_bytes(), text_path.read_bytes()
            with patch.object(kits, "write_atomic", wraps=kits.write_atomic) as writer:
                code, output, errors = _import(checkout, draw.directory, path, signer="CSA-3")
                self.assertEqual((code, errors), (0, ""))
                self.assertIn("pages taken before: 2", output)
                writer.assert_not_called()
            self.assertEqual((marks_path.read_bytes(), text_path.read_bytes()), before)
            with _checked_pages(path, tuple(page.ref for page in draw.pages)) as book:
                _cell(book, "discovery-901-text", first, "Text").value = "Fictitious changed replacement"
                book.save(path)
            code, output, errors = _import(checkout, draw.directory, path)
            self.assertEqual((code, output), (1, ""))
            self.assertIn("taken-transcription-changed", errors)
            self.assertNotIn("Fictitious changed replacement", errors)
            self.assertEqual((marks_path.read_bytes(), text_path.read_bytes()), before)

    def test_mismatched_draft_and_changed_prefix_refuse(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout, directory, _, _ = _replacement_fixture(root)
            self.assertEqual(_replace(checkout, directory, ("discovery-901", 1), ("discovery-901", 2))[0], 0)
            draw, = _supplements(checkout, directory)
            _supplement_text(draw)
            text_draft = draw.directory / drafts.TRANSCRIPTIONS_DRAFT_PATH
            before = text_draft.read_bytes()
            wrong = list(reversed(_records(text_draft)))
            _jsonl(text_draft, wrong)
            path = root / "supplement.xlsx"
            code, output, errors = _export(checkout, draw.directory, path)
            self.assertEqual((code, output), (1, ""))
            self.assertIn("differs from sample order", errors)
            self.assertFalse(path.exists())
            self.assertFalse((draw.directory / drafts.MANIFEST_PATH).exists())
            text_draft.write_bytes(before)
            self.assertEqual(_export(checkout, draw.directory, path)[0], 0)
            with _checked_pages(path, tuple(page.ref for page in draw.pages)) as book:
                _cell(book, "discovery-901-text", workbook_layer.HEADER_ROW + 1, "Text").value = 123
                book.save(path)
            marks_path, text_path = _committed(checkout)
            marks_before, texts_before = marks_path.read_bytes(), text_path.read_bytes()
            text_draft.write_bytes(before + b"\n")
            code, output, errors = _import(checkout, draw.directory, path)
            self.assertEqual((code, output), (1, ""))
            self.assertIn("differs from supplement pin", errors)
            self.assertIn("not-literal-text", errors)
            self.assertEqual((marks_path.read_bytes(), text_path.read_bytes()), (marks_before, texts_before))
            text_draft.write_bytes(before)
            marks_path.write_bytes(marks_before.replace(b'": ', b'":', 1))
            changed = marks_path.read_bytes()
            code, output, errors = _import(checkout, draw.directory, path)
            self.assertEqual((code, output), (1, ""))
            self.assertIn("checked marks prefix differs from pin", errors)
            self.assertEqual((marks_path.read_bytes(), text_path.read_bytes()), (changed, texts_before))

    def test_checked_page_fixed_and_literal_findings_write_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout, directory, _, (multi, _, _) = _replacement_fixture(root)
            self.assertEqual(_replace(checkout, directory, ("discovery-901", 1), ("discovery-901", 2))[0], 0)
            draw, = _supplements(checkout, directory)
            _supplement_text(draw)
            path = root / "supplement.xlsx"
            self.assertEqual(_export(checkout, draw.directory, path)[0], 0)
            first = workbook_layer.HEADER_ROW + 1
            with _checked_pages(path, (("discovery-901", multi),)) as book:
                _cell(book, "discovery-901-text", first, "Draft text").value = "Fictitious invalid draft"
                _cell(book, "discovery-901-text", first, "Text").value = 123
                _cell(book, "discovery-901-text", first + 1, "Line").value = 999
                book.save(path)
            marks_path, text_path = _committed(checkout)
            before = marks_path.read_bytes(), text_path.read_bytes()
            with patch.object(kits, "write_atomic", wraps=kits.write_atomic) as writer:
                code, output, errors = _import(checkout, draw.directory, path)
                self.assertEqual((code, output), (1, ""))
                writer.assert_not_called()
            self.assertIn(f"discovery-901-text row {first} Text: not-literal-text", errors)
            self.assertIn(f"discovery-901-text row {first} Draft text: fixed-cell-changed", errors)
            self.assertIn(f"discovery-901-text row {first + 1} Line: fixed-cell-changed", errors)
            self.assertNotIn("Fictitious invalid draft", errors)
            self.assertEqual((marks_path.read_bytes(), text_path.read_bytes()), before)
