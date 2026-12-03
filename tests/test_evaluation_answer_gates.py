"""The answer gates read fictitious citations and report content-free results."""

import ast
import json
import sys
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import patch

from test_host_import_boundary import (
    REPO_ROOT,
    absolute_targets,
    iter_imports,
    module_name,
)

from gideon.evaluation import answer_gates, bound
from gideon.guardrail.families import REFUSALS
from gideon.turn import notice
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
    def setUp(self) -> None:
        self.data = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def read_case(
        self, case_id: str,
    ) -> tuple[answer_gates.Reading, tuple[_Passage, ...], dict[str, answer_gates.ChunkFacts]]:
        case = self.data["cases"][case_id]
        passages = tuple(_Passage(**passage) for passage in case["passages"])
        chunks = {}
        for chunk_id, facts in case["chunks"].items():
            pages = tuple(answer_gates.PageRow(**page) for page in facts["pages"])
            stored = facts["opinion"]
            opinion = answer_gates.OpinionFacts(tuple(stored["reporter_cites"]), stored["docket"]) if stored else None
            chunks[chunk_id] = answer_gates.ChunkFacts(**{**facts, "pages": pages, "opinion": opinion})
        stored_report = case["report"]
        report = None if stored_report is None else answer_gates.ReportCounts(
            full=stored_report["full"], short=stored_report["short"],
            pinned=stored_report["pincites"].get("pinned", 0), ranged=stored_report["pincites"].get("ranged", 0),
            unpinciteable_lines=stored_report["unpinciteable_lines"],
        )
        return answer_gates.measure(case["answer"], case["question"], passages, chunks, report=report), passages, chunks

    def test_every_fixture_case_yields_its_expected_reading_without_text(self) -> None:
        self.assertEqual(answer_gates.SHAPE_RULE, self.data["shape_rule"])
        unexercised = {"counted": False, "tallies": {}, "codes": []}
        for case_id, case in self.data["cases"].items():
            with self.subTest(case=case_id):
                reading, passages, chunks = self.read_case(case_id)
                self.assertEqual(reading.metrics(), {
                    "fabrication": {"counted": True, "tallies": {}, "codes": []},
                    "pincite_precision": unexercised, "tag_literals": 0,
                    **case["expected"],
                })
                lines = answer_gates.report_lines({case_id: reading})
                private = [case["answer"], case["question"], *(passage.text for passage in passages)]
                for chunk in chunks.values():
                    if chunk.opinion is not None:
                        private.extend(chunk.opinion.reporter_cites)
                        if chunk.opinion.docket:
                            private.append(chunk.opinion.docket)
                for value in (reading, reading.metrics(), lines, passages, chunks):
                    for text in private:
                        self.assertNotIn(text, repr(value))

    def test_fixed_text_leaves_only_the_generator_answer_for_scanning(self) -> None:
        corpus = _Corpus()
        outsiders = ("Fictitious Outside Court [8]",)
        fixed = (
            notice.abstention_notice(corpus, outsiders),
            notice.empty_result(corpus, outsiders),
            notice.closing_block(corpus, ("corpus-2097-04-03",), checked_text=True, support_level="thin"),
            notice.NOTHING_SURVIVES_NOTICE,
            *REFUSALS,
        )
        for paragraph in fixed:
            self.assertEqual(answer_gates.generator_text(paragraph), "")
        released = "Fictitious checked sentence [1]."
        combined = f"{notice.REMOVAL_NOTICE} {released}\n\n" + "\n\n".join(fixed)
        self.assertEqual(answer_gates.generator_text(combined), released)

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
