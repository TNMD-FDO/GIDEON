"""An upload keeps citation offsets and coordinates through whitespace folding."""

import unittest
from dataclasses import astuple, fields
from datetime import UTC, datetime
from typing import SupportsIndex

from test_casecite import EYECITE_AVAILABLE
from test_worker_citations import DOC_ID, found_at

from gideon.casecite import found
from gideon.casecite.found import CITE_FORMS, FoundCitation
from gideon.extraction import grammar
from gideon.worker import assertions, citations, documents
from gideon.worker.pipeline import PIPELINE_VERSION


def whole(text: str) -> tuple[documents.NewSection, ...]:
    return (documents.NewSection(
        "fictional-section", DOC_ID, 0, "unknown", "none", 0, len(text), None, None, None,
    ),)


def build(text: str, *findings: FoundCitation) -> tuple[assertions.AssertedCitation, ...]:
    return assertions.build(DOC_ID, PIPELINE_VERSION, text, whole(text), lambda folded: findings)


class AssertedRows(unittest.TestCase):
    def test_only_public_coordinates_survive_resolution_and_the_pin_stays_in_the_text(self) -> None:
        name = "Fictitious Plumquill"
        cite = "1 Example 2"
        pin = "998877"
        text = f"{name}, {cite}, {pin}. 1 Example at 7. Id. at 8. 9 Other 10."
        findings = (
            found_at(text, cite, "full", "case", 51, first_page="2", reporter_cite=cite, pincite=pin),
            found_at(text, "1 Example at 7", "short", "case", 51, first_page="2", reporter_cite=cite),
            found_at(text, "Id. at 8", "id", "case", 51, first_page="2", reporter_cite=cite),
            found_at(text, "9 Other 10", "full", "case", 74, first_page="10", reporter_cite="9 Other 10"),
        )
        rows = build(text, *findings)
        self.assertEqual([row.reporter_cite for row in rows], [cite, cite, cite, "9 Other 10"])
        self.assertEqual([row.cite_form for row in rows], [item.form for item in findings])
        self.assertEqual([item.name for item in fields(assertions.AssertedCitation)], [
            "doc_id", "pipeline", "ordinal", "char_start", "char_end",
            "cite_type", "cite_form", "reporter_cite", "key", "pattern_id",
        ])
        for ordinal, (row, item) in enumerate(zip(rows, findings, strict=True)):
            self.assertEqual((row.ordinal, row.char_start, row.char_end), (ordinal, item.start, item.end))
            for value in astuple(row):
                self.assertNotIn(name, str(value))
                self.assertNotIn(pin, str(value))
            self.assertNotIn(cite, repr(row))
        self.assertNotIn(name, repr(assertions.fold_whitespace(text)))

    def test_an_orphan_short_and_an_id_after_a_statute_have_no_case_coordinate(self) -> None:
        text = "1 Example at 44. 18 U.S.C. § 3553(a). Id."
        short, statute, following = build(
            text, found_at(text, "1 Example at 44", "short", "case", reporter_cite="1 Example 44"),
            found_at(text, "Id.", "id", "case", 9, first_page="2", reporter_cite="1 Example 2"),
        )
        self.assertIsNone(short.reporter_cite)
        self.assertEqual(following.cite_type, statute.cite_type)
        self.assertIsNotNone(statute.key)
        self.assertEqual(following.key, statute.key)
        self.assertIsNone(following.reporter_cite)

    def test_every_finder_form_and_kind_and_grammar_object_keeps_its_place(self) -> None:
        text = (
            "Fictitious. 1 Example 2. 1 Example at 4. Id. Plum, supra. Plum. A journal. A law. Unknown. "
            "18 U.S.C. § 3553(a). Fed. R. Civ. P. 12(b)(6). U.S.S.G. § 2D1.1. "
            "21 C.F.R. § 1308.11(a). 18 U.S.C. app. 3 § 6. Rule 5. § 23. "
            "Rule 4 of the Rules Governing Section 2254 Cases. Sup. Ct. R. 10."
        )
        findings = (
            found_at(text, "1 Example 2", "full", "case"),
            found_at(text, "1 Example at 4", "short", "case"),
            found_at(text, "Id.", "id", "case"),
            found_at(text, "Plum, supra", "supra", "case"),
            found_at(text, "Plum.", "reference", "case"),
            found_at(text, "A journal", "full", "journal"),
            found_at(text, "A law", "full", "law"),
            found_at(text, "Unknown", "full", "unknown"),
        )
        rows = build(text, *findings)
        objects = grammar.extract(text)
        self.assertEqual(
            [(row.char_start, row.char_end, row.cite_type, row.key, row.pattern_id) for row in rows[len(findings):]],
            [(obj.start, obj.end, obj.type, obj.key, obj.pattern_id) for obj in objects],
        )
        self.assertEqual([row.cite_type for row in rows[:len(findings)]],
                         ["case_cite"] * 5 + ["journal_cite", "law_cite", "unknown"])
        self.assertEqual([row.cite_form for row in rows[:len(findings)]], [item.form for item in findings])
        self.assertEqual({row.cite_type for row in rows}, set(citations.CITE_TYPES) - {"state_code"})
        self.assertEqual({row.cite_form for row in rows}, set(CITE_FORMS))

    def test_only_resolver_requests_supply_coordinates_even_after_overlap_and_a_statute(self) -> None:
        text = "18 U.S.C. § 3553(a). Id. 1 Example 2. 7 Other 8."
        findings = (
            found_at(text, "3553", "full", "case", 1, first_page="4", reporter_cite="3 Hidden 4"),
            found_at(text, "Id.", "id", "case", 2, first_page="6", reporter_cite="5 Barrier 6"),
            found_at(text, "1 Example 2", "full", "case", 3, first_page="2", reporter_cite="1 Example 2"),
            found_at(text, "7 Other 8", "full", "case", 4, first_page="8", reporter_cite="7 Other 8"),
        )
        requests: list[tuple[str, str, str]] = []

        def resolve(key: tuple[str, str, str]) -> int:
            requests.append(key)
            return len(requests) - 1

        edges = citations.edges(DOC_ID, PIPELINE_VERSION, text, whole(text), findings, grammar.extract(text), resolve)
        rows = build(text, *findings)
        self.assertEqual([row.reporter_cite for row in rows], [
            " ".join(requests[edge.to_cluster]) if edge.to_cluster is not None else None for edge in edges
        ])

    def test_parse_time_follows_all_inserts_even_on_an_empty_pass(self) -> None:
        at = datetime(2099, 3, 4, tzinfo=UTC)
        text = "18 U.S.C. § 3553(a). Fed. R. Civ. P. 12(b)(6)."
        for rows in (build(text), build("Fictitious blank note.")):
            with self.subTest(count=len(rows)):
                statements = assertions.statements(DOC_ID, rows, at)
                self.assertEqual(statements[:-1], tuple((assertions.INSERT_SQL, astuple(row)) for row in rows))
                self.assertEqual(statements[-1], (assertions.MARK_CITED_SQL, (at, DOC_ID)))

    def test_a_broken_finder_refuses_without_repeating_the_document(self) -> None:
        def broken(text: str) -> tuple[FoundCitation, ...]:
            raise ValueError(text)

        text = "FICTITIOUS_PRIVATE_WORDS"
        with self.assertRaises(documents.DocumentFailure) as caught:
            assertions.build(DOC_ID, PIPELINE_VERSION, text, whole(text), broken)
        self.assertEqual(caught.exception.reason, "citations")
        self.assertNotIn(text, repr(caught.exception))


class CompactFold(unittest.TestCase):
    def test_every_nonempty_span_matches_the_typed_map_with_one_entry_per_changed_run(self) -> None:
        for text, runs in (("", 0), ("Plum", 0), ("a b c", 0), (" \t\n", 1),
                           ("\n a b\u00a0c\r\n d  ", 4), ("a\tb\nc", 2)):
            with self.subTest(text=text):
                expected = found.fold_whitespace(text)
                folded = assertions.fold_whitespace(text)
                self.assertEqual(folded.text, expected.text)
                self.assertEqual((len(folded.offsets), len(folded.removed)), (runs, runs))
                for start in range(len(expected.text)):
                    for end in range(start + 1, len(expected.text) + 1):
                        self.assertEqual(folded.typed_span(start, end), expected.typed_span(start, end))

    def test_findings_return_to_the_original_spacing(self) -> None:
        def find(copy: str) -> tuple[FoundCitation, ...]:
            self.assertEqual(copy, " See 1 Example 2 and 3 Other 4 ")
            return (found_at(copy, "1 Example 2", "full", "case"), found_at(copy, "3 Other 4", "full", "case"))

        text = "\t  See 1\u00a0Example 2 and 3 Other\r\n 4  "
        findings = assertions.folded_finder(find)(text)
        self.assertEqual([text[item.start:item.end] for item in findings], ["1\u00a0Example 2", "3 Other\r\n 4"])

    def test_a_mapped_slice_that_disagrees_with_the_finder_interrupts_the_pass(self) -> None:
        class InconsistentText(str):
            def __getitem__(self, index: SupportsIndex | slice) -> str:
                if index == slice(0, len(self)):
                    return "Fictitious mismatch"
                return super().__getitem__(index)

        text = InconsistentText("1 Example 2")
        with self.assertRaises(documents.DocumentFailure) as caught:
            assertions.folded_finder(lambda copy: (found_at(copy, copy, "full", "case"),))(text)
        self.assertEqual(caught.exception.reason, "citations")


@unittest.skipUnless(EYECITE_AVAILABLE, "eyecite runs only inside the pinned image")
class ImageFinder(unittest.TestCase):
    def test_full_case_offsets_cover_only_the_reporter_coordinate_as_written(self) -> None:
        from gideon.casecite.adapter import find_citations

        find = assertions.folded_finder(find_citations)
        for text, expected in (
            ("See 912\u00a0F.3d 455.", "912\u00a0F.3d 455"),
            ("See 912 F.3d\n455.", "912 F.3d\n455"),
            ("Strickland v. Washington, 466 U.S. 668, 687", "466 U.S. 668"),
            ("100 F.4th 789, 791–92", "100 F.4th 789"),
            ("100 F.4th 789, 791 & n.2", "100 F.4th 789"),
        ):
            with self.subTest(text=text):
                self.assertEqual([text[item.start:item.end] for item in find(text)
                                  if item.form == "full" and item.kind == "case"], [expected])
