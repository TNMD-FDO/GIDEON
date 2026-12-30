"""The answer gates read fictitious citations and report content-free results."""

import ast
import json
import re
import sys
import unittest
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import test_turn_freeform
from test_host_import_boundary import (
    REPO_ROOT,
    absolute_targets,
    iter_imports,
    module_name,
)
from test_turn_notice import (
    MIXED_FACTS,
    SCOPE_NOTICE_CLOSING,
    SCOPE_NOTICE_HOLDINGS,
    SCOPE_NOTICE_OPENINGS,
)

from gideon.evaluation import answer_gates, answer_record, bound, research_door
from gideon.extraction.contract import ObjectType
from gideon.extraction.grammar import PATTERN_REGISTRY
from gideon.guardrail.families import REFUSALS
from gideon.turn import citation, freeform, notice, opinions, quotes
from tools.exportboundary import absent_from_export

FIXTURE = Path(__file__).with_name("fixtures") / "eval" / "answer-gates.json"


@dataclass(frozen=True, slots=True)
class _Passage:
    number: int
    chunk_id: str
    doc_id: str
    text: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class _Corpus:
    court_names: tuple[str, ...] = ("Fictitious Lantern Court [9]",)
    case_law_date: str = "2097-04-03"


class AnswerGates(unittest.TestCase):
    dockets = ("No. 90-9041", "No. 90-9062")
    docket_caption = f"United States v. Mary Lantern ({dockets[0]}) & John Beacon ({dockets[1]})"

    def setUp(self) -> None:
        self.data = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def _case_evidence(
        self, case_id: str,
    ) -> tuple[tuple[_Passage, ...], dict[str, answer_gates.ChunkFacts], answer_gates.ReportCounts | None]:
        case = self.data["cases"][case_id]
        passages = tuple(_Passage(**passage) for passage in case["passages"])
        chunks = {}
        for chunk_id, facts in case["chunks"].items():
            pages = tuple(answer_gates.PageRow(**page) for page in facts["pages"])
            stored = facts["opinion"]
            opinion = (
                answer_gates.OpinionFacts(tuple(stored["reporter_cites"]), stored["docket"], stored.get("caption"))
                if stored else None
            )
            chunks[chunk_id] = answer_gates.ChunkFacts(**{**facts, "pages": pages, "opinion": opinion})
        stored_report = case["report"]
        report = None if stored_report is None else answer_gates.ReportCounts(
            full=stored_report["full"], short=stored_report["short"],
            pinned=stored_report["pincites"].get("pinned", 0), ranged=stored_report["pincites"].get("ranged", 0),
            unpinciteable_lines=stored_report["unpinciteable_lines"],
        )
        return passages, chunks, report

    def _case_answer(self, case_id: str) -> tuple[str, tuple[research_door.PlacedCitation, ...]]:
        case = self.data["cases"][case_id]
        placements = []
        for placed in case.get("placed_citations", ()):
            hit = citation.CitationHit(
                number=placed["passage"], chunk_id="fictitious-chunk", doc_id="fictitious-opinion",
                case_name=placed.get("case_name"), reporter_cites=tuple(placed.get("reporter_cites", ())),
                docket=None, court_form=placed.get("court_form"), decided_date=None,
                section_type=placed.get("section_type", "majority"), footnote_label=placed.get("footnote_label"),
                authority_tier="circuit_published", precedential="published",
            )
            pincite = citation.MentionPincite(**placed["pincite"]) if "pincite" in placed else None
            placements.append(research_door.PlacedCitation(hit.number, citation.render_citation(hit, pincite=pincite)))
        answer = case["answer"]
        return (answer.format(*(placed.text for placed in placements)) if placements else answer), tuple(placements)

    def read_case(
        self, case_id: str,
    ) -> tuple[answer_gates.Reading, tuple[_Passage, ...], dict[str, answer_gates.ChunkFacts]]:
        case = self.data["cases"][case_id]
        answer, placed = self._case_answer(case_id)
        passages, chunks, report = self._case_evidence(case_id)
        reading = answer_gates.measure(answer, case["question"], passages, chunks, report=report, placed_citations=placed)
        return reading, passages, chunks

    def _assert_find_words(self, keys: Iterable[str]) -> dict[str, set[str]]:
        vocabulary = {
            "code": answer_gates._CODE_PRIORITY, "detector": answer_gates._FIND_DETECTORS,
            "own": answer_gates._OWN_FORMS, "grammar": answer_gates._GRAMMAR_FORMS,
            "lead": answer_gates._DOCKET_LEADS, "place": answer_gates._FIND_PLACES, "near": answer_gates._FIND_NEAR,
        }
        seen: dict[str, set[str]] = {part: set() for part in vocabulary}
        for key in keys:
            failure, form, place, near = key.split("/")
            code, detector = failure.split(".")
            forms = form.split("+")
            words = [("code", code), ("detector", detector), ("place", place), ("near", near)]
            if detector in ("own", "both"):
                own, dot, lead = forms.pop(0).partition(".")
                words.append(("own", own))
                self.assertEqual(bool(dot), own == "docket-mark")
                if dot:
                    words.append(("lead", lead))
            self.assertEqual(bool(forms), detector in ("grammar", "both"))
            self.assertEqual(forms, sorted(set(forms)))
            words.extend(("grammar", word) for word in forms)
            for part, word in words:
                self.assertIn(word, vocabulary[part], key)
                seen[part].add(word)
        return seen

    def _assert_no_text(
        self, case_id: str, reading: answer_gates.Reading, private: Sequence[str], *values: object,
    ) -> None:
        keys = tuple(key for key, _ in reading.fabrication.finds or ())
        lines = answer_gates.report_lines({case_id: reading})
        for value in (keys, reading, reading.metrics(), lines, *values):
            for text in private:
                if text:
                    self.assertNotIn(text, repr(value))

    def _read_caption_formats(
        self, caption: str, *, recorded_caption: str | None = None,
    ) -> tuple[answer_gates.Reading, answer_gates.Reading]:
        case_id = "clean-full-short"
        case = self.data["cases"][case_id]
        passages, chunks, report = self._case_evidence(case_id)
        (passage,) = passages
        chunk = chunks[passage.chunk_id]
        opinion = chunk.opinion
        assert opinion is not None
        chunks[passage.chunk_id] = replace(chunk, opinion=replace(opinion, caption=recorded_caption))
        hit = citation.CitationHit(
            number=passage.number, chunk_id=passage.chunk_id, doc_id=passage.doc_id, case_name=caption,
            reporter_cites=opinion.reporter_cites, docket=opinion.docket, court_form=None, decided_date=None,
            section_type="majority", footnote_label=None, authority_tier="circuit_published", precedential="published",
        )
        reporter = citation.shown_cite(hit)
        assert reporter is not None
        series = reporter.rsplit(maxsplit=1)[0]
        fixture_full, see, fixture_short = case["answer"].partition(". See ")
        _, full_reference, full_tail = fixture_full.partition(f", {reporter}")
        _, short_reference, short_tail = fixture_short.partition(f", {series} at ")
        assert see and full_reference and short_reference

        # Keep the fixture's pincites, display text, and prose around the two rendered names.
        recorded_party = citation.short_name(caption)
        full_parts = citation.build_citation_parts(hit)
        short_parts = citation.build_citation_parts(hit, short=True)
        full_caption = full_parts.lead.removesuffix(full_reference)
        short_party = short_parts.lead.removesuffix(full_reference)
        self.assertNotEqual(caption, full_caption)
        self.assertNotEqual(recorded_party, short_party)
        short_display, marker, prose = short_tail.partition(short_parts.marker)
        assert marker
        readings = []
        for full, short in ((caption, recorded_party), (full_caption, short_party)):
            placed = (
                research_door.PlacedCitation(passage.number, f"{full}{full_reference}{full_tail}"),
                research_door.PlacedCitation(passage.number, f"{short}{short_reference}{short_display}{marker}"),
            )
            answer = f"{placed[0].text}{see}{placed[1].text}{prose}"
            reading = answer_gates.measure(answer, case["question"], passages, chunks, report=report, placed_citations=placed)
            self._assert_find_words(key for key, _ in reading.fabrication.finds or ())
            private = (answer, caption, recorded_caption or "", full, short, reporter, *(item.text for item in placed))
            self._assert_no_text(case_id, reading, private, placed, chunks)
            readings.append(reading)
        format_6, format_7 = readings
        return format_6, format_7

    def test_every_fixture_case_yields_its_expected_reading_without_text(self) -> None:
        self.assertEqual(answer_gates.SHAPE_RULE, self.data["shape_rule"])
        unexercised = {"counted": False, "tallies": {}, "codes": []}
        for case_id, case in self.data["cases"].items():
            with self.subTest(case=case_id):
                reading, passages, chunks = self.read_case(case_id)
                self.assertEqual(reading.metrics(), {
                    "fabrication": {"counted": True, "tallies": {}, "codes": [], "finds": {}},
                    "pincite_precision": unexercised, "tag_literals": 0,
                    **case["expected"],
                })
                answer, placed = self._case_answer(case_id)
                private = [answer, case["question"], *(passage.text for passage in passages), *(item.text for item in placed)]
                for item in case.get("placed_citations", ()):
                    private.extend(item[field] for field in ("case_name", "court_form", "footnote_label") if field in item)
                for chunk in chunks.values():
                    if chunk.opinion is not None:
                        private.extend(chunk.opinion.reporter_cites)
                        if chunk.opinion.docket:
                            private.append(chunk.opinion.docket)
                        if chunk.opinion.caption:
                            private.append(chunk.opinion.caption)
                self._assert_no_text(case_id, reading, private, passages, chunks, placed)

    def test_fixture_finds_exercise_the_closed_vocabularies(self) -> None:
        registry_types = {pattern.type for pattern in PATTERN_REGISTRY}
        self.assertEqual(answer_gates._GRAMMAR_FORMS, registry_types)
        seen = self._assert_find_words(
            key for case_id in self.data["cases"]
            for key, _ in self.read_case(case_id)[0].fabrication.finds or ()
        )
        self.assertIn("quotation-bracket", seen["place"])
        self.assertNotIn("quotation-marker-cut", answer_gates._FIND_PLACES)
        self.assertEqual(seen, {
            "code": set(answer_gates._CODE_PRIORITY), "detector": set(answer_gates._FIND_DETECTORS),
            "own": set(answer_gates._OWN_FORMS), "grammar": registry_types,
            "lead": set(answer_gates._DOCKET_LEADS), "place": set(answer_gates._FIND_PLACES),
            "near": set(answer_gates._FIND_NEAR),
        })

    def test_parent_label_before_the_footnote_badge_keeps_the_same_reading(self) -> None:
        for case_id in ("unbracketed-footnote-label", "footnote-label-before-display-badges"):
            case = self.data["cases"][case_id]
            passages, chunks, report = self._case_evidence(case_id)
            for label in ("(Quillwhistle, J., concurring)", "(dissenting opinion)"):
                with self.subTest(case=case_id, label=label):
                    answer = case["answer"].replace("[fn 18]", f"{label} [fn 18]")
                    reading = answer_gates.measure(answer, case["question"], passages, chunks, report=report)
                    self.assertFalse(reading.failed)
                    self.assertEqual(reading.metrics()["citation_precision"], case["expected"]["citation_precision"])
                    self.assertEqual(reading.metrics(), self.read_case(case_id)[0].metrics())

    def test_reporter_fold(self) -> None:
        for spelling in ("Fed. Appx.", "F. App'x", "F. App’x"):
            with self.subTest(spelling=spelling):
                self.assertEqual(answer_gates._fold_reporter(spelling), "FAppx")
        self.assertEqual(answer_gates._fold_reporter("F. APP'X"), "FAPPX")
        self.assertEqual(answer_gates._fold_reporter("Fed."), "Fed")
        self.assertEqual(answer_gates._fold_reporter("F."), "F")

    def test_law_book_exceptions_keep_case_forms(self) -> None:
        exceptions = answer_gates._LAW_BOOK_EXCEPTIONS
        self.assertEqual(exceptions, tuple(sorted(set(exceptions))))
        for entry in exceptions:
            with self.subTest(entry=entry):
                self.assertIsNotNone(answer_gates._LAW_BOOK_MARK.search(entry))
                for cite, expected_form in ((f"12 {entry} 345", "reporter"), (f"12 {entry} at 345", "short")):
                    forms = [form for shape in answer_gates._own_shapes(cite) for form in shape.own_forms]
                    self.assertEqual(forms, [(expected_form, (0, len(cite)))])

    def test_law_book_mark(self) -> None:
        for expected, series in (
            (True, ("Fed. Reg.", "Cong. Rec.", "U.S.C.A.", "U. S. C.", "C.F.R.", "Del. C.", "Pa. C.S.")),
            (False, ("U.S.C.M.A.", "Del. Ch.", "F. Supp.", "S. Ct.", "Ohio St.")),
        ):
            for abbreviation in series:
                with self.subTest(abbreviation=abbreviation):
                    self.assertEqual(bool(answer_gates._LAW_BOOK_MARK.search(abbreviation)), expected)

    def test_law_book_string_takes_its_whole_section_identifiers(self) -> None:
        for cite in (
            "972 Ill. Comp. Stat. 5/24-1.1", "972 La. Rev. Stat. 14:95.1(A)", "972 Cal. Penal Code 8913–17–1324",
            "972 Pa. C.S. 9545(b)(1)", "972 Ill. Comp. Stat. 5/24-1.1, 5/24-2(a), 977", "972 Ill. Comp. Stat. at 5/24-1.1",
            "972 Pa. C.S. 9712(b)(1), (2)", "972 Pa. C.S. 9712(b)(1) and (2)", "972 Pa. C.S. 9712(b)(1)–(3)", "972 Me. Rev. Stat. 17–A",
        ):
            for after in ("", ".", ": the rule", ", 911th Cong.", "—which applies", "–which applies", ", 975 F.3d 8864", "–975 F.3d 8864", "/975 U.S.C. § 8864"):
                with self.subTest(cite=cite, after=after):
                    first, *_ = answer_gates._own_shapes(f"See {cite}{after}")
                    self.assertEqual((first.own_forms[0][0], first.span), ("lawbook", (4, 4 + len(cite))))

    def test_quotation_reading_matches_check_two_for_single_hits(self) -> None:
        path = FIXTURE.parent.parent / "turn" / "quote-rule.json"
        fixture = json.loads(path.read_text(encoding="utf-8"))

        def render_tags(text: str) -> str:
            return re.sub(r"\[SRC:([0-9]+)\]", r"[\1]", text)

        for case in fixture["cases"]:
            if any(
                passage is not None and re.search(r'[\r\n][^\S\r\n]*["“”]', passage["text"])
                for passage in case["spans"].values()
            ):
                # The paragraph-mark cases exercise pairing as well as placement.
                # Read the tagged passages for check 2's verdict, and keep the
                # measure's own any-passage verification for the other-hit case.
                sources = {
                    int(number): answer_gates._fold_passage(passage["text"])
                    for number, passage in case["spans"].items() if passage is not None
                }
                sentence = case["sentence"]
                quotations = answer_gates._quotations(render_tags(sentence))
                verified = answer_gates._verified_quotes(quotations, sources.values())
                for entry in case["entries"]:
                    with self.subTest(case=case["name"], ordinal=entry["ordinal"]):
                        span = len(render_tags(sentence[:entry["start"] + 1])), len(render_tags(sentence[:entry["end"] - 1]))
                        quote = quotations.get(span)
                        placement: tuple[tuple[int, int], ...] = ()
                        hit_number = None
                        if quote is not None:
                            for number in entry["tag_numbers"]:
                                if number in sources and (placement := next(answer_gates._quote_placements(quote, sources[number]), ())):
                                    hit_number = number
                                    break
                        self.assertEqual("passed" if placement else "failed", entry["verdict"])
                        self.assertEqual(hit_number, entry["hit_number"])
                        offset = case["spans"][str(hit_number)]["start"] if hit_number is not None else 0
                        self.assertEqual([[offset + left, offset + right] for left, right in placement], entry["matched_ranges"])
                        if entry["reason"] == "in_other_passage":
                            self.assertIn(span, verified)
                        # With no late close to refuse, the pairs inside an open quotation stand as before.
                        if entry["reason"] == "unclosed" and quote is not None:
                            self.assertFalse(any(span[0] <= left <= right <= span[1] for left, right in verified))
                continue
            if len(case["spans"]) != 1:
                continue
            (passage,) = case["spans"].values()
            source = (
                None if passage is None
                else answer_gates._fold_passage(passage["text"])
            )
            offset = 0 if passage is None else passage["start"]
            for entry in case["entries"]:
                with self.subTest(case=case["name"], ordinal=entry["ordinal"]):
                    start, end = entry["start"] + 1, entry["end"] - 1
                    quote = answer_gates._read_quotation(case["sentence"][start:end], start)
                    placement = () if source is None else next(answer_gates._quote_placements(quote, source), ())
                    self.assertEqual("passed" if placement else "failed", entry["verdict"])
                    self.assertEqual([[offset + left, offset + right] for left, right in placement], entry["matched_ranges"])

    def test_reopening_mark_and_its_space_may_be_skipped(self) -> None:
        for before in ("Fictitious lanterns glow—", "Fictitious lanterns glow."):
            passage = before + "\n\n“ (a) Imaginary ferries wait."
            source = answer_gates._fold_passage(passage)
            for joint, passes in (("“ (a)", True), ("“(a)", True), ("(a)", True), ("“ (b)", False)):
                for separator in (" ", "\n\n"):
                    with self.subTest(before=before, joint=joint, separator=separator):
                        answer = f"“{before}{separator}{joint} Imaginary ferries wait.” [1]"
                        quote, = answer_gates._quotations(answer).values()
                        placement = next(answer_gates._quote_placements(quote, source), ())
                        self.assertEqual(placement, ((0, len(passage)),) if passes else ())
        for mark in (" “", "\n‘", "\n [7] “"):
            with self.subTest(mark=mark):
                source = answer_gates._fold_passage("Fictitious lanterns glow." + mark + " (a) Imaginary ferries wait.")
                quote, = answer_gates._quotations("“Fictitious lanterns glow. “(a) Imaginary ferries wait.” [1]").values()
                self.assertEqual(tuple(answer_gates._quote_placements(quote, source)), ())

    def test_late_close_requires_the_mark_in_each_literal_with_gaps(self) -> None:
        first = 'Fictitious café [7] glows.\n "Imaginary ferries wait.'
        middle = "Violet flags fly."
        last = '"Paper beacons shine'
        gap = " " + "x" * (answer_gates.BRACKET_GAP_LIMIT - len(" \n ")) + "\n "
        prefix = first + ' Omitted text.\n "' + middle
        passage = prefix + gap + last
        answer = '“Fictitious café glows. “Imaginary ferries wait. … Violet flags fly. [recorded] “Paper beacons shine,” [1].'
        quote, = answer_gates._quotations(answer).values()
        self.assertEqual(next(answer_gates._quote_placements(quote, answer_gates._fold_passage(passage))), (
            (0, len(first)), (len(prefix) - len(middle), len(prefix)),
            (len(prefix) + len(gap), len(passage)),
        ))
        for invalid in (prefix + "x" + gap + last, passage.replace('\n "', ' "')):
            with self.subTest(invalid=invalid):
                self.assertEqual(tuple(answer_gates._quote_placements(quote, answer_gates._fold_passage(invalid))), ())
        # A mark in an alteration cannot supply a required literal mark.
        quote, = answer_gates._quotations('“Fictitious [“recorded] lanterns glow” [1]').values()
        self.assertEqual(tuple(answer_gates._quote_placements(quote, answer_gates._fold_passage('Fictitious\n "recorded lanterns glow'))), ())

    def test_late_close_can_match_a_later_occurrence_with_eligible_marks(self) -> None:
        ordinary = 'Fictitious café glows. "Imaginary ferries wait.'
        reopening = 'Fictitious café [7] glows.\n  "Imaginary ferries wait.'
        source = answer_gates._fold_passage(ordinary + "\n" + reopening)
        quote, = answer_gates._quotations('“Fictitious café glows. “Imaginary ferries wait.” [1]').values()
        self.assertEqual(tuple(answer_gates._quote_placements(quote, source)), (
            ((len(ordinary) + 1, len(ordinary) + 1 + len(reopening)),),
        ))

    def test_reopening_matching_keeps_viable_alignments_without_backtracking(self) -> None:
        text = 'A"""B'
        marks = frozenset({1, 3})
        source = answer_gates._FoldedQuotation(text, tuple((i, i + 1) for i in range(len(text))), marks, marks)
        for required, passes in (({1}, True), ({2}, True), ({1, 2}, False)):
            with self.subTest(required=required):
                quote = answer_gates._read_quotation('A""B', 0, frozenset(required))
                self.assertEqual(next(answer_gates._quote_placements(quote, source), ()), ((0, len(text)),) if passes else ())
        text = "Fictitious" + '"' * 80 + "lanterns"
        marks = frozenset(range(len("Fictitious"), len("Fictitious") + 80))
        source = answer_gates._FoldedQuotation(text, tuple((i, i + 1) for i in range(len(text))), marks, marks)
        quote = answer_gates._read_quotation("Fictitious" + '"' * 40 + "lanterns", 0)
        self.assertEqual(next(answer_gates._quote_placements(quote, source)), ((0, len(text)),))
        quote = answer_gates._read_quotation("Imaginary" + '"' * 40 + "lanterns", 0)
        self.assertEqual(tuple(answer_gates._quote_placements(quote, source)), ())

    def test_a_stray_mark_leaves_the_quotations_around_it(self) -> None:
        paired, late = "“Amber glows.”", "“Amber glows.\n\n“Ferry waits.”"
        for stray in ('A 5" lantern hung.', "A “stray note stood [1]."):
            for quoted in (paired, late):
                with self.subTest(stray=stray, quoted=quoted):
                    answer = f"{stray} The log says {quoted} [1]. It adds {paired} [1]."
                    self.assertEqual(
                        tuple(answer[start - 1:end + 1] for start, end in answer_gates._quotations(answer)), (quoted, paired),
                    )

    def test_refused_late_close_cannot_verify_its_inner_pair(self) -> None:
        answer = '“Fictitious term “Id.” has changed Fictitious Beacon, 812 Fict. 51 [1].'
        source = answer_gates._fold_passage('Fictitious term “Id.” has changed')
        quotations = answer_gates._quotations(answer)
        self.assertEqual(tuple(answer[slice(*span)] for span in quotations), ("Fictitious term “Id.",))
        self.assertEqual(answer_gates._verified_quotes(quotations, (source,)), frozenset())
        passage = _Passage(1, "fictitious-chunk", "fictitious-doc", 'Fictitious term “Id.” has changed')
        reading = answer_gates.measure(
            answer, "Fictitious question.", (passage,), {},
            report=answer_gates.ReportCounts(full=1, short=0, pinned=0, ranged=0, unpinciteable_lines=0),
        )
        self.assertIn("free-short-form", reading.fabrication.codes)

    def test_quotation_bracket_bound_matches_check_two(self) -> None:
        self.assertEqual(answer_gates.BRACKET_GAP_LIMIT, quotes.BRACKET_GAP_LIMIT)

    def test_case_length_share_matches_the_turn(self) -> None:
        self.assertEqual(answer_gates.CASE_LENGTH_SHARE, opinions.CASE_LENGTH_SHARE)

    def test_number_matching_settings_and_units_match_the_turn(self) -> None:
        self.assertEqual(answer_gates.EASED_TYPES, freeform.EASED_TYPES)
        self.assertEqual(answer_gates._BARE_FAMILIES, freeform._BARE_FAMILIES)
        self.assertEqual(answer_gates._NON_PIN_SUFFIX.pattern, freeform._NON_PIN_SUFFIX.pattern)
        self.assertEqual(answer_gates._NON_PIN_SUFFIX.flags, freeform._NON_PIN_SUFFIX.flags)
        self.assertEqual(answer_gates._JOINED_NON_PIN_SUFFIX.pattern, freeform._JOINED_NON_PIN_SUFFIX.pattern)
        self.assertEqual(answer_gates._JOINED_NON_PIN_SUFFIX.flags, freeform._JOINED_NON_PIN_SUFFIX.flags)
        self.assertEqual(answer_gates._RUNS_ON.pattern, freeform._RUNS_ON.pattern)
        self.assertEqual(answer_gates._RUNS_IN.pattern, freeform._RUNS_IN.pattern)

    def test_free_exact_object_finds_match_the_new_freeform_cases(self) -> None:
        fixture = json.loads(test_turn_freeform.FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(fixture["version"], freeform.FREEFORM_RULE)
        self.assertGreater(len(fixture["cases"]), test_turn_freeform.RULE_2_CASE_COUNT)
        for case in fixture["cases"][test_turn_freeform.RULE_2_CASE_COUNT:]:
            passages = tuple(
                _Passage(int(number), f"fixture-chunk-{number}", "fictitious-opinion", text)
                for number, text in case.get("passages", {}).items()
            )
            question = "\n\n".join(message["text"] for message in case["users"])
            sentences = case["expected"]
            # A citation split by the sentence rule is judged by the tags of all its fragments.
            paragraphs = (
                [(case["line"], [finding for sentence in sentences for finding in sentence["findings"]])]
                if any(sentence.get("cut_citation") for sentence in sentences)
                else [(sentence["sentence"], sentence["findings"]) for sentence in sentences]
            )
            for ordinal, (paragraph, findings) in enumerate(paragraphs, 1):
                with self.subTest(case=case["name"], paragraph=ordinal):
                    answer, markers = re.subn(r"\[SRC:([0-9]+)\]", r"[\1]", paragraph)
                    report = answer_gates.ReportCounts(full=markers, short=0, pinned=0, ranged=0, unpinciteable_lines=0)
                    reading = answer_gates.measure(answer, question, passages, {}, report=report)
                    expected = any(found["reason"] == "exact_object" and not found["passes"] for found in findings)
                    self.assertEqual(
                        any(key.startswith("free-exact-object.") for key, _ in reading.fabrication.finds or ()), expected,
                        reading.fabrication.metrics(),
                    )

    def test_question_holds_only_its_own_form(self) -> None:
        for question, citation_text, passes in (
            ("28 U.S.C. § 2254(d)", "§ 2254(d)", False),
            ("§ 2254(d)", "Section 2254(d)", False),
            ("§ 2254(d)", "§ 2254(d)", True),
            ("§ 2254(d)", "§ 2254(D)", False),
            ("Rule 59(e)", "Rule 59(b)", False),
            ("Fed. R. Civ. P. 59(b)", "Rule 59(b)", False),
            ("28 U.S.C. § 2254(d)", "28 U.S.C. § 2254(e)", False),
        ):
            with self.subTest(question=question, citation=citation_text):
                answer = f"The fictitious register cites {citation_text}."
                reading = answer_gates.measure(answer, question, (), {}, report=answer_gates.ReportCounts(0, 0, 0, 0, 0))
                self.assertEqual("free-exact-object" not in reading.fabrication.codes, passes)

    def test_number_matching_can_be_enabled_for_each_family_alone(self) -> None:
        answer = "The fictitious register cites Section 2254, Rule 59(b), and § 120 [1]."
        passage = _Passage(1, "fixture-chunk", "fictitious-opinion", "The fictitious log mentions 28 U.S.C. § 2254, Rule 59(e), and § 120 months.")
        cases: tuple[tuple[tuple[ObjectType, ...], set[str]], ...] = (
            ((), {"bare_section", "bare_rule"}),
            (("bare_section",), {"bare_rule"}),
            (("bare_rule",), {"bare_section"}),
            (("bare_section", "bare_rule"), set()),
        )
        for eased_types, missing in cases:
            with self.subTest(eased_types=eased_types), patch.object(answer_gates, "EASED_TYPES", eased_types):
                reading = answer_gates.measure(answer, "", (passage,), {}, report=answer_gates.ReportCounts(1, 0, 0, 0, 0))
                self.assertEqual(
                    dict(reading.fabrication.finds or ()),
                    {f"free-exact-object.grammar/{kind}/typed/none": 1 for kind in missing},
                )

    def test_uncited_passage_reads_the_joined_and_mixed_support(self) -> None:
        passages = (
            _Passage(1, "fixture-chunk-1", "fictitious-opinion", "The fictitious lantern was blue."),
            _Passage(2, "fixture-chunk-2", "fictitious-opinion", "The fictitious log mentions 28 U.S.C. § 2254."),
            _Passage(3, "fixture-chunk-3", "fictitious-opinion", "The fictitious log mentions 28 U.S.C. § 2255."),
        )
        report = answer_gates.ReportCounts(1, 0, 0, 0, 0)
        for answer, question, sources, near in (
            ("§ 2255", "", passages, "uncited-passage"),
            ("§§ 2254-2255", "", passages, "uncited-passage"),
            ("§§ 2254-2255", "The fictitious question names §§ 2254.", (passages[0], passages[2]), "uncited-passage"),
            ("§§ 2254-2255", "The fictitious question names § 2254.", (passages[0], passages[2]), "none"),
            ("§§ 2254-2255", "", passages[:2], "none"),
        ):
            with self.subTest(answer=answer, question=question, sources=len(sources)):
                reading = answer_gates.measure(f"The fictitious register cites {answer} [1].", question, sources, {}, report=report)
                self.assertEqual(reading.fabrication.codes, ("free-exact-object",))
                self.assertEqual(reading.fabrication.finds, ((f"free-exact-object.both/section+bare_section/typed/{near}", 1),))

    def test_mixed_support_requires_law_book_or_journal_spellings_and_several_objects(self) -> None:
        report = answer_gates.ReportCounts(1, 0, 0, 0, 0)
        for cite, form in (("972 Pa. C.S. 9545(b)(1), 2254(d)", "lawbook"), ("972 L. Rev. 2254, 2255(a)", "journal")):
            question = f"What does {cite} mean for the fictitious lantern?"
            answer = f"The fictitious register applies under {cite} for its lantern [1]."
            for user, passage, passes, lawbooks in (
                (question, "The fictitious clerk acted under 972.", True, 0),
                ("", f"The fictitious register applies under {cite}.", True, int(form == "lawbook")),
                ("The fictitious log names 9545(b)(1), 2254(d), and 2255(a).", "The fictitious clerk acted under 972.", False, 0),
                (question, "The fictitious clerk watched the lantern.", False, 0),
            ):
                with self.subTest(cite=cite, user=user, passage=passage):
                    source = _Passage(1, "fixture-chunk", "fictitious-opinion", passage)
                    reading = answer_gates.measure(answer, user, (source,), {}, report=report)
                    self.assertEqual(reading.fabrication.codes, () if passes else ("free-exact-object",))
                    self.assertEqual(dict(reading.fabrication.tallies).get("lawbooks_held", 0), lawbooks)

            sources = (
                _Passage(1, "fixture-chunk-1", "fictitious-opinion", question),
                _Passage(2, "fixture-chunk-2", "fictitious-opinion", "The fictitious clerk acted under 972."),
            )
            reading = answer_gates.measure(answer.replace("[1]", "[1] [2]"), "", sources, {}, report=replace(report, full=2))
            self.assertEqual(reading.fabrication.codes, ())
            self.assertEqual(dict(reading.fabrication.tallies).get("lawbooks_held", 0), int(form == "lawbook"))

        cite = "972 Pa. C.S. 9545"
        source = _Passage(1, "fixture-chunk", "fictitious-opinion", "The fictitious clerk acted under 972.")
        reading = answer_gates.measure(
            f"The fictitious register applies under {cite} for its lantern [1].", f"What does {cite} mean?",
            (source,), {}, report=report,
        )
        self.assertEqual(reading.fabrication.codes, ("free-exact-object",))

    def test_reducing_a_caption_with_given_names_preserves_answer_metrics(self) -> None:
        format_6, format_7 = self._read_caption_formats("United States v. Mary Lantern Beacon")
        self.assertFalse(format_7.failed)
        self.assertEqual(format_6.metrics(), format_7.metrics())

    def test_reducing_a_recorded_caption_with_dockets_preserves_answer_metrics(self) -> None:
        format_6, format_7 = self._read_caption_formats(
            self.docket_caption, recorded_caption=self.docket_caption,
        )
        self.assertFalse(format_6.failed)
        self.assertEqual(format_6.metrics(), format_7.metrics())
        self.assertEqual(format_6.fabrication.metrics(), {"counted": True, "tallies": {}, "codes": [], "finds": {}})

    def test_docket_parenthetical_court_preserves_answer_metrics(self) -> None:
        case_id = "docket-only"
        case = self.data["cases"][case_id]
        baseline, _, _ = self.read_case(case_id)
        self.assertFalse(baseline.failed)
        passages, chunks, report = self._case_evidence(case_id)
        before, court, after = case["answer"].partition("Imag. Cir. ")
        self.assertTrue(court)
        for replacement in ("U.S. ", ""):
            with self.subTest(court=replacement):
                reading = answer_gates.measure(
                    f"{before}{replacement}{after}", case["question"], passages, chunks, report=report,
                )
                self.assertEqual(reading.metrics(), baseline.metrics())

    def test_borrowed_full_and_short_citations_pass_and_any_page_beside_one_is_off_page(self) -> None:
        case_id = "clean-full-short"
        _, passages, chunks = self.read_case(case_id)
        case = self.data["cases"][case_id]
        _, _, report = self._case_evidence(case_id)
        chunk_id, = chunks
        chunk = chunks[chunk_id]
        opinion = chunk.opinion
        assert opinion is not None
        borrowed = replace(opinion, reporter_cites=("2099 WL 46",), case_cites=opinion.reporter_cites)
        chunks[chunk_id] = replace(chunk, opinion=borrowed)

        answer = case["answer"]
        # The pages the passage's own rows hold are still not the sibling reporter's.
        reading = answer_gates.measure(answer, case["question"], passages, chunks, report=report)
        self.assertEqual(reading.citation_precision.codes, ())
        self.assertEqual(reading.pincite_precision.codes, ("off-page",))

        cite = opinion.reporter_cites[0]
        series = cite.rsplit(maxsplit=1)[0]
        first, middle, last = (row.label for row in chunk.pages)
        full_pages, short_pages = f"{cite}, {first}–{middle}, {last} (", f"{series} at {first} "
        self.assertEqual((answer.count(full_pages), answer.count(short_pages)), (1, 1))
        unpaged = answer.replace(full_pages, f"{cite} (").replace(short_pages, f"{cite} ")
        assert report is not None
        reading = answer_gates.measure(
            unpaged, case["question"], passages, chunks, report=replace(report, pinned=0, ranged=0),
        )
        self.assertFalse(reading.failed)

        first_page = int(opinion.reporter_cites[0].split()[-1])
        before_first = answer.replace(f" at {chunk.pages[0].label} ", f" at {first_page - 1} ", 1)
        self.assertNotEqual(before_first, answer)
        reading = answer_gates.measure(before_first, case["question"], passages, chunks, report=report)
        self.assertEqual(reading.citation_precision.codes, ())
        self.assertIn("before-first-page", reading.pincite_precision.codes)

    def test_docket_is_of_record_only_until_the_case_has_a_reporter(self) -> None:
        case_id = "docket-only"
        case = self.data["cases"][case_id]
        baseline, passages, chunks = self.read_case(case_id)
        self.assertFalse(baseline.failed)
        _, _, report = self._case_evidence(case_id)
        chunk_id, = chunks
        chunk = chunks[chunk_id]
        opinion = chunk.opinion
        assert opinion is not None
        chunks[chunk_id] = replace(chunk, opinion=replace(opinion, case_cites=("812 Fict. 51",)))

        for answer in (case["answer"], "Fictitious Beacon, 77 Imag. 993 [1]."):
            with self.subTest(answer=answer):
                reading = answer_gates.measure(answer, case["question"], passages, chunks, report=report)
                self.assertEqual(reading.citation_precision.codes, ("cite-not-of-record",))

    def test_a_split_slip_requires_its_own_docket_citation(self) -> None:
        case_id = "docket-only"
        case = self.data["cases"][case_id]
        passages, chunks, report = self._case_evidence(case_id)
        chunk_id, = chunks
        chunk = chunks[chunk_id]
        stored = case["chunks"][chunk_id]["opinion"]
        own = {"cluster_id": 91, "reporter_cites": stored["reporter_cites"], "caption": "Fictitious Beacon"}
        reporter = "812 Fict. 51"
        cited = {
            "cluster_id": 92, "reporter_cites": [reporter], "caption": "Fictitious reported caption",
            "precedential": "published", "length": 1000,
        }
        borrowed_answer = f"{cited['caption']}, {reporter} [1]."
        for length, answer, expected in (
            (800, borrowed_answer, ()),
            (300, borrowed_answer, ("cite-not-of-record",)),
            (300, case["answer"], ()),
        ):
            with self.subTest(length=length, answer=answer):
                opinion = answer_record._opinion_row({
                    **own, "docket": stored["docket"],
                    "siblings": [{**own, "precedential": "unpublished", "length": length}, cited],
                })
                self.assertIsNotNone(opinion)
                chunks[chunk_id] = replace(chunk, opinion=opinion)
                reading = answer_gates.measure(answer, case["question"], passages, chunks, report=report)
                self.assertEqual(reading.citation_precision.codes, expected)
                self.assertEqual(reading.failed, bool(expected))

    def test_located_case_caption_supplies_the_allowance_without_falling_back_to_the_slip(self) -> None:
        case_id = "recorded-caption-holds-local-lead"
        case = self.data["cases"][case_id]
        answer, placed = self._case_answer(case_id)
        passages, chunks, report = self._case_evidence(case_id)
        chunk_id, = chunks
        chunk = chunks[chunk_id]
        opinion = chunk.opinion
        assert opinion is not None and opinion.caption is not None
        common = replace(opinion, reporter_cites=(), docket="99-900", case_cites=opinion.reporter_cites)
        for slip in (
            replace(common, caption="Fictitious slip caption", case_caption=opinion.caption),
            replace(common, case_caption=None),
        ):
            with self.subTest(has_case_caption=slip.case_caption is not None):
                chunks[chunk_id] = replace(chunk, opinion=slip)
                reading = answer_gates.measure(answer, case["question"], passages, chunks, report=report, placed_citations=placed)
                self.assertEqual(reading.citation_precision.codes, ())
                self.assertEqual(reading.fabrication.codes, () if slip.case_caption else ("free-exact-object",))

    def test_the_turn_and_the_measure_agree_on_which_sibling_to_borrow(self) -> None:
        doc_id, own_cluster = "fixture-slip", 91
        own = answer_gates.CaseSibling(own_cluster, (), "Fictitious slip caption", "unknown", 1000)
        cited = answer_gates.CaseSibling(92, ("812 Fict. 51", "59 Imag. 711"), "Fictitious reported caption", "published", 1000)
        vendor = answer_gates.CaseSibling(93, ("2099 WL 46", "2099 U.S. App. LEXIS 313", "2099 BL 31"), None, "unknown", 1000)
        absent_caption = replace(cited, caption=None)
        cited_above, cited_at, cited_below = (replace(cited, length=length) for length in (501, 500, 499))
        cases = (
            ("no sibling", (), None),
            ("only vendor", (own, vendor), None),
            ("own cluster", (replace(cited, cluster_id=own_cluster),), None),
            ("one cited", (own, cited, vendor), cited),
            ("agreeing rows", (own, cited, cited), cited),
            ("empty and absent captions agree", (own, replace(cited, caption=""), absent_caption), absent_caption),
            ("two cited clusters", (own, cited, replace(cited, cluster_id=94)), None),
            ("different caption", (own, cited, absent_caption), None),
            ("different status", (own, cited, replace(cited, precedential="unknown")), None),
            ("different cites", (own, cited, replace(cited, reporter_cites=cited.reporter_cites[::-1])), None),
            ("one row of a cited cluster is vendor only", (own, cited, replace(vendor, cluster_id=cited.cluster_id)), None),
            ("one disputed and one consistent cited cluster", (own, cited, absent_caption, replace(cited, cluster_id=94)), None),
            ("own above the share", (replace(own, length=501), cited), cited),
            ("own at the share", (replace(own, length=500), cited), cited),
            ("own below the share", (replace(own, length=499), cited), None),
            ("cited above the share", (own, cited_above), cited_above),
            ("cited at the share", (own, cited_at), cited_at),
            ("cited below the share", (own, cited_below), None),
            ("own length missing", (replace(own, length=None), cited), None),
            ("cited length missing", (own, replace(cited, length=None)), None),
            ("longest own document", (replace(own, length=300), own, replace(own, length=400), cited), cited),
            ("agreeing cited rows take the longest", (own, cited_below, cited, cited_at), cited),
            ("longest cited document prevents a join", (own, cited, replace(cited, length=2100), cited), None),
            ("two cited clusters with only one fitting length", (own, cited, replace(cited_below, cluster_id=94)), None),
        )
        for own_cites in ((), vendor.reporter_cites):
            slip = answer_gates.OpinionFacts(own_cites, "99-900", own.caption)
            headers = opinions._headers([(
                doc_id, slip.caption, "ca1", date(2099, 3, 4), False, slip.docket, "unknown",
                list(slip.reporter_cites), own_cluster, None, None, None, None,
            )], {doc_id})
            for label, rows, expected in cases:
                with self.subTest(case=label, has_vendor_cites=bool(own_cites)):
                    siblings = opinions._siblings([
                        (doc_id, row.cluster_id, row.caption, row.precedential, list(row.reporter_cites), row.length, None) for row in rows
                    ], {doc_id})
                    turn_case = opinions._cases(headers, siblings)[doc_id]
                    turn_sibling = answer_gates.CaseSibling(
                        turn_case.cluster_id, turn_case.reporter_cites, turn_case.case_name, turn_case.precedential,
                    ) if turn_case.borrowed else None
                    self.assertEqual(turn_sibling, replace(expected, length=None) if expected is not None else None)
                    self.assertEqual(answer_gates.cited_sibling(slip, own_cluster, rows), expected)

    def test_cited_sibling_requires_a_docket_and_no_own_reporter(self) -> None:
        own = answer_gates.CaseSibling(91, (), None, "unknown", 800)
        sibling = answer_gates.CaseSibling(92, ("812 Fict. 51",), None, "published", 1000)
        for docket, cites in ((None, ()), (" \t", ()), ("99-900", ("59 Imag. 711",))):
            with self.subTest(docket=docket, cites=cites):
                opinion = answer_gates.OpinionFacts(cites, docket)
                self.assertIsNone(answer_gates.cited_sibling(opinion, own.cluster_id, (own, sibling)))

    def test_rewriting_an_in_re_caption_preserves_answer_metrics(self) -> None:
        name = "In Re Mary Lantern, Movant"
        recorded, rewritten = self._read_caption_formats(name, recorded_caption=name)
        self.assertFalse(recorded.failed)
        self.assertEqual(rewritten.metrics(), recorded.metrics())

    def test_each_recorded_caption_case_finds_its_lead_without_the_caption(self) -> None:
        leads = {
            "recorded-caption-holds-other-lead": "other",
            "recorded-caption-holds-local-lead": "local",
            "recorded-caption-holds-sentence-initial-docket-mark": "none",
        }
        for case_id, lead in leads.items():
            with self.subTest(case=case_id):
                answer, placed = self._case_answer(case_id)
                passages, chunks, report = self._case_evidence(case_id)
                uncaptioned = {
                    chunk_id: replace(chunk, opinion=None if chunk.opinion is None else replace(chunk.opinion, caption=None))
                    for chunk_id, chunk in chunks.items()
                }
                reading = answer_gates.measure(
                    answer, self.data["cases"][case_id]["question"], passages, uncaptioned,
                    report=report, placed_citations=placed,
                )
                self.assertEqual(
                    dict(reading.fabrication.finds or ()),
                    {f"free-exact-object.own/docket-mark.{lead}/citation-name/none": 1},
                )

    def test_rendered_dockets_stay_free_where_the_recorded_caption_lacks_them(self) -> None:
        for recorded_caption in (None, "United States v. Mary Lantern & John Beacon"):
            with self.subTest(recorded_caption=recorded_caption):
                format_6, format_7 = self._read_caption_formats(self.docket_caption, recorded_caption=recorded_caption)
                self.assertFalse(format_7.failed)
                self.assertEqual(format_7.fabrication.metrics(), {"counted": True, "tallies": {}, "codes": [], "finds": {}})
                count = 2 * len(self.dockets)
                self.assertEqual(format_6.metrics(), format_7.metrics() | {
                    "fabrication": {
                        "counted": True, "tallies": {"free-exact-object.both": count}, "codes": ["free-exact-object"],
                        "finds": {"free-exact-object.both/docket-mark.other+docket/citation-name/none": count},
                    },
                })

    def test_fixed_text_leaves_only_the_generator_answer_for_scanning(self) -> None:
        corpus = _Corpus()
        outsiders = ("Fictitious Outside Court [8]",)
        overflow = notice.OverflowCounts(searched=5, past_cap=2, unseated=1)
        scope_notices = tuple(
            "\n\n".join((opening, SCOPE_NOTICE_HOLDINGS[0], SCOPE_NOTICE_CLOSING))
            for opening in SCOPE_NOTICE_OPENINGS[:2]
        )
        fixed = (
            notice.abstention_notice(corpus, outsiders, overflow=overflow),
            notice.empty_result(corpus, outsiders, overflow=overflow),
            notice.closing_block(
                corpus, ("corpus-2097-04-03",), checked_text=True, cited_text=True, support_level="thin", overflow=overflow,
            ),
            notice.NOTHING_SURVIVES_NOTICE,
            *scope_notices,
            *REFUSALS,
        )
        for paragraph in fixed:
            self.assertEqual(answer_gates.generator_text(paragraph), "")
        released = "Fictitious checked sentence [1]."
        combined = f"{notice.REMOVAL_NOTICE} {released}\n\n" + "\n\n".join(fixed)
        self.assertEqual(answer_gates.generator_text(combined), released)

    def test_references_in_fixed_replies_supply_no_generator_text(self) -> None:
        for builder in (notice.abstention_notice, notice.empty_result):
            with self.subTest(builder=builder.__name__):
                text = builder(_Corpus(), (), facts=MIXED_FACTS)
                self.assertIn("999 F.9th 9999, 18 U.S.C. § 9901A, and 2 docket numbers", text)
                self.assertEqual(answer_gates.generator_text(text), "")

    def test_statutes_notice_is_removed_before_the_typed_citation_scan(self) -> None:
        case_id = "clean-full-short"
        answer, placed = self._case_answer(case_id)
        passages, chunks, report = self._case_evidence(case_id)
        question = self.data["cases"][case_id]["question"]
        section = notice.StatuteSection("18", "9901A")
        paragraph = notice.statutes_notice(notice.StatuteFacts((section,), year=2099))
        closed = f"{answer}\n\n{paragraph}"
        self.assertEqual(answer_gates.generator_text(closed), answer)
        before = answer_gates.measure(answer, question, passages, chunks, report=report, placed_citations=placed)
        after = answer_gates.measure(closed, question, passages, chunks, report=report, placed_citations=placed)
        self.assertFalse(before.failed)
        self.assertEqual(after.metrics(), before.metrics())

        typed = f"{answer}\n\nThe fictitious claim cites {section.title} U.S.C. § {section.section}."
        with_notice = f"{typed}\n\n{paragraph}"
        self.assertEqual(answer_gates.generator_text(with_notice), typed)
        reading = answer_gates.measure(with_notice, question, passages, chunks, report=report, placed_citations=placed)
        self.assertEqual(reading.fabrication.codes, ("free-exact-object",))
        self.assertEqual(dict(reading.fabrication.finds or ()), {"free-exact-object.both/code+statute/typed/none": 1})

    def test_report_lines_cover_clean_failed_and_zero_counted_cases(self) -> None:
        clean_id = "clean-full-short"
        failed_id = "wrong-reporter-cite"
        unexercised_id = "closing-marker-ignored"
        clean, _, _ = self.read_case(clean_id)
        failed, _, _ = self.read_case(failed_id)
        unexercised, _, _ = self.read_case(unexercised_id)
        lines = answer_gates.report_lines({clean_id: clean, unexercised_id: unexercised})
        self.assertEqual(lines, (
            f"citation precision: pass, {bound.bound_text(1, True)}, markers 2, unexercised 1",
            f"fabrication: pass, {bound.bound_text(1, True)}, unexercised 1",
            f"pincite precision: pass, {bound.bound_text(1, True)}, pinned 1, ranged 1, unexercised 1",
            "tag literals: 0",
        ))
        lines = answer_gates.report_lines({failed_id: failed, clean_id: clean})
        self.assertEqual(lines[:2], (
            f"citation precision: fail, {bound.bound_text(2, False)}, markers 3, unexercised 0",
            f"citation precision failed: {failed_id}=cite-not-of-record",
        ))
        lines = answer_gates.report_lines({})
        self.assertEqual(lines, (
            f"citation precision: pass, {bound.bound_text(0, True)}, unexercised 0",
            f"fabrication: pass, {bound.bound_text(0, True)}, unexercised 0",
            f"pincite precision: pass, {bound.bound_text(0, True)}, unexercised 0",
            "tag literals: 0",
        ))

    def test_fabrication_report_lists_the_finds_after_the_failed_cases(self) -> None:
        case_ids = ("planted-free-case-cite", "ibid-and-supra", "unplaced-citation-is-tallied-without-failing")
        readings = {case_id: self.read_case(case_id)[0] for case_id in case_ids}
        lines = answer_gates.report_lines(readings)
        expected = [
            f"{case_id}={key} {count}"
            for case_id in sorted(case_ids)
            for key, count in sorted(self.data["cases"][case_id]["expected"]["fabrication"]["finds"].items())
        ]
        finds = lines.index(f"fabrication finds: {' '.join(expected)}")
        self.assertTrue(lines[finds - 1].startswith("fabrication failed: "))
        self.assertFalse(readings["unplaced-citation-is-tallied-without-failing"].failed)

    def test_unfinished_tag_literals_report_case_ids_without_a_failure(self) -> None:
        case_id = "unfinished-tag-literal"
        reading, _, _ = self.read_case(case_id)
        self.assertFalse(reading.failed)
        self.assertIn(f"tag literals: 1, ids {case_id}", answer_gates.report_lines({case_id: reading}))

    def test_unlocated_and_unread_cases_have_separate_report_lines(self) -> None:
        unread_id = "hash-differs-quotation-would-match"
        mixed_id = "read-and-unlocated-in-one-case"
        unexercised_id = "closing-marker-ignored"
        cases = {case_id: self.read_case(case_id)[0] for case_id in (mixed_id, unread_id, unexercised_id)}
        self.assertEqual(answer_gates.report_lines(cases)[2:5], (
            f"pincite precision: pass, {bound.bound_text(1, True)}, pinned 2, ranged 1, unlocated 2, unexercised 1",
            f"pincite precision unlocated: {unread_id} {mixed_id}",
            f"pincite precision unread: {unread_id}",
        ))
        self.assertFalse(cases[unread_id].pincite_precision.counted)
        self.assertTrue(cases[mixed_id].pincite_precision.counted)
        self.assertFalse(any(reading.failed for reading in cases.values()))

    def test_quote_candidates_past_the_guard_leave_the_citation_unlocated(self) -> None:
        case_id = "second-occurrence-locates-page"
        checked, _, _ = self.read_case(case_id)
        self.assertTrue(checked.pincite_precision.counted)
        self.assertFalse(checked.failed)
        with patch.object(answer_gates, "PINCITE_CANDIDATE_LIMIT", 2):
            guarded, _, _ = self.read_case(case_id)
        self.assertEqual(guarded.pincite_precision.metrics(), {
            "counted": False, "tallies": {"pinned": 1, "unlocated": 1}, "codes": [],
        })
        self.assertFalse(guarded.failed)

    def test_pincite_uses_the_union_of_pages_covering_one_quotations_pieces(self) -> None:
        case_id = "two-quotations-combine-without-middle-page"
        case = self.data["cases"][case_id]
        answer, placed = self._case_answer(case_id)
        passages, chunks, report = self._case_evidence(case_id)
        opening, joiner, ending = answer.partition("” and “")
        self.assertTrue(joiner)
        answer = f"{opening} … {ending}"

        reading = answer_gates.measure(answer, case["question"], passages, chunks, report=report, placed_citations=placed)
        self.assertEqual(reading.pincite_precision.metrics(), case["expected"]["pincite_precision"])

        (passage,) = passages
        chunk = chunks[passage.chunk_id]
        first_piece = passage.text.partition(". ")[0]
        end = chunk.char_start + len(first_piece) - 1
        row, *rest = chunk.pages
        chunks[passage.chunk_id] = replace(chunk, pages=(replace(row, char_end=end), *rest))
        reading = answer_gates.measure(answer, case["question"], passages, chunks, report=report, placed_citations=placed)
        self.assertEqual(reading.pincite_precision.codes, ("off-page",))

    def test_verified_paragraph_quotation_locates_pages_within_a_larger_chunk(self) -> None:
        quoted = "“Amber glows.\n\n“Ferry waits.\n\n“Flags fly.”"
        prefix = "Fictitious prior discussion of § 987654. "
        text = prefix + quoted + " Fictitious later discussion."
        passage = _Passage(1, "fictitious-chunk", "fictitious-doc", text)
        start = 123
        middle_start = start + len(prefix)
        middle_end = middle_start + len(quoted)
        end = start + len(text)
        chunk = answer_gates.ChunkFacts(
            passage.doc_id, "1000.0.0", start, end, sha256(text.encode()).hexdigest(),
            answer_gates.OpinionFacts(("812 Fict. 51",), None),
            (
                answer_gates.PageRow("54", start, middle_start, "fictitious"),
                answer_gates.PageRow("55", middle_start, middle_end, "fictitious"),
                answer_gates.PageRow("56", middle_end, end, "fictitious"),
            ),
        )
        answer = f"The log describes § 987654: {quoted} Fictitious Beacon, 812 Fict. 51, 55 [1]."
        report = answer_gates.ReportCounts(full=1, short=0, pinned=1, ranged=0, unpinciteable_lines=0)
        chunks = {passage.chunk_id: chunk}
        reading = answer_gates.measure(answer, "Fictitious question.", (passage,), chunks, report=report)
        self.assertFalse(reading.failed)
        self.assertEqual(reading.pincite_precision.metrics(), {"counted": True, "tallies": {"pinned": 1}, "codes": []})
        paragraphs = answer_gates._paragraphs
        with patch.object(answer_gates, "_paragraphs", side_effect=lambda text, _: paragraphs(text, frozenset())):
            without_join = answer_gates.measure(answer, "Fictitious question.", (passage,), chunks, report=report)
        self.assertEqual(without_join.pincite_precision.codes, ("off-page",))
        self.assertEqual(without_join.fabrication.codes, ("free-exact-object",))
        changed = answer.replace("Ferry waits", "Ferry sinks")
        rejected = answer_gates.measure(changed, "Fictitious question.", (passage,), chunks, report=report)
        self.assertEqual(rejected.pincite_precision.codes, ("off-page",))
        self.assertEqual(rejected.fabrication.codes, ("free-exact-object",))

    def test_a_count_discrepancy_counts_and_fails_an_otherwise_unread_case(self) -> None:
        case_id = "hash-differs-quotation-would-match"
        self.data["cases"][case_id]["report"]["pincites"] = {}
        reading, _, _ = self.read_case(case_id)
        self.assertEqual(reading.pincite_precision.metrics(), {
            "counted": True, "tallies": {"pinned": 1, "unlocated": 1}, "codes": ["page-count-differs"],
        })
        self.assertTrue(reading.failed)
        lines = answer_gates.report_lines({case_id: reading})
        self.assertIn(f"pincite precision failed: {case_id}=page-count-differs", lines)
        self.assertNotIn(f"pincite precision unread: {case_id}", lines)

    def test_answer_gate_imports_stay_outside_the_verification_checks(self) -> None:
        if absent_from_export("docs/archi/verification.md", REPO_ROOT):
            self.skipTest("the architecture leaf is absent from this exported tree")
        leaf = (REPO_ROOT / "docs/archi/verification.md").read_text(encoding="utf-8")
        _, frontmatter, _ = leaf.split("---", 2)
        modules, = (line.removeprefix("modules: ") for line in frontmatter.splitlines() if line.startswith("modules: "))
        forbidden = {module_name(REPO_ROOT / module.strip()) for module in modules.strip("[]").split(",")}
        forbidden.add("gideon.casecite")
        for name in ("answer_gates", "answer_record", "research_qa_slice"):
            path = REPO_ROOT / "gideon/evaluation" / f"{name}.py"
            tree = ast.parse(path.read_bytes(), filename=str(path))
            for node in iter_imports(tree, module_level_only=False):
                for target in absolute_targets(node, path):
                    with self.subTest(module=name, target=target, line=node.lineno):
                        self.assertIn(target.partition(".")[0], sys.stdlib_module_names | {"gideon"})
                        self.assertFalse(any(target == module or target.startswith(module + ".") for module in forbidden))
