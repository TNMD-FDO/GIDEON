"""The invented PDF fixtures and the input of the in-image page check."""

import ast
import hashlib
import importlib.util
import json
from pathlib import Path
from unittest import TestCase

from regenerate_pdf_fixtures import ENCRYPTED, FIXTURES, REPORTS, fixtures

from gideon.parse.limits import READER_REFUSAL_REASONS
from gideon.parse.pageclass import PAGE_CLASSES


class PdfFixtures(TestCase):
    def test_committed_files_match_the_generator_byte_for_byte(self) -> None:
        generated = fixtures()
        self.assertEqual({path.name for path in FIXTURES.iterdir()}, generated.keys())
        for name, data in generated.items():
            with self.subTest(name=name):
                self.assertEqual((FIXTURES / name).read_bytes(), data,
                                 "Regenerate with python3 tests/regenerate_pdf_fixtures.py")

    def test_encrypted_originals_keep_their_invented_bytes(self) -> None:
        digests = {
            "password.pdf": "cd57361af534a944a3727d54af976315f077657b7c173b5899f24caa088afbf5",
            "empty-password.pdf": "1490dd9648155e9c15ace8a243bb7819e01d1bd44a20f0439dd2010b02e8f9db",
        }
        self.assertEqual({path.name for path in ENCRYPTED.iterdir()}, digests.keys())
        for name, digest in digests.items():
            with self.subTest(file=name):
                self.assertEqual(hashlib.sha256((ENCRYPTED / name).read_bytes()).hexdigest(), digest)
                self.assertEqual((FIXTURES / name).read_bytes(), (ENCRYPTED / name).read_bytes())

    def test_manifest_covers_every_file_and_words_identify_one_page(self) -> None:
        manifest = json.loads((FIXTURES / "manifest.json").read_bytes())
        self.assertEqual(len(manifest), 23)
        self.assertEqual(set(manifest), {path.name for path in FIXTURES.glob("*.pdf")})
        seen: set[str] = set()
        classes: set[str] = set()
        for name, expected in manifest.items():
            if expected["end"] != "success":
                self.assertIn(expected["end"], READER_REFUSAL_REASONS)
                self.assertEqual(set(expected), {"end"})
                continue
            self.assertIsInstance(expected["encrypted"], bool)
            self.assertIsInstance(expected["repaired"], bool)
            self.assertTrue(expected["pages"])
            for number, page in enumerate(expected["pages"], 1):
                with self.subTest(file=name, page=number):
                    classes.add(page["class"])
                    self.assertIsInstance(page["ink"], bool)
                    self.assertIsInstance(page["warned"], bool)
                    self.assertEqual(page["class"] == "unread", page["cause"] is not None)
                    self.assertIsInstance(page["content"], list)
                    self.assertIsInstance(page["annotation"], list)
                    words = page["content"] + page["annotation"]
                    if page["class"] in {"typed", "typed-picture", "stamp-only", "scan-text-layer"}:
                        self.assertTrue(words)
                    if page["class"] == "blank":
                        self.assertFalse(words)
                        self.assertFalse(page["ink"])
                    if page["annotation"]:
                        self.assertEqual(len(page["annotation_rect"]), 4)
                        self.assertTrue(page["ink"])
                    # The reports deliberately repeat their margins, column names and entire pages.
                    if name not in REPORTS:
                        self.assertTrue(seen.isdisjoint(words))
                        seen.update(words)
        self.assertEqual(classes, set(PAGE_CLASSES))

    def test_reports_name_sections_and_each_printed_row_in_order(self) -> None:
        manifest = json.loads((FIXTURES / "manifest.json").read_bytes())
        report = manifest["invented-report.pdf"]
        plain = manifest["report-no-margins.pdf"]
        pictured = manifest["table-header-image.pdf"]
        self.assertEqual({name for name, entry in manifest.items() if "sections" in entry}, set(REPORTS))
        # The pinned layout model's reading, which a model or Docling move reads again.
        self.assertEqual(report["sections"], [
            "body", "unknown", "body", "table", "unknown", "table", "body", "unknown",
        ])
        self.assertEqual(plain["sections"], ["unknown", "body", "table", "body"])
        self.assertEqual(pictured["sections"], ["unknown"])
        self.assertNotIn("rows", pictured["pages"][0])
        self.assertEqual(report["pages"][0]["rows"][0], report["pages"][1]["rows"][0])
        for original, copy in zip(report["pages"], plain["pages"], strict=True):
            self.assertEqual(original["rows"], copy["rows"])
            self.assertEqual(original["content"], [
                "Bellhaven", "Fruit", "Exchange", *copy["content"], "Spring", "bulletin",
            ])
        first, second = plain["pages"]
        self.assertEqual(first["content"][-2:], first["rows"][-1])
        self.assertEqual(second["content"][:2], second["rows"][0])
        for name in REPORTS.keys() - {"table-header-image.pdf"}:
            seen: set[str] = set()
            for number, page in enumerate(manifest[name]["pages"], 1):
                with self.subTest(file=name, page=number):
                    rows = page["rows"]
                    self.assertGreater(len(rows), 1)
                    words = []
                    for index, row in enumerate(rows):
                        self.assertEqual(len(row), 2)
                        self.assertTrue(all(cell.strip() for cell in row))
                        tokens = " ".join(row).split()
                        if index:  # The column names repeat on the second page.
                            self.assertTrue(seen.isdisjoint(tokens))
                        seen.update(tokens)
                        words.extend(tokens)
                    self.assertIn(" ".join(words), " ".join(page["content"]))
            leader, = [left for left, _ in manifest[name]["pages"][0]["rows"] if left.endswith(".")]
            self.assertEqual(leader.split()[0], "Lark")
            self.assertEqual(set(leader.split()[1]), {"."})

    def test_program_input_includes_the_program_and_all_committed_bytes(self) -> None:
        module = Path(__file__).resolve().parent / "contract" / "pdf_pages.py"
        spec = importlib.util.spec_from_file_location("pdf_pages", module)
        assert spec is not None and spec.loader is not None
        pdf_pages = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pdf_pages)
        program = pdf_pages.program_input()
        compile(program, "pdf_pages_program.py", "exec")
        self.assertTrue(program.startswith(pdf_pages.PROGRAM.read_bytes()))
        final = ast.parse(program).body[-1]
        assert isinstance(final, ast.Expr) and isinstance(final.value, ast.Call)
        files = ast.literal_eval(final.value.args[0])
        self.assertEqual(set(files), {path.name for path in FIXTURES.iterdir()})
        for name, data in files.items():
            with self.subTest(file=name):
                self.assertEqual(data, (FIXTURES / name).read_bytes())
        manifest = json.loads(files["manifest.json"])
        self.assertEqual(set(files), {*manifest, "manifest.json"})
        self.assertTrue(REPORTS.keys() <= manifest.keys())
