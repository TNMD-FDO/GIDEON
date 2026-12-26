"""The reporter's capitals over fictitious headmatter and recorded captions."""

import ast
import sys
import unittest
from datetime import date
from pathlib import Path

from gideon.worker import captionnames, caselaw


class CaptionNames(unittest.TestCase):
    def test_first_parties_element_keeps_case_and_drops_markup_and_page_marks(self) -> None:
        cell = (
            '<headmatter><court>Fictitious Court</court><parties class="caption">'
            'Ada\n <page-number label="97"/> <i>QUILL</i> <page-number label="98">*98</page-number> WHISTLE&#32;vs. '
            'Bea&nbsp;MOSS&apos;WICKET</parties>'
            '<parties>Ada WRONG v. Bea WRONG</parties></headmatter>'
        )
        self.assertEqual(captionnames.read_cluster(cell, "Ada Quill Whistle v. Bea Moss'Wicket"),
                         ("Quill Whistle", "Moss'Wicket"))

    def test_unreadable_cells_and_captions_have_no_pair(self) -> None:
        name = "Ada Quillwhistle v. Bea Mosswicket"
        line = "<parties>Ada QUILLWHISTLE v. Bea MOSSWICKET</parties>"
        for cell in (None, 42, "", "\n", "<court>Fictitious Court</court>", "<parties>",
                     "<parties>Ada QUILLWHISTLE</parties>", "<parties> v. Bea MOSSWICKET</parties>",
                     "<parties> v. Ada QUILLWHISTLE v. Bea MOSSWICKET</parties>",
                     "<parties>Ada QUILLWHISTLE vs. </parties>", "<parties/>" + line,
                     "<parties></parties>" + line, f"<parties>&#{'9' * 5000};</parties>"):
            with self.subTest(cell=cell):
                self.assertIsNone(captionnames.read_cluster(cell, name))
        for recorded in (None, "", "Ada Quillwhistle", "Ada Quillwhistle vs. Bea Mosswicket",
                         " v. Bea Mosswicket", "Ada Quillwhistle v. ", " v. Ada Quillwhistle v. Bea Mosswicket"):
            with self.subTest(recorded=recorded):
                self.assertIsNone(captionnames.read_cluster(line, recorded))

    def test_each_word_shape_and_first_consecutive_run(self) -> None:
        for line, recorded, expected in (
            ("Ada QUILLWHISTLE", "Ada Quillwhistle", "Quillwhistle"),
            ("QUILLWHISTLE Ada", "Quillwhistle Ada", "Quillwhistle"),
            ("Ada McQUILLWHISTLE", "Ada McQuillwhistle", "McQuillwhistle"),
            ("Ada MacQUILLWHISTLE", "Ada MacQuillwhistle", "MacQuillwhistle"),
            ("Ada MackQUILLWHISTLE", "Ada MackQuillwhistle", None),
            ("Ada QUILL-WHISTLE", "Ada Quill-Whistle", "Quill-Whistle"),
            ("Ada McQUILL-WHISTLE", "Ada McQuill-Whistle", "McQuill-Whistle"),
            ("Ada QUILL-McWHISTLE", "Ada Quill-McWhistle", "Quill-McWhistle"),
            ("Ada Al-QUILLWHISTLE", "Ada Al-Quillwhistle", "Al-Quillwhistle"),
            ("QUILL-McWHISTLE COMPANY", "Quill-McWhistle Company", None),
            ("Ada QUILL-Whistle", "Ada Quill-Whistle", None),
            ("Ada SÁBLE", "Ada Sàble", None),
            ("Ada QUILLWHISTLE", "Ada QUILLWHISTLE", None),
            ("Ada McQUILLWHISTLE", "Ada McQUILLWHISTLE", None),
            ("Ada QUILL WHISTLE", "Ada Quill WHISTLE", None),
            ("Ada SÁBLE", "Ada SÁble", "SÁble"),
            ("Ada [QUILLWHISTLE], Jr.", "Ada Quillwhistle, Jr.", "Quillwhistle"),
            ("Ada QUILLWHISTLE Sr.", "Ada Quillwhistle Sr.", "Quillwhistle"),
            ("QUILLWHISTLE Jr.", "Quillwhistle Jr.", None),
            ("QUILLWHISTLE Sr.", "Quillwhistle Sr.", None),
            ("QUILLWHISTLE II", "Quillwhistle II", None),
            ("QUILLWHISTLE III", "Quillwhistle III", None),
            ("QUILLWHISTLE IV", "Quillwhistle IV", None),
            ("E. W. QUILLWHISTLE COMPANY", "E. W. Quillwhistle Company", None),
            ("The QUILLWHISTLE COMPANY", "The Quillwhistle Company", None),
            ("ADA QUILLWHISTLE", "Ada Quillwhistle", None),
            ("Ada Quillwhistle", "Ada Quillwhistle", None),
            ("Ada Q.", "Ada Q.", None),
            ("Ada A.J. QUILLWHISTLE", "Ada A.J. Quillwhistle", "Quillwhistle"),
            ("Ada A.J.R. QUILLWHISTLE", "Ada A.J.R. Quillwhistle", "Quillwhistle"),
            ("Ada A.J.", "Ada A.J.", None),
            ("A.J. QUILLWHISTLE", "A.J. Quillwhistle", None),
            ("Ada QUILL WHISTLE J. MOSS", "Ada Quill Whistle J. Moss", "Quill Whistle"),
            ("QUILLWHISTLE of Mosswick", "Quillwhistle of Mosswick", "Quillwhistle"),
        ):
            with self.subTest(line=line, recorded=recorded):
                pair = (expected, None) if expected is not None else None
                self.assertEqual(captionnames.read_cluster(
                    f"<parties>{line} v. FICTITIOUS COMPANY</parties>", f"{recorded} v. Fictitious Company",
                ), pair)

    def test_only_first_named_party_supplies_a_reading(self) -> None:
        for separator in (",", ";"):
            with self.subTest(separator=separator):
                cell = (f"<parties>Ada QUILLWHISTLE{separator} Bea MOSSWICKET v. "
                        f"FICTITIOUS COMPANY{separator} Cora THISTLEWICK</parties>")
                self.assertEqual(captionnames.read_cluster(
                    cell, "Ada Quillwhistle, Bea Mosswicket v. Fictitious Company, Cora Thistlewick",
                ), ("Quillwhistle", None))
                self.assertIsNone(captionnames.read_cluster(
                    cell, "Bea Mosswicket v. Fictitious Company, Cora Thistlewick",
                ))

    def test_match_requires_whole_consecutive_words_on_the_same_side(self) -> None:
        cell = "<parties>Ada QUILL WHISTLE v. Bea MOSSWICKET</parties>"
        for recorded, expected in (
            ("Ada Quill Whistle v. Bea Mosswicket", ("Quill Whistle", "Mosswicket")),
            ("Ada Quillwhistle v. Bea Mosswicket", (None, "Mosswicket")),
            ("Ada Quill J. Whistle v. Bea Mosswicket", (None, "Mosswicket")),
            ("Ada Quill Jr. Whistle v. Bea Mosswicket", (None, "Mosswicket")),
            ("Ada Quill Whistle v. Bea Mosswicketson", ("Quill Whistle", None)),
            ("Bea Mosswicket v. Ada Quill Whistle", None),
            ("Ada Quill Whistle v. Bea Mosswicket v. Cora Thistlewick", ("Quill Whistle", "Mosswicket")),
        ):
            with self.subTest(recorded=recorded):
                self.assertEqual(captionnames.read_cluster(cell, recorded), expected)
        self.assertEqual(captionnames.read_cluster(
            "<parties>Ada QUILL WHISTLE v. Bea MOSSWICKET v. Cora THISTLEWICK</parties>",
            "Ada Quill Whistle v. Bea Mosswicket v. Cora Thistlewick",
        ), ("Quill Whistle", "Mosswicket"))


class ReaderContract(unittest.TestCase):
    def test_only_standard_library_imports(self) -> None:
        tree = ast.parse(Path(captionnames.__file__).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertIn(alias.name.split(".")[0], sys.stdlib_module_names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                self.assertIn((node.module or "").split(".")[0], sys.stdlib_module_names)

    def test_family_names_are_excluded_from_record_reprs(self) -> None:
        pair = ("Quillwhistle", "Mosswicket")
        cluster = caselaw._Cluster(1, date(2099, 1, 1), False, "Published", "C", "", False, None, None, pair)
        opinion = caselaw.NewOpinion(1, "a" * 64, "court1", 2, None, date(2099, 1, 1), False,
                                    "published", "Published", (), "020", None, False, None, None,
                                    caption_family_names=pair)
        for row in (cluster, opinion):
            self.assertNotIn("caption_family_names", repr(row))
            self.assertNotIn("Quillwhistle", repr(row))
            self.assertNotIn("Mosswicket", repr(row))
