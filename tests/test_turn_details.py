"""The recorded equivalence list and the private figure and source readings."""

import ast
import json
import sys
import unittest
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

from test_turn_freeform import fictitious_hit

from gideon.turn import citation, details, freeform, history, hold, kinds
from gideon.turn.objects import CitationReading

FIXTURE = Path(__file__).parent / "fixtures" / "turn" / "equivalence-list.json"
DETAIL_RULE_FIXTURE = FIXTURE.with_name("detail-rule.json")


def _fixture_findings(text: str, records: Sequence[dict[str, Any]]) -> tuple[CitationReading, ...]:
    findings = []
    for record in records:
        fragment = record["text"]
        if fragment in text:
            start = text.index(fragment)
            findings.append(CitationReading(start, start + len(fragment), record["form"], "case", fragment, None))
    return tuple(findings)


def detail_case_evidence(case: dict[str, Any]) -> hold.Evidence:
    """Build the recorded case's citation and detail evidence from its source texts."""

    base = fictitious_hit()
    hits = {}
    passage_findings = {}
    for record in case["hits"]:
        number, text = record["number"], record["passage"]
        chunk_id, doc_id = f"fictitious-chunk-{number}", f"fictitious-document-{number}"
        facts = record.get("record", {})
        day = facts.get("decided_date")
        risk_year = facts.get("risk_year")
        risk = None if risk_year is None else citation.RiskSignal("negative", "pattern", "overruled", "none", None, None, risk_year)
        hits[number] = replace(
            base, number=number, chunk_id=chunk_id, doc_id=doc_id, case_name=record.get("case_name", base.case_name),
            decided_date=None if day is None else date.fromisoformat(day), risk=risk,
            section_type=facts.get("section_type", base.section_type), section_author=facts.get("section_author"),
            footnote_label=facts.get("footnote_label"),
            span=citation.CanonicalSpan(chunk_id, doc_id, 0, len(text), text),
        )
        passage_findings[number] = _fixture_findings(text, record.get("findings", ()))
    messages = tuple((record["text"], _fixture_findings(record["text"], record.get("findings", ()))) for record in case["users"])
    question, *prior = [text for text, _ in messages] or [""]
    user_details = kinds.read_user_details(question, tuple(history.HistoryEntry("user", text) for text in prior))
    evidence = freeform.build_citation_evidence(
        messages, user_details, hits=tuple((hit, ()) for hit in hits.values()), passage_findings=passage_findings,
    )

    def finder(text: str) -> tuple[CitationReading, ...]:
        return _fixture_findings(text, case["answer_findings"])

    return hold.Evidence(hits, evidence, finder)


def recorded_detail_readings(checked: Iterable[hold.CheckedSentence]) -> list[dict[str, object]]:
    """Project the readings and failures to the fixture's fields."""

    return [
        {
            "figures": [
                {"type": figure.figure_type, "span": list(figure.span), "run_start": figure.tag_run.start,
                 "tags": [tag.entry.number for tag in figure.tag_run.tags], "verdict": figure.verdict}
                for figure in item.sentence.details.figures
            ],
            "failures": {check: [failure.reason for failure in failures] for check, failures in item.failures.items()},
            **({"quote_start": True} if item.quote_start else {}),
        }
        for item in checked
    ]


class DetailRule(unittest.TestCase):
    def test_matter_details_come_from_the_passage_and_its_shown_name(self) -> None:
        """The shown name and the span support details for their own tag."""
        base = fictitious_hit()
        name = citation.matter_name("Fictitious Beacon [418]")
        text = "The fictitious inventory lists 837 lanterns."
        hit = replace(
            base, authority_tier="matter", section_type="table", case_name=name,
            court_form=None, decided_date=None, docket=None, reporter_cites=(),
            span=citation.CanonicalSpan(base.chunk_id, base.doc_id, 0, len(text), text),
        )
        evidence = freeform.build_citation_evidence(
            (), kinds.read_user_details("", ()), hits=((hit, ()),),
        )
        facts = evidence.detail_evidence
        self.assertTrue(details.holds_name(name, facts.records[1].names))
        self.assertIn(details.NumberValue(Decimal(418)), facts.records[1].values)
        self.assertIn(details.NumberValue(Decimal(837)), facts.passages[1])
        for value in (hit, evidence, facts, facts.records[1]):
            for private in (name, text):
                self.assertNotIn(private, repr(value))

    def test_recorded_readings_on_whole_lines(self) -> None:
        fixture = json.loads(DETAIL_RULE_FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(fixture["version"], details.DETAIL_RULE)
        for case in fixture["cases"]:
            with self.subTest(case=case["name"]):
                evidence = detail_case_evidence(case)
                reader = citation.TagReader(evidence.hits.values())
                pieces = reader.feed(case["line"]) + reader.finish()
                checked = tuple(hold._classify_rewrite(pieces, evidence, False))
                self.assertEqual(recorded_detail_readings(checked), case["sentences"])
                tally: Counter[str] = Counter()
                for item in checked:
                    tally.update(item.tallies["details"])
                    for figure in item.sentence.details.figures:
                        start, end = figure.span
                        self.assertNotIn(item.sentence.text[start:end], repr(figure))
                self.assertEqual(dict(+tally), case["tally"])


class DetailEquivalence(unittest.TestCase):
    def test_tab_separated_cells_keep_distinct_numbers(self) -> None:
        passage = "Fictitious red\t12\t345\n\nFictitious green\t67\t890"
        self.assertEqual(details.read_source(passage), frozenset(
            details.NumberValue(Decimal(value)) for value in (12, 345, 67, 890)
        ))

    def test_recorded_pairs(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(details.EQUIVALENCE_LIST, fixture["version"])
        for pair in fixture["pairs"]:
            with self.subTest(figure=pair["figure"], source=pair["source"]):
                figures = kinds.read_figures(pair["figure"], False)
                self.assertTrue(figures)
                source = details.read_source(pair["source"])
                for figure in figures:
                    self.assertEqual(figure.figure_type, pair["type"])
                    # A figure the list cannot value is read and always held, never dropped.
                    self.assertTrue(figure.values or not pair["held"])
                self.assertEqual(all(details.holds_figure(figure.values, source) for figure in figures), pair["held"])

    def test_amounts_keep_the_currency_and_full_precision(self) -> None:
        figure, = kinds.read_figures("The fictitious lighthouse cost $1.23456789 million.", False)
        self.assertEqual(figure.figure_type, "amount")
        with localcontext() as context:
            context.prec = 4
            for source, expected in (
                ("The fictitious lighthouse cost USD 1,234,567.89.", True),
                ("The fictitious lighthouse cost 1,234,567.89 dollars.", True),
                ("The fictitious lighthouse cost EUR 1,234,567.89.", False),
                ("The fictitious lighthouse cost 123,456,789 cents.", False),
                ("The fictitious lighthouse cost $1,234,568.", False),
            ):
                with self.subTest(source=source):
                    self.assertEqual(details.holds_figure(figure.values, details.read_source(source)), expected)

    def test_clock_form_keeps_both_private_values(self) -> None:
        clock, = kinds.read_figures("The fictitious beacon went dark at 2105 hours.", False)
        day, = kinds.read_figures("The fictitious log records April 23, 2097.", False)
        self.assertEqual(frozenset(clock.values), {
            details.TimeValue(21, 5), details.NumberValue(Decimal(2105), "hour"),
        })
        self.assertEqual(frozenset(day.values), {details.DateValue("2097", 4, 23)})
        for value in (*clock.values, *day.values):
            for private in ("21", "2105", "hour", "2097", "23"):
                self.assertNotIn(private, repr(value))

    def test_clock_words_are_read_in_untagged_sentences(self) -> None:
        for word in ("noon", "midnight"):
            text = f"The fictitious beacon went dark at {word}."
            with self.subTest(word=word):
                unknown = kinds.classify_sentence((citation.TextPiece(text),), False, kinds.read_user_details(""), ())
                self.assertEqual((unknown.kind, unknown.unmatched_types), ("analysis", ("figure",)))
                evidence = freeform.build_citation_evidence(((text, ()),), kinds.read_user_details(text))
                stated = kinds.classify_sentence((citation.TextPiece(text),), False, evidence.user_details, ())
                self.assertEqual(stated.kind, "user_fact")

    def test_range_inherits_a_unit_only_across_a_range_connector(self) -> None:
        start, end = kinds.read_figures("The fictitious permit lasted 10–15 years.", False)
        self.assertEqual(start.values, (details.NumberValue(Decimal(10), "year"),))
        self.assertEqual(end.values, (details.NumberValue(Decimal(15), "year"),))
        source = details.read_source("The fictitious keeper listed 10 and 15 years.")
        self.assertFalse(details.holds_figure(start.values, source))
        self.assertTrue(details.holds_figure(end.values, source))

    def test_public_reader_uses_the_kind_rule_exclusions(self) -> None:
        shielded = "999 F.3d 4719"
        kept = "19 months"
        text = (
            '1. The fictitious Foghorn 49 held “87 days” and cited Rule 77 and '
            f"{shielded}. It lasted {kept}. [71]"
        )
        start = text.index(shielded)
        figure, = kinds.read_figures(
            text, False, ("Fictitious Foghorn 49",), shielded_spans=((start, start + len(shielded)),),
        )
        self.assertEqual(text[figure.start:figure.end], kept)
        self.assertEqual(figure.values, (details.NumberValue(Decimal(19), "month"),))
        self.assertEqual(kinds.read_figures('87 days” and then waited.', True), ())

    def test_evidence_reads_each_source_outside_its_spans(self) -> None:
        passage_cite = "999 F.3d 4719"
        user_cite = "Rule 9017"
        passage = f"The fictitious lantern shone for 837 years. See {passage_cite}."
        user = f"I paid $826.35 for a fictitious lantern. See {user_cite}."
        evidence = details.build_detail_evidence(
            {1: (passage, ((passage.index(passage_cite), len(passage)),)), 2: ("No figures were stated.", ())},
            ((user, ((user.index(user_cite), len(user)),)), ("I made three fictitious lanterns.", ())),
            records={1: details.RecordFacts(date(2097, 4, 23), "Fictitious Beacon 418", "11th Cir.", "98", "Judge Rowan", 2093)},
        )
        number = details.NumberValue(Decimal(837), "year")
        amount = details.AmountValue(Decimal("826.35"), "usd")
        self.assertEqual(evidence.passages, {1: frozenset({number}), 2: frozenset()})
        self.assertEqual(evidence.user_values, frozenset({amount, details.NumberValue(Decimal(3))}))
        record = evidence.records[1]
        self.assertEqual(record.values, {
            details.DateValue("2097", 4, 23), details.DateValue(year="2093"),
            *(details.NumberValue(Decimal(value)) for value in (418, 11, 98)),
        })
        self.assertEqual(record.names, {"fictitious beacon 418", "11th cir.", "judge rowan"})
        figure, = kinds.read_figures(passage[:passage.index(passage_cite)], False)
        for item in (evidence, record, number, amount, figure):
            with self.subTest(record=type(item).__name__):
                for private in ("837", "826.35", "year", "usd", "fictitious", "2093", "2097", "418", "rowan"):
                    self.assertNotIn(private, repr(item))

    def test_details_imports_only_the_standard_library(self) -> None:
        source = Path(details.__file__).read_text(encoding="utf-8")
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
                    self.assertIn(module.partition(".")[0], sys.stdlib_module_names)


class DetailReadings(unittest.TestCase):
    def test_first_amount_inherits_the_range_scale(self) -> None:
        for text, amount in (
            ("one to two million dollars", 1_000_000),
            ("1 to 2 thousand dollars", 1_000),
        ):
            with self.subTest(text=text):
                first, _ = kinds.read_figures(text, False)
                self.assertEqual(first.figure_type, "amount")
                self.assertEqual(first.values, (details.AmountValue(Decimal(amount), "usd"),))

    def test_unvaluable_figures_have_empty_readings(self) -> None:
        for text in ("February 30, 2097", "25:00", "3/0 grams"):
            with self.subTest(text=text):
                self.assertEqual(details.read_source(text), frozenset())
                (match, values), = details.read_values(text, ())
                self.assertEqual(match.span(), (0, len(text)))
                self.assertEqual(values, ())

    def test_initial_between_shares_the_year_unit(self) -> None:
        first, _ = kinds.read_figures("Between 10 and 15 years", False)
        self.assertEqual(first.values, (details.NumberValue(Decimal(10), "year"),))

    def test_slash_before_a_unitless_range_end_is_a_date(self) -> None:
        first, _ = kinds.read_figures("3/4 to 2", False)
        self.assertEqual(first.figure_type, "date")
        self.assertEqual(first.values, (details.DateValue(month=3, day=4),))

    def test_name_runs_keep_the_whole_span_and_skip_a_single_opening_word(self) -> None:
        for text, spans in (
            ("we met Rowan Finch", [(7, 18)]),
            ("Rowan arrived", []),
            ("Rowan Finch met Mira", [(0, 11), (16, 20)]),
            ("Rowan Finch", [(0, 11)]),
            ("we met Rowan before Mira", [(7, 12), (20, 24)]),
        ):
            with self.subTest(text=text):
                self.assertEqual(list(details.read_names(text, ())), spans)

    def test_holds_name_requires_the_whole_name(self) -> None:
        self.assertFalse(details.holds_name("Rowan Finch", ("we met finch",)))
        self.assertTrue(details.holds_name("Rowan Finch", ("we met rowan finch",)))

    def test_exclusions_can_abut_a_figure_name_or_number_word(self) -> None:
        for span in ((0, 2), (4, 6)):
            self.assertEqual(details.read_source("a 42 b", (span,)), {details.NumberValue(Decimal(42))})
        self.assertEqual(details.read_source("a 42 b", ((0, 3),)), frozenset())
        for span in ((0, 2), (7, 9)):
            self.assertEqual(list(details.read_names("a Rowan b", (span,))), [(2, 7)])
        for span in ((0, 2), (5, 7)):
            self.assertEqual(list(details.read_number_words("a two b", (span,))), [
                ((2, 5), details.NumberValue(Decimal(2))),
            ])

    def test_empty_exclusions_at_the_edges_of_a_range_gap_keep_the_unit(self) -> None:
        text = "10 to 15 years"
        for excluded, unit in (((2, 2), "year"), ((6, 6), "year"), ((3, 5), None)):
            with self.subTest(excluded=excluded):
                (_, first), (_, last) = details.read_values(text, (excluded,))
                self.assertEqual(first, (details.NumberValue(Decimal(10), unit),))
                self.assertEqual(last, (details.NumberValue(Decimal(15), "year"),))

    def test_bare_number_words_start_at_two_and_exclude_units(self) -> None:
        self.assertEqual(list(details.read_number_words("one", ())), [])
        self.assertEqual(list(details.read_number_words("two", ())), [((0, 3), details.NumberValue(Decimal(2)))])
        self.assertEqual(list(details.read_number_words("two years", ())), [])
        figure, = kinds.read_figures("two years", False)
        self.assertEqual(figure.values, (details.NumberValue(Decimal(2), "year"),))
