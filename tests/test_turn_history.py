"""Name-only citation stripping and ordered prior-turn messages."""

import importlib
import json
import unittest
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Literal, cast
from unittest.mock import patch

from test_turn_notice import (
    OVERFLOW_FORMS,
    SCOPE_NOTICE_CLOSING,
    SCOPE_NOTICE_HOLDINGS,
    SCOPE_NOTICE_OPENINGS,
    STATUTES_FORMS,
    STATUTES_NEAR_MISSES,
)

from gideon.casecite.found import CITE_FORMS, CiteForm, CiteKind, FoundCitation
from gideon.turn import history, notice
from gideon.turn.history import (
    CITATION_RULES,
    HistoryEntry,
    assemble_prior_turn_messages,
    citation_end,
    counted_name_only,
    name_only,
    prior_turn_messages,
)
from gideon.turn.research import RESEARCH_CONFIG
from gideon.turn.scope import SearchedCorpus

FIXTURE = Path(__file__).with_name("fixtures") / "turn" / "legal-prompt.json"
RENDERED_CITATIONS = FIXTURE.with_name("rendered-citation.json")


def history_fixture() -> tuple[tuple[HistoryEntry, ...], str]:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return tuple(HistoryEntry(**entry) for entry in fixture["history"]), fixture["name_only"]


def finding_at(
    text: str, fragment: str, form: CiteForm, pincite: str | None = None, *, kind: CiteKind = "case", after: int = 0,
) -> FoundCitation:
    start = text.index(fragment, after)
    return FoundCitation(start, start + len(fragment), form, kind, None, None, None, None, None, pincite)


def fixture_findings(text: str) -> tuple[FoundCitation, ...]:
    return (
        finding_at(text, "912 F.3d 386", "full", "397"),
        finding_at(text, "912 F.3d at 398", "short", "398"),
        finding_at(text, "Kestrel at 399", "reference", "at 399"),
        finding_at(text, "Id. at 400", "id", "at 400"),
        finding_at(text, "supra, at 401", "supra", "at 401"),
        finding_at(text, "supra.", "supra"),
        finding_at(text, "45 F.4th 100", "full", "112"),
        finding_at(text, "500 U.S. 1", "full", "5"),
        finding_at(text, "300 F.3d 10", "full"),
        finding_at(text, "12 F. App'x 300", "full"),
        finding_at(text, "371 U.S. 471", "full"),
        finding_at(text, "371 U.S. at ", "short"),
        finding_at(text, "18 U.S.C. § 3583", "full", "(e)(3)", kind="law"),
        finding_at(text, "371 U.S. at ", "short", after=text.index("Under Osprey")),
    )


class TurnHistory(unittest.TestCase):
    def test_rendered_fixture_uses_each_citation_form(self) -> None:
        entries, expected = history_fixture()
        text = entries[1].text
        findings = fixture_findings(text)
        self.assertEqual(CITATION_RULES.keys(), set(CITE_FORMS))
        self.assertEqual({finding.form for finding in findings}, set(CITE_FORMS))
        self.assertEqual(name_only(text, findings), expected)
        result = counted_name_only(text, findings)
        self.assertEqual(result.text, expected)
        self.assertEqual(result.citations_removed, sum(finding.kind == "case" for finding in findings))
        self.assertNotIn(result.text, repr(result))

    def test_source_markers_hold_notices_and_analysis_label_do_not_count_as_citations(self) -> None:
        text = (
            f" {notice.VERIFYING_PLACEHOLDER}\tThe fictitious harbor [SRC:1] {notice.REMOVAL_NOTICE} stayed open [2].\n"
            f"({notice.VERIFYING_PLACEHOLDER}\tnext) {notice.REMOVAL_NOTICE} {notice.ANALYSIS_LABEL} [analysis note]"
        )
        result = counted_name_only(text, ())
        self.assertEqual(result.text, "The fictitious harbor stayed open.\n(next) [analysis note]")
        self.assertEqual(result.citations_removed, 0)
        self.assertEqual(name_only(notice.NOTHING_SURVIVES_NOTICE, ()), notice.NOTHING_SURVIVES_NOTICE)

    def test_each_generated_closing_form_is_stripped_without_changing_the_citation_count(self) -> None:
        answer = "The fictitious notice rule follows Kestrel, 999 F.3d 246 (2098) [1]."
        finding = finding_at(answer, "999 F.3d 246", "full")
        corpus = SearchedCorpus(("Western Court of Example, N.D.", "Eastern Court of Example"), "2099-09-07")
        labels = ("corpus-2099-09-20", "corpus-2099-09-30")
        choices: tuple[Literal["scope", "every_instance"] | None, ...] = (None, "scope", "every_instance")
        expected = counted_name_only(answer, (finding,))
        self.assertEqual(expected.citations_removed, 1)
        for courts, choice, support, (checked, cited), (overflow, _, _) in product(
            (corpus.court_names, ()), choices, ("ok", "thin"), ((False, False), (True, False), (True, True)), OVERFLOW_FORMS,
        ):
            with self.subTest(courts=courts, choice=choice, support=support, checked=checked, cited=cited, overflow=overflow):
                block = notice.closing_block(
                    replace(corpus, court_names=courts), labels,
                    checked_text=checked, cited_text=cited, support_level=support, closing_sentence=choice, overflow=overflow,
                )
                stored = f"{answer}\n\n{block}" if block else answer
                self.assertEqual(counted_name_only(stored, (finding,)), expected)

    def test_stored_notice_loses_its_retired_label_sentence(self) -> None:
        opening = "Legal found nothing in GIDEON's corpus that supports an answer to this question."
        ending = "Rephrasing may help. A question about a source GIDEON does not hold cannot be answered here."
        for labels in ("corpus-2099-09-30", "corpus-2099-09-30, corpus-2099-09-20"):
            with self.subTest(labels=labels):
                prior = f"{opening}\n\nSearched: case law as of {labels}.\n\n{ending}"
                result = counted_name_only(prior, ())
                self.assertEqual(result.text, f"{opening}\n\n{ending}")
                self.assertEqual(result.citations_removed, 0)

    def test_stored_answer_loses_its_retired_footer(self) -> None:
        answer = "The fictitious harbor stayed open."
        for labels in ("corpus-2099-09-30", "corpus-2099-09-30, corpus-2099-09-20"):
            footer = (
                f"Quotes and pincites verified against GIDEON's corpus text ({labels}). "
                "Treatment signals come from explicit negative language in GIDEON's own corpus and detect nothing else — "
                "not point-specific overruling, statutory abrogation, implicit overruling, or anything decided after the snapshot. "
                "GIDEON is not a citator. Validate every authority in Westlaw or Lexis before filing or client reliance."
            )
            for paragraph_break in ("\n\n", "\r\n\r\n"):
                with self.subTest(labels=labels, paragraph_break=paragraph_break):
                    result = counted_name_only(answer + paragraph_break + footer, ())
                    self.assertEqual(result.text, answer)
                    self.assertEqual(result.citations_removed, 0)
            quoted = f"{answer} {footer} The note ends here."
            self.assertEqual(name_only(quoted, ()), quoted)

    def test_all_statutes_forms_are_stripped_with_the_other_closing_notes(self) -> None:
        answer = "Fictitious harbor ruling in Kestrel, 999 F.3d 246 (2098) [1]."
        finding = finding_at(answer, "999 F.3d 246", "full")
        expected = counted_name_only(answer, (finding,))
        self.assertEqual(expected.citations_removed, 1)
        corpus = SearchedCorpus(("Western Court of Example",), "2099-09-07")
        labels = ("corpus-2099-09-30",)
        for (facts, paragraph), support in product(STATUTES_FORMS, ("ok", "thin")):
            with self.subTest(facts=facts, support=support):
                block = notice.closing_block(
                    corpus, labels, checked_text=True, cited_text=True, support_level=support, statutes=facts,
                )
                self.assertIn(paragraph, block.split("\n\n"))
                stored = f"{answer}\n\n{block}"
                law = finding_at(stored, "18 U.S.C. § 9901A", "full", kind="law", after=len(answer))
                self.assertEqual(counted_name_only(stored, (finding, law)), expected)

    def test_statutes_near_misses_stay_in_history(self) -> None:
        for paragraph in STATUTES_NEAR_MISSES:
            with self.subTest(paragraph=paragraph):
                text = f"Fictitious answer.\n\n{paragraph}"
                result = counted_name_only(text, ())
                self.assertEqual(result.text, text)
                self.assertEqual(result.citations_removed, 0)

    def test_looked_for_references_leave_together_and_only_the_answers_own_cite_counts(self) -> None:
        answer = "The fictitious panel followed Kestrel, 999 F.3d 246 (2098)."
        cite = "999 F.9th 9999"
        items = (notice.LookedForItem("case_cite", cite), notice.LookedForItem("docket"))
        facts = notice.LookedForFacts(True, items, not_found=items, every_missed=True)
        corpus = SearchedCorpus((), "2099-09-07")
        stored = notice.abstention_notice(corpus, (), facts=facts)
        opening, paragraph, close = stored.split("\n\n")
        self.assertIn("a docket number", paragraph)
        text = f"{answer}\n\n{stored}"
        findings = (
            finding_at(text, "999 F.3d 246", "full"),
            finding_at(text, cite, "full"),
            finding_at(text, cite, "full", after=text.index(cite) + len(cite)),
        )
        result = counted_name_only(text, findings)
        self.assertEqual(result.text, f"The fictitious panel followed Kestrel (2098).\n\n{opening}\n\n{close}")
        self.assertEqual(result.citations_removed, 1)

    def test_a_stored_abstention_loses_the_whole_looked_for_paragraph_for_a_named_case(self) -> None:
        items = (notice.LookedForItem("case_name"),)
        facts = notice.LookedForFacts(True, items, not_found=items, every_missed=True)
        stored = notice.abstention_notice(SearchedCorpus((), "2099-09-07"), (), facts=facts)
        opening, paragraph, close = stored.split("\n\n")
        self.assertIn("a case named by its parties", paragraph)
        self.assertEqual(counted_name_only(stored, ()).text, f"{opening}\n\n{close}")

    def test_empty_result_loses_the_searched_sentence_and_keeps_its_scope_sentence(self) -> None:
        corpus = SearchedCorpus(("Western Court of Example",), "2099-09-07")
        outside = ("Eastern Court of Example",)
        result = counted_name_only(notice.empty_result(corpus, outside), ())
        self.assertEqual(result.text, notice.empty_result(SearchedCorpus((), corpus.case_law_date), outside))
        self.assertTrue(result.text.endswith(notice.EXISTENCE_SCOPE))
        self.assertEqual(result.citations_removed, 0)

    def test_scope_notice_stays_whole_in_the_name_only_form(self) -> None:
        text = "\n\n".join((SCOPE_NOTICE_OPENINGS[0], SCOPE_NOTICE_HOLDINGS[0], SCOPE_NOTICE_CLOSING))
        result = counted_name_only(text, ())
        self.assertEqual(result.text, text)
        self.assertEqual(result.citations_removed, 0)

    def test_closing_patterns_keep_nonmatching_prose(self) -> None:
        text = "The fictitious answer used these words.\n\nSearched: case law as of the example date."
        self.assertEqual(name_only(text, ()), text)

    def test_name_only_keeps_the_court_and_risk_parentheticals(self) -> None:
        name = "Fictitious Lantern v. Beacon"
        cite = "999 F.3d 246"
        court_and_year = "(6th Cir. 2097)"
        risk = "(overruled in part — see Fictitious Kestrel, 1st Cir. 2098)"
        for suffix, pin in (
            (f", 254 {court_and_year}", "254"),
            (f" {court_and_year} {notice.UNPINCITEABLE_LINE}", None),
        ):
            with self.subTest(pin=pin):
                text = f"See {name}, {cite}{suffix} {risk} [3]."
                finding = finding_at(text, cite, "full", pin)
                result = counted_name_only(text, (finding,))
                self.assertEqual(result.text, f"See {name} {court_and_year} {risk}.")
                self.assertEqual(result.citations_removed, 1)

    def test_name_only_keeps_the_en_banc_parenthetical_of_a_stored_answer(self) -> None:
        fixture = json.loads(RENDERED_CITATIONS.read_text(encoding="utf-8"))
        example = fixture["examples"]["en banc with a pincite"]
        facts = fixture["defaults"] | example["hit"]
        reporter, = facts["reporter_cites"]
        text = f"See {example['expected']}."
        finding = finding_at(text, reporter, "full", example["mention"]["pages"])
        result = counted_name_only(text, (finding,))
        self.assertEqual(result.text, f"See {facts['case_name']} ({facts['court_form']} {facts['decided_date'][:4]}) (en banc).")
        self.assertEqual(result.citations_removed, 1)

    def test_name_only_keeps_a_flattened_labelled_header_and_both_footnote_tails(self) -> None:
        case = json.loads(FIXTURE.with_name("answer-looks.json").read_text(encoding="utf-8"))["labelled-writings"]
        parent, footnote = case["passages"][1:3]
        paragraph = case["cards"]["history"].split("\n\n")[1]
        subject = parent["name"].removesuffix(" [2]")
        self.assertEqual(
            counted_name_only(paragraph, ()).text,
            f"{subject} {parent['writing_label']}. {parent['document']} {footnote['document']}",
        )
        fixture = json.loads(RENDERED_CITATIONS.read_text(encoding="utf-8"))
        facts = fixture["defaults"]
        reporter, = facts["reporter_cites"]
        court_year = f"({facts['court_form']} {facts['decided_date'][:4]})"
        forms: tuple[tuple[CiteForm, str], ...] = (
            ("full", f"{facts['case_name']} {court_year}"), ("short", facts["case_name"].split(" v. ")[0]),
        )
        for form, lead in forms:
            with self.subTest(form=form):
                example = fixture["examples"][f"{form} footnote with named concurrence"]
                hit = example["hit"]
                text = example["expected"]
                finding = finding_at(text, reporter, form)
                result = counted_name_only(text, (finding,))
                self.assertEqual(result.text, f"{lead} ({hit['parent_section_author']}, J., concurring) [fn {hit['footnote_label']}]")
                self.assertEqual(result.citations_removed, 1)

    def test_rendered_citation_ranges_are_removed_in_both_forms(self) -> None:
        fixture = json.loads(RENDERED_CITATIONS.read_text(encoding="utf-8"))
        reporter, = fixture["defaults"]["reporter_cites"]
        for form, reference, expected in (
            ("full", reporter, "Beacon v. Lantern (6th Cir. 2020)"),
            ("short", f"{reporter.rsplit(maxsplit=1)[0]} at ", "Beacon"),
        ):
            with self.subTest(form=form):
                text = fixture["examples"][f"{form} reporter citation with a page range"]["expected"]
                result = counted_name_only(text, (finding_at(text, reference, cast(CiteForm, form)),))
                self.assertEqual(result.text, expected)
                self.assertEqual(result.citations_removed, 1)

    def test_name_only_keeps_the_named_dissent_label(self) -> None:
        fixture = json.loads(RENDERED_CITATIONS.read_text(encoding="utf-8"))
        example = fixture["examples"]["named dissent with a pincite and persuasive badge"]
        hit, rendered = example["hit"], example["expected"]
        reporter, = hit["reporter_cites"]
        pages = example["mention"]["pages"]
        result = counted_name_only(rendered, (finding_at(rendered, reporter, "full", pages),))
        expected = rendered.removesuffix(f" [{hit['number']}]").replace(f", {reporter}, {pages}", "", 1)
        self.assertEqual(result.text, expected)
        self.assertEqual(result.citations_removed, 1)

    def test_rendered_docket_examples_keep_their_name_and_attribution(self) -> None:
        fixture = json.loads(RENDERED_CITATIONS.read_text(encoding="utf-8"))
        for label, example in fixture["examples"].items():
            hit = fixture["defaults"] | example["hit"]
            docket = hit["docket"]
            rendered = example["expected"]
            if not docket or docket not in rendered:
                continue
            with self.subTest(label=label):
                reference = docket if docket.startswith(("No.", "Nos.")) else f"No. {docket}"
                name, attribution = rendered.removesuffix(f" [{hit['number']}]").split(reference, 1)
                expected = (name.removesuffix(", ") + attribution).strip()
                result = counted_name_only(rendered, ())
                self.assertEqual(result.text, expected)
                self.assertEqual(result.citations_removed, 1)
                self.assertEqual(name_only(rendered, ()), expected)

    def test_a_docket_list_counts_once_and_leaves_labels_badges_and_punctuation(self) -> None:
        for separator in (", ", " and ", " & ", ", and "):
            with self.subTest(separator=separator):
                text = f"Fictitious Beacon, Nos. 1:20-cv-00123{separator}99-101 (dissenting opinion) [unpublished] [6]."
                result = counted_name_only(text, ())
                self.assertEqual(result.text, "Fictitious Beacon (dissenting opinion) [unpublished].")
                self.assertEqual(result.citations_removed, 1)

    def test_a_public_law_number_is_not_a_docket(self) -> None:
        for text, expected in (
            ("The fictitious act is Pub. L. No. 115-391.", "The fictitious act is Pub. L. No. 115-391."),
            ("The fictitious act is Pub. L. No. 115-391.", "The fictitious act is Pub. L. No. 115-391."),
            ("The fictitious act is Pub. L.\nNo. 115-391.", "The fictitious act is Pub. L.\nNo. 115-391."),
            (
                "The fictitious acts are pub. l. Nos. 115-391 and 116-12 [2].",
                "The fictitious acts are pub. l. Nos. 115-391 and 116-12.",
            ),
        ):
            with self.subTest(text=text):
                result = counted_name_only(text, ())
                self.assertEqual(result.text, expected)
                self.assertEqual(result.citations_removed, 0)

    def test_a_prose_number_is_not_a_docket(self) -> None:
        text = "No. 5 in the fictitious harbor's queue was a tugboat."
        result = counted_name_only(text, ())
        self.assertEqual(result.text, text)
        self.assertEqual(result.citations_removed, 0)

    def test_prior_messages_keep_user_text_and_entry_order(self) -> None:
        entries, expected = history_fixture()
        user, assistant, follow_up = entries
        messages = [
            {"role": "user", "content": user.text},
            {"role": "assistant", "content": expected},
            {"role": "user", "content": follow_up.text},
        ]
        self.assertEqual(prior_turn_messages(entries, {1: fixture_findings(assistant.text)}), messages)
        self.assertEqual(assemble_prior_turn_messages(entries, {1: expected}), messages)
        self.assertNotIn(assistant.text, repr(assistant))
        self.assertEqual(prior_turn_messages((), {}), [])

    def test_reference_without_a_pin_keeps_the_name(self) -> None:
        text = "The fictitious opinion cites Kestrel v. Lantern."
        finding = finding_at(text, "Kestrel v. Lantern", "reference")
        self.assertEqual(name_only(text, (finding,)), text)
        self.assertEqual(counted_name_only(text, (finding,)).citations_removed, 0)

    def test_citation_end_includes_the_page_run_for_each_form(self) -> None:
        cases: tuple[tuple[CiteForm, str, str, str | None], ...] = (
            ("full", "2097 WL 123456", "2097 WL 123456, at *5–7", "at *5"),
            ("short", "999 F.3d at ", "999 F.3d at 250–52, 254", None),
            ("id", "Id. at 250", "Id. at 250–52", "at 250"),
            ("supra", "supra.", "supra", None),
            ("reference", "Lantern at 250", "Lantern at 250–52", "at 250"),
        )
        for form, fragment, whole_citation, pincite in cases:
            with self.subTest(form=form):
                text = f"[FICTIONAL TEST ANSWER] See {whole_citation}. The harbor remained closed."
                finding = finding_at(text, fragment, form, pincite)
                end = citation_end(text, finding)
                self.assertEqual(text[finding.start:end], whole_citation)

    def test_the_strip_keeps_the_named_reference_before_its_page_run(self) -> None:
        text = "[FICTIONAL TEST ANSWER] See Lantern at 250–52, 254."
        finding = finding_at(text, "Lantern at 250", "reference", "at 250")

        self.assertEqual(citation_end(text, finding), text.rindex("."))
        self.assertEqual(name_only(text, (finding,)), "[FICTIONAL TEST ANSWER] See Lantern.")

    def test_attached_page_ranges_and_lists_are_removed(self) -> None:
        full = "371 U.S. 471"
        short = "371 U.S. at "
        cases: tuple[tuple[str, CiteForm, str], ...] = (
            (full, "full", ", 485–86 (1963) [6]."),
            (full, "full", ", 485–86, 489 (1963) [6]."),
            (short, "short", "485–86 (1963) [6]."),
            (short, "short", "485–86, 489, 491 (1963) [6]."),
            ("371 U.S. at 485", "short", "–86 (1963) [6]."),
        )
        for cite, form, suffix in cases:
            with self.subTest(cite=cite, suffix=suffix):
                text = f"The fictitious rule comes from Osprey, {cite}{suffix}"
                finding = finding_at(text, cite, form)
                self.assertEqual(name_only(text, (finding,)), "The fictitious rule comes from Osprey (1963).")

    def test_comma_suffix_stays_when_it_ends_in_a_prose_figure(self) -> None:
        for suffix in (
            ", 14 months elapsed.", ", 489, 14 months elapsed.", ", 14.5 months elapsed.",
            ", 14 (of 20) petitions were timely.", ", 14 (all filed in 2020) were timely.",
        ):
            with self.subTest(suffix=suffix):
                cite = "371 U.S. at "
                text = f"Under fictitious Osprey, {cite}485–86{suffix}"
                finding = finding_at(text, cite, "short")
                self.assertEqual(name_only(text, (finding,)), f"Under fictitious Osprey{suffix}")

    def test_full_span_requires_a_comma_before_its_pin(self) -> None:
        cite = "371 U.S. 471"
        text = f"After fictitious Osprey, {cite} (1963), 485 permits expired."
        finding = finding_at(text, cite, "full", "485")
        self.assertEqual(name_only(text, (finding,)), "After fictitious Osprey (1963), 485 permits expired.")

    def test_full_span_removes_the_reported_pin_before_a_prose_figure(self) -> None:
        cite = "371 U.S. 471"
        text = f"Under fictitious Osprey, {cite}, 485, 14 months elapsed."
        finding = finding_at(text, cite, "full", "485")
        self.assertEqual(name_only(text, (finding,)), "Under fictitious Osprey, 14 months elapsed.")

    def test_pages_before_a_year_parenthetical_are_removed_when_prose_follows(self) -> None:
        cite = "371 U.S. 471"
        for parenthetical in ("(1963)", "(6th Cir. 1963)", "(N.D. Ill. Mar. 3, 1963)"):
            with self.subTest(parenthetical=parenthetical):
                text = f"Fictitious Osprey, {cite}, 485–86, 489 {parenthetical} supports relief."
                finding = finding_at(text, cite, "full")
                self.assertEqual(name_only(text, (finding,)), f"Fictitious Osprey {parenthetical} supports relief.")

    def test_full_span_removes_a_reported_star_page_pin(self) -> None:
        cite = "2019 WL 123456"
        text = f"Fictitious Harbor, {cite}, at *5 (6th Cir. 2019) [1]."
        finding = finding_at(text, cite, "full", "at *5")
        self.assertEqual(name_only(text, (finding,)), "Fictitious Harbor (6th Cir. 2019).")

    def test_full_span_removes_the_reported_pin_before_prose(self) -> None:
        cite = "371 U.S. 471"
        for pincite, pages in (("485", "485"), ("485–86", "485–86")):
            with self.subTest(pincite=pincite):
                text = f"The discussion in fictitious Osprey, {cite}, {pages} supports relief."
                finding = finding_at(text, cite, "full", pincite)
                self.assertEqual(name_only(text, (finding,)), "The discussion in fictitious Osprey supports relief.")

    def test_invalid_findings_refuse_without_answer_text(self) -> None:
        text = "Fictitious answer sentinel mentions Osprey, 371 U.S. 471."
        finding = finding_at(text, "371 U.S. 471", "full")
        for findings, error in (
            ((replace(finding, end=len(text) + 1),), "outside the answer"),
            ((finding, replace(finding, start=finding.start + 1)), "overlapping citation"),
            ((replace(finding, form=cast(CiteForm, text)),), "unsupported citation form"),
        ):
            with self.subTest(error=error):
                with self.assertRaisesRegex(ValueError, error) as refused:
                    name_only(text, findings)
                self.assertNotIn(text, str(refused.exception))

    def test_invalid_role_refuses_without_entry_text(self) -> None:
        text = "Fictitious entry sentinel"
        for build in (prior_turn_messages, assemble_prior_turn_messages):
            with self.subTest(build=build.__name__):
                with self.assertRaisesRegex(ValueError, "unsupported history role") as refused:
                    build((HistoryEntry(text, text),), {})
                self.assertNotIn(text, str(refused.exception))

    def test_assembly_requires_a_stripped_answer_at_the_assistant_entry_position(self) -> None:
        entries, expected = history_fixture()
        with self.assertRaisesRegex(ValueError, "missing stripped answer at history position 1"):
            assemble_prior_turn_messages(entries, {0: expected})

    def test_unsupported_history_form_is_refused(self) -> None:
        with (
            patch.object(history, "RESEARCH_CONFIG", {**RESEARCH_CONFIG, "history_form": "fixture form"}),
            self.assertRaisesRegex(ValueError, "history_form"),
        ):
            prior_turn_messages((), {})


try:
    importlib.import_module("eyecite")
except ImportError:
    EYECITE_AVAILABLE = False
else:
    EYECITE_AVAILABLE = True


@unittest.skipUnless(EYECITE_AVAILABLE, "eyecite runs only inside the pinned image")
class EyeciteHistory(unittest.TestCase):
    def test_same_fixture_through_real_adapter(self) -> None:
        from gideon.casecite.adapter import find_citations

        entries, expected = history_fixture()
        text = entries[1].text
        self.assertEqual(name_only(text, find_citations(text)), expected)
