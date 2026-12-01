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
from itertools import pairwise
from pathlib import Path
from threading import Barrier
from typing import Any
from unittest.mock import Mock

from gideon.casecite.found import CiteForm, CiteKind
from gideon.turn import citation, freeform, history, hold, quotes
from gideon.turn.kinds import read_user_details
from gideon.turn.objects import (
    CitationReading,
    folding_finder,
    load_case_adapter,
    read_citation_evidence,
)

FIXTURE = Path(__file__).parent / "fixtures" / "turn" / "freeform-rule.json"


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
        for case in fixture["cases"]:
            with self.subTest(case=case["name"]):
                messages = tuple((message["text"], _findings(message["findings"])) for message in case["users"])
                question, *prior = [text for text, _ in messages] or [""]
                details = read_user_details(question, tuple(history.HistoryEntry("user", text) for text in prior))
                hits = _hits(case.get("passages", {}))
                cited_cases = case.get("cited_cases", {})
                evidence = freeform.build_citation_evidence(messages, details, hits=tuple(
                    (hit, tuple(freeform.CitedCase(**record) for record in cited_cases.get(str(number), ())))
                    for number, hit in hits.items()
                ))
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

    def test_only_a_finding_wholly_inside_a_passed_quotation_is_exempt(self) -> None:
        text = '“Fictitious Lantern at” 250.'
        closing = text.index('”') + 1
        span = text.index("Lantern"), text.index(".")
        finder = Mock(return_value=(CitationReading(*span, "reference", "case", None, "at 250"),))
        evidence = freeform.build_citation_evidence((), read_user_details(""))
        quotation = quotes.QuotationEntry(1, 0, closing, (1,), "passed")

        result = freeform.read_line(((citation.TextPiece(text),),), finder, evidence, quotations=((quotation,),))

        self.assertEqual(result, (freeform.SentenceReading((freeform.Finding("short_form", *span),), (span,)),))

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
        shared = {"citation", "history", "kinds", "notice", "plan", "quotes"}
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
        self.assertIs(evidence.user_details, details)
        self.assertEqual(evidence.nested_cases, (freeform.NestedCase("quay v. osprey", "quay"),))
