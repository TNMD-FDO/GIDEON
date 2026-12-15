"""Section author resolution contracts over fictitious judge names."""

import ast
import re
import sys
import unittest
from pathlib import Path

from gideon.worker import sectionauthors

ROOT = Path(__file__).resolve().parent.parent


class AuthorResolution(unittest.TestCase):
    def test_cased_names_require_a_leading_capital_and_no_adjacent_capitals(self) -> None:
        for name, expected in (
            ("McQuillwhistle", True), ("DeMosswicket", True), ("O’Quillwhistle", True),
            ("O'Quillwhistle", True), ("Fable-Quillwhistle", True), ("Q.Quillwhistle", True),
            ("Q Quillwhistle", True), ("Élanquill", True), ("", False), ("Q", False),
            ("McQUILLWHISTLE", False), ("QUILLWHISTLE", False), ("Quillwhistle II", False),
            ("ÉLanternquill", False), ("quillwhistle", False),
        ):
            with self.subTest(name=name):
                self.assertEqual(sectionauthors.is_cased(name), expected)

    def test_index_groups_recorded_spellings_and_drops_blanks(self) -> None:
        self.assertEqual(
            sectionauthors.build_index(("Quillwhistle", "QUILLWHISTLE", "Quillwhistle", "", " \t\n")),
            {"quillwhistle": {"Quillwhistle", "QUILLWHISTLE"}},
        )

    def test_absent_name_keeps_its_basis(self) -> None:
        index = sectionauthors.build_index(("Quillwhistle",))
        for basis in ("no_author_line", "two_judges", "no_recorded_author"):
            with self.subTest(basis=basis):
                self.assertEqual(sectionauthors.resolve(None, basis, index), ("", basis))

    def test_cased_name_stands_as_written(self) -> None:
        index = sectionauthors.build_index(("Nettle Quillwhistle", "Quillwhistle"))
        name = "Nettle Quillwhistle"
        self.assertEqual(sectionauthors.resolve(name, "author_line", index), (name, "written"))

    def test_line_and_row_names_with_adjacent_capitals_use_the_cased_spelling(self) -> None:
        name = "McQuillwhistle"
        index = sectionauthors.build_index((name, "McQUILLWHISTLE", "MCQUILLWHISTLE"))
        for author, basis in (("McQUILLWHISTLE", "author_line"), ("MCQUILLWHISTLE", "author_line"), ("McQUILLWHISTLE", None)):
            with self.subTest(author=author, basis=basis):
                self.assertEqual(sectionauthors.resolve(author, basis, index), (name, "recorded"))

    def test_uncased_names_use_the_courts_recorded_spellings(self) -> None:
        cases = (
            ("QUILLWHISTLE", ("Quillwhistle",), ("Quillwhistle", "recorded")),
            ("STRASSEQUILL", ("Straßequill",), ("Straßequill", "recorded")),
            ("nettle quillwhistle", ("Nettle Quillwhistle",), ("Nettle Quillwhistle", "recorded")),
            ("QUILLWHISTLE", ("QUILLWHISTLE", "quillwhistle", "Quillwhistle"), ("Quillwhistle", "recorded")),
            ("QUILLWHISTLE", ("Quillwhistle", "QuillWhistle"), ("", "ambiguous")),
            ("QUILLWHISTLE", ("QUILLWHISTLE",), ("", "ambiguous")),
            ("MCQUILLWHISTLE", ("McQUILLWHISTLE",), ("", "ambiguous")),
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
    def _migration_bases(self, filename: str) -> frozenset[str]:
        sql = (ROOT / "migrations" / filename).read_text(encoding="utf-8")
        checks = re.findall(r"\bCHECK\s*\(\s*basis\s+IN\s*\(([^)]*)\)", sql)
        self.assertEqual(len(checks), 1)
        return frozenset(re.findall(r"'([^']+)'", checks[0]))

    def test_bases_match_the_migration_checks(self) -> None:
        previous = self._migration_bases("0041_section_authors.sql")
        current = self._migration_bases("0056_section_authors_cased.sql")
        self.assertEqual(current, sectionauthors.BASES)
        self.assertEqual(len(previous), 7)
        self.assertNotIn("no_recorded_author", previous)
        self.assertEqual(current, previous | {"no_recorded_author"})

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
