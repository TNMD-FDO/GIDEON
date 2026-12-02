"""Exercise the frozen evidence reader and its projections over the fixture."""

import ast
import sys
import unittest
from collections.abc import Iterator
from copy import deepcopy
from datetime import date
from pathlib import Path
from typing import Any

from test_host_import_boundary import absolute_targets
from test_turn_legs import turn_fixture

from gideon.turn import frozen
from gideon.turn.citation import CanonicalSpan, PageFacts, PageRow
from gideon.turn.finalset import FinalHit
from gideon.turn.passages import Passage
from gideon.turn.tier import AuthorityTier


def frozen_evidence_fixture() -> dict[str, Any]:
    return turn_fixture("frozen-evidence.json")["valid"]


def malformed_evidence_cases() -> Iterator[tuple[str, object]]:
    """Apply each case's path edits to a fresh copy of the valid field."""

    fixture = turn_fixture("frozen-evidence.json")
    for name, edits in fixture["malformed"].items():
        evidence = deepcopy(fixture["valid"])
        for edit in edits:
            path = edit["path"]
            if not path:
                evidence = edit["value"]
                continue
            parent = evidence
            for key in path[:-1]:
                parent = parent[key]
            if "value" in edit:
                replacement = edit["value"]
                parent[path[-1]] = replacement * edit["repeat"] if "repeat" in edit else replacement
            else:
                del parent[path[-1]]
        yield name, evidence


class FrozenEvidence(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = frozen_evidence_fixture()
        self.evidence = frozen.read(self.fixture)

    def test_malformed_values_raise_a_content_free_error(self) -> None:
        for name, evidence in malformed_evidence_cases():
            with self.subTest(name=name):
                with self.assertRaises(frozen.FrozenEvidenceError) as refused:
                    frozen.read(evidence)
                self.assertEqual(str(refused.exception), "")

    def test_reads_carried_passages_in_order(self) -> None:
        self.assertEqual(self.evidence.lockfiles, tuple(self.fixture["lockfiles"]))
        for source, passage in zip(self.fixture["passages"], self.evidence.passages, strict=True):
            with self.subTest(chunk_id=source["chunk_id"]):
                for key in ("chunk_id", "doc_id", "section_id", "section_type", "footnote_label", "text", "char_start", "tokens"):
                    self.assertEqual(getattr(passage, key), source[key])
                for key in ("case_name", "court_id", "year", "docket", "precedential"):
                    self.assertEqual(getattr(passage.opinion, key), source[key])
                raw_date = source["decided_date"]
                self.assertEqual(passage.opinion.decided_date, date.fromisoformat(raw_date) if raw_date else None)
                self.assertEqual(passage.opinion.reporter_cites, tuple(source["reporter_cites"]))
                pages = source["pages"]
                self.assertEqual(passage.pages, PageFacts(
                    tuple(PageRow(**row) for row in pages["rows"]), pages["scheme_count"], pages["lowest_numeric_label"],
                ))

    def test_builders_project_each_passage(self) -> None:
        canonical = turn_fixture("canonical-documents.json")
        for number, (source, passage) in enumerate(zip(self.fixture["passages"], self.evidence.passages, strict=True), 1):
            with self.subTest(chunk_id=source["chunk_id"]):
                chunk_id, doc_id = source["chunk_id"], source["doc_id"]
                tier: AuthorityTier = "persuasive"
                self.assertEqual(passage.final_hit(number, tier), FinalHit(
                    number, chunk_id, number, number, None, tier, "frozen", None, doc_id, source["tokens"],
                ))
                self.assertEqual(passage.store_passage(number), Passage(
                    chunk_id, number, source["section_type"], source["text"], doc_id, source["section_id"], source["tokens"],
                ))
                start = source["char_start"]
                end = start + len(source["text"])
                self.assertEqual(passage.canonical_span(), CanonicalSpan(chunk_id, doc_id, start, end, canonical[doc_id][start:end]))

    def test_repr_keeps_carried_text_private(self) -> None:
        for number, passage in enumerate(self.evidence.passages, start=1):
            header = passage.opinion
            texts = (passage.text, passage.footnote_label, header.case_name, header.docket, *header.reporter_cites,
                     *(row.label for row in passage.pages.rows))
            values = (self.evidence, passage, header, passage.pages, *passage.pages.rows,
                      passage.canonical_span(), passage.store_passage(number), passage.final_hit(number, "persuasive"))
            for value in values:
                for text in texts:
                    if text:
                        self.assertNotIn(text, repr(value))

    def test_imports_are_standard_library_guardrail_or_turn_modules(self) -> None:
        assert frozen.__file__ is not None
        path = Path(frozen.__file__)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target in absolute_targets(node, path):
                    with self.subTest(line=node.lineno, target=target):
                        self.assertTrue(
                            target.partition(".")[0] in sys.stdlib_module_names
                            or target in {"gideon.guardrail", "gideon.turn"}
                            or target.startswith(("gideon.guardrail.", "gideon.turn.")),
                        )
