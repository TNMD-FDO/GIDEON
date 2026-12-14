"""The image-only case citation adapter and its content-free JSON-lines entry."""

import ast
import importlib
import io
import json
import logging
import re
import sys
import unittest
import warnings
from dataclasses import astuple, fields
from datetime import date
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

from gideon.casecite.__main__ import main
from gideon.casecite.found import (
    EDGE_PATTERN_ID,
    CaseCiteExtraction,
    CaseCiteFacts,
    FoundCitation,
    fold_whitespace,
    own_parentheticals,
    stated_date,
    stated_year,
)
from gideon.extraction.contract import ExactObject, object_from_wire

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "gideon" / "casecite"

try:
    importlib.import_module("eyecite")
except ImportError:
    EYECITE_AVAILABLE = False
else:
    EYECITE_AVAILABLE = True


class Package(unittest.TestCase):
    """The adapter stays behind the image boundary."""

    def test_imports_stay_within_the_image_adapter_boundary(self) -> None:
        standard_library = set(sys.stdlib_module_names)
        for path in sorted(PACKAGE.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            type_checking_nodes = {
                node
                for guard in tree.body
                if isinstance(guard, ast.If) and isinstance(guard.test, ast.Name) and guard.test.id == "TYPE_CHECKING"
                for statement in guard.body
                for node in ast.walk(statement)
            }
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = tuple(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    names = (node.module or "",)
                else:
                    continue
                for name in names:
                    allowed = name.split(".", 1)[0] in standard_library
                    if path.name == "found.py":
                        allowed = allowed or (node in type_checking_nodes and name == "gideon.extraction.contract")
                        if isinstance(node, ast.ImportFrom) and node.level != 0:
                            allowed = False
                    else:
                        allowed = (
                            allowed
                            or name == "eyecite"
                            or name.startswith("eyecite.")
                            or name.startswith("gideon.extraction.")
                            or name.startswith("gideon.casecite.")
                        )
                    self.assertTrue(allowed, f"{path}:{node.lineno}: import outside the adapter boundary: {name}")

    def test_pattern_ids_are_versioned_without_importing_eyecite(self) -> None:
        for path, name in (("adapter.py", "PATTERN_ID"), ("found.py", "EDGE_PATTERN_ID")):
            tree = ast.parse((PACKAGE / path).read_text(encoding="utf-8"))
            pattern_ids = [
                node.value.value
                for node in tree.body
                if isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == name
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ]
            self.assertEqual(len(pattern_ids), 1)
            self.assertIsNotNone(
                re.fullmatch(r"eyecite/[a-z-]+@[1-9][0-9]*", pattern_ids[0])
            )
        self.assertEqual(EDGE_PATTERN_ID, pattern_ids[0])


class WhitespaceFold(unittest.TestCase):
    """The copy the library reads and the map back run without eyecite."""

    def test_single_ascii_spaces_fold_to_themselves(self) -> None:
        source = "[FICTIONAL TEST ONLY] 912 F.3d 455"
        folded = fold_whitespace(source)
        self.assertEqual(folded.text, source)
        for start in range(len(source)):
            for end in range(start + 1, len(source) + 1):
                self.assertEqual(folded.typed_span(start, end), (start, end))

    def test_each_whitespace_kind_and_a_mixed_run_fold_to_one_space(self) -> None:
        for run in (" ", "\t", "\n", "\r\n", "\x0b", "\x0c", " ", " ", "　", "  ", "  \t\n "):
            with self.subTest(run=run.encode("unicode_escape")):
                folded = fold_whitespace(f"912{run}F.3d")
                self.assertEqual(folded.text, "912 F.3d")
                self.assertEqual(folded.typed_span(3, 4), (3, 3 + len(run)))

    def test_spans_before_across_and_after_a_run_map_to_typed_offsets(self) -> None:
        source = "ab  \t cd\n\nef"
        folded = fold_whitespace(source)
        self.assertEqual(folded.text, "ab cd ef")
        for span, typed in (
            ((0, 2), "ab"),
            ((0, 5), "ab  \t cd"),
            ((3, 5), "cd"),
            ((2, 3), "  \t "),
            ((3, 8), "cd\n\nef"),
            ((6, 8), "ef"),
            ((0, 8), source),
        ):
            with self.subTest(span=span):
                start, end = folded.typed_span(*span)
                self.assertEqual(source[start:end], typed)

    def test_runs_at_the_edges_fold_and_map_whole(self) -> None:
        source = "\n\t ab  "
        folded = fold_whitespace(source)
        self.assertEqual(folded.text, " ab ")
        self.assertEqual(folded.typed_span(1, 3), (3, 5))
        self.assertEqual(folded.typed_span(0, 4), (0, len(source)))

    def test_a_span_outside_the_copy_is_refused(self) -> None:
        folded = fold_whitespace("ab  cd")
        for span in ((-1, 1), (0, 6), (2, 2), (3, 2), (5, 7)):
            with self.subTest(span=span), self.assertRaises(ValueError):
                folded.typed_span(*span)

    def test_empty_and_all_whitespace_texts(self) -> None:
        empty = fold_whitespace("")
        self.assertEqual(empty.text, "")
        with self.assertRaises(ValueError):
            empty.typed_span(0, 1)
        blank = fold_whitespace("  \t\n")
        self.assertEqual(blank.text, " ")
        self.assertEqual(blank.typed_span(0, 1), (0, 4))

    def test_repr_holds_lengths_alone(self) -> None:
        sentinel = "PRIVATE MATTER TEXT"
        self.assertNotIn(sentinel, repr(fold_whitespace(f"{sentinel}  ")))


class StatedFacts(unittest.TestCase):
    """Read a full cite's parenthetical without eyecite."""

    def test_own_parenthetical_follows_the_full_cite_or_parallel_group(self) -> None:
        for text, cites, expected in (
            ("601 U.S. 111 (2026)", (("601 U.S. 111", "U.S."),), ("2026",)),
            ("601 U.S. 111, 115 (2026)", (("601 U.S. 111, 115", "U.S."),), ("2026",)),
            (
                "601 U.S. 111, 115, 145 S. Ct. 987, 990 (Nov. 2, 2026)",
                (("601 U.S. 111, 115", "U.S."), ("145 S. Ct. 987, 990", "S. Ct.")),
                ("Nov. 2, 2026", "Nov. 2, 2026"),
            ),
            (
                "601 U.S. 111, 605 U.S. 300 (Nov. 2, 2026)",
                (("601 U.S. 111", "U.S."), ("605 U.S. 300", "U.S.")),
                (None, "Nov. 2, 2026"),
            ),
            (
                "601 U.S. 111, 605 U.S. 300, 145 S. Ct. 987 (Nov. 2, 2026)",
                (("601 U.S. 111", "U.S."), ("605 U.S. 300", "U.S."), ("145 S. Ct. 987", "S. Ct.")),
                (None, None, "Nov. 2, 2026"),
            ),
            (
                "Compare 123 F.3d 456 and 100 F.4th 789 (6th Cir. Nov. 2, 2026)",
                (("123 F.3d 456", "F.3d"), ("100 F.4th 789", "F.4th")),
                (None, "6th Cir. Nov. 2, 2026"),
            ),
            (
                "123 F.3d 456 (en banc). See 100 F.4th 789 (6th Cir. 2025)",
                (("123 F.3d 456", "F.3d"), ("100 F.4th 789", "F.4th")),
                ("en banc", "6th Cir. 2025"),
            ),
            ("601 U.S. 111", (("601 U.S. 111", "U.S."),), (None,)),
            # The library's pin stops before an en-dash range or a footnote.
            ("100 F.4th 789, 791–92 (6th Cir. 2026)", (("100 F.4th 789", "F.4th"),), ("6th Cir. 2026",)),
            ("100 F.4th 789, 791 & n.2 (6th Cir. 2026)", (("100 F.4th 789", "F.4th"),), ("6th Cir. 2026",)),
            (
                "601 U.S. 111, 115–16, 145 S. Ct. 987, 990 n.3 (Nov. 2, 2026)",
                (("601 U.S. 111", "U.S."), ("145 S. Ct. 987", "S. Ct.")),
                ("Nov. 2, 2026", "Nov. 2, 2026"),
            ),
        ):
            source = f"[FICTIONAL TEST ONLY] {text}"
            with self.subTest(source=source):
                spans = tuple((source.index(cite), source.index(cite) + len(cite), reporter) for cite, reporter in cites)
                self.assertEqual(own_parentheticals(source, spans), expected)

    def test_pin_grammar_equals_the_turns_attached_parenthesis_pin(self) -> None:
        from gideon.casecite import found
        from gideon.turn import scope

        self.assertEqual((found._PIN_NOTE, found._PIN_PAGE), (scope._NOTE, scope._PIN_PAGE))

    def test_only_a_matching_closing_year_is_kept(self) -> None:
        self.assertEqual(stated_year("6th Cir. 2026", 2026), 2026)
        self.assertIsNone(stated_year("6th Cir. 2026", 2025))
        self.assertIsNone(stated_year("en banc", 2026))
        self.assertIsNone(stated_year("2026 en banc", 2026))
        self.assertIsNone(stated_year("12026", 2026))
        self.assertIsNone(stated_year("2026", None))
        self.assertIsNone(stated_year(None, 2026))
        self.assertIsNone(stated_year("Fictitious explanation. " * 100 + "2026", 2026))

    def test_bluebook_abbreviations_and_full_month_names(self) -> None:
        for number, names in enumerate((
            ("Jan.", "January"), ("Feb.", "February"), ("Mar.", "March"),
            ("Apr.", "April"), ("May",), ("June",), ("July",), ("Aug.", "August"),
            ("Sept.", "September"), ("Oct.", "October"), ("Nov.", "November"), ("Dec.", "December"),
        ), 1):
            for name in names:
                with self.subTest(month=name):
                    self.assertEqual(stated_date(f"{name} 2, 2026", 2026), date(2026, number, 2))

    def test_full_date_requires_a_known_month_and_a_valid_day(self) -> None:
        self.assertEqual(stated_date("6th Cir. Nov. 2, 2026", 2026), date(2026, 11, 2))
        for parenthetical in ("6th Cir. 2026", "Feb. 29, 2026", "Nov. 31, 2026", "Fictober 2, 2026"):
            with self.subTest(parenthetical=parenthetical):
                self.assertIsNone(stated_date(parenthetical, 2026))
        self.assertIsNone(stated_date("Nov. 2, 2026", None))
        self.assertIsNone(stated_date("Nov. 2, 2026", 2025))

    def test_facts_and_extraction_fields_are_hidden_from_repr(self) -> None:
        self.assertTrue(all(not fact.repr for fact in fields(CaseCiteFacts)))
        typed = "Fictitious full citation"
        obj = ExactObject("case_cite", 0, len(typed), typed)
        facts = CaseCiteFacts(reporter="Fictitious corrected reporter")
        extraction = CaseCiteExtraction(((obj, obj.text),), (), {obj: facts})
        self.assertNotIn("case_cite_facts", repr(extraction))
        self.assertNotIn(obj.text, repr(extraction))


class Entry(unittest.TestCase):
    """The JSON-lines entry runs in a dev venv with no eyecite installed."""

    @unittest.skipIf(EYECITE_AVAILABLE, "the adapter is available in this environment")
    def test_missing_eyecite_refuses_before_reading_input(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(sys, "stdin", io.StringIO("PRIVATE MATTER TEXT\n")),
            patch.object(sys, "stdout", stdout),
            patch.object(sys, "stderr", stderr),
        ):
            self.assertEqual(main(), 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("adapter unavailable", stderr.getvalue())
        self.assertIn("Fix:", stderr.getvalue())
        self.assertNotIn("PRIVATE MATTER TEXT", stderr.getvalue())

    def test_wire_round_trip_and_no_warning_or_log_text(self) -> None:
        source = "[FICTIONAL TEST ONLY] 503 F. App’x. 345"
        citation = "503 F. App’x. 345"
        expected = ExactObject(
            "case_cite",
            source.index(citation),
            source.index(citation) + len(citation),
            citation,
            pattern_id="eyecite/full-case@2",
        )

        def fake_extract(text: str) -> tuple[ExactObject, ...]:
            warnings.warn(f"private warning: {text}", stacklevel=2)
            logging.getLogger("eyecite").error("private log: %s", text)
            return (expected,) if text == source else ()

        fake_adapter = ModuleType("gideon.casecite.adapter")
        fake_adapter.__dict__["extract_case_cites"] = fake_extract
        requests = (
            json.dumps({"id": "fiction-1", "text": source})
            + "\n"
            + json.dumps({"id": "fiction-2", "text": "[FICTIONAL TEST ONLY] no cite"})
            + "\n"
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        original_logging_level = logging.root.manager.disable
        with (
            patch.dict(sys.modules, {"gideon.casecite.adapter": fake_adapter}),
            patch.object(sys, "stdin", io.StringIO(requests)),
            patch.object(sys, "stdout", stdout),
            patch.object(sys, "stderr", stderr),
        ):
            self.assertEqual(main(), 0)
        rows = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(tuple(row["id"] for row in rows), ("fiction-1", "fiction-2"))
        self.assertEqual(tuple(object_from_wire(obj) for obj in rows[0]["objects"]), (expected,))
        self.assertEqual(rows[1]["objects"], [])
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(logging.root.manager.disable, original_logging_level)

    def test_malformed_line_refuses_by_number_without_echoing_text(self) -> None:
        fake_adapter = ModuleType("gideon.casecite.adapter")
        fake_adapter.__dict__["extract_case_cites"] = lambda _text: ()
        for malformed in (
            "PRIVATE MATTER TEXT",
            json.dumps({"id": "PRIVATE MATTER TEXT"}),
            json.dumps({"id": "fiction-2", "text": 5}),
        ):
            with self.subTest(malformed=malformed):
                stdin = io.StringIO(
                    json.dumps({"id": "fiction-1", "text": "[FICTIONAL TEST ONLY]"})
                    + "\n"
                    + malformed
                    + "\n"
                )
                stdout = io.StringIO()
                stderr = io.StringIO()
                with (
                    patch.dict(sys.modules, {"gideon.casecite.adapter": fake_adapter}),
                    patch.object(sys, "stdin", stdin),
                    patch.object(sys, "stdout", stdout),
                    patch.object(sys, "stderr", stderr),
                ):
                    self.assertEqual(main(), 2)
                self.assertEqual(len(stdout.getvalue().splitlines()), 1)
                self.assertIn("line 2: invalid request", stderr.getvalue())
                self.assertIn("Fix:", stderr.getvalue())
                self.assertNotIn("PRIVATE MATTER TEXT", stderr.getvalue())

    def test_adapter_failure_does_not_echo_the_source_or_exception(self) -> None:
        source = "[FICTIONAL TEST ONLY] PRIVATE MATTER TEXT"

        def fail(text: str) -> tuple[ExactObject, ...]:
            raise RuntimeError(text)

        fake_adapter = ModuleType("gideon.casecite.adapter")
        fake_adapter.__dict__["extract_case_cites"] = fail
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.dict(sys.modules, {"gideon.casecite.adapter": fake_adapter}),
            patch.object(sys, "stdin", io.StringIO(json.dumps({"id": "fiction-1", "text": source}) + "\n")),
            patch.object(sys, "stdout", stdout),
            patch.object(sys, "stderr", stderr),
        ):
            self.assertEqual(main(), 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("line 1: extraction failed", stderr.getvalue())
        self.assertIn("Fix:", stderr.getvalue())
        self.assertNotIn("PRIVATE MATTER TEXT", stderr.getvalue())


@unittest.skipUnless(EYECITE_AVAILABLE, "eyecite runs only inside the pinned image")
class EyeciteAdapter(unittest.TestCase):
    """The pinned library's citation kinds and spans determine the objects."""

    def test_turn_case_cites_keep_only_the_facts_stated_by_each_cite(self) -> None:
        from gideon.casecite.adapter import extract_turn_case_cites

        november_date = date(2026, 11, 2)
        scotus = CaseCiteFacts("scotus", 2026, november_date, "601", "U.S.")
        sixth_circuit = CaseCiteFacts("ca6", 2026, november_date, "100", "F.4th")
        unstated = CaseCiteFacts(volume="123", reporter="F.3d")
        for text, expected in (
            ("601 U.S. 111 (Nov. 2, 2026)", (("601 U.S. 111", scotus),)),
            (
                "Compare 123 F.3d 456 and 100 F.4th 789 (6th Cir. Nov. 2, 2026)",
                (("123 F.3d 456", unstated), ("100 F.4th 789", sixth_circuit)),
            ),
            (
                "123 F.3d 456 (en banc). See 100 F.4th 789 (6th Cir. 2025)",
                (("123 F.3d 456", unstated), ("100 F.4th 789", CaseCiteFacts("ca6", 2025, None, "100", "F.4th"))),
            ),
            (
                "601 U.S. 111, 605 U.S. 300 (Nov. 2, 2026)",
                (
                    ("601 U.S. 111", CaseCiteFacts(volume="601", reporter="U.S.")),
                    ("605 U.S. 300", CaseCiteFacts("scotus", 2026, november_date, "605", "U.S.")),
                ),
            ),
            ("100 F.4th\t789, 795 (6th Cir. November\n2, 2026)", (("100 F.4th\t789", sixth_circuit),)),
            ("100 F.4th 789, 791–92 (6th Cir. Nov. 2, 2026)", (("100 F.4th 789", sixth_circuit),)),
            ("100 F.4th 789, 791 n.2 (6th Cir. Nov. 2, 2026)", (("100 F.4th 789", sixth_circuit),)),
            ("100 F.4th 789 (6th Cir. 2026)", (("100 F.4th 789", CaseCiteFacts("ca6", 2026, None, "100", "F.4th")),)),
            ("601 U.S. 111", (("601 U.S. 111", CaseCiteFacts(volume="601", reporter="U.S.")),)),
            ("601 U. S. 111 (2026)", (("601 U. S. 111", CaseCiteFacts("scotus", 2026, None, "601", "U.S.")),)),
            (
                "601 U.S. 111, 115, 145 S. Ct. 987, 990 (Nov. 2, 2026)",
                (("601 U.S. 111", scotus), ("145 S. Ct. 987", CaseCiteFacts("scotus", 2026, november_date, "145", "S. Ct."))),
            ),
            (
                "2026 WL 987654, at *4 (E.D. Tenn. 2026)",
                (("2026 WL 987654", CaseCiteFacts("tned", 2026, None, "2026", "WL")),),
            ),
        ):
            source = f"[FICTIONAL TEST ONLY] {text}"
            with self.subTest(source=source):
                extraction = extract_turn_case_cites(source)
                self.assertEqual(set(extraction.case_cite_facts), {obj for obj, _ in extraction.cites})
                self.assertEqual(
                    tuple((obj.text, astuple(extraction.case_cite_facts[obj])) for obj, _ in extraction.cites),
                    tuple((cite, astuple(facts)) for cite, facts in expected),
                )

    def test_full_case_spans_and_determinism(self) -> None:
        from gideon.casecite.adapter import PATTERN_ID, extract_case_cites

        cases = (
            ("What can you tell me about 503 F. App’x. 345", "503 F. App’x. 345"),
            ("[FICTIONAL TEST ONLY] 503 F. App'x. 345", "503 F. App'x. 345"),
            (
                "see Strickland v. Washington, 466 U.S. 668, 687 (1984)",
                "466 U.S. 668",
            ),
            ("United States v. Booker, 543 U.S. 220 (2005)", "543 U.S. 220"),
            ("Bruton v. United States, 391 U.S. 123, 126 (1968)", "391 U.S. 123"),
            ("Shepard v. United States, 544 U.S. 13 (2005)", "544 U.S. 13"),
        )
        for source, citation in cases:
            with self.subTest(citation=citation):
                start = source.index(citation)
                expected = ExactObject(
                    "case_cite", start, start + len(citation), citation,
                    pattern_id=PATTERN_ID,
                )
                self.assertEqual(extract_case_cites(source), (expected,))
                self.assertEqual(extract_case_cites(source), (expected,))

    def test_non_full_citations_and_party_reference_are_not_objects(self) -> None:
        from gideon.casecite.adapter import extract_case_cites

        for source in (
            "18 U.S.C. § 3663A",
            "Tenn. Code Ann. § 39-17-417",
            "466 U.S. at 690",
            "Id. at 5",
            "Strickland, supra, at 690",
            "Strickland at 691",
        ):
            with self.subTest(source=source):
                self.assertEqual(extract_case_cites(source), ())

        source = "Strickland v. Washington, 466 U.S. 668 (1984). Strickland at 691."
        objects = extract_case_cites(source)
        self.assertEqual(tuple(obj.text for obj in objects), ("466 U.S. 668",))

    def test_parallel_citations_are_disjoint_and_ordered(self) -> None:
        from gideon.casecite.adapter import extract_case_cites

        source = "[FICTIONAL TEST ONLY] 466 U.S. 668, 104 S. Ct. 2052."
        self.assertEqual(
            tuple(obj.text for obj in extract_case_cites(source)),
            ("466 U.S. 668", "104 S. Ct. 2052"),
        )

    def test_indexed_spelling_matches_the_full_finding_at_each_span(self) -> None:
        from gideon.casecite.adapter import (
            extract_case_cites,
            extract_indexed_case_cites,
            find_citations,
        )

        typed = ("444 U. S. 987", "444 U.S. 987")
        source = f"[FICTIONAL TEST ONLY] {typed[0]}. {typed[1]}."
        entries = extract_indexed_case_cites(source)
        self.assertEqual(tuple(obj.text for obj, _ in entries), typed)
        self.assertEqual(tuple(obj for obj, _ in entries), extract_case_cites(source))
        findings = {
            (cite.start, cite.end): cite.reporter_cite
            for cite in find_citations(source)
            if cite.form == "full" and cite.kind == "case"
        }
        for obj, spelling in entries:
            with self.subTest(typed=obj.text):
                self.assertEqual(obj.text, source[obj.start:obj.end])
                self.assertEqual(spelling, findings[obj.start, obj.end])
                self.assertEqual(spelling, typed[1])

    def test_turn_case_cites_read_name_spans_for_full_and_short_forms(self) -> None:
        from gideon.casecite.adapter import (
            extract_indexed_case_cites,
            extract_turn_case_cites,
        )

        for form, prefix, party, reporter in (
            ("full", "see ", "Strickland v. Washington", "466 U.S. 668, 687 (1984)"),
            ("short", "", "Strickland", "466 U.S. at 690"),
        ):
            with self.subTest(form=form, party=party):
                source = f"{prefix}{party}, {reporter}"
                extraction = extract_turn_case_cites(source)
                self.assertEqual(extraction.name_spans, ((len(prefix), len(source)),))
                (start, end), = extraction.name_spans
                self.assertTrue(source[start:end].startswith(f"{party}, "), "The name span must include the typed party.")
                self.assertTrue(
                    extraction.cites == extract_indexed_case_cites(source),
                    "The turn and indexed citation entries must return the same cites.",
                )

    def test_turn_case_cites_drop_the_out_of_text_name_span(self) -> None:
        from gideon.casecite.adapter import extract_turn_case_cites

        self.assertEqual(extract_turn_case_cites("eyecite").name_spans, ())

    def test_find_citations_over_fictitious_opinion(self) -> None:
        from gideon.casecite.adapter import find_citations

        source = (
            "[FICTIONAL TEST OPINION] Strickland v. Washington, "
            "466 U.S. 668, 687 (1984). Id. at 690. "
            "Strickland, 466 U.S. at 691. Strickland, supra, at 692. "
            "466 U.S. 668. 104 S. Ct. 2052. "
            "18 U.S.C. § 922(g)(1). Id. at 5. § 3553."
        )
        found = find_citations(source)
        self.assertEqual(found, find_citations(source))
        self.assertTrue(all(isinstance(cite, FoundCitation) for cite in found))
        self.assertTrue(all(source[cite.start:cite.end] for cite in found))
        self.assertEqual(tuple(cite.start for cite in found), tuple(sorted(cite.start for cite in found)))

        def citation(fragment: str, occurrence: int = 0) -> FoundCitation:
            start = source.index(fragment)
            if occurrence:
                start = source.index(fragment, start + len(fragment))
            end = start + len(fragment)
            return next(cite for cite in found if cite.start < end and start < cite.end)

        full = citation("466 U.S. 668")
        self.assertEqual((full.form, full.kind), ("full", "case"))
        self.assertEqual(full.resource, found.index(full))
        self.assertEqual((full.volume, full.reporter, full.page), ("466", "U.S.", "668"))
        self.assertEqual(full.reporter_cite, "466 U.S. 668")
        self.assertEqual(full.pincite, "687")

        for fragment, form in (
            ("Id. at 690", "id"),
            ("466 U.S. at 691", "short"),
            ("supra, at 692", "supra"),
        ):
            with self.subTest(fragment=fragment):
                cite = citation(fragment)
                self.assertEqual((cite.form, cite.kind), (form, "case"))
                self.assertEqual(cite.resource, full.resource)
                self.assertEqual(
                    (cite.volume, cite.reporter, cite.page),
                    (full.volume, full.reporter, full.page),
                )

        repeated = citation("466 U.S. 668", 1)
        parallel = citation("104 S. Ct. 2052")
        self.assertEqual(repeated.resource, found.index(repeated))
        self.assertEqual(parallel.resource, found.index(parallel))
        self.assertNotEqual(full.resource, repeated.resource)
        self.assertNotEqual(parallel.resource, full.resource)
        law = citation("18 U.S.C. § 922(g)(1)")
        self.assertEqual((law.form, law.kind), ("full", "law"))
        self.assertIsNone(law.reporter_cite)
        law_id = citation("Id. at 5")
        self.assertEqual((law_id.form, law_id.kind), ("id", "law"))
        self.assertEqual(law_id.resource, law.resource)
        bare = source.index("§ 3553")
        self.assertFalse(any(cite.start <= bare < cite.end for cite in found))

    def test_unresolved_short_order_reference_and_canned_reply(self) -> None:
        from gideon.casecite.adapter import find_citations

        after_unknown = find_citations("[FICTIONAL TEST ONLY] § 3553. 466 U.S. 668")
        self.assertEqual(len(after_unknown), 1)
        self.assertEqual(after_unknown[0].resource, 0)

        short = find_citations("[FICTIONAL TEST ONLY] 466 U.S. at 690")
        self.assertEqual(len(short), 1)
        self.assertEqual((short[0].form, short[0].kind, short[0].resource),
                         ("short", "case", None))
        self.assertEqual((short[0].volume, short[0].reporter, short[0].page),
                         (None, None, None))
        self.assertIsNotNone(short[0].reporter_cite)

        # The library lists the bare section sign after the full cite; read
        # out of order, the sign would leave the Id. unresolved.
        ordered = find_citations("[FICTIONAL TEST ONLY] § 924(e)(1). 466 U.S. 668. Id.")
        self.assertEqual(tuple((cite.form, cite.kind, cite.resource) for cite in ordered),
                         (("full", "case", 0), ("id", "case", 0)))

        reference_text = "Wong Sun v. United States, 371 U.S. 471 (1963); Wong Sun at 485."
        reference = find_citations(reference_text)
        self.assertEqual(
            tuple((reference_text[cite.start:cite.end], cite.form, cite.kind, cite.resource)
                  for cite in reference),
            (("371 U.S. 471", "full", "case", 0),
             ("Wong Sun at 485", "reference", "case", 0)),
        )
        self.assertEqual(reference[1].reporter_cite, "371 U.S. 471")

        # The canned reply to the library's own name spans past the text.
        self.assertEqual(find_citations("eyecite"), ())

    def test_respelled_reporter_cites_yield_the_typed_span_and_the_stored_spelling(self) -> None:
        from gideon.casecite.adapter import (
            PATTERN_ID,
            extract_case_cites,
            extract_indexed_case_cites,
        )

        stored = "912 F.3d 455"
        ((_, single_space_spelling),) = extract_indexed_case_cites(f"[FICTIONAL TEST ONLY] {stored}")
        self.assertEqual(single_space_spelling, stored)
        for form, typed in (
            ("no-break space at the volume", "912 F.3d 455"),
            ("no-break space before the page", "912 F.3d 455"),
            ("no-break spaces throughout", "912 F.3d 455"),
            ("tab at the volume", "912\tF.3d 455"),
            ("doubled space at the volume", "912  F.3d 455"),
        ):
            with self.subTest(form=form):
                source = f"[FICTIONAL TEST ONLY] see {typed}."
                start = source.index(typed)
                expected = ExactObject("case_cite", start, start + len(typed), typed, pattern_id=PATTERN_ID)
                self.assertEqual(extract_indexed_case_cites(source), ((expected, stored),))
                self.assertEqual(extract_case_cites(source), (expected,))

    def test_a_wrapped_cite_and_cites_after_runs_keep_typed_offsets(self) -> None:
        from gideon.casecite.adapter import extract_indexed_case_cites

        source = "[FICTIONAL TEST ONLY]\n\n\t  see 912\nF.3d 455 and   then  466 U.S. 668."
        entries = extract_indexed_case_cites(source)
        self.assertEqual(
            tuple((obj.text, spelling) for obj, spelling in entries),
            (("912\nF.3d 455", "912 F.3d 455"), ("466 U.S. 668", "466 U.S. 668")),
        )
        for obj, _ in entries:
            with self.subTest(typed=obj.text.encode("unicode_escape")):
                self.assertEqual(source[obj.start:obj.end], obj.text)

    def test_the_library_name_alone_yields_no_object(self) -> None:
        from gideon.casecite.adapter import extract_indexed_case_cites

        self.assertEqual(extract_indexed_case_cites("eyecite"), ())

    def test_a_respelled_full_cite_name_span_is_typed_and_begins_at_the_party(self) -> None:
        from gideon.casecite.adapter import extract_turn_case_cites

        prefix = "see  "
        source = f"{prefix}Strickland v. Washington, 466 U.S. 668, 687 (1984)"
        extraction = extract_turn_case_cites(source)
        self.assertEqual(extraction.name_spans, ((len(prefix), len(source)),))
        self.assertEqual(tuple(obj.text for obj, _ in extraction.cites), ("466 U.S. 668",))

    def test_find_citations_reads_its_text_as_given(self) -> None:
        from gideon.casecite.adapter import find_citations

        found = find_citations("[FICTIONAL TEST ONLY] 912 F.3d 455")
        self.assertFalse(any(cite.form == "full" and cite.kind == "case" for cite in found))
