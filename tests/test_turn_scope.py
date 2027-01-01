"""The court file, the names a turn reads from it, and the stated scope they resolve to."""

import json
import re
import tempfile
import unittest
from collections.abc import Iterator
from pathlib import Path

from regenerate_render_fixtures import fixture_lockfile_inputs
from test_turn_legs import FIXTURES, turn_fixture

from gideon.extraction import extract
from gideon.extraction.contract import ExactObject, ObjectType
from gideon.host.courts import (
    LEVELS,
    STATE_CODES,
    CourtMap,
    load_court_map,
    render_errors,
)
from gideon.host.render.courts import api_courts_text
from gideon.turn import scope
from gideon.turn.scope import (
    CourtFile,
    CourtFileError,
    LockfileOutsideRelease,
    NamedCourt,
    StatedScope,
    read_court_file,
)

_FIRST_LOCKFILE = "corpus-2099-01-01"
_SECOND_LOCKFILE = "corpus-2099-01-02"
_MISSING_LOCKFILE = "corpus-2099-01-03"
_COURTS = """{
  "format": 2,
  "courts": {
    "top": {"level": "scotus", "circuit": null, "state": null,
      "name": "Supreme Court of the United States"},
    "ca6": {"level": "circuit", "circuit": "ca6", "state": null,
      "name": "Court of Appeals for the Sixth Circuit"},
    "ca9": {"level": "circuit", "circuit": "ca9", "state": null,
      "name": "Court of Appeals for the Ninth Circuit"},
    "cadc": {"level": "circuit", "circuit": "cadc", "state": null,
      "name": "Court of Appeals for the D.C. Circuit"},
    "cafc": {"level": "circuit", "circuit": "cafc", "state": null,
      "name": "Court of Appeals for the Federal Circuit"},
    "cax": {"level": "circuit", "circuit": "cax", "state": null,
      "name": "Circuit Court of Example"},
    "tnmd": {"level": "district", "circuit": "ca6", "state": "TN",
      "name": "District Court, M.D. Tennessee"},
    "tnwd": {"level": "district", "circuit": "ca6", "state": "TN",
      "name": "District Court of the Sixth Circuit, W.D. Tennessee"},
    "ord": {"level": "district", "circuit": "ca9", "state": "OR",
      "name": "District Court, D. Oregon"},
    "tenn": {"level": "state_supreme", "circuit": "ca6", "state": "TN",
      "name": "Supreme Court of Tennessee"},
    "tennx": {"level": "state_supreme", "circuit": "ca6", "state": "TN",
      "name": "High Court of Example"},
    "tennapp": {"level": "state_appellate", "circuit": "ca6", "state": "TN",
      "name": "Sixth Circuit Court of Tennessee"},
    "bap6": {"level": "other", "circuit": null, "state": null,
      "name": "Bankruptcy Appellate Panel of the Sixth Circuit"},
    "appealspanel": {"level": "other", "circuit": null, "state": null,
      "name": "Circuit Court of Appeals for the Ninth Circuit"},
    "shared": {"level": "other", "circuit": null, "state": null,
      "name": "  Ninth   CIR  "}
  },
  "lockfiles": {
    "corpus-2099-01-01": {"courts": ["ca6", "ord", "top"], "case_law_date": "2098-12-31"},
    "corpus-2099-01-02": {"courts": ["ca9", "tnmd"], "case_law_date": "2099-01-01"}
  }
}"""


def _state_forms(state: str) -> Iterator[str]:
    for noun in ("courts", "state courts"):
        yield f"{state} {noun}"
        for apostrophe in ("'", "’"):
            yield f"{state}{apostrophe}s {noun}"
            if state.endswith("s"):
                yield f"{state}{apostrophe} {noun}"
        for article in ("", "the ", "the state of "):
            yield f"the {noun} of {article}{state}"


class TurnScopeTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "courts.json"
        self.file = self.read(_COURTS)

    def read(self, text: str) -> CourtFile:
        self.path.write_text(text, encoding="utf-8")
        return read_court_file(self.path)

    def test_court_levels_match_the_host_map_vocabulary(self) -> None:
        self.assertEqual(scope._LEVELS, LEVELS)

    def test_court_name_preserves_the_name_from_the_court_file(self) -> None:
        fixture = turn_fixture("courts.json")
        court_file = read_court_file(FIXTURES / "courts.json")
        self.assertEqual(court_file.court_name("fx-sup-al"), fixture["courts"]["fx-sup-al"]["name"])

    def test_find_court_name_returns_none_for_an_unknown_id(self) -> None:
        fixture = turn_fixture("courts.json")
        court_file = read_court_file(FIXTURES / "courts.json")
        self.assertEqual(court_file.find_court_name("fx-sup-al"), fixture["courts"]["fx-sup-al"]["name"])
        self.assertIsNone(court_file.find_court_name("fx-unknown-court"))

    def test_citation_form_omits_the_supreme_court_and_preserves_other_names(self) -> None:
        courts = json.loads(_COURTS)["courts"]
        self.assertEqual(self.file.find_citation_form("top"), "")
        self.assertIsNone(self.file.find_citation_form("fx-unknown-court"))
        for court_id in ("bap6", "shared", "tenn", "tennapp", "cax", "tnwd"):
            with self.subTest(court_id=court_id):
                self.assertEqual(self.file.find_citation_form(court_id), courts[court_id]["name"])

    def test_strict_reader_refusals_name_faults_without_quoting_values(self) -> None:
        for old, new, fault in (
            ('"format": 2', '"format": true', "format"),
            ('"format": 2', '"format": 2.0', "format"),
            ('"format": 2', '"sentinel": 2', "file keys"),
            ('"format": 2', '"format": 2, "sentinel": null', "file keys"),
            ('"format": 2', '"sentinel": 2, "sentinel": 2', "duplicate JSON key"),
            ('"format": 2', '"format": NaN', "JSON constant"),
            ('"format": 2', '"format": "sentinel', "JSON"),
            ('"name": "District Court, D. Oregon"', '"sentinel": "example"', "court keys"),
            ('"level": "district"', '"level": "sentinel"', "court level"),
            ('"name": "District Court, D. Oregon"', '"name": " "', "court name"),
            ('"state": "OR"', '"state": "sentinel"', "state code"),
            ('"ord": {', '"sentinel court id": {', "court id"),
            ('"circuit": "ca6"', '"circuit": "sentinel circuit id"', "circuit id"),
            (f'"{_FIRST_LOCKFILE}"', '"sentinel"', "lockfile label"),
            ('["ca6", "ord", "top"]', '"sentinel"', "lockfile court list"),
            ('["ca6", "ord", "top"]', '["sentinel court id"]', "lockfile court id"),
            ('["ca6", "ord", "top"]', '["ord", "ca6"]', "unsorted lockfile court list"),
            ('["ca6", "ord", "top"]', '["sentinel"]', "unknown lockfile court id"),
        ):
            with self.subTest(fault=fault, new=new):
                with self.assertRaisesRegex(CourtFileError, fault) as caught:
                    self.read(_COURTS.replace(old, new, 1))
                self.assertNotIn("sentinel", str(caught.exception))

    def test_reader_refuses_format_one(self) -> None:
        document = json.loads(_COURTS)
        document["format"] = 1
        document["lockfiles"] = {label: entry["courts"] for label, entry in document["lockfiles"].items()}
        with self.assertRaisesRegex(CourtFileError, "^invalid court file format$"):
            self.read(json.dumps(document))

    def test_reader_refuses_malformed_case_law_dates(self) -> None:
        document = json.loads(_COURTS)
        for value in (None, "sentinel", "2099-02-29", "20991231", "2099-W52-1", "2099-12-31T00:00:00"):
            with self.subTest(value=value):
                document["lockfiles"][_FIRST_LOCKFILE]["case_law_date"] = value
                with self.assertRaisesRegex(CourtFileError, "^invalid lockfile case law date$"):
                    self.read(json.dumps(document))

    def test_reader_requires_exact_lockfile_entry_keys(self) -> None:
        document = json.loads(_COURTS)
        entry = document["lockfiles"][_FIRST_LOCKFILE]
        for invalid in (
            entry["courts"], {"courts": entry["courts"]}, {"case_law_date": entry["case_law_date"]},
            {**entry, "sentinel": None},
        ):
            with self.subTest(entry=invalid):
                document["lockfiles"][_FIRST_LOCKFILE] = invalid
                with self.assertRaisesRegex(CourtFileError, "^invalid lockfile keys$"):
                    self.read(json.dumps(document))

    def test_reader_refuses_wrong_containers_and_unreadable_files(self) -> None:
        for key in ("courts", "lockfiles"):
            with self.subTest(key=key):
                document = json.loads(_COURTS)
                document[key] = []
                with self.assertRaisesRegex(CourtFileError, rf"{key} mapping"):
                    self.read(json.dumps(document))
        self.path.write_bytes(b"\xff")
        with self.assertRaisesRegex(CourtFileError, "UTF-8"):
            read_court_file(self.path)
        self.path.unlink()
        with self.assertRaisesRegex(CourtFileError, "unreadable"):
            read_court_file(self.path)

    def test_circuit_forms_and_offsets(self) -> None:
        for court, spellings in {
            "ca6": (
                "Court of Appeals for the Sixth Circuit", "SiXTH\n\t CIRCUIT", "6th Circuit",
                "Sixth Cir.", "6th Cir.", "6TH CIR",
            ),
            "cadc": (
                "Court of Appeals for the D.C. Circuit", "District of Columbia Circuit",
                "D.C. Circuit", "D. C. Cir.", "D C Cir", "DC Cir", "DCCir",
            ),
            "cafc": ("Federal Circuit", "Fed. Circuit", "Fed. Cir.", "Fed Cir", "Fed.Cir."),
            "cax": ("Circuit Court of Example",),
        }.items():
            for spelling in spellings:
                with self.subTest(spelling=spelling):
                    prefix = "Straße — "
                    message = f"{prefix}{spelling} applies?"
                    self.assertEqual(self.file.match(message, ()), (
                        NamedCourt(court, len(prefix), len(prefix) + len(spelling)),
                    ))

    def test_state_forms_name_both_high_courts_at_the_original_offsets(self) -> None:
        prefix = "Straße — "
        for spelling in (
            *_state_forms("Tennessee"), "TeNNeSSee’s\n STATE\tCourts", "THE courts\nof the State of Tennessee",
        ):
            with self.subTest(spelling=spelling):
                message = f"{prefix}{spelling} held what?"
                start = len(prefix)
                end = start + len(spelling)
                self.assertEqual(self.file.read_names(message, ()), ((
                    NamedCourt("tenn", start, end), NamedCourt("tennx", start, end),
                ), False))

    def test_state_forms_require_a_high_court_in_the_file(self) -> None:
        for spelling in _state_forms("Oregon"):
            with self.subTest(spelling=spelling):
                self.assertEqual(self.file.read_names(spelling, ()), ((), False))

    def test_places_parties_and_federal_courts_in_a_state_do_not_name_state_courts(self) -> None:
        for message in (
            "Tennessee", "Tennessee law", "Tennessee authorities", "Tennessee v. Example",
            "federal courts in Tennessee", "Tennessee federal courts", "Tennessee's federal district courts",
            "the federal courts of Tennessee",
        ):
            with self.subTest(message=message):
                self.assertEqual(self.file.read_names(message, ()), ((), False))

    def test_state_forms_inside_exact_objects_and_citation_parentheticals_are_ignored(self) -> None:
        caption = "Tennessee Courts Company v. Example"
        cite = "123 F.4th 456"
        for message, objects in (
            (caption, (ExactObject("caption", 0, len(caption), caption),)),
            (f"{cite} (Tennessee courts)", (ExactObject("case_cite", 0, len(cite), cite),)),
            ("A decision (the state courts of Tennessee 2025)", ()),
        ):
            with self.subTest(message=message):
                self.assertEqual(self.file.read_names(message, objects), ((), False))

    def test_state_courts_joined_to_federal_courts_on_either_side_leave_scope_open(self) -> None:
        for conjunction in ("and", "or"):
            for message in (
                f"federal {conjunction} Tennessee courts",
                f"federal courts {conjunction} Tennessee courts",
                f"federal courts {conjunction} the Tennessee state courts",
                f"federal {conjunction} the courts of Tennessee",
                f"Tennessee state courts {conjunction} federal courts",
                f"Tennessee’s courts {conjunction} the federal courts",
            ):
                with self.subTest(message=message):
                    self.assertEqual(self.file.read_names(message, ()), ((), False))

    def test_state_scope_widens_to_appeals_and_checks_each_named_high_court_for_installation(self) -> None:
        message = "Tennessee courts"
        named = self.file.match(message, ())
        widened = ("tenn", "tennapp", "tennx", "top")
        self.assertEqual(self.file.resolve(named, (_FIRST_LOCKFILE,)), StatedScope(
            named, widened, ("tenn", "tennx"), False,
        ))

        document = json.loads(_COURTS)
        lockfile = document["lockfiles"][_SECOND_LOCKFILE]
        lockfile["courts"] = sorted([*lockfile["courts"], "tennx"])
        partial = self.read(json.dumps(document))
        self.assertEqual(partial.resolve(named, (_SECOND_LOCKFILE,)), StatedScope(
            named, widened, ("tenn",), True,
        ))

        beside = self.file.match(f"{message} and the Sixth Circuit", ())
        self.assertEqual(self.file.resolve(beside, (_FIRST_LOCKFILE,)), StatedScope(
            beside, ("ca6", "tenn", "tennapp", "tennx", "tnmd", "tnwd", "top"), ("tenn", "tennx"), True,
        ))

    def test_shared_forms_boundaries_and_no_scope_names(self) -> None:
        for message in (
            "Bankruptcy Appellate Panel of the Sixth Circuit",
            "Supreme Court of the United States",
            "Tennessee v. Example",
            "W.D. Tennessee",
            "the arrest occurred in the District of Columbia",
            "Fifteenth Circuit",
            "Ninth Cir.",
            "xSixth Circuit or Sixth Circuitous or _6th Cir.",
            "Sixth Circuit Court of Appeals for the Ninth Circuit",
        ):
            with self.subTest(message=message):
                self.assertEqual(self.file.match(message, ()), ())

        message = "Bankruptcy Appellate Panel of the Sixth Circuit and the Sixth Circuit BAP"
        self.assertEqual(self.file.match(message, ()), (
            NamedCourt("ca6", message.rindex("Sixth Circuit"), message.index(" BAP")),
        ))

    def test_full_names_take_precedence_over_shorter_court_forms(self) -> None:
        for court, message in (
            ("tennapp", "Sixth Circuit Court of Tennessee"),
            ("tnwd", "District Court of the Sixth Circuit, W.D. Tennessee"),
        ):
            with self.subTest(message=message):
                self.assertEqual(self.file.match(message, ()), (NamedCourt(court, 0, len(message)),))

    def test_two_scoping_courts_drop_their_shared_forms(self) -> None:
        court_file = self.read(_COURTS.replace("Circuit Court of Example", "Ninth Circuit"))
        for message in ("Ninth Circuit", "9th Circuit", "9th Cir."):
            with self.subTest(message=message):
                self.assertEqual(court_file.match(message, ()), ())
        message = "Court of Appeals for the Ninth Circuit"
        self.assertEqual(court_file.match(message, ()), (NamedCourt("ca9", 0, len(message)),))

    def test_shared_abbreviations_drop_the_whole_form(self) -> None:
        court_file = self.read(_COURTS.replace("  Ninth   CIR  ", "D C Cir"))
        for message in ("D.C. Cir.", "D C Cir", "DCCir"):
            with self.subTest(message=message):
                self.assertEqual(court_file.match(message, ()), ())
        message = "D.C. Circuit"
        self.assertEqual(court_file.match(message, ()), (NamedCourt("cadc", 0, len(message)),))

    def test_citation_parentheticals_and_exact_span_discards(self) -> None:
        def exact(message: str, kind: ObjectType, spelling: str) -> ExactObject:
            start = message.index(spelling)
            return ExactObject(kind, start, start + len(spelling), spelling)

        for tail in (" (6th Cir.)", ", 552 (6th Cir. 2025)", ", 552–54, 558 (Sixth Circuit)"):
            with self.subTest(tail=tail):
                message = "126 F.4th 547" + tail
                self.assertEqual(self.file.match(message, (exact(message, "case_cite", "126 F.4th 547"),)), ())

        for message in (
            "No. 99-345 (Sixth Circuit)", "No. 99-345, at *4–*7 (Sixth Circuit)",
            "No. 99-345, at 5 & n.2 (6th Cir.)", "No. 99-345, slip op. at 5 (6th Cir.)",
            "No. 99-345, at 5 n.2, 7 and 9 (6th Cir.)",
        ):
            with self.subTest(message=message):
                self.assertEqual(self.file.match(message, extract(message)), ())

        for message in ("The rule (Sixth Circuit 2025)", "The rule (2025 (Sixth Circuit))"):
            with self.subTest(message=message):
                self.assertEqual(self.file.match(message, ()), ())

        message = "A party called Sixth Circuit Company"
        self.assertEqual(self.file.match(message, (exact(message, "caption", "Circuit Company"),)), ())

        for message in ("Can the defendant receive a Class D or E felony sentence?", "plan D or me"):
            with self.subTest(message=message):
                self.assertEqual(self.file.match(message, ()), ())
        for message in ("D. Or.", "D.Or.", "D. Or", "DOr", "District of Oregon"):
            with self.subTest(message=message):
                self.assertEqual(self.file.match(message, ()), (NamedCourt("ord", 0, len(message)),))

        for message in (
            "What is the standard of review (Sixth Circuit)?",
            "What relief is available under 28 U.S.C. § 2255 (Sixth Circuit)?",
            "Compare No. 99-345 with the answer here (Sixth Circuit).",
            "No. 99-345. What is the result (Sixth Circuit)?",
        ):
            with self.subTest(message=message):
                start = message.index("Sixth Circuit")
                self.assertEqual(self.file.match(message, extract(message)), (
                    NamedCourt("ca6", start, start + len("Sixth Circuit")),
                ))

    def test_supreme_court_forms_count_without_naming_a_scoping_court(self) -> None:
        for form in (
            self.file.court_name("top"), "United States Supreme Court", "U.S. Supreme Court",
            "US Supreme Court", "U S Supreme Court", "SCOTUS",
        ):
            with self.subTest(form=form):
                message = f"The state’s {form} of New York"
                self.assertEqual(self.file.match(message, ()), ())
                self.assertTrue(self.file.supreme_court_named(message, ()))
        for spelling in ("the Supreme Court", "the SUPREME\nCourt"):
            with self.subTest(spelling=spelling):
                self.assertEqual(self.file.match(spelling, ()), ())
                self.assertTrue(self.file.supreme_court_named(spelling, ()))

    def test_supreme_court_inside_an_exact_object_or_citation_parenthetical_is_ignored(self) -> None:
        caption = "SCOTUS Systems v. Example"
        cite = "123 F.4th 456"
        for message, objects in (
            (f"{caption} applies", (ExactObject("caption", 0, len(caption), caption),)),
            (f"{cite} (U.S. Supreme Court)", (ExactObject("case_cite", 0, len(cite), cite),)),
            ("A ruling (2025, the United States Supreme Court)", ()),
        ):
            with self.subTest(message=message):
                self.assertFalse(self.file.supreme_court_named(message, objects))
        self.assertTrue(self.file.supreme_court_named("A ruling (the Supreme Court)", ()))

    def test_state_qualified_supreme_court_does_not_count_beside_an_uninstalled_circuit(self) -> None:
        for form in (
            "California Supreme Court", "California's Supreme Court", "California’s Supreme Court",
            "Arkansas's Supreme Court", "Arkansas’s Supreme Court", "Arkansas' Supreme Court",
            "Arkansas’ Supreme Court", "New York’s Supreme Court", "Northern Mariana Islands' Supreme Court",
            "state Supreme Court", "state's Supreme Court", "state’s Supreme Court",
            "Supreme Court of California", "Supreme Court of New York", "Supreme Court of the State of Example",
            "the Supreme Court",
        ):
            with self.subTest(form=form):
                message = f"Ninth Circuit and {form}"
                named = self.file.match(message, ())
                self.assertEqual(named, (NamedCourt("ca9", 0, len("Ninth Circuit")),))
                supreme_court_named = self.file.supreme_court_named(message, ())
                expected = form == "the Supreme Court"
                self.assertEqual(supreme_court_named, expected)
                resolved = self.file.resolve(named, (_FIRST_LOCKFILE,), supreme_court_named=supreme_court_named)
                assert resolved is not None
                self.assertEqual(resolved.names_installed, expected)
                self.assertEqual(resolved.out_of_corpus, ("ca9",))

    def test_guarded_bare_supreme_court_still_occupies_its_span(self) -> None:
        court_file = self.read(_COURTS.replace("High Court of Example", "Supreme"))
        self.assertEqual(court_file.match("Supreme", ()), (NamedCourt("tennx", 0, len("Supreme")),))
        message = "California's Supreme Court"
        self.assertEqual(court_file.match(message, ()), ())
        self.assertFalse(court_file.supreme_court_named(message, ()))

    def test_supreme_court_counts_only_when_pinned_and_a_scoping_court_is_named(self) -> None:
        message = "Circuit Court of Example and the Supreme Court"
        named = self.file.match(message, ())
        supreme_court_named = self.file.supreme_court_named(message, ())
        self.assertTrue(supreme_court_named)
        for labels, expected in (((_SECOND_LOCKFILE,), False), ((_SECOND_LOCKFILE, _FIRST_LOCKFILE), True)):
            with self.subTest(labels=labels):
                resolved = self.file.resolve(named, iter(labels), supreme_court_named=supreme_court_named)
                assert resolved is not None
                self.assertEqual(resolved.names_installed, expected)
                self.assertEqual(resolved.out_of_corpus, ("cax",))
        self.assertIsNone(self.file.resolve((), (_FIRST_LOCKFILE,), supreme_court_named=True))

    def test_resolution_preserves_first_match_order_and_checks_own_ids(self) -> None:
        message = "Ninth Circuit or 6th Cir.? Compare the Sixth Circuit."
        named = self.file.match(message, ())
        self.assertEqual(named, (
            NamedCourt("ca9", 0, len("Ninth Circuit")),
            NamedCourt("ca6", message.index("6th Cir."), message.index("?")),
        ))
        courts = ("ca6", "ca9", "ord", "tnmd", "tnwd", "top")
        self.assertEqual(self.file.resolve(named, (_FIRST_LOCKFILE,)), StatedScope(named, courts, ("ca9",), True))
        scope = self.file.resolve(named, (_FIRST_LOCKFILE, _SECOND_LOCKFILE))
        self.assertEqual(scope, StatedScope(named, courts, (), True))
        self.assertIn("names_installed=True", repr(scope))
        self.assertNotIn("named=", repr(scope))
        self.assertNotIn("start=", repr(scope))
        self.assertNotIn("Ninth Circuit", repr(scope))

    def test_district_and_state_widening(self) -> None:
        for identifier, courts, outside in (
            ("tnmd", ("tnmd", "top"), ("tnmd",)),
            ("tenn", ("tenn", "tennapp", "tennx", "top"), ("tenn",)),
            ("tennapp", ("tennapp", "top"), ("tennapp",)),
        ):
            with self.subTest(identifier=identifier):
                named = (NamedCourt(identifier, 0, 10),)
                self.assertEqual(self.file.resolve(named, (_FIRST_LOCKFILE,)), StatedScope(named, courts, outside, False))

    def test_missing_lockfile_refuses_only_a_scoped_turn(self) -> None:
        self.assertIsNone(self.file.resolve((), (_MISSING_LOCKFILE,)))
        named = self.file.match("Sixth Circuit", ())
        with self.assertRaises(LockfileOutsideRelease) as caught:
            self.file.resolve(named, (_FIRST_LOCKFILE, _MISSING_LOCKFILE))
        self.assertNotIn(_MISSING_LOCKFILE, str(caught.exception))

    def test_pinned_corpus_returns_court_ids_and_snapshot_dates_for_the_requested_labels(self) -> None:
        lockfiles = turn_fixture("courts.json")["lockfiles"]
        court_file = read_court_file(FIXTURES / "courts.json")
        first, second = lockfiles
        for labels in ((first,), (second, first, second)):
            with self.subTest(labels=labels):
                self.assertEqual(court_file.pinned_corpus(iter(labels)), (
                    {court for label in labels for court in lockfiles[label]["courts"]},
                    {lockfiles[label]["case_law_date"] for label in labels},
                ))

    def test_pinned_corpus_refuses_a_missing_label(self) -> None:
        with self.assertRaisesRegex(LockfileOutsideRelease, "^pinned lockfile is absent from the court file$"):
            self.file.pinned_corpus((_FIRST_LOCKFILE, _MISSING_LOCKFILE))

    def test_searched_corpus_uses_the_pinned_union_in_display_order(self) -> None:
        fixture = turn_fixture("courts.json")
        court_file = read_court_file(FIXTURES / "courts.json")
        first, second = fixture["lockfiles"]
        expected_names = tuple(
            fixture["courts"][court_id]["name"]
            for court_id in ("scotus", "ca8", "ca11", "alnd", "fx-sup-al")
        )
        expected_date = fixture["lockfiles"][second]["case_law_date"]
        self.assertLess(expected_date, fixture["lockfiles"][first]["case_law_date"])
        for labels in ((first, second), (second, first)):
            with self.subTest(labels=labels):
                corpus = court_file.searched_corpus(iter(labels), None)
                self.assertEqual(corpus.court_names, expected_names)
                self.assertEqual(corpus.case_law_date, expected_date)
                for name in expected_names:
                    self.assertNotIn(name, repr(corpus))
                self.assertNotIn(expected_date, repr(corpus))

    def test_searched_corpus_intersects_the_stated_scope_and_keeps_the_earliest_date(self) -> None:
        fixture = turn_fixture("courts.json")
        court_file = read_court_file(FIXTURES / "courts.json")
        first, second = fixture["lockfiles"]
        labels = (first, second)
        stated_scope = court_file.resolve(court_file.match("First Circuit", ()), labels)
        assert stated_scope is not None
        corpus = court_file.searched_corpus(labels, stated_scope)
        self.assertEqual(corpus.court_names, (fixture["courts"]["scotus"]["name"],))
        self.assertEqual(corpus.case_law_date, fixture["lockfiles"][second]["case_law_date"])

    def test_searched_corpus_allows_an_empty_scope_intersection(self) -> None:
        labels = (_SECOND_LOCKFILE,)
        stated_scope = self.file.resolve((NamedCourt("tenn", 0, 1),), labels)
        assert stated_scope is not None
        corpus = self.file.searched_corpus(labels, stated_scope)
        self.assertEqual(corpus.court_names, ())
        self.assertEqual(corpus.case_law_date, json.loads(_COURTS)["lockfiles"][_SECOND_LOCKFILE]["case_law_date"])

    def test_searched_corpus_refuses_a_missing_label_without_a_scope(self) -> None:
        with self.assertRaisesRegex(LockfileOutsideRelease, "^pinned lockfile is absent from the court file$"):
            self.file.searched_corpus((_FIRST_LOCKFILE, _MISSING_LOCKFILE), None)


class CommittedCourtForms(unittest.TestCase):
    court_map: CourtMap
    file: CourtFile
    lockfile_courts: dict[str, tuple[str, ...]]

    @classmethod
    def setUpClass(cls) -> None:
        path = Path(__file__).resolve().parents[1] / "courts.yaml"
        loaded = load_court_map(path)
        assert loaded.ok and loaded.court_map is not None, render_errors(loaded.errors)
        cls.court_map = loaded.court_map
        cls.lockfile_courts, case_law_dates = fixture_lockfile_inputs()
        directory = cls.enterClassContext(tempfile.TemporaryDirectory())
        rendered = Path(directory) / "courts.json"
        rendered.write_text(api_courts_text(cls.court_map, cls.lockfile_courts, case_law_dates), encoding="utf-8")
        cls.file = read_court_file(rendered)

    def test_every_state_form_names_exactly_the_states_high_courts_in_id_order(self) -> None:
        high_courts: dict[str, list[str]] = {}
        for court_id in self.court_map.ids_at_level("state_supreme"):
            code = self.court_map.courts[court_id].state
            assert code is not None
            high_courts.setdefault(code, []).append(court_id)
        self.assertEqual(set(high_courts), set(STATE_CODES))
        for state, code in scope._STATE_CODES.items():
            ids = high_courts[code]
            self.assertEqual(len(ids), 2 if code in ("TX", "OK", "KY", "NY") else 1, code)
            for spelling in _state_forms(state):
                with self.subTest(spelling=spelling):
                    expected = tuple(NamedCourt(court, 0, len(spelling)) for court in ids)
                    self.assertEqual(self.file.read_names(spelling, ()), (expected, False))

    def test_longer_state_names_keep_their_whole_span_even_when_joined_to_federal_courts(self) -> None:
        for state, code in (("West Virginia", "WV"), ("Arkansas", "AR")):
            court, = (
                court.id for court in self.court_map.courts.values()
                if court.level == "state_supreme" and court.state == code
            )
            message = f"{state} courts"
            self.assertEqual(self.file.match(message, ()), (NamedCourt(court, 0, len(message)),))
            self.assertEqual(self.file.match(f"federal and {message}", ()), ())
            self.assertEqual(self.file.match(f"{message} or the federal courts", ()), ())

    def test_a_city_county_or_the_capital_after_a_state_name_names_no_state(self) -> None:
        for message in (
            "the courts of Kansas City, Missouri",
            "the courts of New York City",
            "the courts of Washington County",
            "the courts of Washington, D.C.",
            "the courts of Washington DC",
            "the state courts of Orleans Parish",
        ):
            with self.subTest(message=message):
                self.assertEqual(self.file.match(message, ()), ())
        california, = (
            court.id for court in self.court_map.courts.values()
            if court.level == "state_supreme" and court.state == "CA"
        )
        message = "the courts of California, and of Kansas City"
        self.assertEqual(self.file.match(message, ()), (NamedCourt(california, 0, len("the courts of California")),))
        maryland, = (
            court.id for court in self.court_map.courts.values()
            if court.level == "state_supreme" and court.state == "MD"
        )
        message = "the courts of Maryland, D.C., and the Fourth Circuit"
        self.assertEqual(self.file.match(message, ()), (
            NamedCourt(maryland, 0, len("the courts of Maryland")),
            NamedCourt("ca4", message.index("Fourth"), len(message)),
        ))

    def test_federal_courts_named_by_tier_beside_a_state_leave_scope_open(self) -> None:
        for tier in ("district", "trial", "appeals", "appellate", "bankruptcy"):
            for message in (
                f"Do federal {tier} courts and California courts agree?",
                f"Do California courts and the federal {tier} courts agree?",
                f"federal {tier} courts or the courts of California",
            ):
                with self.subTest(message=message):
                    self.assertEqual(self.file.match(message, ()), ())

    def test_no_map_name_or_derived_form_equals_a_state_form(self) -> None:
        state_forms = {form for state in scope.STATE_NAMES for form in _state_forms(state)}
        for court in self.court_map.courts.values():
            for form in scope._court_forms(self.file._courts[court.id]):
                self.assertNotIn(form, state_forms, court.id)

    def test_district_of_columbia_circuit_wins_over_the_longer_collective_name(self) -> None:
        message = "the courts of the District of Columbia Circuit"
        self.assertEqual(self.file.match(message, ()), (NamedCourt("cadc", message.index("District"), len(message)),))

    def test_circuits_and_districts_keep_their_span_where_state_forms_overlap(self) -> None:
        # Join on shared words at either end, including only part of a multiword place.
        before: dict[str, set[str]] = {}
        after: dict[str, set[str]] = {}
        for state in scope.STATE_NAMES:
            for spelling in _state_forms(state):
                words = spelling.split()
                for split in range(1, len(words)):
                    left, right = " ".join(words[:split]), " ".join(words[split:])
                    before.setdefault(right, set()).add(left)
                    after.setdefault(left, set()).add(right)

        for court in self.court_map.courts.values():
            if court.level not in ("circuit", "district"):
                continue
            for form in scope._court_forms(self.file._courts[court.id]):
                words = form.split()
                for width in range(1, len(words) + 1):
                    for prefix in before.get(" ".join(words[:width]), ()):
                        message = f"{prefix} {form}"
                        start = len(prefix) + 1
                        self.assertEqual(self.file.match(message, ()), (NamedCourt(court.id, start, len(message)),), message)
                    for suffix in after.get(" ".join(words[-width:]), ()):
                        message = f"{form} {suffix}"
                        self.assertEqual(self.file.match(message, ()), (NamedCourt(court.id, 0, len(form)),), message)

    def test_all_committed_circuits_have_abbreviated_citation_forms(self) -> None:
        named_circuits = {"cadc": "D.C. Cir.", "cafc": "Fed. Cir."}
        for court_id in self.court_map.ids_at_level("circuit"):
            with self.subTest(court_id=court_id):
                expected = named_circuits.get(court_id)
                if expected is None:
                    number = int(court_id.removeprefix("ca"))
                    suffix = {1: "st", 2: "d", 3: "d"}.get(number, "th")
                    expected = f"{number}{suffix} Cir."
                self.assertEqual(self.file.find_citation_form(court_id), expected)

    def test_all_committed_districts_abbreviate_the_direction_and_place(self) -> None:
        for court_id in self.court_map.ids_at_level("district"):
            with self.subTest(court_id=court_id):
                name = self.court_map.courts[court_id].name
                match = re.fullmatch(r"District Court, (?:(?P<direction>[A-Z]\.D\.|D\.) )?(?P<place>.+)", name)
                assert match is not None, name
                district = match["direction"] or "D."
                place = scope._STATE_ABBREVIATIONS[match["place"].casefold()]
                space = "" if re.fullmatch(r"(?:[A-Z]\.)+", place) else " "
                self.assertEqual(self.file.find_citation_form(court_id), f"{district}{space}{place}")

    def test_lockfile_membership_uses_the_named_court_even_when_widening_finds_installed_courts(self) -> None:
        supreme, = self.court_map.ids_at_level("scotus")
        label = next(label for label, courts in self.lockfile_courts.items() if supreme in courts)
        installed = set(self.lockfile_courts[label])
        present, absent, another_absent = self.file.match("Sixth Circuit or Ninth Circuit or Fifth Circuit", ())
        self.assertIn(present.court, installed)
        self.assertNotIn(absent.court, installed)
        self.assertNotIn(another_absent.court, installed)

        scoped = self.file.resolve((present, absent, another_absent), (label,))
        present_only = self.file.resolve((present,), (label,))
        absent_only = self.file.resolve((absent,), (label,))
        assert scoped is not None and present_only is not None and absent_only is not None
        self.assertTrue(scoped.names_installed)
        self.assertTrue(present_only.names_installed)
        self.assertFalse(absent_only.names_installed)
        self.assertEqual(scoped.out_of_corpus, tuple(sorted((absent.court, another_absent.court))))
        self.assertIn(supreme, absent_only.courts)
        self.assertEqual(absent_only.out_of_corpus, (absent.court,))

    def test_pinned_labels_contribute_their_union_in_either_order(self) -> None:
        supreme, = self.court_map.ids_at_level("scotus")
        narrow = next(label for label, courts in self.lockfile_courts.items() if supreme not in courts)
        wide = next(label for label, courts in self.lockfile_courts.items() if supreme in courts)
        # The Supreme Court witnesses the labels' difference at the resolver boundary.
        # The matcher itself consumes its name without naming a court.
        named = (NamedCourt(supreme, 0, 1),)
        scoped = self.file.resolve(named, (narrow,))
        assert scoped is not None
        self.assertEqual(scoped.out_of_corpus, (supreme,))
        for labels in ((narrow, wide), (wide, narrow)):
            with self.subTest(labels=labels):
                self.assertEqual(self.file.resolve(named, labels), StatedScope(named, scoped.courts, (), True))

    def test_all_scoping_map_names_and_derived_forms_match_unless_shared(self) -> None:
        enabled = {
            (form.pattern.pattern, court)
            for forms in self.file._forms.values() for form in forms
            if not form.state_form
            for court in form.courts
        }
        dropped: set[str] = set()
        for court in self.court_map.courts.values():
            if court.level in ("scotus", "other"):
                continue
            name = " ".join(court.name.casefold().split())
            forms = tuple(scope._court_forms(self.file._courts[court.id]))
            self.assertIn(name, forms, court.id)
            for form in forms:
                self.assertNotIn(form, scope._STATE_ABBREVIATIONS)
                message = court.name if form == name else form
                if (scope._form_pattern(form).pattern, court.id) in enabled:
                    expected: tuple[NamedCourt, ...] = (NamedCourt(court.id, 0, len(message)),)
                else:
                    dropped.add(form)
                    expected = ()
                self.assertEqual(self.file.match(message, ()), expected, f"{court.id}: {message}")
        self.assertEqual(len(dropped), 0, sorted(dropped))

    def test_longer_state_high_court_wins_the_bare_supreme_court_span(self) -> None:
        california = next(court.id for court in self.court_map.courts.values() if court.name == "California Supreme Court")
        message = "Supreme Court of California"
        self.assertEqual(self.file.match(message, ()), (NamedCourt(california, 0, len(message)),))
        self.assertFalse(self.file.supreme_court_named(message, ()))

    def test_common_forms_match_in_mixed_case_without_periods_and_across_lines(self) -> None:
        by_name = {court.name: court.id for court in self.court_map.courts.values() if court.level != "other"}
        for form, name in (
            ("6th Cir.", "Court of Appeals for the Sixth Circuit"),
            ("Sixth Circuit", "Court of Appeals for the Sixth Circuit"),
            ("D.C. Cir.", "Court of Appeals for the D.C. Circuit"),
            ("M.D. Tenn.", "District Court, M.D. Tennessee"),
            ("S.D.N.Y.", "District Court, S.D. New York"),
            ("Middle District of Tennessee", "District Court, M.D. Tennessee"),
            ("Supreme Court of Tennessee", "Tennessee Supreme Court"),
            ("D. Kan.", "District Court, D. Kansas"),
            ("E.D. Va.", "District Court, E.D. Virginia"),
            ("D. Md.", "District Court, D. Maryland"),
            ("W.D. Pa.", "District Court, W.D. Pennsylvania"),
            ("District of Kansas", "District Court, D. Kansas"),
            ("D.D.C.", "District Court, District of Columbia"),
            ("District Court for the District of Columbia", "District Court, District of Columbia"),
            ("D.V.I.", "District Court, Virgin Islands"),
            ("District Court for the Virgin Islands", "District Court, Virgin Islands"),
            ("D.N. Mar. I.", "District Court, Northern Mariana Islands"),
            ("District Court for the Northern Mariana Islands", "District Court, Northern Mariana Islands"),
            ("Tennessee Court of Appeals", "Court of Appeals of Tennessee"),
        ):
            on_two_lines = form.replace(" ", "\n", 1) if " " in form else form.replace(".", ".\n", 1)
            for spelling in (form, form.swapcase(), form.replace(".", ""), on_two_lines):
                with self.subTest(spelling=spelling):
                    self.assertEqual(self.file.match(spelling, ()), (NamedCourt(by_name[name], 0, len(spelling)),))

    def test_abbreviation_table_covers_every_district_jurisdiction(self) -> None:
        self.assertEqual(len(scope._STATE_ABBREVIATIONS), len(STATE_CODES))
        for court in self.court_map.courts.values():
            if court.level == "district":
                short = court.name.casefold().removeprefix("district court, ")
                state = re.sub(r"^(?:[a-z]\.)+ ", "", short)
                self.assertIn(state, scope._STATE_ABBREVIATIONS, court.id)

    def test_supreme_court_other_courts_and_bare_places_name_no_court(self) -> None:
        for court in self.court_map.courts.values():
            if court.level in ("scotus", "other"):
                self.assertEqual(self.file.match(court.name, ()), (), court.id)
        for message in (
            *scope._STATE_ABBREVIATIONS,
            "Tennessee v. Smith",
            "Fifteenth Circuit",
            "Bankruptcy Appellate Panel of the Sixth Circuit",
            "the arrest occurred in the District of Columbia",
        ):
            self.assertEqual(self.file.match(message, ()), (), message)

    def test_resolution_matches_the_host_map_plus_circuit_districts(self) -> None:
        circuit = "Court of Appeals for the Sixth Circuit"
        district = "District Court, M.D. Tennessee"
        high_court = "Tennessee Supreme Court"
        by_name = {court.name: court.id for court in self.court_map.courts.values() if court.level != "other"}
        home = set(self.court_map.controlling_courts(by_name[circuit], (by_name[district],), (by_name[high_court],)))
        for names in (
            (circuit,), (district,), (high_court,), ("Court of Appeals of Tennessee",),
            ("Court of Appeals for the Ninth Circuit", high_court, "District Court, S.D. New York"),
        ):
            with self.subTest(names=names):
                identifiers = tuple(by_name[name] for name in names)
                named = self.file.match(" and ".join(names), ())
                self.assertEqual(tuple(match.court for match in named), identifiers)
                resolved = self.file.resolve(named, ())
                assert resolved is not None
                circuits = {identifier for identifier in identifiers if self.court_map.courts[identifier].level == "circuit"}
                expected = set(self.court_map.scope_courts(identifiers)) | {
                    court.id for court in self.court_map.courts.values()
                    if court.level == "district" and court.circuit in circuits
                }
                self.assertEqual(resolved.courts, tuple(sorted(expected)))
                self.assertTrue(home.intersection(resolved.courts))
