"""Recorded free-form readings and the image adapter's citation findings."""

import ast
import asyncio
import importlib
import json
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from threading import Barrier
from typing import Any
from unittest.mock import Mock

from gideon.casecite.found import CiteForm, CiteKind
from gideon.extraction.contract import ObjectType
from gideon.extraction.grammar import extract
from gideon.turn import citation, freeform, history, hold, quotes
from gideon.turn.details import DateValue, DetailValue, NumberValue
from gideon.turn.kinds import read_user_details
from gideon.turn.objects import (
    CitationReading,
    folding_finder,
    load_case_adapter,
    read_citation_evidence,
)

FIXTURE = Path(__file__).parent / "fixtures" / "turn" / "freeform-rule.json"
RULE_2_CASE_COUNT = 62


def fictitious_hit() -> citation.CitationHit:
    # The image lacks the host modules test_turn_citation imports, so the hit is built here.
    return citation.CitationHit(
        number=1, chunk_id="fictitious-majority", doc_id="fictitious-harbor", case_name="Fictitious Harbor v. Beacon",
        reporter_cites=("999 F.3d 42",), docket="98-42", court_form="6th Cir.", decided_date=date(2020, 3, 3),
        section_type="majority", footnote_label=None, authority_tier="persuasive", precedential="unpublished",
    )


def _findings(records: list[dict[str, Any]]) -> tuple[CitationReading, ...]:
    return tuple(CitationReading(**record) for record in records)


def _hits(passages: dict[str, str]) -> dict[int, citation.CitationHit]:
    base = fictitious_hit()
    hits = {base.number: base}
    for label, text in passages.items():
        number = int(label)
        chunk_id = f"fixture-chunk-{number}"
        span = citation.CanonicalSpan(chunk_id, base.doc_id, 0, len(text), text)
        hits[number] = replace(base, number=number, chunk_id=chunk_id, span=span)
    return hits


def _sentences(line: str, hits: dict[int, citation.CitationHit]) -> tuple[tuple[citation.Piece, ...], ...]:
    reader = citation.TagReader(hits.values())
    atoms, = hold._LineReader().feed(reader.feed(line) + reader.finish(), finish=True)
    return tuple(hold._pieces(atoms[start:end]) for start, end in pairwise((0, *hold._boundaries(atoms))))


def _finder_line(sentences: tuple[tuple[citation.Piece, ...], ...]) -> str:
    return "".join(
        piece.text if isinstance(piece, citation.TextPiece) else "\0"
        for pieces in sentences for piece in pieces
    )


class FreeformRule(unittest.TestCase):
    def test_recorded_cases_match_the_reading_of_each_sentence(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(freeform.FREEFORM_RULE, fixture["version"])
        self.assert_recorded_cases(fixture["cases"], freeform.EASED_TYPES)

    def test_rule_two_cases_keep_their_readings_with_no_eased_types(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertGreater(len(fixture["cases"]), RULE_2_CASE_COUNT)
        self.assert_recorded_cases(fixture["cases"][:RULE_2_CASE_COUNT], ())

    def assert_recorded_cases(self, cases: list[dict[str, Any]], eased_types: tuple[ObjectType, ...]) -> None:
        for case in cases:
            with self.subTest(case=case["name"]):
                for text in (case["line"], *case.get("passages", {}).values()):
                    if any(f"18 U.S.C. §§ 922 and 924, {tail}" in text for tail in (
                        "120 to 150 months", "120–150 months",
                    )):
                        self.assertLessEqual(
                            {"120", "150"}, {obj.text for obj in extract(text) if obj.type == "statute" and obj.key},
                        )
                messages = tuple((message["text"], _findings(message["findings"])) for message in case["users"])
                question, *prior = [text for text, _ in messages] or [""]
                details = read_user_details(question, tuple(history.HistoryEntry("user", text) for text in prior))
                hits = _hits(case.get("passages", {}))
                cited_cases = case.get("cited_cases", {})
                evidence = freeform.build_citation_evidence(messages, details, hits=tuple(
                    (hit, tuple(freeform.CitedCase(**record) for record in cited_cases.get(str(number), ())))
                    for number, hit in hits.items()
                ), eased_types=eased_types)
                sentences = _sentences(case["line"], hits)
                quotation_readings = tuple(quotes.read_quotations(pieces, hits) for pieces in sentences)
                expected = case["expected"]
                self.assertEqual(["".join(piece.text for piece in pieces) for pieces in sentences],
                                 [record["sentence"] for record in expected])
                finder = Mock(return_value=_findings(case["findings"]))

                self.assertEqual(freeform.read_line(sentences, finder, evidence, quotations=quotation_readings), tuple(
                    freeform.SentenceReading(
                        tuple(freeform.Finding(**found) for found in record["findings"]),
                        tuple(tuple(span) for span in record["shielded_spans"]),
                        nested_captions=tuple(tuple(span) for span in record.get("nested_captions", ())),
                        lone_names=record.get("lone_names", 0),
                        cut_citation=record.get("cut_citation", False),
                    )
                    for record in expected
                ))
                finder.assert_called_once_with(_finder_line(sentences))

    def test_supplied_passages_replace_each_sentences_tags(self) -> None:
        statute = "18 U.S.C. § 9999(a)"
        hits = _hits({
            "1": "The fictitious lantern register cites 18 U.S.C. § 9999(b).",
            "2": "The fictitious harbor had a wooden gate.",
        })
        evidence = freeform.build_citation_evidence((), read_user_details(""), hits=tuple((hit, ()) for hit in hits.values()))
        first = f"The fictitious rule cites {statute}."
        second = f" The fictitious rule cites {statute} [SRC:1]."
        reader = citation.TagReader(hits.values())
        sentences = ((citation.TextPiece(first),), reader.feed(second) + reader.finish())
        finder = Mock(return_value=())

        def expected(first_held: bool, second_held: bool) -> tuple[freeform.SentenceReading, ...]:
            return tuple(
                freeform.SentenceReading((freeform.Finding(
                    "exact_object", text.index(statute), text.index(statute) + len(statute), passes=held,
                ),))
                for text, held in ((first, first_held), (second, second_held))
            )

        self.assertEqual(freeform.read_line(sentences, finder, evidence, quotations=((), ())), expected(False, True))
        for numbers, held in (((1,), True), ((2,), False), ((), False), ((9,), False), ((2, 1), True)):
            with self.subTest(numbers=numbers):
                self.assertEqual(
                    freeform.read_line(sentences, finder, evidence, quotations=((), ()), passage_numbers=iter(numbers)),
                    expected(held, held),
                )

    def test_supplied_passages_do_not_hold_id_or_supra(self) -> None:
        identity, supra = "Id. at 250", "Lantern, supra, at 252"
        line = f"{identity}; {supra}."
        spans = ((0, len(identity)), (line.index(supra), line.index(supra) + len(supra)))
        findings = (
            CitationReading(*spans[0], "id", "case", "999 F.3d 246", "at 250"),
            CitationReading(*spans[1], "supra", "case", "999 F.3d 246", "at 252"),
        )
        hits = _hits({"1": f"The fictitious lantern register writes {line}"})
        evidence = freeform.build_citation_evidence(
            ((line, findings),), read_user_details(line), hits=tuple((hit, ()) for hit in hits.values()),
        )
        sentences = ((citation.TextPiece(line),),)
        expected = (freeform.SentenceReading(
            tuple(freeform.Finding("short_form", *span) for span in spans), spans,
        ),)
        finder = Mock(return_value=findings)
        self.assertEqual(freeform.read_line(sentences, finder, evidence, quotations=((),)), expected)
        self.assertEqual(
            freeform.read_line(sentences, finder, evidence, quotations=((),), passage_numbers=(1,)), expected,
        )

    def test_the_line_bound_includes_the_typed_lengths_of_tags(self) -> None:
        hits = _hits({})
        prefix = "Fictitious lantern [SRC:1]."
        tail = " Another fictitious sentence."
        at_limit = prefix + " " * (freeform.READ_CHAR_LIMIT - len(prefix) - len(tail)) + tail
        evidence = freeform.build_citation_evidence((), read_user_details(""))
        finder = Mock(return_value=())

        sentences = _sentences(at_limit, hits)
        self.assertEqual(freeform.read_line(sentences, finder, evidence, quotations=((), ())), (
            freeform.SentenceReading(), freeform.SentenceReading(),
        ))
        finder.assert_called_once_with(_finder_line(sentences))
        finder.reset_mock()

        too_long = _sentences(at_limit + " ", hits)
        self.assertEqual(freeform.read_line(too_long, finder, evidence, quotations=((), ())), (
            freeform.SentenceReading((freeform.Finding("unread", 0, len(prefix)),)),
            freeform.SentenceReading((freeform.Finding("unread", 0, len(at_limit) + 1 - len(prefix)),)),
        ))
        finder.assert_not_called()

    def test_a_raising_finder_holds_every_sentence_as_unread(self) -> None:
        first, second = "Fictitious Lantern failed.", " Fictitious Beacon stayed open."
        sentences = ((citation.TextPiece(first),), (citation.TextPiece(second),))
        evidence = freeform.build_citation_evidence((), read_user_details(""))
        diagnostic = "Fictitious citation diagnostic sentinel"
        finder = Mock(side_effect=ValueError(diagnostic))

        result = freeform.read_line(sentences, finder, evidence, quotations=((), ()))

        self.assertEqual(result, tuple(
            freeform.SentenceReading((freeform.Finding("unread", 0, len(text)),)) for text in (first, second)
        ))
        finder.assert_called_once_with(first + second)
        for text in (first, second, diagnostic):
            self.assertNotIn(text, repr(result))

    def test_a_citation_must_fit_inside_a_passed_quotation_and_clear_its_alterations(self) -> None:
        evidence = freeform.build_citation_evidence((), read_user_details(""))
        for text, passes in (
            ("“Fictitious Lantern at” 250.", False),
            ("“Fictitious Lantern at 250”.", True),
            ("“Fictitious [Lantern at 250]”.", False),
            ("“Fictitious Lantern [at 250]”.", False),
        ):
            with self.subTest(text=text):
                span = text.index("Lantern"), text.index("250") + len("250")
                finder = Mock(return_value=(CitationReading(*span, "reference", "case", None, "at 250"),))
                alterations = ((text.index("["), text.index("]") + 1),) if "[" in text else ()
                quotation = quotes.QuotationEntry(
                    1, 0, text.index("”") + 1, (1,), "passed", alteration_spans=alterations,
                )

                result = freeform.read_line(((citation.TextPiece(text),),), finder, evidence, quotations=((quotation,),))

                self.assertEqual(result, (freeform.SentenceReading(
                    (freeform.Finding("short_form", *span, passes=passes),), (span,),
                ),))

    def test_citation_evidence_and_readings_hide_user_and_answer_text_in_repr(self) -> None:
        cite = "999 WL 123456"
        question = f"Fictitious user citation sentinel {cite}."
        answer = f"Fictitious answer citation sentinel {cite}."
        start = question.index(cite)
        record = CitationReading(start, start + len(cite), "full", "case", cite, None)
        evidence = freeform.build_citation_evidence(((question, (record,)),), read_user_details(question))
        start = answer.index(cite)
        finder = Mock(return_value=(replace(record, start=start, end=start + len(cite)),))

        result = freeform.read_line(((citation.TextPiece(answer),),), finder, evidence, quotations=((),))

        self.assertTrue(result[0].findings[0].passes)
        for value in (evidence, result):
            for private in (question, question.casefold(), answer, cite, cite.casefold()):
                self.assertNotIn(private, repr(value))

    def test_freeform_imports_only_the_standard_library_and_shared_turn_readers(self) -> None:
        source = Path(freeform.__file__).read_text(encoding="utf-8")
        shared = {"citation", "details", "history", "kinds", "notice", "plan", "quotes"}
        allowed = {f"gideon.turn.{module}" for module in shared} | {
            "gideon.extraction.contract", "gideon.extraction.grammar",
        }
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                modules = [node.module or ""]
            else:
                continue
            for module in modules:
                with self.subTest(module=module):
                    self.assertTrue(module in allowed or module.partition(".")[0] in sys.stdlib_module_names)


class AuthorityNumbers(unittest.TestCase):
    """The free-citation check's comparison of section and rule numbers."""

    def test_keyed_numbers_follow_the_type_and_its_key(self) -> None:
        cases: tuple[tuple[str, ObjectType, freeform._AuthorityNumber], ...] = (
            ("18 U.S.C. § 3663A(b)", "statute", ("section", "3663a")),
            ("18 U.S.C. § 1234–56A", "statute", ("section", "1234-56a")),
            ("28 C.F.R. § 35.130(a)", "regulation", ("section", "35.130")),
            ("18 U.S.C. App. II, § 3(a)", "appendix_statute", ("section", "3")),
            ("Fed. R. Crim. P. 32.1(a)", "court_rule", ("rule", "32.1")),
            ("§ 2254 Rule 6(a)", "habeas_rule", ("rule", "6")),
            ("Sup. Ct. R. 14.1(a)", "scotus_rule", ("rule", "14")),
        )
        for text, kind, expected in cases:
            with self.subTest(text=text):
                objects = extract(text)
                obj, = objects
                self.assertEqual(obj.type, kind)
                self.assertIsNotNone(obj.key)
                self.assertEqual(freeform._authority_number(text, objects, 0), expected)
                for malformed in (None, "", "/example/", "/example/unexpected", "/example/s", "/example/rule"):
                    self.assertIsNone(freeform._authority_number(text, (replace(obj, key=malformed),), 0))
                wrong_segment = "s123" if kind in ("court_rule", "habeas_rule", "scotus_rule", "regulation") else "rule123"
                self.assertIsNone(freeform._authority_number(text, (replace(obj, key=f"/example/{wrong_segment}"),), 0))

    def test_other_object_types_hold_no_authority_number(self) -> None:
        for text, kind in (("U.S.S.G. § 2D1.1", "guideline"), ("No. 98-42", "docket")):
            with self.subTest(text=text):
                objects = extract(text)
                obj, = objects
                self.assertEqual(obj.type, kind)
                self.assertIsNone(freeform._authority_number(text, objects, 0))

    def test_range_end_and_cue_read_have_the_same_text_but_different_numbers(self) -> None:
        for dash in ("-", "–"):
            text = f"The fictitious register mentions §§ 2254{dash}2255 under 2255."
            with self.subTest(dash=dash):
                objects = extract(text)
                lower, upper, cue = objects
                self.assertEqual(upper.text, cue.text)
                self.assertEqual(tuple(freeform._authority_number(text, objects, i) for i in range(len(objects))), (
                    ("section", "2254"), ("section", "2255"), None,
                ))
                # A case span can exclude an object from the candidates, but its
                # place in the full extraction still identifies the range end.
                candidates = tuple(freeform._authority_candidates(text, (), ((lower.start, lower.end),)))
                self.assertEqual([candidate.exact for candidate in candidates], [upper, cue])
                self.assertEqual([candidate.number for candidate in candidates], [("section", "2255"), None])

    def test_quantity_guard_reads_all_joined_number_separators(self) -> None:
        for join in (", ", ", and ", ", or ", ", & ", " and ", " or ", " & ", " to ", " through ", "-", "–", "—", "‑"):
            for unit in (" months", "-month terms", "‑month terms"):
                text = f"18 U.S.C. §§ 922 and 924, 120{join}150{unit}"
                with self.subTest(join=join, unit=unit):
                    objects = extract(text)
                    self.assertEqual(objects[1].text, "924")
                    self.assertTrue(all(obj.type == "statute" and obj.key for obj in objects))
                    self.assertEqual(freeform._authority_number(text, objects, 0), ("section", "922"))
                    # A hyphenated end can leave the whole quantity outside the list; what the list holds holds no number.
                    self.assertTrue(unit != " months" or objects[2].text == "120")
                    self.assertEqual({freeform._authority_number(text, objects, index) for index in range(1, len(objects))}, {None})

    def test_a_number_running_on_through_an_unread_hyphen_holds_none(self) -> None:
        for text in (
            "18 U.S.C. §§ 922 and 924, 24‑month terms", "§ 24‑month terms", "§ 2000e‑5", "42 U.S.C. § 2000e‑5", "Rule 59‑month",
        ):
            with self.subTest(text=text):
                objects = extract(text)
                self.assertIsNone(freeform._authority_number(text, objects, len(objects) - 1))
        for text in ("42 U.S.C. § 2000e‑5(e)(1)", "§§ 2254(a)‑2255(b)"):
            with self.subTest(text=text):
                objects = extract(text)
                self.assertEqual([freeform._authority_number(text, objects, index) for index in range(len(objects))], [None, None])
        for text in ("§ 2254—years before the change", "28 U.S.C. § 2254 – years before the change"):
            with self.subTest(text=text):
                self.assertEqual(freeform._authority_number(text, extract(text), 0), ("section", "2254"))

    def test_quantity_guard_reads_beyond_the_line_limit_in_a_passage(self) -> None:
        prefix = "18 U.S.C. §§ 922 and 924"
        text = prefix + ", 120" * (freeform.READ_CHAR_LIMIT // len(", 120") + 1)
        for suffix, expected in ((" months", None), (" in the fictitious register", ("section", "924"))):
            passage = text + suffix
            with self.subTest(suffix=suffix):
                objects = extract(passage)
                self.assertEqual(objects[1].text, "924")
                self.assertEqual(freeform._authority_number(passage, objects, 1), expected)

    def test_eased_types_select_passage_families_and_leave_exact_matches_alone(self) -> None:
        hits = _hits({"1": "The fictitious log mentions 28 U.S.C. § 2254, Rule 59(e), and § 120 months."})
        sentences = _sentences("The fictitious pier cites Section 2254, Rule 59(b), and § 120 [SRC:1].", hits)
        cases: tuple[tuple[tuple[ObjectType, ...], set[freeform._AuthorityNumber], tuple[bool, ...]], ...] = (
            ((), set(), (False, False, True)),
            (("bare_section",), {("section", "2254")}, (True, False, True)),
            (("bare_rule",), {("rule", "59")}, (False, True, True)),
            (("bare_section", "bare_rule"), {("section", "2254"), ("rule", "59")}, (True, True, True)),
        )
        for eased_types, numbers, verdicts in cases:
            with self.subTest(eased_types=eased_types):
                evidence = freeform.build_citation_evidence(
                    (), read_user_details(""), hits=tuple((hit, ()) for hit in hits.values()), eased_types=eased_types,
                )
                self.assertEqual(evidence.passages[1].numbers, numbers)
                reading, = freeform.read_line(sentences, Mock(return_value=()), evidence, quotations=((),))
                self.assertEqual(tuple(found.passes for found in reading.findings), verdicts)

    def test_number_evidence_and_candidates_hide_the_number_in_repr(self) -> None:
        text = "The fictitious register mentions § 654321a."
        hits = _hits({"1": text})
        evidence = freeform.build_citation_evidence((), read_user_details(""), hits=tuple((hit, ()) for hit in hits.values()))
        candidate, = freeform._authority_candidates(text, (), ())
        self.assertEqual(evidence.passages[1].numbers, {("section", "654321a")})
        self.assertEqual(candidate.number, ("section", "654321a"))
        for value in (evidence.passages[1], candidate):
            self.assertNotIn("654321a", repr(value))


class SourceCitationSpans(unittest.TestCase):
    def assert_source_values(
        self, text: str, findings: tuple[CitationReading, ...], values: tuple[DetailValue, ...],
    ) -> None:
        hit, = _hits({"1": text}).values()
        evidence = freeform.build_citation_evidence(
            ((text, findings),), read_user_details(text), hits=((hit, ()),), passage_findings={hit.number: findings},
        ).detail_evidence
        self.assertEqual(evidence.passages[hit.number], frozenset(values))
        self.assertEqual(evidence.user_values, frozenset(values))

    def test_case_forms_widen_over_pages_and_stop_before_parentheticals_or_units(self) -> None:
        reporter = "999 F.3d 246"
        short = "Osprey, 999 F.3d at 290"
        identity = "Id. at 310"
        supra = "Osprey, supra, at 320"
        reference = "Osprey at 330"
        days = (NumberValue(Decimal(14), "day"),)
        years = (NumberValue(Decimal(10), "year"), NumberValue(Decimal(15), "year"))
        cases: tuple[tuple[CiteForm, str, str, str, str | None, tuple[DetailValue, ...]], ...] = (
            ("full", reporter, f"{reporter}, 398–400 (D. Del. 2097) and continued", f"{reporter}, 398–400", None,
             (NumberValue(Decimal(2097)), DateValue(year="2097"))),
            ("full", reporter, f"{reporter}, 398–400 for the fictitious rule", f"{reporter}, 398–400", None, ()),
            ("full", reporter, f"{reporter}, 14 days remained", reporter, None, days),
            ("full", reporter, f"{reporter}, 14 days remained", reporter, "14", days),
            ("full", reporter, f"{reporter}, 14days remained", reporter, "14", days),
            ("full", reporter, f"{reporter}, 14-day delay followed", reporter, "14", days),
            ("full", reporter, f"{reporter}, 398, 14 days remained", f"{reporter}, 398", None, days),
            ("full", reporter, f"{reporter}, 10–15 years remained", reporter, None, years),
            ("short", short, f"{short}–92", f"{short}–92", None, ()),
            ("id", identity, f"{identity}, 312", f"{identity}, 312", None, ()),
            ("supra", supra, f"{supra}–22", f"{supra}–22", None, ()),
            ("reference", reference, f"{reference}, 332", f"{reference}, 332", None, ()),
        )
        for form, typed, tail, excluded, reported_pin, values in cases:
            text = f"See {tail}."
            with self.subTest(text=text, reported_pin=reported_pin):
                start = text.index(typed)
                finding = CitationReading(start, start + len(typed), form, "case", None, reported_pin)
                self.assertEqual(freeform.citation_spans(text, (finding,)), ((start, start + len(excluded)),))
                self.assert_source_values(text, (finding,), values)

    def test_reads_name_and_pin_references_without_finder_findings(self) -> None:
        cite = "*Osprey* at 250–52"
        text = f"See {cite}; Monday at 5 and the fictitious lantern at 7 km."
        start = text.index(cite)
        self.assertEqual(freeform.citation_spans(text, ()), ((start, start + len(cite)),))
        self.assert_source_values(text, (), (NumberValue(Decimal(5)), NumberValue(Decimal(7), "kilometer")))

    def test_evidence_values_come_from_outside_citations_in_each_source(self) -> None:
        reporter, journal = "999 F.3d 246", "123 Fictional L. Rev. 456"
        passage = (
            f"See {reporter}, 398–400 (D. Del. 2097); Id. at 250; *Osprey* at 252; "
            "the fictitious permit under Rule 987 lasted fourteen days."
        )
        question = (
            f"See {reporter}, 31 months remained under Rule 876. "
            f"See also {journal} and *Osprey* at 253."
        )
        user_details = read_user_details(question)
        hit, other = _hits({"1": passage, "2": "The fictitious light flashed three times."}).values()
        case_forms: tuple[tuple[str, CiteForm], ...] = ((reporter, "full"), ("Id. at 250", "id"))
        user_cites: tuple[tuple[str, CiteKind, str | None], ...] = ((reporter, "case", "31"), (journal, "journal", None))
        passage_findings = tuple(
            CitationReading(passage.index(fragment), passage.index(fragment) + len(fragment), form, "case", None, None)
            for fragment, form in case_forms
        )
        user_findings = tuple(
            CitationReading(question.index(fragment), question.index(fragment) + len(fragment), "full", kind, None, pin)
            for fragment, kind, pin in user_cites
        )

        evidence = freeform.build_citation_evidence(
            ((question, user_findings),), user_details, hits=((hit, ()), (other, ())),
            passage_findings={hit.number: passage_findings},
        )

        self.assertEqual(evidence.detail_evidence.passages, {
            hit.number: frozenset({NumberValue(Decimal(2097)), DateValue(year="2097"), NumberValue(Decimal(14), "day")}),
            other.number: frozenset({NumberValue(Decimal(3))}),
        })
        self.assertEqual(evidence.detail_evidence.user_values, frozenset({NumberValue(Decimal(31), "month")}))
        self.assertEqual(evidence.user_details, replace(user_details, values=evidence.detail_evidence.user_values))
        self.assertIs(evidence.user_details.values, evidence.detail_evidence.user_values)

    def test_only_shown_record_fields_supply_values_and_folded_names(self) -> None:
        first = replace(
            fictitious_hit(), case_name="Fictitious  Beacon 417 v. Quay", court_form="11th Cir.",
            section_type="footnote", footnote_label="268", section_author="Unshown Judge 493",
            docket="No. 98-9187", reporter_cites=("999 F.3d 8237",), decided_date=date(2097, 4, 23),
            risk=citation.RiskSignal("negative", "pattern", "overruled", "none", "Unshown Fictitious 712", None, 2099),
        )
        second = replace(
            first, number=2, case_name=None, court_form=None, decided_date=None, risk=None,
            section_type="dissent", footnote_label="313", section_author="Rowan",
        )
        third = replace(
            second, number=3, section_type="footnote", footnote_label="291 " + "x" * citation.FOOTNOTE_LABEL_LIMIT,
        )
        fourth = replace(second, number=4, section_author="Judge Rowan 727")
        evidence = freeform.build_citation_evidence(
            (), read_user_details(""), hits=tuple((hit, ()) for hit in (first, second, third, fourth)),
        )

        self.assertEqual(evidence.detail_evidence.passages, {})
        records = evidence.detail_evidence.records
        self.assertEqual(records[1].values, {
            DateValue("2097", 4, 23), DateValue(year="2099"),
            *(NumberValue(Decimal(value)) for value in (417, 11, 268)),
        })
        self.assertEqual(records[1].names, {"fictitious beacon 417 v. quay", "11th cir."})
        self.assertEqual(records[2].values, frozenset())
        self.assertEqual(records[2].names, {"rowan"})
        self.assertEqual(records[3].values, frozenset())
        self.assertEqual(records[3].names, frozenset())
        self.assertEqual(citation.shown_section_attribution(fourth), (None, None))
        self.assertEqual(records[4].values, frozenset())
        self.assertEqual(records[4].names, frozenset())

    def test_record_facts_read_the_shown_footnote_label(self) -> None:
        base = replace(
            fictitious_hit(), case_name=None, court_form=None, decided_date=None,
            section_type="footnote", footnote_label="[268]",
        )
        stray = replace(base, number=2, footnote_label="[313")
        evidence = freeform.build_citation_evidence((), read_user_details(""), hits=((base, ()), (stray, ())))

        records = evidence.detail_evidence.records
        self.assertEqual(citation.shown_section_attribution(base), ("268", None))
        self.assertEqual(records[1].values, {NumberValue(Decimal(268))})
        self.assertEqual(citation.shown_section_attribution(stray), (None, None))
        self.assertEqual(records[2].values, frozenset())


try:
    importlib.import_module("eyecite")
    importlib.import_module("gideon.casecite.adapter")
except ImportError:
    EYECITE_AVAILABLE = False
else:
    EYECITE_AVAILABLE = True


@unittest.skipUnless(EYECITE_AVAILABLE, "eyecite and its adapter run only inside the pinned image")
class EyeciteFreeform(unittest.TestCase):
    def test_two_threads_match_the_serial_reading(self) -> None:
        # The service's loader silences the adapter's diagnostics before the import, as here.
        self.assertIsNotNone(load_case_adapter())
        from gideon.casecite.adapter import find_citations

        lines = (
            "[FICTIONAL TEST ANSWER] Lantern v. Beacon, 999 F.3d 246, 249 (6th Cir. 2097). "
            "Id. at 250. Lantern, 999 F.3d at 251. Lantern, supra, at 252.",
            "[FICTIONAL TEST ANSWER] Osprey v. Kestrel, 999 U.S. 310, 315 (2098). "
            "Osprey, 999 U.S. at 317.",
            "The fictitious moon-permit law appears at 18 U.S.C. § 9999(a)(1).",
            "The fictitious article Moon Permits appears at 999 Harv. L. Rev. 42, 47 (2099).",
        )

        def read(line: str) -> tuple[tuple[tuple[int, int], CiteForm, CiteKind, str | None, str | None], ...]:
            return tuple(
                ((found.start, found.end), found.form, found.kind, found.reporter_cite, found.pincite)
                for found in find_citations(line)
            )

        serial = tuple(read(line) for line in lines)
        self.assertLessEqual(
            {
                ("full", "case"),
                ("short", "case"),
                ("id", "case"),
                ("supra", "case"),
                ("full", "law"),
                ("full", "journal"),
            },
            {(form, kind) for reading in serial for _, form, kind, _, _ in reading},
        )

        start = Barrier(2, timeout=10)

        def read_repeatedly(line_order: range) -> None:
            start.wait()
            for iteration in range(200):
                for index in line_order:
                    self.assertEqual(read(lines[index]), serial[index], f"line {index + 1}, pass {iteration + 1}")

        with ThreadPoolExecutor(max_workers=2) as pool:
            forward = pool.submit(read_repeatedly, range(len(lines)))
            backward = pool.submit(read_repeatedly, range(len(lines) - 1, -1, -1))
            forward.result()
            backward.result()


@unittest.skipUnless(EYECITE_AVAILABLE, "eyecite and its adapter run only inside the pinned image")
class EyeciteFreeformFixture(unittest.TestCase):
    def test_recorded_findings_match_the_real_folding_finder(self) -> None:
        adapter = load_case_adapter()
        assert adapter is not None
        finder = folding_finder(adapter.finder)
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        for case in fixture["cases"]:
            with self.subTest(case=case["name"]):
                sentences = _sentences(case["line"], _hits(case.get("passages", {})))
                self.assertEqual(finder(_finder_line(sentences)), _findings(case["findings"]))
                for message in case["users"]:
                    self.assertEqual(finder(message["text"]), _findings(message["findings"]))

    def test_the_pre_stream_read_uses_the_real_folding_finder(self) -> None:
        adapter = load_case_adapter()
        assert adapter is not None
        cite = "999 F.3d 246"
        page_run = ", 250–52"
        spaced = cite.replace(" ", "   ")
        question = f"Did the fictitious lantern rule come from {spaced}{page_run}?"
        details = read_user_details(question)
        passage = "Quay v. Osprey, 999 F.3d 240 (6th Cir. 2097)."
        base = fictitious_hit()
        hit = replace(base, span=citation.CanonicalSpan(base.chunk_id, base.doc_id, 0, len(passage), passage))

        evidence = asyncio.run(read_citation_evidence(
            question, (), details, folding_finder(adapter.finder), hits=(hit,), extractor=adapter.extractor,
        ))

        self.assertEqual(evidence.user_forms, frozenset({(cite.casefold(), page_run)}))
        self.assertEqual(evidence.user_details, replace(details, values=evidence.detail_evidence.user_values))
        self.assertEqual(evidence.nested_cases, (freeform.NestedCase("quay v. osprey", "quay"),))
