"""The invented PDF fixtures and the input of the in-image page check."""

import hashlib
import importlib.util
import json
from pathlib import Path
from unittest import TestCase

from regenerate_pdf_fixtures import ENCRYPTED, FIXTURES, fixtures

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
        self.assertTrue(manifest)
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
                    self.assertTrue(seen.isdisjoint(words))
                    seen.update(words)
        self.assertEqual(classes, set(PAGE_CLASSES))

    def test_program_input_includes_the_program_and_all_committed_bytes(self) -> None:
        module = Path(__file__).resolve().parent / "contract" / "pdf_pages.py"
        spec = importlib.util.spec_from_file_location("pdf_pages", module)
        assert spec is not None and spec.loader is not None
        pdf_pages = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pdf_pages)
        program = pdf_pages.program_input()
        compile(program, "pdf_pages_program.py", "exec")
        self.assertTrue(program.startswith(pdf_pages.PROGRAM.read_bytes()))
        for path in FIXTURES.iterdir():
            with self.subTest(file=path.name):
                self.assertIn(repr(path.read_bytes()).encode("ascii"), program)
