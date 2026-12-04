"""Treatment panel wording, attribution, and validation over fictitious case facts."""

import ast
import sys
import unittest
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from test_host_import_boundary import absolute_targets
from test_turn_legs import turn_fixture

from gideon.turn import citation, panel


def panel_inputs(case: dict[str, Any], opinions: Mapping[str, panel.CitingOpinion]) -> panel.PanelInputs:
    signals = tuple(
        panel.PanelSignal(**(row | {"opinion": opinions[row["opinion"]]} if "opinion" in row else row))
        for row in case.get("signals", ())
    )
    findings = tuple(
        panel.NoStateFinding(**(row | {"opinion": opinions[row["opinion"]]}))
        for row in case.get("findings", ())
    )
    return panel.PanelInputs(case["state"], case["citing_count"], signals, findings)


class TurnPanel(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = turn_fixture("treatment-panel.json")
        self.date: str = self.fixture["case_law_date"]
        self.opinions = {
            doc_id: panel.CitingOpinion(doc_id, **opinion) for doc_id, opinion in self.fixture["opinions"].items()
        }

    def inputs(self, form: str) -> panel.PanelInputs:
        return panel_inputs(self.fixture["cases"][form], self.opinions)

    def test_every_form_matches_the_recorded_heading_and_paragraphs(self) -> None:
        for form, case in self.fixture["cases"].items():
            with self.subTest(form=form):
                rendered = panel.build_panel(self.inputs(form), self.date)
                self.assertEqual(rendered.heading, self.fixture["heading"])
                self.assertEqual(rendered.paragraphs, (*case["expected"], self.fixture["not_checked"]))
                for paragraph in rendered.paragraphs:
                    self.assertTrue(paragraph)
                    self.assertNotRegex(paragraph, r"^\d+\.")

    def test_a_citing_opinion_keeps_its_whole_party_beside_the_reduced_risk_parenthetical(self) -> None:
        opinion = self.opinions["lantern"]
        assert opinion.name is not None
        name, reduced = citation.short_name(opinion.name), citation.source_party(opinion.name)
        self.assertNotEqual(name, reduced)
        inputs = self.inputs("list entries and ordered groups")
        signal = next(item for item in inputs.signals if item.opinion is opinion and item.state == "negative")
        parenthetical = citation.render_risk(citation.RiskSignal(
            signal.state, signal.source, signal.signal, signal.qualifier, opinion.name, opinion.court_form, opinion.year,
        ))
        rendered = panel.build_panel(inputs, self.date)
        self.assertIn(f" {reduced}, ", parenthetical)
        self.assertNotIn(name, parenthetical)
        self.assertTrue(any(f"{name} (" in paragraph for paragraph in rendered.paragraphs))

    def test_names_and_rendered_text_stay_out_of_reprs(self) -> None:
        for form in self.fixture["cases"]:
            with self.subTest(form=form):
                inputs = self.inputs(form)
                rendered = panel.build_panel(inputs, self.date)
                for text in (rendered.heading, *rendered.paragraphs):
                    self.assertNotIn(text, repr(rendered))
                for opinion in self.opinions.values():
                    for attribution in (opinion.name, opinion.court_form):
                        if attribution:
                            self.assertNotIn(attribution, repr(opinion))
                            self.assertNotIn(attribution, repr(inputs))
                for signal in inputs.signals:
                    if signal.overruling_name:
                        self.assertNotIn(signal.overruling_name, repr(signal))
                        self.assertNotIn(signal.overruling_name, repr(inputs))

    def test_unsupported_words_refuse_without_echoing_input(self) -> None:
        fictitious: Any = "fictitious panel vocabulary sentinel"
        inputs = self.inputs("list entries and ordered groups")
        pattern = next(signal for signal in inputs.signals if signal.source == "pattern")
        listed = next(signal for signal in inputs.signals if signal.source == "list")
        finding, = inputs.findings
        bad_signals = (
            replace(pattern, source=fictitious), replace(pattern, state=fictitious),
            replace(pattern, signal=fictitious), replace(pattern, qualifier=fictitious),
            replace(pattern, section=fictitious), replace(listed, state="caution"),
            replace(listed, signal=fictitious), replace(listed, qualifier=fictitious),
        )
        bad_findings = (
            replace(finding, reason=fictitious), replace(finding, signal=fictitious),
            replace(finding, qualifier=fictitious), replace(finding, section=fictitious),
        )
        for malformed in (
            replace(inputs, state=fictitious),
            *(replace(inputs, signals=(signal,)) for signal in bad_signals),
            *(replace(inputs, findings=(finding,)) for finding in bad_findings),
        ):
            with self.subTest(inputs=malformed):
                with self.assertRaises(ValueError) as caught:
                    panel.build_panel(malformed, self.date)
                self.assertNotIn(fictitious, str(caught.exception))

        with self.assertRaisesRegex(ValueError, "^invalid case law date$"):
            panel.build_panel(inputs, fictitious)

    def test_imports_are_standard_library_citation_or_notice(self) -> None:
        assert panel.__file__ is not None
        path = Path(panel.__file__)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        allowed = {"gideon.turn.citation", "gideon.turn.notice"}
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target in absolute_targets(node, path):
                    with self.subTest(line=node.lineno, target=target):
                        self.assertTrue(
                            target.partition(".")[0] in sys.stdlib_module_names
                            or target in allowed or target.rpartition(".")[0] in allowed,
                        )
