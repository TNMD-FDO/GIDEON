"""The closed disposition vocabulary and whole-wording reader."""

import ast
import re
import sys
import unittest
from pathlib import Path

from gideon.worker import sectionforms

_FORM_CHECK = re.compile(r"\bCHECK\s*\(\s*form\s+IN\s*\(([^)]*)\)")
_SQL_VALUE = re.compile(r"'([^']+)'")


class SectionForms(unittest.TestCase):
    def test_closed_list(self) -> None:
        self.assertEqual(sectionforms.FORMS, (
            "dissenting",
            "concurring",
            "concurring in the judgment",
            "concurring in part and dissenting in part",
            "concurring in part and concurring in the judgment",
            "concurring in the result",
            "dissenting in part",
            "concurring in part",
            "concurring in the judgment in part and dissenting in part",
            "concurring and dissenting",
            "dissenting in part and concurring in part",
            "concurring specially",
            "concurring in part, concurring in the judgment in part, and dissenting in part",
            "concurring in part and concurring in the result",
        ))

    def test_forms_match_the_migration_check(self) -> None:
        sql = (Path(__file__).resolve().parent.parent / "migrations" / "0071_section_forms.sql").read_text(
            encoding="utf-8",
        )
        check, = _FORM_CHECK.findall(sql)
        self.assertEqual(tuple(_SQL_VALUE.findall(check)), sectionforms.FORMS)

    def test_each_form_and_fold(self) -> None:
        for form in sectionforms.FORMS:
            words = form.replace(",", "").split()
            for wording in (form, " (" + "\t—_42\n".join(words).upper() + "). "):
                with self.subTest(form=form, wording=wording):
                    self.assertEqual(sectionforms.fold(wording), form)

    def test_variants(self) -> None:
        for form in sectionforms.FORMS:
            for phrase in ("in the judgment", "in the result"):
                if phrase in form:
                    variant = form.replace(phrase, phrase.replace(" the", ""))
                    with self.subTest(variant=variant):
                        self.assertEqual(sectionforms.fold(variant), form)
        for wording, expected in (
            ("concurring in part, dissenting in part", "concurring in part and dissenting in part"),
            ("dissenting in part, concurring in part", "dissenting in part and concurring in part"),
        ):
            with self.subTest(wording=wording):
                self.assertEqual(sectionforms.fold(wording), expected)

    def test_wordings_without_a_form(self) -> None:
        for wording in (
            "", "( )", "per curiam", "delivered the opinion of the Court",
            "concurs", "concurred", "dissents", "dissented", "dissented in part",
            "concurred in the judgment", "concurred in the result", "concurred specially",
            "concurs in the judgment", "concurs in the result", "concurs in part dissenting",
            "dissenting from the denial of certiorari", "dissenting from denial of certiorari",
            "concurring in the denial of certiorari", "concurring in denial of certiorari",
            "dissenting from denial of rehearing", "concurring in the denial of rehearing",
            "concurring in", "concurring in part and", "concurring in part and concurring",
            "concurring in part and concurring in", "concurring in part and concurring in the",
            "concurring in part and dissenting in", "concurring in the judgment in part and",
            "concurring in the judgment in part and dissenting in",
            "concurring and concurring in the", "dissenting in part and concurring in the",
            "concurring and dissenting in part", "concurring in part and dissenting",
            "concurring in part and in the judgment", "concurring in part and in the result",
            "concurring in part and concurring in the judgment in part",
            "concurring in part and concurring in the result in part",
            "concurring in part in the judgment", "concurring in the judgment in part",
            "concurring in part in the judgment and dissenting in part",
            "concurring and concurring in the judgment", "dissenting and concurring",
            "concurring in the judgment and dissenting in part",
            "concurring in the judgment and concurring in part",
            "concurring in the result and concurring in part", "concurring in the result and dissenting",
            "concurring in the judgment and concurring in part and dissenting in part",
            "concurring in part concurring in the judgment and dissenting in part",
            "concurring in part concurring in the result in part and dissenting in part",
            "concurring in part dissenting in part and concurring in the judgment",
            "concurring in part dissenting in part and concurring in the judgment in part",
            "concurring in part dissenting in part and dissenting from the judgment",
            "concurring in part and dissenting in part and dissenting from the judgment",
            "concurring in part and dissenting in part and from the judgment",
            "concurring in the result in part and dissenting in part",
            "dissenting in part and concurring in the judgment",
            "dissenting in part and concurring in the judgment in part",
            "dissenting in part and concurring in the result in part",
            "dissenting in part concurring in the result in part",
            "dissenting in part and dissenting in the judgment",
            "dissenting from the judgment", "dissenting in part and dissenting from the judgment",
            "concurring in the judgment of the fictitious court", "dissentingé",
        ):
            with self.subTest(wording=wording):
                self.assertIsNone(sectionforms.fold(wording))

    def test_module_imports_only_the_standard_library(self) -> None:
        source = Path(sectionforms.__file__)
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
