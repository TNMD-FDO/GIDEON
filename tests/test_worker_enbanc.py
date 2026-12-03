"""E56 reader and rule contracts over fictitious cluster metadata."""

import ast
import sys
import unittest
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from gideon.worker import enbanc

UNMEASURED = "fictitiousunknown"
EMPTY = enbanc.Reading("none", "none", "none", "none", "none")
PHRASE_READERS = ("judges_phrase", "other_dates_phrase", "headmatter_phrase")


class PhraseReaders(unittest.TestCase):
    def assert_phrase(self, value: str, expected: enbanc.Word) -> None:
        for index, reader in enumerate(PHRASE_READERS):
            with self.subTest(reader=reader):
                values = ["", "", ""]
                values[index] = value
                reading = enbanc.read_cluster(UNMEASURED, *values)
                self.assertEqual(
                    tuple(getattr(reading, field) for field in PHRASE_READERS),
                    tuple(expected if field == reader else "none" for field in PHRASE_READERS),
                )

    def test_each_sitting_pattern(self) -> None:
        values = (
            "the fictitious court is sitting en banc.",
            "the fictitious appeal was reargued en banc.",
            "the fictitious appeal was reheard en banc.",
            "the fictitious appeal was submitted en banc.",
            "oral argument en banc in the fictitious appeal.",
            "the en banc panel heard the fictitious appeal.",
            "judge quillwhistle will participate in the en banc decision.",
            "before quillwhistle and mosswicket, judges en banc.",
            "before the court, en banc, in the fictitious appeal.",
        )
        for pattern, value in zip(enbanc.SITTING_PATTERNS, values, strict=True):
            with self.subTest(pattern=pattern):
                self.assertRegex(value, pattern)
                self.assert_phrase(value, "sitting")

    def test_each_history_pattern(self) -> None:
        values = (
            "rehearing of the fictitious appeal en banc was denied.",
            "the fictitious court declined en banc review.",
            "the fictitious court declined to reconsider en banc.",
        )
        for pattern, value in zip(enbanc.HISTORY_PATTERNS, values, strict=True):
            with self.subTest(pattern=pattern):
                self.assertRegex(value, pattern)
                self.assert_phrase(value, "history")

    def test_markup_entities_case_whitespace_and_spellings(self) -> None:
        values: tuple[tuple[str, enbanc.Word], ...] = (
            ("<p>SITTING<strong>EN&#45;BANC</strong></p>", "sitting"),
            ("OrAL\n\t ArGUMENT&nbsp;IN    BANC", "sitting"),
            ("REHEARING&nbsp;<em>EN&#32;BANC</em> denied", "history"),
            ('<p title="sitting en banc">Fictitious opinion</p>', "none"),
        )
        for value, expected in values:
            with self.subTest(value=value):
                self.assert_phrase(value, expected)

    def test_sitting_wins_over_history_within_one_field(self) -> None:
        sitting = "The fictitious court heard the appeal, sitting en banc."
        history = "Rehearing en banc was granted."
        for value in (f"{history} {sitting}", f"{sitting} {history}"):
            with self.subTest(value=value):
                self.assert_phrase(value, "sitting")
        self.assert_phrase(history, "history")

    def test_citation_parenthetical_and_blank_read_none(self) -> None:
        for value in ("(en banc)", "Quillwhistle, 12 Fictitious Reporter 34 (en banc)", "", " \t\n "):
            with self.subTest(value=value):
                self.assert_phrase(value, "none")


class OtherReaders(unittest.TestCase):
    def test_argued_date(self) -> None:
        for word in ("Argued", "Reargued", "Submitted"):
            with self.subTest(word=word):
                dates = f"<p>{word}&nbsp;February 2, 2099</p>"
                self.assertEqual(enbanc.read_cluster(UNMEASURED, "", dates, "").argued_date, "argued")
        for dates in ("Rehearing en banc denied February 2, 2099", ""):
            with self.subTest(dates=dates):
                reading = enbanc.read_cluster(UNMEASURED, "Argued en banc", dates, "Submitted en banc")
                self.assertEqual(reading.argued_date, "none")

    def test_count_splits_names_and_drops_designations_and_suffixes(self) -> None:
        self.assertEqual(enbanc.count_judges(
            "Before: Chief Judge Quillwhistle, Jr., Mosswicket II; Thimblebrook III and "
            "Nettlequill Sr. & Wrenwobble IV\nBramblewick, Circuit Judges"
        ), 6)
        self.assertEqual(enbanc.count_judges(
            "Sitting by designation, Senior District Judge; Magistrate Judge & C.J.\nJ.; JJ. and "
            "The Court, En Banc, In Banc, Per Curiam, Jr., Sr., II, III, IV"
        ), 0)
        self.assertEqual(enbanc.count_judges(" \n "), 0)

    def test_full_court_threshold_edges_and_unknown_court(self) -> None:
        names = (
            "Quillwhistle", "Mosswicket", "Thimblebrook", "Nettlequill", "Wrenwobble",
            "Bramblewick", "Puddlefen", "Cricketfern", "Snailwhisk", "Dapplemoth",
        )
        for count, expected in ((9, "none"), (10, "full_court")):
            with self.subTest(count=count):
                reading = enbanc.read_cluster("ca6", ", ".join(names[:count]), "", "")
                self.assertEqual(reading.judges_count, expected)
        self.assertEqual(enbanc.read_cluster("ca6", "", "", ""), EMPTY)
        self.assertNotIn(UNMEASURED, enbanc.FULL_COURT_THRESHOLDS)
        for judges in ("", ", ".join(names), ", ".join(names * 2)):
            with self.subTest(count=enbanc.count_judges(judges)):
                self.assertEqual(enbanc.read_cluster(UNMEASURED, judges, "", "").judges_count, "none")


class Rules(unittest.TestCase):
    def test_candidates_admit_only_with_their_words_and_without_a_veto(self) -> None:
        no_word: enbanc.Word = "none"
        for candidate in enbanc.CANDIDATE_RULES:
            with self.subTest(rule=candidate.name):
                self.assertEqual(enbanc.rule(candidate.name), candidate)
                words = {candidate.reader: candidate.admits, **dict(candidate.requires)}
                reading = replace(EMPTY, **words)
                self.assertTrue(enbanc.admits(candidate, reading))
                for reader in words:
                    with self.subTest(missing=reader):
                        self.assertFalse(enbanc.admits(candidate, replace(reading, **{reader: no_word})))
                for reader, word in candidate.vetoes:
                    with self.subTest(veto=reader):
                        self.assertFalse(enbanc.admits(candidate, replace(reading, **{reader: word})))

    def test_only_the_measured_rule_is_switched_on_for_the_measured_court(self) -> None:
        self.assertEqual(enbanc.ENABLED, {"ca6": ("headmatter_phrase",)})
        counted = enbanc.Reading("none", "none", "none", "full_court", "argued")
        self.assertIsNone(enbanc.admitting_rule("ca6", counted))
        sitting = enbanc.Reading("none", "none", "sitting", "none", "none")
        self.assertEqual(enbanc.admitting_rule("ca6", sitting), "headmatter_phrase")
        everything = enbanc.Reading("sitting", "sitting", "sitting", "full_court", "argued")
        for court in ("scotus", UNMEASURED):
            with self.subTest(court=court):
                self.assertIsNone(enbanc.admitting_rule(court, everything))

    def test_enabled_rules_are_tried_in_each_courts_order(self) -> None:
        enabled: dict[str, tuple[enbanc.RuleName, ...]] = {
            "fictitiousnorth": ("headmatter_phrase", "judges_phrase", "other_dates_phrase"),
            "fictitioussouth": ("other_dates_phrase", "judges_phrase"),
        }
        reading = enbanc.Reading("sitting", "sitting", "none", "none", "none")
        self.assertEqual(enbanc.admitting_rule("fictitiousnorth", reading, enabled=enabled), "judges_phrase")
        self.assertEqual(enbanc.admitting_rule("fictitioussouth", reading, enabled=enabled), "other_dates_phrase")
        self.assertIsNone(enbanc.admitting_rule(UNMEASURED, reading, enabled=enabled))


class ReaderContract(unittest.TestCase):
    def test_rule_version_and_digest_move_together(self) -> None:
        values = (
            enbanc.EN_BANC,
            enbanc.SITTING_PATTERNS,
            enbanc.HISTORY_PATTERNS,
            enbanc.ARGUED_PATTERN,
            enbanc.JUDGES_SEPARATORS,
            enbanc.DESIGNATIONS,
            tuple(sorted(enbanc.SUFFIXES)),
            tuple(sorted(enbanc.FULL_COURT_THRESHOLDS.items())),
            enbanc.CANDIDATE_RULES,
            tuple(sorted(enbanc.ENABLED.items())),
        )
        digest = sha256(repr(values).encode("utf-8")).hexdigest()
        self.assertEqual(
            (enbanc.EN_BANC_RULE, digest),
            (2, "d3f555f0a7d0741f58e73435f1a395edcc57ce6ad7a76e4b11e3268fa8ce57f8"),
            "When the rule set changes, move EN_BANC_RULE and update the version and digest literals together.",
        )

    def test_reprs_exclude_cluster_field_text(self) -> None:
        sentinel = "FICTITIOUS_CLUSTER_FIELD_SENTINEL"
        reading = enbanc.read_cluster(UNMEASURED, f"Judges en banc: {sentinel}", sentinel, sentinel)
        self.assertEqual(reading.judges_phrase, "sitting")
        for item in (reading, *enbanc.CANDIDATE_RULES):
            self.assertNotIn(sentinel, repr(item))

    def test_module_imports_only_the_standard_library(self) -> None:
        source = Path(enbanc.__file__)
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [entry.name for entry in node.names]
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, f"{source}:{node.lineno}")
                modules = [node.module or ""]
            else:
                continue
            for module in modules:
                self.assertIn(module.partition(".")[0], sys.stdlib_module_names, f"{source}:{node.lineno}")
