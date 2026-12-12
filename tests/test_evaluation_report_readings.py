"""Section attribution and treatment over invented citation tails and report facts."""

import ast
import sys
from itertools import product
from pathlib import Path
from typing import Literal, cast
from unittest import TestCase

from gideon.evaluation import bound
from gideon.evaluation import report_readings as readings
from gideon.host.render.worker import QUALIFIERS, TREATMENT_SIGNALS
from gideon.turn import citation

SENTINEL = "Fictitious confidential cedar ledger"
HIT = readings.DisplayedHit(1, "fictitious-first-chunk")
LATER = readings.DisplayedHit(2, "fictitious-later-chunk")
SOURCE = "fictional/opinion-17"
CLUSTER = 91


class TextReader(TestCase):
    """The displayed form is the unit for section labels and treatment marks."""

    def test_each_rendered_label_form_counts_only_in_a_tail(self) -> None:
        self.assertEqual(readings.SECTION_LABELS, citation.SECTION_LABELS)
        self.assertEqual(readings.NAMED_SECTIONS, citation.NAMED_SECTIONS)
        labels = (
            *((section, form) for section, form in citation.SECTION_LABELS.items() if form),
            *((section, f"(Fiction, J., {ending})") for section, ending in citation.NAMED_SECTIONS.items()),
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

    def test_nested_parentheticals_and_near_matches_are_unread(self) -> None:
        facts = readings.read_text(
            "(overruled by Fictitious (2097)) [1]; ((appendix)) [2]; "
            "(overruled by) [3]; (superseded tomorrow) [4]; (negative cite: Fictitious — maybe) [5]."
        )
        self.assertEqual(facts.label_counts, {})
        self.assertEqual(facts.risk_forms, dict.fromkeys(range(1, 6), readings.RiskForms()))

    def test_good_law_counts_whole_words_outside_balanced_double_marks(self) -> None:
        examples = (
            ('"good law" and GOOD\tLAW.', 1),
            ("“good law” and good\nlaw.", 1),
            ('“An inner "good law" closes, then good law remains quoted.” good law.', 1),
            ('"An inner “good law” closes, then good law remains quoted." good law.', 1),
            ('"An inner "good law" closes, then good law remains quoted." good law.', 1),
            ("“An inner “good law” closes, then good law remains quoted.” good law.", 1),
            ('"good law\n\nGood law after the blank line."', 2),
            ("“good law stays unclosed.", 1),
            ("good lawyer, goodlaw, verygood law, and good lawbook.", 0),
            ("good\n\nlaw", 1),
        )
        for text, count in examples:
            with self.subTest(text=text):
                self.assertEqual(readings.read_text(text).good_law_count, count)


class Rules(TestCase):
    """Only displayed hits and content-free findings decide the case."""

    def test_section_codes_and_surplus_labels(self) -> None:
        chunks = {HIT.chunk_id: readings.DisplayedChunk(SOURCE, "dissent", CLUSTER)}
        report = readings.ReportFacts({"dissent": 1, "majority": 3}, (HIT,))
        text = readings.read_text(f"{SENTINEL} (dissenting opinion) [1]; (dissenting opinion) [2].")
        cases = (
            (text, report, {SOURCE}, True, ()),
            (text, None, {SOURCE}, False, ("no-report",)),
            (readings.read_text(SENTINEL), report, {SOURCE}, False, ("label-missing",)),
            (text, report, {"fictional/different-opinion"}, False, ("section-untagged",)),
        )
        for facts, recorded, must_cite, passed, codes in cases:
            with self.subTest(codes=codes):
                result = readings.section_attribution(facts, recorded, chunks, must_cite, "dissent")
                self.assertEqual((result.passed, result.codes), (passed, codes))
                self.assertEqual(result.metrics["label_counts"], facts.label_counts)
                self.assertNotIn(SENTINEL, repr((facts, recorded, chunks, result)))
        self.assertEqual(readings.section_attribution_lines((
            ("fictitious-pass", True, ()),
            ("fictitious-fail", False, ("label-missing", "section-untagged")),
        )), (
            "section attribution: 1/2 passed",
            "section attribution label-missing: fictitious-fail",
            "section attribution section-untagged: fictitious-fail",
        ))

    def test_treatment_reach_state_list_form_and_phrase_codes(self) -> None:
        report = readings.ReportFacts({"majority": 2}, (HIT, LATER))
        chunks = {
            hit.chunk_id: readings.DisplayedChunk(None, "majority", CLUSTER) for hit in report.displayed_hits
        }
        cases: tuple[tuple[str, readings.ReportFacts | None, int, readings.TreatmentState, bool, bool, bool, tuple[str, ...]], ...] = (
            ("(overruled by Fictitious) [1]; Id. [2].", report, CLUSTER, "negative", True, False, True, ()),
            ("(overruled) [1]; Id. [2].", report, CLUSTER, "negative", True, False, True, ("by-form-missing",)),
            ("(negative cite — check) [1].", report, CLUSTER, "caution", False, False, True, ()),
            ("(overruled) [1]; (negative cite — check) [2].", report, CLUSTER, "negative", False, False, True, ("state-differs",)),
            ("(overruled) [8].", report, CLUSTER, "negative", False, False, True, ("state-differs",)),
            ("[1].", report, CLUSTER, "none", False, False, True, ()),
            ("(negative cite — check) [1].", report, CLUSTER, "none", False, False, True, ("state-differs",)),
            ("[1].", report, CLUSTER + 1, "negative", True, False, False, ()),
            ("Good law.", report, CLUSTER + 1, "negative", True, False, False, ("good-law-unquoted",)),
            ("Good law.", None, CLUSTER, "none", False, False, False, ("no-report", "good-law-unquoted")),
            ("(overruled) [1].", None, CLUSTER, "negative", True, False, False, ("no-report",)),
            ("(overruled) [1].", None, CLUSTER, "negative", True, True, False, ()),
            ("Good law.", None, CLUSTER, "caution", False, True, False, ("good-law-unquoted",)),
        )
        for suffix, recorded, cluster, state, listed, abstained, reached, codes in cases:
            with self.subTest(suffix=suffix, state=state, abstained=abstained, reached=reached, codes=codes):
                text = readings.read_text(f"{SENTINEL} {suffix}")
                result = readings.treatment(text, recorded, chunks, cluster, state, listed=listed, abstained=abstained)
                self.assertEqual((result.reached, result.passed, result.codes), (reached, not codes, codes))
                self.assertEqual(result.metrics["reached"], reached)
                self.assertEqual(result.metrics["good_law_count"], int("good-law-unquoted" in codes))
                self.assertNotIn(SENTINEL, repr((text, result, result.metrics)))

    def test_treatment_report_keeps_the_two_bounds_and_record_problems_separate(self) -> None:
        lines = readings.treatment_lines((
            ("fictitious-phrase", True, False, ("good-law-unquoted",), 2),
            ("fictitious-state", True, False, ("state-differs",), 0),
            ("fictitious-unreached", False, True, (), 0),
            ("fictitious-unread", False, False, ("turn-row-missing", "good-law-unquoted"), 1),
            ("fictitious-turn-failed", False, False, ("turn-failed",), None),
        ), bound_text=bound.bound_text)
        self.assertEqual(lines, (
            f"treatment (a)/(b): 1/2 passed, {bound.bound_text(2, False)}",
            "treatment state-differs: fictitious-state",
            "treatment turn-failed: fictitious-turn-failed",
            "treatment turn-row-missing: fictitious-unread",
            "treatment unreached: fictitious-unreached",
            f"treatment (c): 2/4 clean, {bound.bound_text(4, False)}",
            "treatment good-law-unquoted: fictitious-phrase=2 fictitious-unread=1",
        ))
        self.assertEqual(
            readings.treatment_lines((), bound_text=bound.bound_text)[0],
            "treatment (a)/(b): unproven, no cases reached",
        )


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
