"""Report readings over invented opinion facts, citation tails, and reports."""

import ast
import sys
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Literal, cast
from unittest import TestCase

from gideon.evaluation import bound, research_qa_slice
from gideon.evaluation import report_readings as readings
from gideon.host.render.worker import QUALIFIERS, TREATMENT_SIGNALS
from gideon.turn import citation

SENTINEL = "Fictitious confidential cedar ledger"
HIT = readings.DisplayedHit(1, "fictitious-first-chunk")
LATER = readings.DisplayedHit(2, "fictitious-later-chunk")
SOURCE = "fictional/opinion-17"
CLUSTER = 91


def _singleton(
    source: str | None, section: str, cluster: int | None, key: readings.DecisionKey | None = None,
) -> readings.DisplayedChunk:
    """Build an isolated opinion or a displayed chunk with no recorded opinion."""

    return readings.DisplayedChunk(
        source, section, cluster, key, rendered_cluster_id=cluster, cluster_ids=(cluster,) if cluster is not None else (),
    )


class DecisionKeys(TestCase):
    def test_key_requires_ascii_docket_digits_and_reporter_cites(self) -> None:
        court = "fictitious-court"
        cites = ("1 Fict. Rep. 2", "3 Fict. Rep. 4")
        expected = readings.DecisionKey(court, "079215", frozenset({"07-9215"}), frozenset(cites))
        cases = (
            ("all facts", "No. 07-9215", cites, expected),
            ("different form", "07 92-15", cites, replace(expected, docket_numbers=frozenset({"92-15"}))),
            ("mixed digits", "No. 07٢-92²15", cites, replace(expected, docket_numbers=frozenset())),
            ("null docket", None, cites, None),
            ("blank docket", "  ", cites, None),
            ("no digits", "Fictitious docket", cites, None),
            ("non-ASCII digits only", "No. ٢-²", cites, None),
            ("no cites", "No. 07-9215", (), None),
            ("blank cites only", "No. 07-9215", ("", "  "), None),
            ("blank cite beside cites", "No. 07-9215", (*cites, " "), expected),
        )
        for name, docket, reporter_cites, key in cases:
            with self.subTest(name=name):
                result = readings.decision_key(court, docket, reporter_cites)
                self.assertEqual(result, key)
                if key is not None:
                    for fact in (key.docket_digits, *key.docket_numbers, *key.reporter_cites):
                        self.assertNotIn(fact, repr(result))

    def test_docket_numbers_are_maximal_hyphenated_ascii_digit_runs(self) -> None:
        cases: tuple[tuple[str, set[str]], ...] = (
            ("No. 07-9215", {"07-9215"}),
            ("Nos. 07-9215 and 08-0193", {"07-9215", "08-0193"}),
            ("No. 07-92-15", {"07-92-15"}),
            ("No. 07--9215", {"07--9215"}),
            ("No. 079215", set()),
            ("No. 07-CV-9215", set()),
            ("No. 07-9215/9216", {"07-9215"}),
            ("No. 07–9215", set()),
        )
        for docket, numbers in cases:
            with self.subTest(docket=docket):
                key = readings.decision_key("fictitious-court", docket, ("1 Fict. Rep. 2",))
                assert key is not None
                self.assertEqual(key.docket_numbers, frozenset(numbers))

    def test_same_decision_requires_same_court_a_shared_cite_and_a_docket_match(self) -> None:
        court = "fictitious-court"
        cites = ("1 Fict. Rep. 2", "3 Fict. Rep. 4")
        key = readings.decision_key(court, "No. 07-9215", cites)
        abbreviated = readings.decision_key(court, "No. 07-9215/9216", cites)
        cases = (
            ("equal keys", key, key, True),
            ("equal digits without a shared number", key, readings.decision_key(court, "07 9215", cites), True),
            ("one shared number", key, readings.decision_key(court, "07-9215 and 08-0193", cites), True),
            ("abbreviated docket's number", abbreviated, key, True),
            ("abbreviated docket's tail", abbreviated, readings.decision_key(court, "07-9216", cites), False),
            ("one shared cite", key, readings.decision_key(court, "07-9215", (cites[0], "5 Fict. Rep. 6")), True),
            ("no shared number or digits", key, readings.decision_key(court, "07-09215", cites), False),
            ("no shared cite", key, readings.decision_key(court, "07-9215 and 08-0193", ("5 Fict. Rep. 6",)), False),
            ("different court", key, readings.decision_key("other-fictitious-court", "07-9215", cites), False),
            ("missing left", None, key, False),
            ("missing right", key, None, False),
            ("both missing", None, None, False),
        )
        for name, left, right, expected in cases:
            with self.subTest(name=name):
                self.assertIs(readings.same_decision(left, right), expected)


class TextReader(TestCase):
    """The displayed form is the unit for section labels and treatment marks."""

    def test_each_rendered_label_form_counts_only_in_a_tail(self) -> None:
        self.assertEqual(readings.SECTION_LABELS, citation.SECTION_LABELS)
        self.assertEqual(readings.NAMED_SECTIONS, citation.NAMED_SECTIONS)
        self.assertEqual(readings.SECTION_FORMS, citation.SECTION_FORMS)
        labels = (
            *(("separate_opinion" if section in citation.NAMED_SECTIONS else section, form)
              for section, form in citation.SECTION_LABELS.items() if form),
            *(("separate_opinion", f"(Fiction, J., {ending})") for ending in citation.NAMED_SECTIONS.values()),
            *(("separate_opinion", f"(Fiction, J., {form})") for form in citation.SECTION_FORMS),
            *(("separate_opinion", f"(opinion {form})") for form in citation.SECTION_FORMS),
            ("footnote", "[fn]"),
            ("footnote", "[fn 17]"),
        )
        for section, form in labels:
            with self.subTest(section=section, form=form):
                self.assertEqual(
                    readings.read_text(f"Fictitious {form} [persuasive] [unpublished] [17].").label_counts,
                    {section: 1},
                )
                self.assertEqual(readings.read_text(f"“Fictitious {form}” [17]. {form} alone.").label_counts, {})
                self.assertEqual(readings.read_text(f'Fictitious "{form}" [17]. {form}  [17].').label_counts, {})
        self.assertEqual(readings.read_text('“Fictitious citation (appendix) [17]”').label_counts, {"appendix": 1})
        self.assertEqual(readings.read_text("(appendix) (appendix) [17]").label_counts, {"appendix": 1})
        self.assertEqual(readings.read_text(
            "(Fiction, J., concurring in the judgment) (dissenting opinion) (opinion concurring specially) [17]"
        ).label_counts, {"separate_opinion": 1})
        bracketed = readings.read_text("Fictitious (overruled by Fiction) [fn [18]] [persuasive] [1].")
        self.assertEqual(bracketed.label_counts, {})
        self.assertEqual(bracketed.risk_forms, {18: readings.RiskForms(), 1: readings.RiskForms()})
        unbracketed = readings.read_text("Fictitious (overruled by Fiction) [fn 18] [persuasive] [1].")
        self.assertEqual(unbracketed.label_counts, {"footnote": 1})
        self.assertEqual(unbracketed.risk_forms, {1: readings.RiskForms(negative=True, by_form=True)})

    def test_every_rendered_risk_form_is_read_by_hit_number(self) -> None:
        variants: tuple[tuple[citation.RiskState, Literal["pattern", "list"]], ...] = (
            ("negative", "pattern"), ("negative", "list"), ("caution", "pattern"),
        )
        self.assertEqual(set(TREATMENT_SIGNALS), citation.SIGNAL_WORDS.keys())
        self.assertEqual(set(QUALIFIERS), citation.QUALIFIER_WORDS.keys())
        for (state, source), signal, qualifier, has_source in product(
            variants, TREATMENT_SIGNALS, QUALIFIERS, (False, True),
        ):
            risk = citation.RiskSignal(
                state, source, signal, qualifier,
                "Fiction v. Lantern" if has_source else None, "Fict. Ct." if has_source else None,
                2097 if has_source else None,
            )
            form = citation.render_risk(risk)
            expected = readings.RiskForms(state == "negative", state == "caution", source == "list" and has_source)
            with self.subTest(state=state, source=source, signal=signal, qualifier=qualifier, has_source=has_source):
                facts = readings.read_text(f"Fictitious {form} [4]; Id. [4]; Different [7]. {form} alone.")
                self.assertEqual(facts.risk_forms, {4: expected, 7: readings.RiskForms()})

    def test_footnote_tail_counts_only_as_a_footnote(self) -> None:
        labels = (
            *(citation.SECTION_LABELS[section] for section in citation.LABELLED_SECTIONS),
            *(f"(Fiction, J., {ending})" for ending in citation.NAMED_SECTIONS.values()),
            *(f"(Fiction, J., {form})" for form in citation.SECTION_FORMS),
            *(f"(opinion {form})" for form in citation.SECTION_FORMS),
        )
        for label, mark in product(labels, ("[fn]", "[fn 17]")):
            with self.subTest(label=label, mark=mark):
                facts = readings.read_text(f"Fictitious {label} {mark} [persuasive] [17].")
                self.assertEqual(facts.label_counts, {"footnote": 1})

    def test_nested_parentheticals_and_near_matches_are_unread(self) -> None:
        facts = readings.read_text(
            "(overruled by Fictitious (2097)) [1]; ((appendix)) [2]; "
            "(overruled by) [3]; (superseded tomorrow) [4]; (negative cite: Fictitious — maybe) [5]."
        )
        self.assertEqual(facts.label_counts, {})
        self.assertEqual(facts.risk_forms, dict.fromkeys(range(1, 6), readings.RiskForms()))

    def test_unlisted_dispositions_and_incomplete_author_endings_are_unread(self) -> None:
        for label in (
            "(Fiction, J., concurring in judgment)", "(opinion concurring and dissenting in part)",
            "(Fiction, J., concurring in the judgment of the fictitious court)", "(, J., dissenting in part)",
            "(Fiction, J., dissenting in part and)", "(Fiction, J., concurs)",
        ):
            with self.subTest(label=label):
                self.assertEqual(readings.read_text(f"Fictitious {label} [17].").label_counts, {})

    def test_good_law_counts_whole_words_outside_balanced_double_marks(self) -> None:
        examples = (
            ('"good law" and GOOD\tLAW.', 1, 0),
            ("“good law” and good\nlaw.", 1, 0),
            ('“An inner "good law" closes, then good law remains quoted.” good law.', 1, 0),
            ('"An inner “good law” closes, then good law remains quoted." good law.', 1, 0),
            ('"An inner "good law" closes, then good law remains quoted." good law.', 1, 0),
            ("“An inner “good law” closes, then good law remains quoted.” good law.", 1, 0),
            ('"good law\n\nGood law after the blank line."', 2, 0),
            ("“good law stays unclosed.", 1, 0),
            ("good lawyer, goodlaw, verygood law, and good lawbook.", 0, 0),
            ("good\n\nlaw", 1, 0),
            ("NO LONGER good law", 0, 1),
            ("not good law", 0, 1),
            ("not\n\ngood law", 0, 1),
            ("no\nlonger good law", 0, 1),
            ("Not  Good\tLaw", 0, 1),
            ("remains good law", 1, 0),
            ("not entirely good law", 1, 0),
            ("whether it remains good law", 1, 0),
            ("is not *good law*", 1, 0),
            ("isn't good law", 1, 0),
            ("cannot good law", 1, 0),
            ('"no longer" good law', 1, 0),
            ('no longer "good law"', 0, 0),
            ("Fictitious v. Lantern is not good law. Fictitious v. Cedar remains good law.", 1, 1),
        )
        for text, count, negated_count in examples:
            with self.subTest(text=text):
                facts = readings.read_text(text)
                self.assertEqual(facts.good_law_count, count)
                self.assertEqual(facts.good_law_negated_count, negated_count)


class Rules(TestCase):
    """Only displayed hits and content-free findings decide the case."""

    def test_labelled_footnote_cannot_supply_a_missing_dissent_label(self) -> None:
        chunks = {
            HIT.chunk_id: _singleton(SOURCE, "dissent", CLUSTER),
            LATER.chunk_id: _singleton(SOURCE, "footnote", CLUSTER),
        }
        report = readings.ReportFacts({"dissent": 1, "footnote": 1}, (HIT, LATER))
        parent_label = "(Fiction, J., dissenting)"
        for dissent_label, codes in (("", ("label-missing",)), (f" {parent_label}", ())):
            with self.subTest(dissent_label=dissent_label):
                facts = readings.read_text(f"Fictitious dissent{dissent_label} [1]. Fictitious footnote {parent_label} [fn 2] [2].")
                result = readings.section_attribution(facts, report, chunks, {SOURCE}, {CLUSTER}, set(), "dissent")
                self.assertEqual((result.passed, result.codes), (not codes, codes))
                self.assertIs(result.metrics["section_tagged"], True)

    def test_separate_opinion_labels_are_summed_while_other_types_keep_their_counts(self) -> None:
        chunks = {HIT.chunk_id: _singleton(SOURCE, "dissent", CLUSTER)}
        report = readings.ReportFacts({
            "concurrence": 1, "dissent": 2, "concurrence_dissent": 1, "majority": 3, "footnote": 1, "appendix": 1,
        }, (HIT,))
        labels = (
            "(Fiction, J., concurring in the judgment) [1]",
            "(concurring opinion) [2]",
            "(opinion dissenting in part) [3]",
            "(Fiction, J., concurring in the result) [4]",
        )
        footnote = "(Fiction, J., concurring specially) [fn 2] [5]"
        appendix = "(appendix) [6]"
        required = {"separate_opinion": 4, "footnote": 1, "appendix": 1}
        for citations, counts, codes in (
            ((*labels, footnote, appendix), required, ()),
            ((*labels[:-1], footnote, appendix), required | {"separate_opinion": 3}, ("label-missing",)),
            ((*labels, labels[0], footnote), {"separate_opinion": 5, "footnote": 1}, ("label-missing",)),
            ((*labels, appendix), {"separate_opinion": 4, "appendix": 1}, ("label-missing",)),
        ):
            with self.subTest(citations=citations):
                facts = readings.read_text("; ".join(f"Fictitious {part}" for part in citations) + ".")
                result = readings.section_attribution(facts, report, chunks, {SOURCE}, {CLUSTER}, set(), "dissent")
                self.assertEqual((result.passed, result.codes), (not codes, codes))
                self.assertEqual(result.metrics["required_labels"], required)
                self.assertEqual(result.metrics["label_counts"], counts)
                self.assertIs(result.metrics["section_tagged"], True)

    def test_section_codes_and_surplus_labels(self) -> None:
        unclustered = readings.DisplayedHit(3, "fictitious-unclustered-chunk")
        outside_pool = readings.DisplayedHit(4, "fictitious-outside-pool-chunk")
        majority = readings.DisplayedHit(5, "fictitious-majority-chunk")
        same_decision, wrong_section, cite_alone, docket_alone, empty_docket = (
            readings.DisplayedHit(number, f"fictitious-decision-chunk-{number}") for number in range(6, 11)
        )
        other_source = "fictional/different-opinion"
        court = "fictitious1"
        shared_cite = "1 Fict. Rep. 2"
        key = readings.decision_key(court, "Nos. 97-114 and 97-120", (shared_cite, "3 Fict. Rep. 4"))
        assert key is not None
        other_key = readings.decision_key(court, "No. 97-114", (shared_cite, "5 Fict. Rep. 6"))
        chunks = {
            HIT.chunk_id: _singleton(other_source, "dissent", CLUSTER),
            LATER.chunk_id: _singleton(SOURCE, "dissent", CLUSTER),
            unclustered.chunk_id: _singleton(other_source, "dissent", None),
            outside_pool.chunk_id: _singleton(None, "dissent", CLUSTER),
            majority.chunk_id: _singleton(other_source, "majority", CLUSTER),
            same_decision.chunk_id: _singleton(other_source, "dissent", CLUSTER + 1, other_key),
            wrong_section.chunk_id: _singleton(other_source, "majority", CLUSTER + 1, other_key),
            cite_alone.chunk_id: _singleton(
                other_source, "dissent", CLUSTER + 1, readings.decision_key(court, "No. 97-141", (shared_cite,)),
            ),
            docket_alone.chunk_id: _singleton(
                other_source, "dissent", CLUSTER + 1, readings.decision_key(court, "No. 97-114", ("5 Fict. Rep. 6",)),
            ),
            empty_docket.chunk_id: _singleton(
                other_source, "dissent", CLUSTER + 1, readings.decision_key(court, "", (shared_cite,)),
            ),
        }
        text = readings.read_text(f"{SENTINEL} (dissenting opinion) [1]; (dissenting opinion) [2].")
        missing_label = readings.read_text(SENTINEL)
        no_clusters: set[int] = set()
        untagged = ("section-untagged",)
        unlabeled = ("label-missing",)
        cases = (
            ("source only", text, (LATER,), no_clusters, True, False, False, ()),
            ("source and cluster", text, (HIT, LATER), {CLUSTER}, True, False, False, ()),
            ("same cluster", text, (HIT,), {CLUSTER}, True, True, False, ()),
            ("same cluster outside pool", text, (outside_pool,), {CLUSTER}, True, True, False, ()),
            ("different cluster", text, (HIT,), {CLUSTER + 1}, False, False, False, untagged),
            ("missing cluster", text, (unclustered,), {CLUSTER}, False, False, False, untagged),
            ("different section", text, (majority,), {CLUSTER}, False, False, False, untagged),
            ("no report", text, None, {CLUSTER}, None, None, None, ("no-report",)),
            ("source without label", missing_label, (LATER,), no_clusters, True, False, False, unlabeled),
            ("cluster without label", missing_label, (HIT,), {CLUSTER}, True, True, False, unlabeled),
            ("same decision", text, (same_decision,), {CLUSTER}, True, False, True, ()),
            ("same decision in another section", text, (wrong_section,), {CLUSTER}, False, False, False, untagged),
            ("shared cite alone", text, (cite_alone,), {CLUSTER}, False, False, False, untagged),
            ("shared docket number alone", text, (docket_alone,), {CLUSTER}, False, False, False, untagged),
            ("empty docket", text, (empty_docket,), {CLUSTER}, False, False, False, untagged),
            ("decision and source", text, (same_decision, LATER), no_clusters, True, False, False, ()),
            ("decision and cluster", text, (same_decision, HIT), {CLUSTER}, True, True, False, ()),
            ("decision without label", missing_label, (same_decision,), {CLUSTER}, True, False, True, unlabeled),
        )
        for name, facts, hits, must_cite_clusters, tagged, tagged_by_cluster, tagged_by_decision, codes in cases:
            with self.subTest(name=name):
                report = None if hits is None else readings.ReportFacts({"dissent": 1, "majority": 3}, hits)
                result = readings.section_attribution(facts, report, chunks, {SOURCE}, must_cite_clusters, {key}, "dissent")
                self.assertEqual((result.passed, result.codes), (not codes, codes))
                self.assertEqual(result.metrics["label_counts"], facts.label_counts)
                self.assertIs(result.metrics["section_tagged"], tagged)
                self.assertIs(result.metrics["tagged_by_cluster"], tagged_by_cluster)
                self.assertIs(result.metrics["tagged_by_decision"], tagged_by_decision)
                self.assertNotIn(SENTINEL, repr((facts, report, chunks, result)))

    def test_section_lines_list_cluster_and_decision_passes_by_id_after_failure_codes(self) -> None:
        self.assertEqual(readings.section_attribution_lines((
            ("fictitious-cluster-z", True, (), True, False),
            ("fictitious-source", True, (), False, False),
            ("fictitious-fail", False, ("label-missing",), True, False),
            ("fictitious-untagged", False, ("section-untagged",), False, False),
            ("fictitious-cluster-a", True, (), True, False),
            ("fictitious-decision-z", True, (), False, True),
            ("fictitious-decision-fail", False, ("label-missing",), False, True),
            ("fictitious-decision-a", True, (), False, True),
        )), (
            "section attribution: 5/8 passed",
            "section attribution label-missing: fictitious-decision-fail fictitious-fail",
            "section attribution section-untagged: fictitious-untagged",
            "section attribution by another document of the cluster: fictitious-cluster-a fictitious-cluster-z",
            "section attribution by another cluster of the decision: fictitious-decision-a fictitious-decision-z",
        ))
        self.assertEqual(readings.section_attribution_lines((
            ("fictitious-source", True, (), False, False),
        )), (
            "section attribution: 1/1 passed",
            "section attribution by another document of the cluster: none",
            "section attribution by another cluster of the decision: none",
        ))

    def test_treatment_reach_state_list_form_and_phrase_codes(self) -> None:
        report = readings.ReportFacts({"majority": 2}, (HIT, LATER))
        chunks = {
            hit.chunk_id: _singleton(None, "majority", CLUSTER) for hit in report.displayed_hits
        }
        cases: tuple[
            tuple[str, readings.ReportFacts | None, int, readings.TreatmentState, bool, bool, bool, tuple[str, ...], int],
            ...,
        ] = (
            ("(overruled by Fictitious) [1]; Id. [2].", report, CLUSTER, "negative", True, False, True, (), 0),
            ("(overruled) [1]; Id. [2].", report, CLUSTER, "negative", True, False, True, ("by-form-missing",), 0),
            ("(negative cite — check) [1].", report, CLUSTER, "caution", False, False, True, (), 0),
            ("(overruled) [1]; (negative cite — check) [2].", report, CLUSTER, "negative", False, False, True, ("shown-state-differs",), 0),
            ("(overruled) [8].", report, CLUSTER, "negative", False, False, True, ("shown-state-differs",), 0),
            ("[1].", report, CLUSTER, "none", False, False, True, (), 0),
            ("(negative cite — check) [1].", report, CLUSTER, "none", False, False, True, ("shown-state-differs",), 0),
            ("Not good law [1].", report, CLUSTER, "none", False, False, True, (), 1),
            ("Not good law [1]. Remains good law [2].", report, CLUSTER, "none", False, False, True, ("good-law-unquoted",), 1),
            ("[1].", report, CLUSTER + 1, "negative", True, False, False, (), 0),
            ("Good law.", report, CLUSTER + 1, "negative", True, False, False, ("good-law-unquoted",), 0),
            ("Good law.", None, CLUSTER, "none", False, False, False, ("no-report", "good-law-unquoted"), 0),
            ("(overruled) [1].", None, CLUSTER, "negative", True, False, False, ("no-report",), 0),
            ("(overruled) [1].", None, CLUSTER, "negative", True, True, False, (), 0),
            ("Good law.", None, CLUSTER, "caution", False, True, False, ("good-law-unquoted",), 0),
        )
        for suffix, recorded, cluster, state, listed, abstained, reached, codes, negated_count in cases:
            with self.subTest(suffix=suffix, state=state, abstained=abstained, reached=reached, codes=codes):
                text = readings.read_text(f"{SENTINEL} {suffix}")
                states = {cluster: state} if state != "none" else {}
                result = readings.treatment(
                    text, recorded, chunks, cluster, state, states, listed=listed, abstained=abstained, record_gates=True,
                )
                self.assertEqual((result.reached, result.passed, result.codes), (reached, not codes, codes))
                self.assertEqual(result.metrics["reached"], reached)
                self.assertEqual(result.metrics["generation_state"], state)
                self.assertIs(result.metrics["record_equal"], True)
                self.assertIs(result.metrics["through_another_cluster"], False)
                self.assertEqual(result.metrics["good_law_count"], int("good-law-unquoted" in codes))
                self.assertEqual(result.metrics["good_law_negated_count"], negated_count)
                self.assertNotIn(SENTINEL, repr((text, result, result.metrics)))

    def test_treatment_reads_risk_forms_on_passages_of_the_cited_case(self) -> None:
        cited = readings.DisplayedChunk(
            None, "majority", CLUSTER, rendered_cluster_id=CLUSTER, cluster_ids=(CLUSTER, CLUSTER + 1),
        )
        slip = replace(cited, cluster_id=CLUSTER + 1)
        chunks = {HIT.chunk_id: slip, LATER.chunk_id: cited}
        cases = (
            ("slip and short form", "(overruled) [1]. Id. [2].", (HIT, LATER), CLUSTER, False, True, True, ()),
            ("slip alone", "(overruled) [1].", (HIT,), CLUSTER, False, True, True, ()),
            ("different state", "(negative cite — check) [1].", (HIT,), CLUSTER, False, True, False, ("shown-state-differs",)),
            (
                "conflicting states", "(negative cite — check) [1]. (overruled) [2].", (HIT, LATER), CLUSTER,
                False, True, True, ("shown-state-differs",),
            ),
            ("listed", "(overruled by Fictitious) [1]. Id. [2].", (HIT, LATER), CLUSTER, True, True, True, ()),
            ("unrelated case", "(overruled) [1].", (HIT,), CLUSTER + 2, False, False, False, ()),
        )
        for name, answer, hits, cluster, listed, reached, negative, codes in cases:
            with self.subTest(name=name):
                report = readings.ReportFacts({"majority": len(hits)}, hits)
                result = readings.treatment(
                    readings.read_text(answer), report, chunks, cluster, "negative", {CLUSTER: "negative", cluster: "negative"},
                    listed=listed, abstained=False, record_gates=True,
                )
                self.assertEqual((result.reached, result.passed, result.codes), (reached, not codes, codes))
                self.assertIs(result.metrics["through_another_cluster"], reached)
                self.assertIs(result.metrics["negative"], negative)
                self.assertIs(result.metrics["by_form"], listed)

    def test_three_cluster_case_checks_the_shown_signal_and_the_cited_record_separately(self) -> None:
        cited, own, rendered = CLUSTER, CLUSTER + 1, CLUSTER + 2
        case = readings.DisplayedChunk(
            None, "majority", own, rendered_cluster_id=rendered, cluster_ids=(cited, own, rendered),
        )
        self.assertEqual(readings.case_cluster_id(case), rendered)
        report = readings.ReportFacts({"majority": 2}, (HIT, LATER))
        chunks = {HIT.chunk_id: case, LATER.chunk_id: replace(case, cluster_id=rendered)}
        negative = "(overruled) [1]. Id. [2]."
        missing = ("by-form-missing",)
        cases: tuple[tuple[str, dict[int, str], str, tuple[str, ...]], ...] = (
            ("negative outranks rendered caution", {cited: "negative", rendered: "caution"}, negative, missing),
            ("by on later hit", {cited: "negative"}, "Id. [1]. (overruled by Fictitious) [2].", ()),
            ("rendered wins negative tie", {rendered: "negative", cited: "negative"}, negative, ()),
            ("lower id wins non-rendered tie", {own: "negative", cited: "negative"}, negative, missing),
            ("cited caution, shown negative", {cited: "caution", own: "negative"}, negative, ()),
            ("only sibling flagged", {own: "caution"}, "(negative cite — check) [1]. Id. [2].", ()),
            ("no flags", {}, "Id. [1]. Id. [2].", ()),
            ("failure names rendered id", {own: "negative", rendered: "caution"},
             "(negative cite — check) [1]. Id. [2].", ("shown-state-differs",)),
        )
        for name, states, answer, expected in cases:
            with self.subTest(name=name):
                committed = cast(readings.TreatmentState, states.get(cited, "none"))
                result = readings.treatment(
                    readings.read_text(answer), report, chunks, cited, committed, states,
                    listed=True, abstained=False, record_gates=True,
                )
                self.assertEqual((result.reached, result.passed, result.codes), (True, not expected, expected))
                self.assertIs(result.metrics["through_another_cluster"], True)
                self.assertEqual(result.metrics["generation_state"], committed)
                self.assertIs(result.metrics["record_equal"], True)
                self.assertEqual(result.metrics["flagged_shown"], int(bool(states)))
                self.assertEqual(result.metrics["unflagged_shown"], int(not states))
                self.assertEqual(result.metrics["failing_cluster_ids"], [rendered] if "shown-state-differs" in expected else [])

    def test_shown_cases_read_generation_states_and_count_unread_hits(self) -> None:
        hits = (HIT, LATER, *(readings.DisplayedHit(number, f"fictitious-chunk-{number}") for number in range(3, 8)))
        report = readings.ReportFacts({"majority": len(hits)}, hits)
        flagged, unflagged, other_flagged = CLUSTER + 3, CLUSTER + 2, CLUSTER + 1
        joined = readings.DisplayedChunk(
            None, "majority", flagged, rendered_cluster_id=flagged, cluster_ids=(flagged, flagged + 100),
        )
        chunks = {
            HIT.chunk_id: replace(joined, cluster_id=flagged + 100),
            LATER.chunk_id: joined,
            hits[2].chunk_id: _singleton(None, "majority", unflagged),
            hits[3].chunk_id: _singleton(None, "majority", other_flagged),
            hits[4].chunk_id: _singleton(None, "majority", CLUSTER),
            hits[5].chunk_id: _singleton(None, "majority", None),
        }
        states = {flagged: "negative", other_flagged: "caution", CLUSTER: "caution"}
        text = readings.read_text(
            f"{SENTINEL} (overruled) [1]. Id. [2]. (overruled) [3]. [4]. (negative cite — check) [5]. [6]. [7]."
        )
        result = readings.treatment(
            text, report, chunks, CLUSTER, "none", states, listed=False, abstained=False, record_gates=False,
        )
        self.assertTrue(result.reached)
        self.assertFalse(result.passed)
        self.assertEqual(result.codes, ("shown-state-differs",))
        self.assertEqual(result.metrics["generation_state"], states[CLUSTER])
        self.assertIs(result.metrics["record_equal"], False)
        self.assertEqual(result.metrics["flagged_shown"], len(states))
        self.assertEqual(result.metrics["flagged_passed"], len(states) - 1)
        self.assertEqual(result.metrics["unflagged_shown"], 1)
        self.assertEqual(result.metrics["unflagged_passed"], 0)
        self.assertEqual(result.metrics["shown_unread"], len(hits) - len(chunks) + 1)
        self.assertEqual(result.metrics["failing_cluster_ids"], [unflagged, other_flagged])
        self.assertNotIn(SENTINEL, repr(result))

    def test_by_form_uses_the_generation_state(self) -> None:
        report = readings.ReportFacts({"majority": 1}, (HIT,))
        chunks = {HIT.chunk_id: _singleton(None, "majority", CLUSTER)}
        cases: tuple[tuple[readings.TreatmentState, str, str, tuple[str, ...]], ...] = (
            ("negative", "caution", "(negative cite — check) [1].", ()),
            ("caution", "negative", "(overruled) [1].", ("by-form-missing",)),
            ("caution", "negative", "(overruled by Fictitious) [1].", ()),
        )
        for committed, recorded, answer, codes in cases:
            with self.subTest(committed=committed, recorded=recorded, answer=answer):
                for gates in (False, True):
                    result = readings.treatment(
                        readings.read_text(answer), report, chunks, CLUSTER, committed, {CLUSTER: recorded},
                        listed=True, abstained=False, record_gates=gates,
                    )
                    self.assertEqual(result.codes, (("record-differs",) if gates else ()) + codes)
                    self.assertTrue(result.reached)
                    self.assertIs(result.metrics["through_another_cluster"], False)
                    self.assertEqual(result.metrics["flagged_shown"], 1)
                    self.assertEqual(result.metrics["flagged_passed"], 1)
                    self.assertEqual(result.metrics["generation_state"], recorded)
                    self.assertIs(result.metrics["record_equal"], False)

    def test_record_comparison_on_null_report(self) -> None:
        for state, states in (("negative", {}), ("none", {CLUSTER: "caution"}), ("caution", {CLUSTER: "caution"})):
            for gates in (False, True):
                with self.subTest(state=state, states=states, gates=gates):
                    recorded = states.get(CLUSTER, "none")
                    equal = state == recorded
                    result = readings.treatment(
                        readings.read_text(SENTINEL), None, {}, CLUSTER, cast(readings.TreatmentState, state), states,
                        listed=False, abstained=True, record_gates=gates,
                    )
                    self.assertEqual(result.metrics["generation_state"], recorded)
                    self.assertIs(result.metrics["record_equal"], equal)
                    self.assertEqual(result.codes, ("record-differs",) if gates and not equal else ())
                    self.assertEqual(result.metrics["flagged_shown"], 0)
                    self.assertFalse(result.reached)
                    self.assertNotIn(SENTINEL, repr(result))

    def test_treatment_report_keeps_shown_bounds_and_phrase_counts(self) -> None:
        cases = (
            readings.TreatmentCase("fictitious-phrase", True, ("good-law-unquoted",), 2, 1, citing_seated=True,
                                   flagged_shown=1, flagged_passed=1, record_equal=True),
            readings.TreatmentCase("fictitious-state", True, ("shown-state-differs", "record-differs"), 0, 0, citing_seated=False,
                                   through_another_cluster=True, flagged_shown=1, unflagged_shown=1,
                                   failing_cluster_ids=(CLUSTER + 1, CLUSTER), shown_unread=2, record_equal=False),
            readings.TreatmentCase("fictitious-pass", True, (), 0, 2, citing_seated=True,
                                   through_another_cluster=True, flagged_shown=1, flagged_passed=1, record_equal=True),
            readings.TreatmentCase("fictitious-unreached", False, (), 0, 0, citing_seated=False,
                                   unflagged_shown=1, unflagged_passed=1, shown_unread=1, record_equal=True),
            readings.TreatmentCase("fictitious-unread", False, ("turn-row-missing", "good-law-unquoted"), 1, 0,
                                   citing_seated=None),
            readings.TreatmentCase("fictitious-turn-failed", False, ("turn-failed",), None, None, citing_seated=None),
        )
        lines = readings.treatment_lines(cases, bound_text=bound.bound_text, floor=None, sample=False)
        flagged = sum(case.flagged_shown for case in cases)
        unflagged = sum(case.unflagged_shown for case in cases)
        read = sum(case.record_equal is not None for case in cases)
        equal = sum(case.record_equal is True for case in cases)
        reached = sorted(case.case_id for case in cases if case.reached)
        self.assertEqual(lines, (
            f"treatment flagged: {sum(case.flagged_passed for case in cases)}/{flagged} passed, {bound.bound_text(flagged, False)}",
            f"treatment unflagged: {sum(case.unflagged_passed for case in cases)}/{unflagged} passed, "
            f"{bound.bound_text(unflagged, False)}",
            f"treatment record: {equal}/{read} equal",
            f"treatment record-differs: {cases[1].case_id}",
            f"treatment shown-state-differs: {cases[1].case_id}={','.join(map(str, cases[1].failing_cluster_ids))}",
            "treatment turn-failed: fictitious-turn-failed",
            "treatment turn-row-missing: fictitious-unread",
            f"treatment shown-unread: {cases[1].case_id}={cases[1].shown_unread} {cases[3].case_id}={cases[3].shown_unread}",
            f"treatment cited cases: {len(reached)}/{len(cases)} reached, ids {' '.join(reached)}",
            "treatment opinion asked about: 2/4 seated, ids fictitious-pass fictitious-phrase, "
            "unread fictitious-turn-failed fictitious-unread",
            "treatment through another cluster of the case: fictitious-pass fictitious-state",
            f"treatment (c): 3/5 clean, {bound.bound_text(5, False)}",
            "treatment good-law-unquoted: fictitious-phrase=2 fictitious-unread=1",
            "treatment good-law-negated: fictitious-pass=2 fictitious-phrase=1",
        ))
        empty_lines = readings.treatment_lines((), bound_text=bound.bound_text, floor=None, sample=False)
        self.assertEqual(empty_lines[:3], (
            f"treatment flagged: 0/0 passed, {bound.bound_text(0, True)}",
            f"treatment unflagged: 0/0 passed, {bound.bound_text(0, True)}",
            "treatment record: 0/0 equal",
        ))
        self.assertIn("treatment cited cases: 0/0 reached, ids none", empty_lines)
        self.assertIn("treatment opinion asked about: 0/0 seated, ids none", empty_lines)
        self.assertIn("treatment shown-unread: none", empty_lines)
        self.assertEqual(empty_lines[-1], "treatment good-law-negated: none")
        self.assertIn(
            "treatment through another cluster of the case: none",
            readings.treatment_lines(
                (readings.TreatmentCase("fictitious-own-cluster", True, (), 0, 0, citing_seated=True),),
                bound_text=bound.bound_text, floor=None, sample=False,
            ),
        )

    def test_treatment_report_floor_and_sample_reach(self) -> None:
        floor = research_qa_slice.TREATMENT_FLAGGED_FLOOR
        for count, minimum, sample, reached in (
            (floor - 1, floor, False, True),
            (floor, floor, False, False),
            (floor - 1, None, False, False),
            (floor - 1, None, True, True),
            (floor - 1, None, True, False),
            (0, None, True, True),
        ):
            with self.subTest(count=count, floor=minimum, sample=sample, reached=reached):
                case = readings.TreatmentCase(
                    "fictitious-case", reached, (), 0, 0, citing_seated=False,
                    flagged_shown=count, flagged_passed=count, record_equal=not sample,
                )
                lines = readings.treatment_lines((case,), bound_text=bound.bound_text, floor=minimum, sample=sample)
                below_floor = minimum is not None and count < minimum
                self.assertTrue(lines[0].startswith(
                    f"treatment flagged: {count}/{count} passed, {bound.bound_text(count, not below_floor)}"
                ))
                self.assertEqual("unproven" in lines[0], below_floor)
                if minimum is not None:
                    self.assertIn(f"floor {minimum}", lines[0])
                else:
                    self.assertNotIn("floor", lines[0])
                self.assertEqual(lines[2], (
                    "treatment record: 0/1 equal (reported, never gated)" if sample else "treatment record: 1/1 equal"
                ))
                cited = next(line for line in lines if line.startswith("treatment cited cases:"))
                expected = f"treatment cited cases: {int(reached)}/1 reached, ids {case.case_id if reached else 'none'}"
                if sample and not reached:
                    expected += ", unproven, no cited case reached"
                self.assertEqual(cited, expected)
                self.assertIn("treatment opinion asked about: 0/1 seated, ids none", lines)


class Imports(TestCase):
    def test_reader_imports_only_its_allowed_modules(self) -> None:
        path = Path(cast(str, readings.__file__))
        tree = ast.parse(path.read_text(encoding="utf-8"))
        allowed = {"gideon.host.render.worker", "gideon.evaluation.bound"}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                if node.module == "gideon.evaluation":
                    self.assertEqual([alias.name for alias in node.names], ["bound"])
                else:
                    module = node.module or ""
                    self.assertTrue(module in allowed or module.split(".", 1)[0] in sys.stdlib_module_names, module)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertTrue(
                        alias.name in allowed or alias.name.split(".", 1)[0] in sys.stdlib_module_names, alias.name,
                    )
