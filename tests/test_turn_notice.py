"""Fixed turn notices and their no-green-state assertion."""

import ast
import re
import sys
import unittest
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Literal, cast, get_args

from test_host_import_boundary import absolute_targets

from gideon.parse.members import MEMBER_REASONS
from gideon.turn import attachments, notice, readycount
from gideon.turn.hold import CHECKS
from gideon.turn.notice import LookedForFacts, LookedForItem, OverflowCounts
from gideon.turn.scope import SearchedCorpus
from gideon.worker import caselaw, listing, upload

PLAIN = "Asking the question in different words may find passages."
KEPT = "A question about a source GIDEON does not hold cannot be answered here."
MISSING = (
    "Legal found no match for a reference in your question. "
    "Check how it is typed, or ask about the point of law without it."
)
MISSING_MANY = (
    "Legal found no match for some references in your question. "
    "Check how each is typed, or ask about the point of law without them."
)
MISSING_ALL = (
    "Legal found no match for any of the references it looked for. "
    "Check how each is typed, or ask about the point of law without them."
)
NAMED = (
    "Your question named a court, so Legal searched only the courts listed above. "
    "To search every court GIDEON holds, ask again without naming a court."
)
PAST_CAP = "To have Legal search for the references beyond its search limit, ask about them in a separate question."
NONE_RECOGNIZED = (
    "Legal recognized no case citation, statute, rule, or docket number in your question and searched by its words."
)
GIVE_CITE = (
    f"{PLAIN} To have Legal search for a case, statute, or rule by name, give its citation or its section or rule number."
)
REFERENCE_FORMS = (
    ("statute", "18 U.S.C. § 9901A"), ("guideline", "U.S.S.G. § 9Z9.9"),
    ("Crim", "Fed. R. Crim. P. 999.1"), ("Civil", "Fed. R. Civ. P. 999"),
    ("App", "Fed. R. App. P. 991"), ("Evid", "Fed. R. Evid. 990"),
    ("regulation", "99 C.F.R. § 999.9a-1"), ("scotus_rule", "Sup. Ct. R. 999"),
    ("2254", "Rule 99 of the Rules Governing Section 2254 Cases"),
    ("2255", "Rule 99 of the Rules Governing Section 2255 Proceedings"),
    ("case_cite", "999 F.9th 9999"),
)
REFERENCE_KINDS = (
    ("case_cite", "a case citation", "2 case citations"),
    ("case_name", "a case named by its parties", "2 cases named by their parties"),
    ("docket", "a docket number", "2 docket numbers"),
    ("bare_section", "a section number with no title", "2 section numbers with no title"),
    ("bare_rule", "a rule number with no rule set", "2 rule numbers with no rule set"),
    ("appendix_statute", "a statute in a title's appendix", "2 statutes in a title's appendix"),
    ("state_code", "a state code section", "2 state code sections"),
)
MIXED_REFERENCES = (
    LookedForItem("case_cite", "999 F.9th 9999"), LookedForItem("statute", "18 U.S.C. § 9901A"),
    LookedForItem("docket", count=2),
)
MIXED_FACTS = LookedForFacts(True, MIXED_REFERENCES, not_found=MIXED_REFERENCES, every_missed=True)

SCOPE_NOTICE_OPENINGS = (
    "The court you named, Northern Court of Example, is outside GIDEON's corpus. "
    "Legal does not answer a question about that court from other courts' case law.",
    "The courts you named, Northern Court of Example and Central Court of Example, are outside GIDEON's corpus. "
    "Legal does not answer a question about those courts from other courts' case law.",
    "The courts you named, Northern Court of Example, Central Court of Example, and Coastal Court of Example, "
    "are outside GIDEON's corpus. Legal does not answer a question about those courts from other courts' case law.",
)
SCOPE_NOTICE_HOLDINGS = (
    "GIDEON holds: Western Court of Example, case law as of September 7, 2099.",
    "GIDEON holds: Western Court of Example and Eastern Court of Example, case law as of September 7, 2099.",
    "GIDEON holds: Western Court of Example, Eastern Court of Example, and Southern Court of Example, "
    "case law as of September 7, 2099.",
)
SCOPE_NOTICE_CLOSING = "To search what GIDEON holds, ask the question again without naming a court."

OVERFLOW_FORMS = tuple(
    (notice.OverflowCounts(searched, skipped, unseated), past_cap, left_out)
    for (searched, skipped, past_cap), (unseated, left_out) in product(
        (
            (0, 0, ""), (5, 0, ""),
            (1, 1, "Legal searched for the first reference in your question by name and not the one after it."),
            (1, 2, "Legal searched for the first reference in your question by name and not the 2 after it."),
            (5, 1, "Legal searched for the first 5 different references in your question by name and not the one after them."),
            (5, 2, "Legal searched for the first 5 different references in your question by name and not the 2 after them."),
        ), (
            (0, ""),
            (1, "Legal found passages for one reference in your question that were too long to include."),
            (2, "Legal found passages for 2 references in your question that were too long to include."),
        ),
    )
    if unseated <= searched
)

STATUTE_SECTIONS = (
    notice.StatuteSection("18", "9901A"), notice.StatuteSection("21", "9902-9903"),
    notice.StatuteSection("28", "9904–9905"),
)
STATUTES_FORMS = (
    (
        notice.StatuteFacts(STATUTE_SECTIONS[:1], year=2099),
        "Legal holds no statutes. Congress may have changed 18 U.S.C. § 9901A since the opinions cited here were decided. "
        "The newest of them that cites it is from 2099. Check the statute's text before you rely on this answer.",
    ),
    (
        notice.StatuteFacts(STATUTE_SECTIONS[:1]),
        "Legal holds no statutes. Congress may have changed 18 U.S.C. § 9901A since the opinions cited here were decided. "
        "Check the statute's text before you rely on this answer.",
    ),
    (
        notice.StatuteFacts(STATUTE_SECTIONS[:2], year=2099),
        "Legal holds no statutes. Congress may have changed 18 U.S.C. § 9901A and 21 U.S.C. § 9902-9903 "
        "since the opinions cited here were decided. The newest of them that cites any of them is from 2099. "
        "Check each statute's text before you rely on this answer.",
    ),
    (
        notice.StatuteFacts(STATUTE_SECTIONS[:2]),
        "Legal holds no statutes. Congress may have changed 18 U.S.C. § 9901A and 21 U.S.C. § 9902-9903 "
        "since the opinions cited here were decided. Check each statute's text before you rely on this answer.",
    ),
    (
        notice.StatuteFacts(STATUTE_SECTIONS, year=2099),
        "Legal holds no statutes. Congress may have changed 18 U.S.C. § 9901A, 21 U.S.C. § 9902-9903, and 28 U.S.C. § 9904–9905 "
        "since the opinions cited here were decided. The newest of them that cites any of them is from 2099. "
        "Check each statute's text before you rely on this answer.",
    ),
    (
        notice.StatuteFacts(STATUTE_SECTIONS),
        "Legal holds no statutes. Congress may have changed 18 U.S.C. § 9901A, 21 U.S.C. § 9902-9903, and 28 U.S.C. § 9904–9905 "
        "since the opinions cited here were decided. Check each statute's text before you rely on this answer.",
    ),
    (
        notice.StatuteFacts(STATUTE_SECTIONS, others=True, year=2099),
        "Legal holds no statutes. Congress may have changed 18 U.S.C. § 9901A, 21 U.S.C. § 9902-9903, 28 U.S.C. § 9904–9905, "
        "and others since the opinions cited here were decided. The newest of them that cites any of them is from 2099. "
        "Check each statute's text before you rely on this answer.",
    ),
    (
        notice.StatuteFacts(STATUTE_SECTIONS, others=True),
        "Legal holds no statutes. Congress may have changed 18 U.S.C. § 9901A, 21 U.S.C. § 9902-9903, 28 U.S.C. § 9904–9905, "
        "and others since the opinions cited here were decided. Check each statute's text before you rely on this answer.",
    ),
)
STATUTES_NEAR_MISSES = (
    STATUTES_FORMS[0][1].replace("Check the statute", "Check each statute"),
    STATUTES_FORMS[0][1].replace("cites it", "cites any of them"),
    STATUTES_FORMS[2][1].replace("Check each statute", "Check the statute"),
    STATUTES_FORMS[2][1].replace("cites any of them", "cites it"),
    STATUTES_FORMS[6][1].replace(", 28 U.S.C. § 9904–9905", ""),
    STATUTES_FORMS[0][1].replace("from 2099", "from 999"),
    STATUTES_FORMS[0][1].replace("from 2099", "from 20999"),
    STATUTES_FORMS[0][1].replace("from 2099", "from 0000"),
    STATUTES_FORMS[0][1] + " Fictitious trailing prose.",
)


def assert_no_green_state(case: unittest.TestCase, text: str) -> None:
    """Reject check marks and words that could imply a source is safe."""

    case.assertNotRegex(text, r"[\u2713\u2714\u2611\u2705]")
    case.assertNotRegex(text, r"(?i)\b(?:green|good\s+law|valid|current|still\s+good)\b")


class TurnNotice(unittest.TestCase):
    def test_form_request_notice_names_the_character_limit_and_both_fixes(self) -> None:
        self.assertEqual(notice.FORM_REQUEST_TOO_LONG, (
            f"The requested change is too long. Shorten it to {notice.FORM_REQUEST_LIMIT} characters, "
            "or send it as a new message."
        ))
        self._assert_notice_constraints(notice.FORM_REQUEST_TOO_LONG)

    def test_unnamed_matter_document_label(self) -> None:
        self.assertEqual(notice.MATTER_DOCUMENT, "Matter document")
        self._assert_notice_constraints(notice.MATTER_DOCUMENT)

    def test_asserted_citation_sentences(self) -> None:
        for line, expected in (
            (notice.ASSERTED_NOT_HELD, "GIDEON does not hold this case."),
            (notice.ASSERTED_SEVERAL_HELD, "GIDEON holds more than one case at this citation and cannot tell which is meant."),
            (notice.ASSERTED_NO_COORDINATE, "GIDEON cannot tell which case this citation means."),
            (notice.ASSERTED_UNREAD, "The citations in this document were not read."),
        ):
            with self.subTest(line=line):
                self.assertEqual(line, expected)
                self._assert_notice_constraints(line)

    def _assert_notice_constraints(self, text: str) -> None:
        self.assertNotRegex(text, r"(?i)@|\b(?:contact|call|e-?mail|phone|chat|general|assistant)\b")
        self.assertNotRegex(text, r"(?<!\d)(?:\+?1[ .-]?)?(?:\(\d{3}\)[ .-]?|\d{3}[ .-]?)?\d{3}[ .-]?\d{4}(?!\d)")
        assert_no_green_state(self, text)

    def test_searched_sentence_lists_one_two_and_three_courts(self) -> None:
        names = ("Western Court of Example", "Eastern Court of Example", "Southern Court of Example")
        for count, expected in enumerate((
            "Searched: Western Court of Example, case law as of September 7, 2099.",
            "Searched: Western Court of Example and Eastern Court of Example, case law as of September 7, 2099.",
            "Searched: Western Court of Example, Eastern Court of Example, and Southern Court of Example, "
            "case law as of September 7, 2099.",
        ), 1):
            with self.subTest(count=count):
                text = notice.searched_sentence(names[:count], "2099-09-07")
                self.assertEqual(text, expected)
                self.assertIsNotNone(re.fullmatch(notice.SEARCHED_PATTERN, text))
                self._assert_notice_constraints(text)

    def test_case_law_date_spells_out_all_twelve_months(self) -> None:
        for month, expected in enumerate((
            "January", "February", "March", "April", "May", "June",
            "July", "August", "September", "October", "November", "December",
        ), 1):
            with self.subTest(month=month):
                self.assertEqual(notice.render_case_law_date(f"2099-{month:02d}-07"), f"{expected} 7, 2099")

    def test_searched_sentence_refuses_an_empty_court_list(self) -> None:
        with self.assertRaisesRegex(ValueError, "^at least one searched court is required$"):
            notice.searched_sentence((), "2099-09-07")

    def test_closing_block_paragraphs_for_every_displayed_form(self) -> None:
        searched_forms = (
            (("Western Court of Example",), "Searched: Western Court of Example, case law as of September 7, 2099."),
            ((), ""),
        )
        bounded = "This answer is built from the top-ranked passages and is not a complete list."
        labels = ("corpus-2099-09-30", "corpus-2099-09-20")
        footer = (
            "Quotes and pincites verified against GIDEON's corpus text (corpus-2099-09-30, corpus-2099-09-20). "
            "GIDEON does not check whether a source supports the proposition it is cited for, "
            "whether a passage states the court's holding, or whether contrary authority exists. "
            "Treatment signals come from explicit negative language in GIDEON's own corpus and detect nothing else — "
            "not point-specific overruling, statutory abrogation, implicit overruling, or anything decided after the snapshot. "
            "GIDEON is not a citator. Validate every authority in Westlaw or Lexis before filing or client reliance."
        )
        thin = "Support for this answer is thin: Legal found few passages that met its bar. Treat it as a starting point."
        choices: tuple[tuple[Literal["scope", "every_instance"] | None, str], ...] = (
            (None, ""),
            ("scope", " Not finding a holding here is not evidence that none exists."),
            ("every_instance", " A case missing from this answer is not evidence that no such case exists."),
        )
        for (courts, searched), (checked, cited), support_level, (choice, sentence), (overflow, past_cap, unseated) in product(
            searched_forms, ((False, False), (True, False), (True, True)), ("ok", "thin"), choices, OVERFLOW_FORMS,
        ):
            with self.subTest(
                courts=courts, checked=checked, cited=cited, support_level=support_level, choice=choice, overflow=overflow,
            ):
                corpus = SearchedCorpus(courts, "2099-09-07")
                noted = checked and (cited or choice is not None)
                search = searched if noted or not checked else ""
                reach = " ".join(filter(None, (search, past_cap, unseated, bounded + sentence if noted else "")))
                paragraphs = (reach, footer) if noted else (reach,)
                if noted and support_level == "thin":
                    paragraphs = (thin, *paragraphs)
                text = notice.closing_block(
                    corpus, labels, checked_text=checked, cited_text=cited,
                    support_level=support_level, closing_sentence=choice, overflow=overflow,
                )
                self.assertEqual(text, "\n\n".join(paragraphs))
                self._assert_notice_constraints(text)
                parts = notice.closing_parts(
                    corpus, labels, checked_text=checked, cited_text=cited,
                    support_level=support_level, closing_sentence=choice, overflow=overflow,
                )
                kinds = ("reach", "footer") if noted else ("reach",) if reach else ()
                if noted and support_level == "thin":
                    kinds = ("thin_support", *kinds)
                self.assertEqual(tuple(part.kind for part in parts), kinds)
                self.assertEqual(tuple(part.text for part in parts), tuple(filter(None, paragraphs)))
                for part in parts:
                    self.assertEqual(part.counts, ())
                    self.assertNotIn(part.text, repr(part))
                    if part.kind == "reach":
                        self.assertIsNotNone(re.fullmatch(notice.REACH_PATTERN, part.text))
                refusal = "Fictitious refusal."
                self.assertEqual(notice.closing_parts(
                    corpus, labels, checked_text=checked, cited_text=cited,
                    support_level=support_level, closing_sentence=choice, refusal=refusal, overflow=overflow,
                ), (notice.ClosingPart("refusal", refusal), *parts))

    def test_footer_is_one_paragraph_with_the_limits_second(self) -> None:
        parts = notice.closing_parts(
            SearchedCorpus(("Western Court of Example",), "2099-09-07"), ("corpus-2099-09-30",),
            checked_text=True, cited_text=True, support_level="ok",
        )
        footer = next(part.text for part in parts if part.kind == "footer")
        self.assertEqual(footer.splitlines(), [footer])
        self.assertEqual(
            footer.split(". ")[1],
            "GIDEON does not check whether a source supports the proposition it is cited for, "
            "whether a passage states the court's holding, or whether contrary authority exists",
        )

    def test_current_and_retired_footer_patterns_are_distinct(self) -> None:
        for labels in (("corpus-2099-09-30",), ("corpus-2099-09-30", "corpus-2099-09-20")):
            with self.subTest(labels=labels):
                parts = notice.closing_parts(
                    SearchedCorpus(("Western Court of Example",), "2099-09-07"), labels,
                    checked_text=True, cited_text=True, support_level="ok",
                )
                current = next(part.text for part in parts if part.kind == "footer")
                retired = (
                    f"Quotes and pincites verified against GIDEON's corpus text ({', '.join(labels)}). "
                    "Treatment signals come from explicit negative language in GIDEON's own corpus and detect nothing else — "
                    "not point-specific overruling, statutory abrogation, implicit overruling, or anything decided after the snapshot. "
                    "GIDEON is not a citator. Validate every authority in Westlaw or Lexis before filing or client reliance."
                )
                self.assertIsNotNone(re.fullmatch(notice.FOOTER_PATTERN, current))
                self.assertIsNone(re.fullmatch(notice.FOOTER_PATTERN, retired))
                self.assertIsNotNone(re.fullmatch(notice.RETIRED_FOOTER_PATTERN, retired))
                self.assertIsNone(re.fullmatch(notice.RETIRED_FOOTER_PATTERN, current))
                self.assertIsNone(re.fullmatch(notice.FIXED_PARAGRAPH_PATTERN, retired))

    def test_uncited_answer_keeps_refusal_removals_and_overflow_at_thin_support(self) -> None:
        parts = notice.closing_parts(
            SearchedCorpus(("Western Court of Example",), "2099-09-07"), ("corpus-2099-09-30",),
            checked_text=True, cited_text=False, support_level="thin", refusal="Fictitious refusal.",
            removal_reasons=("source_not_found",), overflow=notice.OverflowCounts(searched=1, past_cap=2, unseated=1),
        )
        self.assertEqual(parts, (
            notice.ClosingPart("refusal", "Fictitious refusal."),
            notice.ClosingPart(
                "removals", "Legal removed one of its own sentences because it pointed to a source Legal did not find.",
                (("source_not_found", 1),),
            ),
            notice.ClosingPart(
                "reach", "Legal searched for the first reference in your question by name and not the 2 after it. "
                "Legal found passages for one reference in your question that were too long to include.",
            ),
        ))

    def test_uncited_answer_keeps_the_cut_short_line_without_overflow(self) -> None:
        parts = notice.closing_parts(
            SearchedCorpus(("Western Court of Example",), "2099-09-07"), ("corpus-2099-09-30",),
            checked_text=True, cited_text=False, support_level="ok", truncated=True,
        )
        self.assertEqual(parts, (notice.ClosingPart(
            "cut_short", "This answer reached Legal's length limit and was cut short. "
            "A narrower question may get a complete answer.",
        ),))

    def test_cited_text_requires_checked_text_in_both_builders(self) -> None:
        corpus = SearchedCorpus((), "2099-09-07")
        for builder in (notice.closing_parts, notice.closing_block):
            with self.subTest(builder=builder.__name__), self.assertRaisesRegex(ValueError, "^cited text requires checked text$"):
                builder(corpus, (), checked_text=False, cited_text=True, support_level="ok")

    def test_statutes_forms_match_the_fixed_text_and_patterns(self) -> None:
        for facts, expected in STATUTES_FORMS:
            with self.subTest(facts=facts):
                text = notice.statutes_notice(facts)
                self.assertEqual(text, expected)
                self.assertIsNotNone(re.fullmatch(notice.STATUTES_PATTERN, text))
                self.assertIsNotNone(re.fullmatch(notice.FIXED_PARAGRAPH_PATTERN, text))
                assert_no_green_state(self, text)

    def test_statutes_patterns_refuse_near_misses(self) -> None:
        for text in STATUTES_NEAR_MISSES:
            with self.subTest(text=text):
                self.assertIsNone(re.fullmatch(notice.STATUTES_PATTERN, text))
                self.assertIsNone(re.fullmatch(notice.FIXED_PARAGRAPH_PATTERN, text))

    def test_statute_section_refuses_titles_and_sections_outside_the_pattern(self) -> None:
        for title, section in (
            ("", "9901"), ("1000", "9901"), ("18a", "9901"), ("١٨", "9901"),
            ("18", ""), ("18", "9901(a)"), ("18", "9901ABC"), ("18", "1234567"), ("18", "9901—9902"),
            ("18", "9901-9902-9903"), ("18", "9901\n"), ("18 ", "9901"),
        ):
            with self.subTest(title=title, section=section), self.assertRaises(ValueError):
                notice.StatuteSection(title, section)

    def test_statute_facts_refuse_invalid_lists_and_years(self) -> None:
        for sections, others in (
            ((), False), ((*STATUTE_SECTIONS, notice.StatuteSection("18", "9906")), False),
            (STATUTE_SECTIONS[:1], True), (STATUTE_SECTIONS[:2], True),
        ):
            with self.subTest(sections=sections, others=others), self.assertRaises(ValueError):
                notice.StatuteFacts(sections, others=others)
        for year in (0, -1, 10000, True, 2099.0, "2099"):
            with self.subTest(year=year), self.assertRaises(ValueError):
                notice.StatuteFacts(STATUTE_SECTIONS, year=cast(int, year))

    def test_statutes_are_between_reach_and_footer_in_both_builders(self) -> None:
        corpus = SearchedCorpus(("Western Court of Example",), "2099-09-07")
        labels = ("corpus-2099-09-30",)
        original = notice.closing_parts(corpus, labels, checked_text=True, cited_text=True, support_level="thin")
        self.assertEqual(tuple(part.kind for part in original), ("thin_support", "reach", "footer"))
        for facts, expected in STATUTES_FORMS:
            with self.subTest(facts=facts):
                parts = notice.closing_parts(corpus, labels, checked_text=True, cited_text=True, support_level="thin", statutes=facts)
                self.assertEqual(parts, (*original[:-1], notice.ClosingPart("statutes", expected), original[-1]))
                self.assertEqual(
                    notice.closing_block(corpus, labels, checked_text=True, cited_text=True, support_level="thin", statutes=facts),
                    "\n\n".join(part.text for part in parts),
                )

    def test_statutes_require_cited_text_in_both_builders(self) -> None:
        corpus = SearchedCorpus((), "2099-09-07")
        facts, _ = STATUTES_FORMS[0]
        for builder in (notice.closing_parts, notice.closing_block):
            for checked in (True, False):
                with self.subTest(builder=builder.__name__, checked=checked), self.assertRaisesRegex(ValueError, "^statutes require cited text$"):
                    builder(corpus, (), checked_text=checked, cited_text=False, support_level="ok", statutes=facts)

    def test_reach_pattern_refuses_invalid_counts_wording_and_sentence_order(self) -> None:
        _, past_cap, unseated = next(form for form in OVERFLOW_FORMS if form[0] == notice.OverflowCounts(5, 2, 2))
        for text in (
            "", f"Fictitious prefix. {past_cap}", f"{past_cap} Fictitious suffix.", f"{unseated} {past_cap}",
            f"{past_cap}\n{unseated}", f"{past_cap} {past_cap}", f"{past_cap} {notice.EXISTENCE_SCOPE}",
            past_cap.replace("after them", "after it"), past_cap.replace("the 2", "the 1"),
            past_cap.replace("first 5", "first 01"), unseated.replace("2 references", "1 references"),
        ):
            with self.subTest(text=text):
                self.assertIsNone(re.fullmatch(notice.REACH_PATTERN, text))

    def test_abstention_and_empty_result_paragraphs_with_and_without_searched_courts(self) -> None:
        names = ("Northern Court of Example", "Southern Court of Example")
        searched = "Searched: Northern Court of Example and Southern Court of Example, case law as of September 7, 2099."
        outside = ("Western Court of Example", "Eastern Court of Example")
        outside_paragraphs = tuple(f"The court you named, {name}, is outside GIDEON's corpus." for name in outside)
        for render, opening, closing in (
            (
                notice.abstention_notice, "Legal found nothing in GIDEON's corpus that supports an answer to this question.",
                "Asking the question in different words may find passages. "
                "A question about a source GIDEON does not hold cannot be answered here.",
            ),
            (
                notice.empty_result, "Legal found no holding on this in GIDEON's corpus.",
                "Not finding a holding here is not evidence that none exists.",
            ),
        ):
            for (courts, search), (named, warnings), (overflow, past_cap, _) in product(
                ((names, searched), ((), "")), (((), ()), (outside, outside_paragraphs)), OVERFLOW_FORMS,
            ):
                with self.subTest(render=render.__name__, courts=courts, named=named, overflow=overflow):
                    text = render(SearchedCorpus(courts, "2099-09-07"), named, overflow=overflow)
                    self.assertEqual(text, "\n\n".join(filter(None, (opening, search, *warnings, past_cap, closing))))
                    self._assert_notice_constraints(text)

    def test_shown_forms_and_counted_kinds_match_their_search_paragraphs(self) -> None:
        for form, text in REFERENCE_FORMS:
            with self.subTest(form=form):
                item = LookedForItem(form, text)
                self.assertEqual(item.render(), text)
                self.assert_search_text(LookedForFacts(True, (item,)), f"Looked for: {text}.")
        for kind, one, many in REFERENCE_KINDS:
            for count, phrase in ((1, one), (2, many)):
                with self.subTest(kind=kind, count=count):
                    item = LookedForItem(kind, count=count)
                    self.assertEqual(item.render(), phrase)
                    if kind == "state_code":
                        self.assert_search_text(
                            LookedForFacts(True, not_searched=(item,)), f"Recognized and not searched by name: {phrase}.",
                        )
                    else:
                        self.assert_search_text(LookedForFacts(True, (item,)), f"Looked for: {phrase}.")

    def assert_search_text(self, facts: LookedForFacts, expected: str) -> None:
        paragraph = notice.looked_for_paragraph(facts)
        self.assertEqual(paragraph, expected)
        self.assertIsNotNone(re.fullmatch(notice.LOOKED_FOR_PATTERN, paragraph))
        self.assertIsNotNone(re.fullmatch(notice.FIXED_PARAGRAPH_PATTERN, paragraph))
        self._assert_notice_constraints(paragraph)

    def test_search_reports_a_hit_a_miss_and_no_recognized_reference(self) -> None:
        items = (LookedForItem("statute", "18 U.S.C. § 9901A"),)
        searched = "Looked for: 18 U.S.C. § 9901A."
        self.assert_search_text(LookedForFacts(True, items), searched)
        self.assert_search_text(
            LookedForFacts(True, items, not_found=items, every_missed=True), f"{searched} Not found in GIDEON's corpus: 18 U.S.C. § 9901A.",
        )
        self.assert_search_text(LookedForFacts(False), NONE_RECOGNIZED)
        self.assert_search_text(
            LookedForFacts(True, items, not_found=items, every_missed=True, not_searched=(LookedForItem("state_code"),), scoped=True),
            f"{searched} Not found in the courts searched: 18 U.S.C. § 9901A. "
            "Recognized and not searched by name: a state code section.",
        )

    def test_suggestions_follow_the_search_in_order_and_only_the_abstention_suggests(self) -> None:
        corpus = SearchedCorpus(("Northern Court of Example",), "2099-09-07")
        searched = notice.searched_sentence(corpus.court_names, corpus.case_law_date)
        kinds = (LookedForItem("docket"),)
        for (recognized, misses, advice), scoped, skipped in product(
            ((True, (), ""), (True, kinds, MISSING), (False, (), GIVE_CITE)), (False, True), (False, True),
        ):
            with self.subTest(recognized=recognized, misses=misses, scoped=scoped, skipped=skipped):
                facts = LookedForFacts(recognized, kinds if recognized else (), not_found=misses, every_missed=bool(misses), scoped=scoped)
                overflow = OverflowCounts(searched=1, past_cap=1) if skipped else OverflowCounts()
                suggestions = [MISSING] if misses else []
                if scoped:
                    suggestions.append(NAMED)
                if skipped:
                    suggestions.append(PAST_CAP)
                if not recognized:
                    suggestions.append(advice)
                expected = " ".join([*(suggestions or [PLAIN]), KEPT])
                text = notice.abstention_notice(corpus, (), facts=facts, overflow=overflow)
                parts = text.split("\n\n")
                self.assertEqual(parts[1:3], [notice.looked_for_paragraph(facts), searched])
                self.assertEqual(parts[-1], expected)
                self.assertIsNotNone(re.fullmatch(notice.FIXED_PARAGRAPH_PATTERN, parts[-1]))
                self._assert_notice_constraints(text)
                empty = notice.empty_result(corpus, (), facts=facts, overflow=overflow).split("\n\n")
                self.assertEqual(empty[1:], [*parts[1:-1], notice.EXISTENCE_SCOPE])
                self.assertEqual(len(empty), 4 + int(skipped))

    def test_a_recognized_reference_that_lists_nothing_takes_no_paragraph_and_the_plain_suggestion(self) -> None:
        corpus = SearchedCorpus(("Northern Court of Example",), "2099-09-07")
        searched = notice.searched_sentence(corpus.court_names, corpus.case_law_date)
        facts = LookedForFacts(True)
        self.assertEqual(notice.looked_for_paragraph(facts), "")
        abstention = notice.abstention_notice(corpus, (), facts=facts, overflow=OverflowCounts())
        empty = notice.empty_result(corpus, (), facts=facts, overflow=OverflowCounts())
        self.assertEqual(abstention.split("\n\n")[1:], [searched, f"{PLAIN} {KEPT}"])
        self.assertEqual(empty.split("\n\n")[1:], [searched, notice.EXISTENCE_SCOPE])
        for text in (abstention, empty):
            self.assertNotIn(NONE_RECOGNIZED, text)
            self.assertNotIn(GIVE_CITE, text)
            self._assert_notice_constraints(text)

    def test_no_match_suggestion_counts_the_missed_references(self) -> None:
        corpus = SearchedCorpus(("Northern Court of Example",), "2099-09-07")
        statutes = tuple(LookedForItem("statute", f"18 U.S.C. § {9901 + index}") for index in range(notice.LOOKED_FOR_CAP))
        one_docket, two_dockets = (LookedForItem("docket"),), (LookedForItem("docket", count=2),)
        for name, facts, advice in (
            ("one miss", LookedForFacts(True, statutes[:2], not_found=statutes[:1]), MISSING),
            ("one counted miss", LookedForFacts(True, one_docket, not_found=one_docket, every_missed=True), MISSING),
            ("two shown misses", LookedForFacts(True, statutes[:2], not_found=statutes[:2], every_missed=True), MISSING_ALL),
            ("a counted kind of two", LookedForFacts(True, two_dockets, not_found=two_dockets, every_missed=True), MISSING_ALL),
            (
                "a list ending in others",
                LookedForFacts(True, statutes, True, statutes, not_found_others=True),
                MISSING_MANY,
            ),
            ("all missed beyond the list", LookedForFacts(True, statutes, True, statutes, True, True), MISSING_ALL),
            ("mixed misses", MIXED_FACTS, MISSING_ALL),
        ):
            for scoped, skipped in product((False, True), (False, True)):
                with self.subTest(facts=name, scoped=scoped, skipped=skipped):
                    facts = replace(facts, scoped=scoped)
                    overflow = OverflowCounts(searched=1, past_cap=1) if skipped else OverflowCounts()
                    suggestions = [advice, *((NAMED,) if scoped else ()), *((PAST_CAP,) if skipped else ())]
                    close = notice.abstention_notice(corpus, (), facts=facts, overflow=overflow).split("\n\n")[-1]
                    self.assertEqual(close, " ".join((*suggestions, KEPT)))
                    self.assertIsNotNone(re.fullmatch(notice.FIXED_PARAGRAPH_PATTERN, close))

    def test_patterns_refuse_malformed_lists_forms_and_sentence_orders(self) -> None:
        names = [f"18 U.S.C. § {9900 + index}" for index in range(notice.LOOKED_FOR_CAP + 1)]
        too_many = ", ".join(names[:-1]) + f", and {names[-1]}"
        for text in (
            "Looked for: 1 docket numbers.", "Looked for: 0 docket numbers.", "Looked for: 2 docket number.",
            f"Looked for: {too_many}.", "Looked for: a docket number and others.",
            "Looked for: 18 U.S.C. § 9901(a).", "Looked for: 999 F.3d 9999 extra.",
            "Looked for: a state code section.", "Recognized and not searched by name: a docket number.",
            "Not found in the courts searched: a docket number. Looked for: a docket number.",
            "Looked for: a docket number. Recognized and not searched by name: a state code section. "
            "Not found in GIDEON's corpus: a docket number.",
        ):
            with self.subTest(text=text):
                self.assertIsNone(re.fullmatch(notice.LOOKED_FOR_PATTERN, text))
                self.assertIsNone(re.fullmatch(notice.FIXED_PARAGRAPH_PATTERN, text))
        for text in (
            f"{PAST_CAP} {NAMED} {KEPT}", f"{PLAIN} {MISSING} {KEPT}", f"{MISSING} {PLAIN} {KEPT}",
            f"{MISSING} {GIVE_CITE} {KEPT}", f"{NAMED} {NAMED} {KEPT}", KEPT, PLAIN, f"Rephrasing may help. {KEPT}",
            f"{MISSING} {MISSING_MANY} {KEPT}", f"{MISSING_MANY} {MISSING} {KEPT}", f"{MISSING_MANY} {PLAIN} {KEPT}",
            f"{NAMED} {MISSING_MANY} {KEPT}",
        ):
            with self.subTest(text=text):
                self.assertIsNone(re.fullmatch(notice.FIXED_PARAGRAPH_PATTERN, text))

    def test_reference_refusals_and_private_display_text(self) -> None:
        for count in (0, -1, True, 1.5):
            with self.subTest(count=count), self.assertRaises(ValueError):
                LookedForItem("docket", count=cast(int, count))
        for form, text in (
            ("caption", None), ("statute", None), ("docket", "Fictitious docket"), ("caption", "Party"),
            ("statute", "18 U.S.C. § 9901(a)"), ("guideline", "U.S.S.G. § 9z9.9"),
            ("Civil", "Fed. R. Civ. P. 1.123"), ("regulation", "99 C.F.R. § 999"),
            ("scotus_rule", "Sup. Ct. R. 99.1"), ("case_cite", "999 F.  3d 9999"),
            ("case_cite", "999 F.3d 9999\n"), ("case_cite", "999 " + "X" * 41 + " 9999"),
            ("case_cite", cast(str, 999)),
        ):
            with self.subTest(form=form, text=text), self.assertRaises(ValueError):
                LookedForItem(form, text)
        for form, text in REFERENCE_FORMS:
            with self.subTest(form=form):
                with self.assertRaises(ValueError):
                    LookedForItem(form, text, count=2)
                item = LookedForItem(form, text)
                self.assertNotIn(text, repr(item))
                self.assertNotIn(text, repr(LookedForFacts(True, (item,), not_found=(item,), every_missed=True)))

    def test_search_facts_refuse_impossible_lists(self) -> None:
        docket = (LookedForItem("docket"),)
        state = (LookedForItem("state_code"),)
        shown = MIXED_REFERENCES[:1]
        full = tuple(LookedForItem("statute", f"18 U.S.C. § {9900 + i}") for i in range(notice.LOOKED_FOR_CAP))
        for items, others, misses, missing_others in (
            (full + docket, False, (), False), (full, False, full + docket, False),
            (docket, True, (), False), (docket, False, docket, True), ((), False, docket, False),
            (state, False, (), False), (docket, False, state, False),
        ):
            with self.subTest(items=items, misses=misses, others=others, missing_others=missing_others), self.assertRaises(ValueError):
                LookedForFacts(True, items, others, misses, missing_others)
        for items, others, misses, missing_others, every_missed in (
            ((), False, (), False, True), (docket, False, (), False, True),
            (docket, False, shown, False, True), (full, True, full, False, True),
            (full, False, full, True, True), (docket, False, docket, False, False),
        ):
            with self.subTest(items=items, misses=misses), self.assertRaisesRegex(ValueError, "invalid every-missed reading"):
                LookedForFacts(True, items, others, misses, missing_others, every_missed)
        for unsearched in (shown, docket, state + state):
            with self.subTest(unsearched=unsearched), self.assertRaises(ValueError):
                LookedForFacts(True, not_searched=unsearched)
        with self.assertRaises(ValueError):
            LookedForFacts(False, docket)
        with self.assertRaises(ValueError):
            LookedForFacts(False, not_searched=state)

    def test_scope_notice_matches_the_fixed_paragraphs_for_each_court_list(self) -> None:
        """Hold the scope notice to its wording over every installed and named court list."""
        installed = ("Western Court of Example", "Eastern Court of Example", "Southern Court of Example")
        named = ("Northern Court of Example", "Central Court of Example", "Coastal Court of Example")
        for (installed_count, holdings), (named_count, opening) in product(
            enumerate(SCOPE_NOTICE_HOLDINGS, 1), enumerate(SCOPE_NOTICE_OPENINGS, 1),
        ):
            with self.subTest(installed=installed_count, named=named_count):
                corpus = SearchedCorpus(installed[:installed_count], "2099-09-07")
                text = notice.scope_notice(corpus, named[:named_count])
                self.assertEqual(text, "\n\n".join((opening, holdings, SCOPE_NOTICE_CLOSING)))
                self._assert_notice_constraints(text)
                for paragraph in text.split("\n\n"):
                    self.assertIsNotNone(re.fullmatch(notice.FIXED_PARAGRAPH_PATTERN, paragraph), paragraph)

    def test_scope_notice_refuses_missing_named_courts_or_holdings(self) -> None:
        corpus = SearchedCorpus(("Western Court of Example",), "2099-09-07")
        with self.assertRaisesRegex(ValueError, "^at least one out-of-corpus court is required$"):
            notice.scope_notice(corpus, ())
        with self.assertRaisesRegex(ValueError, "^at least one installed court is required$"):
            notice.scope_notice(SearchedCorpus((), corpus.case_law_date), ("Northern Court of Example",))

    def test_every_gate_failure_maps_to_a_removal_reason(self) -> None:
        expected: dict[str, str | dict[str, str]] = {
            "analysis_rule": {
                "citation": "cited_without_passage", "case": "case_without_passage",
                "figure": "figure_without_passage", "quotation": "quote_without_passage",
            },
            "tag_resolution": "source_not_found", "quote_verbatim": "quote_not_in_passage",
            "user_fact": "detail_not_in_question", "free_citation": "citation_written_out",
            "nested_citation": "case_only_mentioned", "details": "figure_not_in_passage",
            "web_link": "web_address_written",
        }
        self.assertEqual({check.id for check in CHECKS}, expected.keys())
        mapped = set()
        for check in CHECKS:
            self.assertTrue(check.reasons)
            for reason in check.reasons:
                with self.subTest(check=check.id, reason=reason):
                    words = expected[check.id]
                    word = notice.removal_reason(check.id, reason)
                    self.assertEqual(word, words[reason] if isinstance(words, dict) else words)
                    mapped.add(word)
        self.assertEqual(mapped, set(get_args(notice.RemovalReason)) - {notice.LEANED_ON_REMOVED})
        for check_id, reason in (("fictitious_check", "figure"), ("analysis_rule", "fictitious_reason")):
            with self.subTest(check=check_id, reason=reason), self.assertRaisesRegex(ValueError, "^unknown removal reason$"):
                notice.removal_reason(check_id, reason)

    def test_removal_line_frames_and_reason_order(self) -> None:
        wordings: tuple[tuple[notice.RemovalReason, str], ...] = (
            ("cited_without_passage", "cited a case without pointing to a passage it found"),
            ("case_without_passage", "named a case without pointing to a passage it found"),
            ("figure_without_passage", "gave a date or number without pointing to a passage it found"),
            ("quote_without_passage", "quoted words without pointing to the passage they came from"),
            ("source_not_found", "pointed to a source Legal did not find"),
            ("quote_not_in_passage", "quoted words that are not in the passage it cited"),
            ("detail_not_in_question", "stated a detail that is not in your question"),
            ("citation_written_out", "wrote out a citation itself instead of pointing to a passage"),
            ("case_only_mentioned", "named a case that the cited opinion only mentions"),
            ("figure_not_in_passage", "gave a date or number that is not in the passage it cited"),
            ("web_address_written", "gave a web address that is not in your question or in a passage it quoted"),
            ("leaned_on_removed", "depended on a sentence Legal removed"),
        )
        words = tuple(word for word, _ in wordings)
        self.assertEqual(get_args(notice.RemovalReason), words)
        self.assertEqual(notice.LEANED_ON_REMOVED, words[-1])
        corpus = SearchedCorpus((), "2099-09-07")
        for word, phrase in wordings:
            for count, expected in (
                (1, f"Legal removed one of its own sentences because it {phrase}."),
                (2, f"Legal removed 2 of its own sentences because each {phrase}."),
            ):
                with self.subTest(reason=word, count=count):
                    (part,) = notice.closing_parts(
                        corpus, (), checked_text=False, cited_text=False, support_level="thin", removal_reasons=(word,) * count,
                    )
                    self.assertEqual(part, notice.ClosingPart("removals", expected, ((word, count),)))
                    self._assert_notice_constraints(part.text)
        reasons = (words[-1], *reversed(words))
        (part,) = notice.closing_parts(corpus, (), checked_text=False, cited_text=False, support_level="ok", removal_reasons=reasons)
        counts = tuple((word, 2 if word == words[-1] else 1) for word in words)
        entries = "; ".join(f"{count} {phrase}" for (_, count), (_, phrase) in zip(counts, wordings, strict=True))
        self.assertEqual(part, notice.ClosingPart("removals", f"Legal removed {len(reasons)} of its own sentences: {entries}.", counts))
        self._assert_notice_constraints(part.text)

    def test_attachment_notice_groups_the_three_unreadable_outcomes_and_skips_zero_counts(self) -> None:
        for counts in (attachments.Counts(), attachments.Counts(named=2, searched=2)):
            self.assertIsNone(notice.attachment_part(counts))
        for counts, text in (
            (attachments.Counts(named=1, preparing=1),
             "1 attached file is still being prepared and was not searched for this answer. Ask again in a moment."),
            (attachments.Counts(named=1, unconfirmed=1), "1 attached file could not be read and was not searched."),
            (attachments.Counts(named=1, failed=1), "1 attached file could not be read and was not searched."),
            (attachments.Counts(named=1, unmapped=1), "1 attached file could not be read and was not searched."),
            (attachments.Counts(named=1, no_room=1),
             "1 attached file was not searched because GIDEON has no room for more files right now. Ask your CSA to free room."),
            (attachments.Counts(named=9, searched=2, preparing=2, unconfirmed=1, failed=1, unmapped=1, no_room=2),
             "2 attached files are still being prepared and were not searched for this answer. Ask again in a moment. "
             "3 attached files could not be read and were not searched. "
             "2 attached files were not searched because GIDEON has no room for more files right now. Ask your CSA to free room."),
        ):
            with self.subTest(counts=counts):
                self.assertEqual(notice.attachment_part(counts), notice.ClosingPart("attachments", text))
                self._assert_notice_constraints(text)

    def test_matter_document_sentences_and_counts(self) -> None:
        self.assertIsNone(notice.matter_documents_part(None))
        none = " No matter document was searched for this answer."
        for ready, processing, expected in (
            (0, 0, "No matter document is ready." + none),
            (1, 0, "1 of 1 matter document ready."),
            (12, 0, "12 of 12 matter documents ready."),
            (0, 1, "0 of 1 matter document ready · 1 processing." + none),
            (0, 12, "0 of 12 matter documents ready · 12 processing." + none),
            (9, 1, "9 of 10 matter documents ready · 1 processing. The document still processing was not searched for this answer."),
            (9, 3, "9 of 12 matter documents ready · 3 processing. The documents still processing were not searched for this answer."),
        ):
            group = readycount.Group(readycount.Counts(ready, processing, 0), (), {})
            part = notice.matter_documents_part(group)
            assert part is not None
            with self.subTest(expected=expected):
                self.assertEqual((part.kind, part.text), ("matter_documents", expected))
                self.assertEqual(part.matter_documents, {
                    "counts": {"ready": ready, "processing": processing, "failed": 0, "total": ready + processing},
                    "failed": [], "failed_more": {},
                })
                self._assert_notice_constraints(part.text)

    def test_failures_follow_the_search_notice_even_when_none_are_ready(self) -> None:
        entries = (
            readycount.FailedEntry("Inventory.pdf", False, {"encrypted": 1}),
            readycount.FailedEntry("Production.zip", True, {"media": 1, "encrypted": 2}),
            readycount.FailedEntry("Scan 14.pdf", False, {"damaged": 1}),
        )
        for ready, processing, opening in (
            (0, 0, "0 of 5 matter documents ready. No matter document was searched for this answer."),
            (2, 0, "2 of 7 matter documents ready."),
            (1, 1, "1 of 7 matter documents ready · 1 processing. The document still processing was not searched for this answer."),
        ):
            part = notice.matter_documents_part(readycount.Group(readycount.Counts(ready, processing, 5), entries, {}))
            assert part is not None and part.matter_documents is not None
            self.assertEqual(part.text, opening + " 5 matter documents could not be read and were not searched: "
                             "Inventory.pdf (encrypted); Production.zip: 3 files inside not read "
                             "(2 encrypted, 1 an audio or video file); Scan 14.pdf (damaged).")
            self.assertEqual(part.matter_documents["counts"]["failed"], 5)
            self.assertNotIn("Inventory", repr(part))
            self._assert_notice_constraints(part.text)
        for name, archive, ending in (
            ("Matter document", False, "Matter document (encrypted)."),
            ("Fiction.zip", True, "Fiction.zip: 1 file inside not read (1 encrypted)."),
        ):
            failed = readycount.FailedEntry(name, archive, {"encrypted": 1})
            part = notice.matter_documents_part(readycount.Group(readycount.Counts(0, 0, 1), (failed,), {}))
            assert part is not None
            self.assertEqual(part.text, "0 of 1 matter document ready. No matter document was searched for this answer. "
                             "1 matter document could not be read and was not searched: " + ending)

    def test_archive_uses_one_name_and_overflow_counts_documents_by_reason(self) -> None:
        cap = notice.MATTER_FAILED_NAME_CAP
        entries = (readycount.FailedEntry("Fable.zip", True, {"encrypted": 5}), *(
            readycount.FailedEntry(f"Fiction {i}.txt", False, {"damaged": 1}) for i in range(cap)
        ))
        group = readycount.Group(readycount.Counts(2, 0, cap + 41), entries, {"encrypted": 25, "damaged": 11})
        part = notice.matter_documents_part(group)
        assert part is not None and part.matter_documents is not None
        wire = part.matter_documents
        self.assertEqual([item["name"] for item in wire["failed"]], [item.name for item in entries[:cap]])
        self.assertEqual(wire["failed"][0], {"name": "Fable.zip", "container": True, "reasons": {"encrypted": 5}})
        self.assertEqual(wire["failed_more"], {"encrypted": 25, "damaged": 12})
        shown = sum(sum(item["reasons"].values()) for item in wire["failed"])
        self.assertEqual(shown + sum(wire["failed_more"].values()), wire["counts"]["failed"])
        self.assertIn("Fable.zip: 5 files inside not read (5 encrypted)", part.text)
        self.assertNotIn(entries[-1].name, part.text)
        self.assertTrue(part.text.endswith("; and 37 more (25 encrypted, 12 damaged)."))

    def test_every_matter_failure_admitted_by_the_document_record_has_a_count_phrase(self) -> None:
        # The constraint is shared across profiles. Keep case-law-only reasons
        # out, but keep reasons that both the opinion and upload writers use.
        migrations = Path(__file__).resolve().parents[1] / "migrations"
        checks = re.findall(
            r"ADD CONSTRAINT documents_failure_reason_check CHECK \(failure_reason IN \(([^)]+)\)\)",
            " ".join(" ".join(path.read_text(encoding="utf-8").split()) for path in sorted(migrations.glob("*.sql"))),
        )
        self.assertTrue(checks)
        admitted = set(re.findall(r"'([^']+)'", checks[-1]))
        case_only = caselaw.DOCUMENT_FAILURE_REASONS - upload.ROW_FAILURE_REASONS
        self.assertEqual(admitted - case_only, upload.ROW_FAILURE_REASONS)
        self.assertLessEqual(admitted - case_only, notice.MATTER_FAILURE_PHRASES.keys())

    def test_document_and_archive_reasons_have_reader_phrases(self) -> None:
        words = notice.MATTER_FAILURE_PHRASES
        self.assertEqual(set(words), upload.ROW_FAILURE_REASONS | MEMBER_REASONS | {"withdrawn", "archive-nesting"})
        differences = {
            "members": "more files than one archive may hold", "pages": "more pages than one file may hold",
            "unlisted": "a type of file not read in this release", "unparseable": "could not be read",
            "too-large": "larger than accepted", "unsupported": "stored in a way that is not read",
        }
        self.assertEqual(words["archive-nesting"], "an archive inside too many others to open")
        self.assertEqual(words["nesting"], "too large or too complex to read")
        for reason, phrase in listing.WORDS.items():
            key = "archive-nesting" if reason == "nesting" else reason
            with self.subTest(reason=reason):
                self.assertEqual(words[key], differences.get(key, phrase))
                self.assertEqual(words[key] != phrase, key in differences)
        self.assertEqual({key: words[key] for key in words.keys() - listing.WORDS.keys() - {"archive-nesting"}}, {
            "deadline": "not ready in time, send it again", "interrupted": "interrupted, send it again",
            "room": "no room for more files right now", "withdrawn": "withdrawn",
        })

    def test_cut_short_line_and_all_parts_in_order(self) -> None:
        corpus = SearchedCorpus(("Western Court of Example",), "2099-09-07")
        parts = notice.closing_parts(
            corpus, ("corpus-2099-09-30",), checked_text=True, cited_text=True, support_level="thin",
            refusal="Fictitious refusal.", truncated=True, removal_reasons=("source_not_found",),
            attachments=notice.attachment_part(attachments.Counts(named=1, failed=1)),
            matter_documents=notice.matter_documents_part(readycount.Group(readycount.Counts(1, 0, 0), (), {})),
        )
        self.assertEqual(tuple(part.kind for part in parts), (
            "refusal", "thin_support", "cut_short", "removals", "attachments", "matter_documents", "reach", "footer",
        ))
        text = parts[2].text
        self.assertEqual(text, "This answer reached Legal's length limit and was cut short. A narrower question may get a complete answer.")
        self._assert_notice_constraints(text)
        self.assertEqual(notice.closing_parts(
            SearchedCorpus((), "2099-09-07"), (), checked_text=False, cited_text=False, support_level="thin", truncated=True,
        ), (parts[2],))

    def test_search_unavailable(self) -> None:
        self.assertEqual(notice.SEARCH_UNAVAILABLE, "Search is unavailable right now. Try again later.")
        self._assert_notice_constraints(notice.SEARCH_UNAVAILABLE)

    def test_message_too_long(self) -> None:
        text = notice.message_too_long(4_000)
        self.assertEqual(
            text,
            "This message is too long to search. Keep it under about 4,000 words, or name the case.",
        )
        self._assert_notice_constraints(text)

    def test_message_too_long_requires_a_positive_integer(self) -> None:
        for bound_words in (0, -1, True, 4_000.0, "4000", None):
            with self.subTest(bound_words=bound_words), self.assertRaises(ValueError):
                notice.message_too_long(cast(int, bound_words))

    def test_fixed_hold_texts(self) -> None:
        for text, expected in (
            (notice.VERIFYING_PLACEHOLDER, "[verifying…]"),
            (notice.REMOVAL_NOTICE, "[A sentence has been removed. Legal could not confirm it against the passages it found.]"),
            (
                notice.NOTHING_SURVIVES_NOTICE,
                "Legal found passages on this question but could not give an answer it could match to them. "
                "The passages are included with this reply. Asking again or rewording the question may help.",
            ),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(text, expected)
                self._assert_notice_constraints(text)

    def test_analysis_label(self) -> None:
        self.assertEqual(notice.ANALYSIS_LABEL, "[analysis]")
        self._assert_notice_constraints(notice.ANALYSIS_LABEL)

    def test_unpinciteable_line(self) -> None:
        self.assertEqual(notice.UNPINCITEABLE_LINE, "(pincite unavailable — no page data for this text)")
        assert_no_green_state(self, notice.UNPINCITEABLE_LINE)

    def test_notice_imports_only_the_standard_library(self) -> None:
        assert notice.__file__ is not None
        path = Path(notice.__file__)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target in absolute_targets(node, path):
                    with self.subTest(line=node.lineno, target=target):
                        self.assertIn(target.partition(".")[0], sys.stdlib_module_names)
