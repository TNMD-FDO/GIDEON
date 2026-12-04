"""Section author resolution contracts over fictitious judge names."""

import ast
import re
import sys
import unittest
from pathlib import Path

from gideon.worker import sectionauthors

ROOT = Path(__file__).resolve().parent.parent


class AuthorResolution(unittest.TestCase):
    def test_index_groups_recorded_spellings_and_drops_blanks(self) -> None:
        self.assertEqual(
            sectionauthors.build_index(("Quillwhistle", "QUILLWHISTLE", "Quillwhistle", "", " \t\n")),
            {"quillwhistle": {"Quillwhistle", "QUILLWHISTLE"}},
        )

    def test_absent_name_keeps_the_segmenter_basis(self) -> None:
        index = sectionauthors.build_index(("Quillwhistle",))
        for basis in ("no_author_line", "two_judges"):
            with self.subTest(basis=basis):
                self.assertEqual(sectionauthors.resolve(None, basis, index), ("", basis))

    def test_name_with_lowercase_stands_as_written(self) -> None:
        index = sectionauthors.build_index(("Nettle Quillwhistle", "Quillwhistle"))
        name = "nettle quillwhistle"
        self.assertEqual(sectionauthors.resolve(name, "author_line", index), (name, "written"))

    def test_capitals_use_the_courts_recorded_spellings(self) -> None:
        cases = (
            ("QUILLWHISTLE", ("Quillwhistle",), ("Quillwhistle", "recorded")),
            ("STRASSEQUILL", ("Straßequill",), ("Straßequill", "recorded")),
            ("QUILLWHISTLE", ("QUILLWHISTLE", "quillwhistle", "Quillwhistle"), ("Quillwhistle", "recorded")),
            ("QUILLWHISTLE", ("Quillwhistle", "QuillWhistle"), ("", "ambiguous")),
            ("QUILLWHISTLE", ("QUILLWHISTLE",), ("", "ambiguous")),
            ("QUILLWHISTLE", ("quillwhistle",), ("", "ambiguous")),
            ("QUILLWHISTLE", ("Mosswicket",), ("", "unmatched")),
            ("NETTLE J. QUILLWHISTLE", ("Quillwhistle", "QUILLWHISTLE"), ("Quillwhistle", "surname")),
            ("NETTLE QUILLWHISTLE", ("Nettle Quillwhistle", "Quillwhistle"), ("Nettle Quillwhistle", "recorded")),
            ("NETTLE QUILLWHISTLE", ("NETTLE QUILLWHISTLE", "Quillwhistle"), ("", "ambiguous")),
            ("NETTLE QUILLWHISTLE", ("Quillwhistle", "QuillWhistle"), ("", "ambiguous")),
            ("NETTLE QUILLWHISTLE", ("Mosswicket",), ("", "unmatched")),
        )
        for name, authors, expected in cases:
            with self.subTest(name=name, authors=authors):
                self.assertEqual(sectionauthors.resolve(name, "author_line", sectionauthors.build_index(authors)), expected)


class AuthorContract(unittest.TestCase):
    def test_bases_match_the_migrations_check(self) -> None:
        sql = (ROOT / "migrations/0041_section_authors.sql").read_text(encoding="utf-8")
        checks = re.findall(r"\bCHECK\s*\(\s*basis\s+IN\s*\(([^)]*)\)", sql)
        self.assertEqual(len(checks), 1)
        self.assertEqual(sectionauthors.BASES, frozenset(re.findall(r"'([^']+)'", checks[0])))

    def test_row_repr_excludes_the_author(self) -> None:
        author = "Fictitious Quillwhistle"
        row = sectionauthors.SectionAuthorRow("fictitious-section", author, "written")
        self.assertNotIn(author, repr(row))

    def test_module_imports_only_the_standard_library(self) -> None:
        source = Path(sectionauthors.__file__)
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
