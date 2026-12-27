"""Statute sections and opinion years collected from the turn's three sources."""

import ast
import re
import sys
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path

from test_extraction_set import _available_case_files
from test_host_import_boundary import absolute_targets
from test_turn_freeform import fictitious_hit

from gideon.extraction import ExactObject, extract
from gideon.turn import freeform, notice, statutes
from gideon.turn.citation import CanonicalSpan, CitationHit
from gideon.turn.kinds import read_user_details
from gideon.turn.notice import StatuteFacts, StatuteSection


def passage(number: int, text: str | None, year: int | None = 2099) -> CitationHit:
    base = fictitious_hit()
    chunk_id = f"fictitious-chunk-{number}"
    span = CanonicalSpan(chunk_id, base.doc_id, 0, len(text), text) if text is not None else None
    return replace(base, number=number, chunk_id=chunk_id, span=span, decided_date=date(year, 3, 4) if year else None)


class TurnStatutes(unittest.TestCase):
    def test_matter_sections_count_without_suppressing_the_opinion_year(self) -> None:
        opinion = passage(1, "Fictitious opinion cites 18 USC 9901.", 2097)
        upload = replace(
            passage(2, "Fictitious table cites 18 USC 9902.", None), authority_tier="matter", section_type="table",
        )
        sections = (StatuteSection("18", "9901"), StatuteSection("18", "9902"))
        self.assertEqual(statutes.statute_facts((), (), (opinion, upload)), StatuteFacts(sections, year=2097))
        self.assertEqual(statutes.statute_facts((), (), (upload,)), StatuteFacts(sections[1:]))

    def test_each_source_alone_and_all_three_in_order(self) -> None:
        question = extract("Fictitious question about 18 U.S.C. § 9901.")
        sentences = ("The fictitious answer mentions 21 U.S.C. § 9902.",)
        hits = (passage(1, "The fictitious opinion cites 28 U.S.C. § 9903."),)
        first = StatuteSection("18", "9901")
        second = StatuteSection("21", "9902")
        third = StatuteSection("28", "9903")
        for objects, shown, cited, expected in (
            (question, (), (), StatuteFacts((first,))),
            ((), sentences, (), StatuteFacts((second,))),
            ((), (), hits, StatuteFacts((third,), year=2099)),
            (question, sentences, hits, StatuteFacts((first, second, third), year=2099)),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(statutes.statute_facts(objects, shown, cited), expected)
        self.assertIsNone(statutes.statute_facts((), (), ()))

    def test_occurrence_count_then_passage_number_then_offset(self) -> None:
        hits = (
            passage(7, "Fictitious opinion cites 18 U.S.C. § 9901 and 18 U.S.C. § 9903."),
            passage(2, "Fictitious opinion cites 18 U.S.C. § 9902, then 18 U.S.C. § 9904."),
            passage(5, "Fictitious opinion cites 18 U.S.C. § 9901 and again 18 U.S.C. § 9901."),
            passage(3, "Fictitious opinion cites 18 U.S.C. § 9902 and 18 U.S.C. § 9903."),
            passage(8, "Fictitious opinion cites 18 U.S.C. § 9904."),
        )
        self.assertEqual(statutes.statute_facts((), (), hits), StatuteFacts((
            StatuteSection("18", "9901"), StatuteSection("18", "9902"), StatuteSection("18", "9904"),
        ), others=True, year=2099))

    def test_question_and_sentence_order_case_folding_and_first_spelling(self) -> None:
        question = extract("Fictitious question cites 18 USC 9902a(b), then 18 USC 9901.")
        sentences = ("Fictitious answer cites 18 USC 9902A.", "Fictitious answer cites 21 USC 9903b.")
        hits = (passage(1, "Fictitious opinion cites 21 USC 9903B and 18 USC 9902A."),)
        self.assertEqual(statutes.statute_facts(question, sentences, hits), StatuteFacts((
            StatuteSection("18", "9902a"), StatuteSection("18", "9901"), StatuteSection("21", "9903b"),
        ), year=2099))
        self.assertEqual(statutes.statute_facts((), (), (
            passage(2, "Fictitious opinion cites 18 USC 9902A twice: 18 USC 9902A."),
            passage(1, "Fictitious opinion cites 18 USC 9902a."),
        )), StatuteFacts((StatuteSection("18", "9902a"),), year=2099))

    def test_shown_sentences_keep_their_order_ahead_of_the_passages(self) -> None:
        sentences = (
            "Fictitious answer first cites 18 USC 9903, then 18 USC 9902.",
            "Fictitious answer next cites 18 USC 9901.",
        )
        hits = (passage(1, "Fictitious opinion cites 18 USC 9904 and again 18 USC 9904."),)
        self.assertEqual(statutes.statute_facts((), sentences, hits), StatuteFacts((
            StatuteSection("18", "9903"), StatuteSection("18", "9902"), StatuteSection("18", "9901"),
        ), others=True, year=2099))

    def test_cap_and_year_include_sections_beyond_the_display(self) -> None:
        question = extract("Fictitious question cites 18 USC §§ 9901, 9902, and 9903.")
        hits = (
            passage(1, "Fictitious older opinion cites 18 USC 9901.", 2097),
            passage(2, "Fictitious newer opinion cites 18 USC 9904.", 2099),
        )
        named = tuple(StatuteSection("18", section) for section in ("9901", "9902", "9903"))
        self.assertEqual(statutes.statute_facts(question, (), hits[:1]), StatuteFacts(named, year=2097))
        self.assertEqual(statutes.statute_facts(question, (), hits), StatuteFacts(named, others=True, year=2099))
        self.assertEqual(
            statutes.statute_facts(question, (), (hits[0], replace(hits[1], decided_date=None))),
            StatuteFacts(named, others=True),
        )

    def test_year_counts_only_passages_naming_sections_and_requires_all_their_dates(self) -> None:
        question = extract("Fictitious question cites 18 USC 9901.")
        named = (StatuteSection("18", "9901"),)
        older = passage(1, "Fictitious opinion cites 18 USC 9901.", 2097)
        newer = passage(2, "Fictitious opinion cites 18 USC 9901.", 2098)
        unrelated = passage(3, "Fictitious opinion describes the harbor.", 2099)
        for hits, year in (
            ((newer, older, unrelated), 2098),
            ((unrelated,), None),
            ((older, replace(newer, decided_date=None)), None),
            ((older, replace(unrelated, decided_date=None)), 2097),
            ((older, passage(4, None, 2099)), 2097),
            ((older, passage(4, None, None)), 2097),
        ):
            with self.subTest(hits=hits):
                self.assertEqual(statutes.statute_facts(question, (), hits), StatuteFacts(named, year=year))
        self.assertIsNone(statutes.statute_facts((), (), (passage(1, None),)))

    def test_duplicate_passage_does_not_increase_occurrence_count(self) -> None:
        first = passage(1, "Fictitious opinion cites 18 USC 9901.")
        second = passage(2, "Fictitious opinion cites 18 USC 9902.")
        expected = StatuteFacts((StatuteSection("18", "9901"), StatuteSection("18", "9902")), year=2099)
        self.assertEqual(statutes.statute_facts((), (), (second, first)), expected)
        self.assertEqual(statutes.statute_facts((), (), (second, first, second)), expected)

    def test_only_statute_objects_count(self) -> None:
        text = (
            "Fictitious references: § 9901; 18 U.S.C. app. 3 § 6; Fed. R. Crim. P. 41; "
            "Guideline 2B1.1; 21 C.F.R. § 1308.11."
        )
        objects = extract(text)
        self.assertEqual({obj.type for obj in objects}, {"bare_section", "appendix_statute", "court_rule", "guideline", "regulation"})
        state = "Fictitious state code § 9901"
        self.assertIsNone(statutes.statute_facts(
            (*objects, ExactObject("state_code", 0, len(state), state)), (text,), (passage(1, text),),
        ))

    def test_invalid_statute_key_is_refused(self) -> None:
        obj, = extract("Fictitious statute 18 USC 9901.")
        for key in (None, "fictitious/key", "/us/usc/t18/s", "/us/usc/t18/s9901/b", "/us/usc/t18a/s9901", "/us/usc/t18/s9901(b)"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                statutes.statute_facts((replace(obj, key=key),), (), ())

    def test_every_extracted_statute_renders_a_recognized_notice(self) -> None:
        count = 0
        for path, _, lines in _available_case_files(self):
            for line in lines:
                question = line.record["question"]
                assert isinstance(question, str)
                for obj in extract(question):
                    if obj.type != "statute":
                        continue
                    with self.subTest(file=path.name, line=line.number, key=obj.key):
                        facts = statutes.statute_facts((obj,), (), ())
                        assert facts is not None
                        self.assertIsNotNone(re.fullmatch(notice.STATUTES_PATTERN, notice.statutes_notice(facts)))
                        count += 1
        self.assertGreater(count, 0)

    def test_passage_sections_match_the_gate_evidence(self) -> None:
        hits = (
            passage(1, "Fictitious opinion cites 18 USC 9901A(b), 18 USC 9901a(c), and Rule 41."),
            passage(2, "Fictitious opinion cites 21 USC 9902 and 28 USC 9903."),
            passage(3, None),
            passage(4, "Fictitious opinion cites 21 CFR 1308.11."),
        )
        evidence = freeform.build_citation_evidence((), read_user_details(""), hits=tuple((hit, ()) for hit in hits))
        for hit in hits:
            with self.subTest(number=hit.number):
                facts = statutes.statute_facts((), (), (hit,))
                sections = facts.sections if facts else ()
                actual = {f"/us/usc/t{section.title}/s{section.section}".casefold() for section in sections}
                passage_evidence = evidence.passages.get(hit.number)
                objects = passage_evidence.objects if passage_evidence else ()
                expected = {key for kind, key in objects if kind == "statute"}
                self.assertEqual(actual, expected)

    def test_statutes_imports_only_the_standard_library_and_shared_readers(self) -> None:
        assert statutes.__file__ is not None
        path = Path(statutes.__file__)
        allowed = {
            "gideon.extraction.contract", "gideon.extraction.grammar", "gideon.turn.notice", "gideon.turn.citation",
        }
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target in absolute_targets(node, path):
                    with self.subTest(target=target):
                        self.assertTrue(
                            target.partition(".")[0] in sys.stdlib_module_names
                            or target == "gideon.turn"
                            or any(target == module or target.startswith(f"{module}.") for module in allowed)
                        )
