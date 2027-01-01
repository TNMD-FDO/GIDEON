"""Display only normalized references, in question order, once per search."""

import ast
import re
import sys
import unittest
from pathlib import Path

from test_host_import_boundary import absolute_targets

from gideon.extraction import contract, grammar
from gideon.turn import lookedfor, notice
from gideon.turn.notice import LookedForItem


class ReferenceForms(unittest.TestCase):
    def test_every_keyed_pattern_supplies_a_display_item(self) -> None:
        examples = (
            ("18 USC 9901A(b)(1)", ("18 U.S.C. § 9901A",)),
            ("18 U.S.C. §§ 9901, 9902", ("18 U.S.C. § 9901", "18 U.S.C. § 9902")),
            ("U.S.S.G. § 9z9.9(a)", ("U.S.S.G. § 9Z9.9",)),
            ("Fed. R. Crim. P. 99.1(b)", ("Fed. R. Crim. P. 99.1",)),
            ("Federal Rule of Civil Procedure 998", ("Fed. R. Civ. P. 998",)),
            ("Federal Rule of Appellate Procedure 997", ("Fed. R. App. P. 997",)),
            ("Federal Rule of Evidence 996", ("Fed. R. Evid. 996",)),
            ("99 C.F.R. § 999.9a-1(b)", ("99 C.F.R. § 999.9a-1",)),
            ("99 C.F.R. §§ 999.8, 999.9", ("99 C.F.R. § 999.8", "99 C.F.R. § 999.9")),
            ("Section 2254 Rule 99", ("Rule 99 of the Rules Governing Section 2254 Cases",)),
            ("Section 2255 Rule 98", ("Rule 98 of the Rules Governing Section 2255 Proceedings",)),
            ("Supreme Court Rule 99.1(a)", ("Sup. Ct. R. 99",)),
            ("18 U.S.C. App. III § 9901", ("a statute in a title's appendix",)),
        )
        seen = set()
        for source, expected in examples:
            with self.subTest(source=source):
                objects = grammar.extract(f"[FICTIONAL TEST ONLY] {source}")
                self.assertEqual(len(objects), len(expected))
                for obj, display in zip(objects, expected, strict=True):
                    self.assertIn(obj.type, contract.KEYED_TYPES)
                    seen.add(obj.pattern_id)
                    item = lookedfor.looked_for_item(obj, None)
                    self.assertIsNotNone(item)
                    assert item is not None
                    self.assertEqual(item.render(), display)
        self.assertEqual(seen, {pattern.id for pattern in grammar.PATTERN_REGISTRY if pattern.type in contract.KEYED_TYPES})

    def test_each_keyed_type_refuses_a_foreign_key(self) -> None:
        for kind in contract.KEYED_TYPES:
            for key in (None, "invented/foreign/key", "/us/usc/t18/s9901/unexpected"):
                with self.subTest(kind=kind, key=key), self.assertRaises(ValueError):
                    lookedfor.looked_for_item(contract.ExactObject(kind, 0, 5, "typed", key), None)

    def test_unkeyed_objects_show_only_their_kind_or_the_indexed_cite(self) -> None:
        types: dict[contract.ObjectType, str | None] = {
            "docket": "a docket number", "bare_section": "a section number with no title",
            "bare_rule": "a rule number with no rule set", "state_code": "a state code section",
            "case_cite": "a case citation", "caption": None,
        }
        self.assertEqual(set(types) | contract.KEYED_TYPES, set(contract.OBJECT_TYPES))
        for kind, phrase in types.items():
            with self.subTest(kind=kind):
                obj = contract.ExactObject(kind, 0, 5, "typed")
                item = lookedfor.looked_for_item(obj, None)
                self.assertEqual(item.render() if item else None, phrase)
        cite = contract.ExactObject("case_cite", 0, 5, "typed")
        for corrected in ("999 F.9th 9999", "999 F. App'x 9999"):
            self.assertEqual(lookedfor.looked_for_item(cite, corrected), LookedForItem("case_cite", corrected))
        for unsafe in (None, "", "999 F.9th\n9999", "999 F.9th 9999 extra", "999 R&X 9999"):
            with self.subTest(spelling=unsafe):
                self.assertEqual(lookedfor.looked_for_item(cite, unsafe), LookedForItem("case_cite"))

    def test_display_reader_imports_only_the_contract_and_notice_beside_the_standard_library(self) -> None:
        assert lookedfor.__file__ is not None
        path = Path(lookedfor.__file__)
        allowed = {contract.__name__, notice.__name__}
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                targets = absolute_targets(node, path)
                for target in targets:
                    if target in {"gideon.turn", "gideon.extraction"} and len(targets) > 1:
                        continue
                    with self.subTest(target=target):
                        self.assertTrue(
                            target.partition(".")[0] in sys.stdlib_module_names
                            or any(target == module or target.startswith(module + ".") for module in allowed)
                        )


class SearchFacts(unittest.TestCase):
    def test_shared_owners_and_counted_kinds_keep_their_first_place_in_each_list(self) -> None:
        first = LookedForItem("statute", "18 U.S.C. § 9901")
        second = LookedForItem("statute", "18 U.S.C. § 9902")
        docket = LookedForItem("docket")
        state = LookedForItem("state_code")
        facts = lookedfor.looked_for_facts((
            (docket, 8, False), (first, 3, True), (docket, 8, False), (state, None, True),
            (docket, 4, True), (second, 0, False), (first, 3, True), (docket, 6, True), (state, None, False),
        ), recognized=True, scoped=True)
        self.assertEqual(facts.items, (LookedForItem("docket", count=3), first, second))
        self.assertEqual(facts.not_found, (first, LookedForItem("docket", count=2)))
        self.assertEqual(facts.not_searched, (LookedForItem("state_code", count=2),))
        self.assertTrue(facts.scoped)
        self.assertEqual(notice.looked_for_paragraph(facts), (
            "Looked for: 3 docket numbers, 18 U.S.C. § 9901, and 18 U.S.C. § 9902. "
            "Not found in the courts searched: 18 U.S.C. § 9901 and 2 docket numbers. "
            "Recognized and not searched by name: 2 state code sections."
        ))

    def test_every_missed_compares_search_owners_before_either_list_is_capped(self) -> None:
        forms = tuple(LookedForItem("statute", f"18 U.S.C. § {9900 + i}") for i in range(notice.LOOKED_FOR_CAP + 2))
        for size in (2, len(forms)):
            for last_missed in (True, False):
                with self.subTest(size=size, last_missed=last_missed):
                    references = [(item, i, i < size - 1 or last_missed) for i, item in enumerate(forms[:size])]
                    facts = lookedfor.looked_for_facts(references, recognized=True, scoped=False)
                    self.assertIs(facts.every_missed, last_missed)

    def test_search_and_misses_are_bounded_independently_after_counting(self) -> None:
        cap = notice.LOOKED_FOR_CAP
        forms = tuple(LookedForItem("statute", f"18 U.S.C. § {9900 + i}") for i in range(cap + 2))
        for size in (cap, cap + 1, cap + 2):
            with self.subTest(size=size):
                references = [(item, i, i > 0) for i, item in enumerate(forms[:size])]
                facts = lookedfor.looked_for_facts(references, recognized=True, scoped=False)
                self.assertEqual(facts.items, forms[:cap])
                self.assertEqual(facts.not_found, forms[1:min(size, cap + 1)])
                self.assertIs(facts.others, size > cap)
                self.assertIs(facts.not_found_others, size > cap + 1)
                text = notice.looked_for_paragraph(facts)
                self.assertEqual(text.count("and others"), int(size > cap) + int(size > cap + 1))
                self.assertIsNotNone(re.fullmatch(notice.FIXED_PARAGRAPH_PATTERN, text))
        repeated = [(LookedForItem("docket"), i, True) for i in range(cap + 1)]
        counted = lookedfor.looked_for_facts(repeated, recognized=True, scoped=False)
        self.assertEqual(counted.items, (LookedForItem("docket", count=cap + 1),))
        self.assertEqual(counted.not_found, counted.items)
        self.assertFalse(counted.others or counted.not_found_others)
