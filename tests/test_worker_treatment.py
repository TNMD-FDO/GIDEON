"""Pure treatment patterns over fictitious opinions and court geography."""

import hashlib
import json
import re
import time
import unittest
from dataclasses import dataclass, fields, replace
from pathlib import Path

from gideon.evaluation import synthetic
from gideon.host.courts import CIRCUITS, STATE_CODES
from gideon.host.courts import LEVELS as HOST_LEVELS
from gideon.worker import treatment
from gideon.worker.citations import NewCitation, NewPick, with_picks
from gideon.worker.treatment import (
    CIRCUIT_PATTERN,
    LEVELS,
    PATTERN_SET_ID,
    PATTERN_WINDOW,
    RULES,
    RULES_1,
    STATE_PATTERN,
    Geography,
    NewSignal,
    Occurrence,
    PatternRules,
    binds,
    effective_section,
    occurrences,
    parse_geography,
    sentence,
    signals,
)

DOC_ID = "fictional-document"
SAME_CIRCUIT = Geography("circuit", "ca6", None)
RULES_5 = replace(RULES, trailing_history=False, overruling_case=False, finding_before=False)


class Occurrences(unittest.TestCase):
    def test_each_verb_and_fragment_offsets(self) -> None:
        verbs = (
            ("overruled", "overruled"),
            ("abrogated", "abrogated"),
            ("superseded", "superseded"),
            ("reversed", "reversed"),
            ("vacated", "vacated"),
            ("disapproved", "disapproved"),
        )
        fragment = "brix was " + ", then ".join(word for word, _ in verbs)
        expected = tuple(
            Occurrence(signal, "none", fragment.index(word), fragment.index(word) + len(word))
            for word, signal in verbs
        )
        self.assertEqual(occurrences(fragment, RULES_1), expected)

    def test_qualifiers_follow_each_occurrence(self) -> None:
        fragment = "alden was overruled in part; brix was abrogated on other grounds"
        self.assertEqual(occurrences(fragment, RULES_1), (
            Occurrence("overruled", "in_part", fragment.index("overruled"),
                       fragment.index("overruled") + len("overruled")),
            Occurrence("abrogated", "on_other_grounds", fragment.index("abrogated"),
                       fragment.index("abrogated") + len("abrogated")),
        ))

    def test_exclusions_leave_only_eligible_occurrences(self) -> None:
        excluded = (
            "whether alden was overruled",
            "alden was not yet clearly overruled",
            "alden was never abrogated",
            "the court moved to supersede brix",
            "the court might overrule brix",
        )
        for fragment in excluded:
            with self.subTest(fragment=fragment):
                self.assertEqual(occurrences(fragment, RULES_1), ())
        fragment = "not one two three four overruled"
        self.assertEqual(occurrences(fragment, RULES_1), (
            Occurrence("overruled", "none", fragment.index("overruled"), len(fragment)),
        ))


@dataclass(frozen=True)
class Section:
    section_id: str
    section_type: str
    char_start: int
    char_end: int
    parent_section_id: str | None = None


def citation(
    text: str, fragment: str = "Bricker, 1 U.S. 2", *,
    section: Section | None = None, kind: str = "case_cite",
    cluster: int | None = 1, ordinal: int = 0, occurrence: int = 0,
) -> NewCitation:
    start = text.index(fragment)
    for _ in range(occurrence):
        start = text.index(fragment, start + len(fragment))
    section = section or Section("body", "majority", 0, len(text))
    return NewCitation(
        f"fictional-citation-{ordinal}", DOC_ID, ordinal, start,
        start + len(fragment), section.section_id, section.section_type,
        kind, "full", fragment, fragment, None, None, cluster, "fictional-edges",
    )


def findings(
    text: str, rows: tuple[NewCitation, ...] | None = None,
    sections: tuple[Section, ...] | None = None,
    citing: Geography = SAME_CIRCUIT,
    cited: Geography | None = SAME_CIRCUIT,
    rules: PatternRules = RULES_1,
) -> tuple[NewSignal, ...]:
    sections = sections or (Section("body", "majority", 0, len(text)),)
    rows = rows if rows is not None else (citation(text, section=sections[0]),)
    return signals(
        DOC_ID, text, sections, rows, citing,
        lambda cluster: "fictional-court" if cluster == 1 else None,
        lambda court: cited if court == "fictional-court" else None,
        rules,
    )


def signal_without_actor_or_set(row: NewSignal) -> NewSignal:
    return replace(row, actor_citation_id=None, signal_id="", pattern_set="")


class RuleChoices(unittest.TestCase):
    def test_baseline_fields_and_shipped_window(self) -> None:
        expected = {
            "window": 300,
            "hyphenated": False,
            "negator_reach": 3,
            "procedural_objects": False,
            "direction": True,
            "attribution": "sentence",
            "semicolon_boundary": False,
            "procedural_before": False,
            "comma_skip": False,
            "actor_skip": False,
            "trailing_history": False,
            "overruling_case": False,
            "finding_before": False,
        }
        self.assertEqual(
            {field.name: getattr(RULES_1, field.name) for field in fields(PatternRules)},
            expected,
        )
        self.assertEqual(PATTERN_WINDOW, RULES.window)

    def test_invalid_rule_values_refuse(self) -> None:
        for changes in (
            {"attribution": "elsewhere"}, {"window": 0}, {"negator_reach": 0},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(RULES_1, **changes)

    def test_hyphenated_verbs_and_base_form_exclusions(self) -> None:
        changed = replace(RULES_1, hyphenated=True)
        for form, signal in (
            ("over-ruled", "overruled"), ("over-rule", "overruled"),
            ("super-seded", "superseded"), ("dis-approved", "disapproved"),
        ):
            text = f"We {form} Bricker, 1 U.S. 2."
            with self.subTest(form=form):
                self.assertEqual(findings(text, rules=RULES_1), ())
                self.assertEqual(findings(text, rules=changed)[0].treatment_signal, signal)
        for prefix in ("We declined to", "We might"):
            text = f"{prefix} over-rule Bricker, 1 U.S. 2."
            with self.subTest(prefix=prefix):
                self.assertEqual(findings(text, rules=RULES_1), ())
                self.assertEqual(findings(text, rules=changed), ())

    def test_longer_negator_reach(self) -> None:
        text = "We do not read Lang to have overruled Bricker, 1 U.S. 2."
        self.assertEqual(len(findings(text, rules=RULES_1)), 1)
        self.assertEqual(findings(text, rules=replace(RULES_1, negator_reach=5)), ())

    def test_procedural_objects_and_phrases(self) -> None:
        changed = replace(RULES_1, procedural_objects=True)
        for text in (
            "The objection was overruled Bricker, 1 U.S. 2.",
            "We overruled the motions involving Bricker, 1 U.S. 2.",
            "We overruled his assignments of error concerning Bricker, 1 U.S. 2.",
            "The points of error were overruled Bricker, 1 U.S. 2.",
        ):
            with self.subTest(text=text):
                self.assertEqual(len(findings(text, rules=RULES_1)), 1)
                self.assertEqual(findings(text, rules=changed), ())
        text = "We overruled Bricker, 1 U.S. 2."
        self.assertEqual(len(findings(text, rules=RULES_1)), 1)
        self.assertEqual(len(findings(text, rules=changed)), 1)

    def test_direction_can_include_actor_citation(self) -> None:
        bricker = "Bricker, 1 U.S. 2"
        hall = "Hall, 3 U.S. 4"
        changed = replace(RULES_1, direction=False)
        for preposition in ("by", "in"):
            text = f"{bricker} was overruled {preposition} {hall}."
            rows = (citation(text, bricker), citation(text, hall, ordinal=1))
            with self.subTest(preposition=preposition):
                self.assertEqual(
                    [item.citation_id for item in findings(text, rows, rules=RULES_1)],
                    [rows[0].citation_id],
                )
                self.assertEqual(
                    [item.citation_id for item in findings(text, rows, rules=changed)],
                    [row.citation_id for row in rows],
                )

    def test_nearest_attribution_tie_and_later_occurrence(self) -> None:
        cites = (
            "Alden, 1 U.S. 2", "Brix, 3 U.S. 4",
            "Coda, 5 U.S. 6", "Dell, 7 U.S. 8",
        )
        text = f"{cites[0]} and {cites[1]} overruled {cites[2]} and {cites[3]}."
        rows = tuple(citation(text, value, ordinal=index)
                     for index, value in enumerate(cites))
        nearest = replace(RULES_1, attribution="nearest")
        self.assertEqual(len(findings(text, rows, rules=RULES_1)), 4)
        self.assertEqual(
            [item.citation_id for item in findings(text, rows, rules=nearest)],
            [rows[2].citation_id],
        )

        text = f"{cites[0]} overruled {cites[1]} and then disapproved {cites[2]}."
        rows = tuple(citation(text, value, ordinal=index)
                     for index, value in enumerate(cites[:3]))
        result = findings(text, rows, rules=nearest)
        self.assertEqual(
            [(item.citation_id, item.treatment_signal) for item in result],
            [(rows[1].citation_id, "overruled"),
             (rows[2].citation_id, "disapproved")],
        )

    def test_semicolon_separates_citation_from_later_verb(self) -> None:
        bricker = "Bricker, 1 U.S. 2"
        hall = "Hall, 3 U.S. 4"
        text = f"{bricker}; overruled {hall}."
        rows = (citation(text, bricker), citation(text, hall, ordinal=1))
        self.assertEqual(len(findings(text, rows, rules=RULES_1)), 2)
        self.assertEqual(
            [item.citation_id for item in findings(
                text, rows, rules=replace(RULES_1, semicolon_boundary=True)
            )],
            [rows[1].citation_id],
        )

    def test_window_changes_sentence_bounds(self) -> None:
        text = "overruled " + "x" * 310 + " Bricker, 1 U.S. 2"
        row = citation(text)
        section = Section("body", "majority", 0, len(text))
        base = sentence(text, row.char_start, row.char_end, section, (row,), RULES_1)
        wider = sentence(
            text, row.char_start, row.char_end, section, (row,),
            replace(RULES_1, window=600),
        )
        self.assertNotIn("overruled", text[base[0]:base[1]])
        self.assertIn("overruled", text[wider[0]:wider[1]])
        self.assertEqual(findings(text, rules=RULES_1), ())
        self.assertEqual(len(findings(text, rules=replace(RULES_1, window=600))), 1)


class ShippedSet(unittest.TestCase):
    def test_default_rules_are_the_shipped_set(self) -> None:
        self.assertEqual(RULES, replace(
            RULES_1, hyphenated=True, procedural_objects=True, procedural_before=True,
            comma_skip=True, actor_skip=True, trailing_history=True, overruling_case=True,
            finding_before=True,
        ))
        self.assertEqual(PATTERN_SET_ID, "treatment/patterns@7")

    def test_procedural_words_and_phrases_before_performed_verbs(self) -> None:
        previous_rules = replace(RULES, procedural_before=False)
        texts = []
        for word, distance, bridge in (
            ("contention", 2, "was"),
            ("objection", 6, "after careful consideration was unanimously"),
            ("assignments", 17,
             "of error after the panel carefully considered the full record "
             "and heard both counsel were unanimously"),
            ("motion", 30,
             "after all three judges had carefully reviewed the complete record "
             "and heard counsel explain the disputed facts during a lengthy "
             "hearing earlier that morning was then unanimously and expressly"),
        ):
            with self.subTest(word=word, distance=distance):
                self.assertEqual(len(bridge.split()) + 1, distance)
            texts.append(f"The {word} {bridge} overruled under Bricker, 1 U.S. 2.")
        texts.extend(
            f"The {phrase} after careful consideration was unanimously "
            "overruled under Bricker, 1 U.S. 2."
            for phrase in (
                "assignment of error", "assignments of error",
                "point of error", "points of error", "POINTS\tOF\nERROR",
            )
        )
        texts.extend(
            f"We relied {phrase} Bricker, 1 U.S. 2, and overruled the ruling."
            for phrase in ("on the authority of", "on authority of", "ON\tTHE\nAUTHORITY OF")
        )
        for text in texts:
            with self.subTest(text=text):
                previous = findings(text, rules=previous_rules)
                self.assertEqual(len(previous), 1)
                self.assertEqual(previous[0].treatment_signal, "overruled")
                self.assertEqual(findings(text, rules=RULES), ())

    def test_procedural_before_keeps_later_objects_reported_reads_and_they(self) -> None:
        for text in (
            "We overruled the ruling concerning a motion under Bricker, 1 U.S. 2.",
            "Under Bricker, 1 U.S. 2, they are overruled.",
        ):
            with self.subTest(text=text):
                result = findings(text, rules=RULES)
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0].treatment_signal, "overruled")
                self.assertEqual(result[0].state, "negative")
        bricker = "Bricker, 1 U.S. 2"
        hall = "Hall, 3 U.S. 4"
        for direction in ("by", "in"):
            text = (
                f"{bricker}, concerning an objection after careful consideration "
                f"was unanimously overruled {direction} {hall}."
            )
            rows = (citation(text, bricker), citation(text, hall, cluster=2, ordinal=1))
            with self.subTest(direction=direction):
                result = findings(text, rows, rules=RULES)
                self.assertEqual(tuple(item.citation_id for item in result),
                                 (rows[0].citation_id,))
                self.assertEqual(result[0].treatment_signal, "overruled")
                self.assertEqual(result[0].state, "negative")

    def test_excluded_lineage_verb_yields_to_later_reported_treatment(self) -> None:
        bricker = "Bricker, 1 U.S. 2"
        hall = "Hall, 3 U.S. 4"
        text = (
            f"{bricker}, concerning an objection after careful consideration "
            f"was unanimously reversed and later overruled by {hall}."
        )
        rows = (citation(text, bricker), citation(text, hall, cluster=2, ordinal=1))
        previous = findings(text, rows, rules=replace(RULES, procedural_before=False))
        self.assertEqual(tuple(item.citation_id for item in previous),
                         tuple(row.citation_id for row in rows))
        for item in previous:
            self.assertEqual(item.treatment_signal, "reversed")
            self.assertEqual(item.no_state_reason, "lineage_unverified")
            self.assertIsNone(item.state)
            self.assertEqual((item.char_start, item.char_end),
                             (text.index("reversed"), text.index("reversed") + len("reversed")))
        result = findings(text, rows, rules=RULES)
        self.assertEqual(tuple(item.citation_id for item in result), (rows[0].citation_id,))
        self.assertEqual(result[0].treatment_signal, "overruled")
        self.assertEqual(result[0].state, "negative")
        self.assertIsNone(result[0].no_state_reason)
        self.assertEqual((result[0].char_start, result[0].char_end),
                         (text.index("overruled"), text.index("overruled") + len("overruled")))

    def test_committed_treatment_gold_quotes_keep_their_occurrences(self) -> None:
        path = (Path(__file__).resolve().parents[1]
                / "eval/sets/eval-v1/research-qa/synthetic-treatment.jsonl")
        entries = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(entries)
        previous_rules = replace(RULES, procedural_before=False)
        for entry in entries:
            for gold in entry["gold"]:
                with self.subTest(id=entry["id"], citation_id=gold["citation_id"]):
                    found = occurrences(gold["quote"], RULES)
                    self.assertEqual(found, occurrences(gold["quote"], previous_rules))
                    self.assertTrue(found)
                    self.assertIn(entry["expected"]["relation"]["verb"],
                                  tuple(item.signal for item in found))

    def test_default_signals_read_hyphens_and_skip_procedural_objects(self) -> None:
        geography = (
            lambda cluster: "fictional-court",
            lambda court: SAME_CIRCUIT,
        )
        for text, expected in (
            ("We over-rule Bricker, 1 U.S. 2.", ("overruled",)),
            ("We overruled Bricker, 1 U.S. 2.", ("overruled",)),
            ("Bricker, 1 U.S. 2, drew an objection that was overruled.", ()),
            ("We overruled his assignments of error under Bricker, 1 U.S. 2.", ()),
            ("The objection after careful consideration was unanimously overruled "
             "under Bricker, 1 U.S. 2.", ()),
        ):
            row = citation(text)
            section = Section("body", "majority", 0, len(text))
            with self.subTest(text=text):
                self.assertEqual(
                    tuple(item.treatment_signal for item in signals(
                        DOC_ID, text, (section,), (row,), SAME_CIRCUIT, *geography,
                    )),
                    expected,
                )
                self.assertEqual(
                    tuple(item.signal for item in occurrences(text)), expected,
                )


class AnchoredTreatment(unittest.TestCase):
    earlier_case = "Fictitious Wrenwillow, 11 Example 22"
    second_case = "Pretend Pebblewing, 33 Example 44"
    anchor_case = "Imaginary Moonquill, 55 Example 66"
    actor_case = "Fictitious Quillwhistle, 77 Example 88"
    later_case = "Imaginary Foxfeather, 99 Example 101"

    def assert_kept(
        self, text: str, rows: tuple[NewCitation, ...],
        previous_indices: tuple[int, ...], kept_indices: tuple[int, ...],
    ) -> None:
        result = findings(text, rows, rules=RULES)
        kept_ids = tuple(rows[index].citation_id for index in kept_indices)
        self.assertEqual(tuple(row.citation_id for row in result), kept_ids)
        previous = findings(text, rows, rules=RULES_5)
        self.assertEqual(tuple(row.citation_id for row in previous),
                         tuple(rows[index].citation_id for index in previous_indices))
        self.assertEqual(result, tuple(row for row in previous if row.citation_id in kept_ids))

    def test_trailing_history_signals_the_last_clause_and_preserves_actor(self) -> None:
        text = (
            f"{self.earlier_case}; see also {self.second_case}; "
            f"{self.anchor_case}, overruled in part by {self.actor_case}."
        )
        rows = tuple(citation(text, case, ordinal=index, cluster=index + 1)
                     for index, case in enumerate((self.earlier_case, self.second_case,
                                                   self.anchor_case, self.actor_case)))
        self.assert_kept(text, rows, (0, 1, 2), (2,))
        result = findings(text, rows, rules=RULES)[0]
        self.assertEqual((result.treatment_signal, result.qualifier, result.actor_citation_id),
                         ("overruled", "in_part", rows[3].citation_id))

    def test_trailing_history_keeps_parallel_cites(self) -> None:
        parallel = "7 Example 8"
        text = f"{self.earlier_case}; {self.anchor_case}, {parallel}, overruled by {self.actor_case}."
        rows = (
            citation(text, self.earlier_case, cluster=3),
            citation(text, self.anchor_case, ordinal=1),
            citation(text, parallel, ordinal=2),
            citation(text, self.actor_case, ordinal=3, cluster=2),
        )
        self.assert_kept(text, rows, (0, 1, 2), (1, 2))

    def test_trailing_history_keeps_cites_in_the_same_clause(self) -> None:
        for joining in (" and ", ", affirmed in "):
            with self.subTest(joining=joining):
                text = f"{self.earlier_case}{joining}{self.anchor_case}, overruled by {self.actor_case}."
                rows = (
                    citation(text, self.earlier_case, cluster=3),
                    citation(text, self.anchor_case, ordinal=1),
                    citation(text, self.actor_case, ordinal=2, cluster=2),
                )
                self.assert_kept(text, rows, (0, 1), (0, 1))

    def test_trailing_history_skips_cites_past_the_verb_clause(self) -> None:
        text = f"{self.anchor_case}, overruled; see {self.later_case}."
        rows = (citation(text, self.anchor_case), citation(text, self.later_case, ordinal=1))
        self.assert_kept(text, rows, (0, 1), (0,))

    def test_trailing_history_reads_each_tail_form(self) -> None:
        for tail, closing in (
            (" ", ""), (", ", ""), (", 9, ", ""),
            (", 87-90, ", ""), (", 87–90, ", ""), (", 87—90, ", ""),
            (", at 9, ", ""), (", n.5, ", ""), (", nn.3-4, ", ""),
            (", 9 & n.5, ", ""), (", *3, ", ""), (" (1999), ", ""),
            (" [explaining the holding], ", ""), (" (", ")"), (" [", "]"),
        ):
            with self.subTest(tail=tail):
                text = f"{self.earlier_case}; {self.anchor_case}{tail}overruled by {self.actor_case}{closing}."
                rows = (
                    citation(text, self.earlier_case, cluster=3),
                    citation(text, self.anchor_case, ordinal=1),
                    citation(text, self.actor_case, ordinal=2, cluster=2),
                )
                self.assert_kept(text, rows, (0, 1), (1,))

    def test_a_spaced_note_pincite_still_ends_the_sentence(self) -> None:
        text = f"{self.earlier_case}; {self.anchor_case}, n. 5, overruled by {self.actor_case}."
        rows = (
            citation(text, self.earlier_case, cluster=3),
            citation(text, self.anchor_case, ordinal=1),
            citation(text, self.actor_case, ordinal=2, cluster=2),
        )
        self.assert_kept(text, rows, (), ())

    def test_trailing_history_passes_over_a_whole_parenthetical(self) -> None:
        for parenthetical in (
            f"(explaining {self.second_case})",
            f"(reviewing the reasoning; explaining {self.second_case})",
        ):
            with self.subTest(parenthetical=parenthetical):
                text = (
                    f"{self.earlier_case}; {self.anchor_case} {parenthetical}, "
                    f"overruled by {self.actor_case}."
                )
                rows = (
                    citation(text, self.earlier_case, cluster=3),
                    citation(text, self.anchor_case, ordinal=1),
                    citation(text, self.second_case, ordinal=2, cluster=4),
                    citation(text, self.actor_case, ordinal=3, cluster=2),
                )
                self.assert_kept(text, rows, (0, 1, 2), (1, 2))

    def test_trailing_history_requires_an_anchor(self) -> None:
        for gap in (" was ", " (explaining the holding, ", " (explaining the holding], "):
            with self.subTest(gap=gap):
                text = f"{self.earlier_case}; {self.anchor_case}{gap}overruled by {self.actor_case}."
                rows = (
                    citation(text, self.earlier_case, cluster=3),
                    citation(text, self.anchor_case, ordinal=1),
                    citation(text, self.actor_case, ordinal=2, cluster=2),
                )
                self.assert_kept(text, rows, (0, 1), (0, 1))

    def test_trailing_history_ignores_semicolons_inside_citations(self) -> None:
        statute = "§§ 7; 8"
        text = f"{self.earlier_case} under {statute} and {self.anchor_case}, overruled by {self.actor_case}."
        rows = (
            citation(text, self.earlier_case, cluster=3),
            citation(text, statute, kind="law_cite", cluster=None, ordinal=1),
            citation(text, self.anchor_case, ordinal=2),
            citation(text, self.actor_case, ordinal=3, cluster=2),
        )
        self.assert_kept(text, rows, (0, 2), (0, 2))

    def test_trailing_history_keeps_a_cite_reaching_left_of_the_verb_window(self) -> None:
        verb = "overruled"
        gap = f" and {self.anchor_case}, "
        filler = "x" * (RULES.window - len(gap) - len(", ") - len(verb))
        text = f"{self.earlier_case}, {filler}{gap}{verb} by {self.actor_case}."
        rows = (
            citation(text, self.earlier_case, cluster=3),
            citation(text, self.anchor_case, ordinal=1),
            citation(text, self.actor_case, ordinal=2, cluster=2),
        )
        section = Section("body", "majority", 0, len(text))
        start = text.index(verb)
        first, last = sentence(text, rows[0].char_start, rows[0].char_end, section, rows, RULES)
        verb_first, _ = sentence(text, start, start + len(verb), section, rows, RULES)
        self.assertLess(first, verb_first)
        self.assertLess(rows[0].char_start, verb_first)
        self.assertLessEqual(start + len(verb), last)
        self.assert_kept(text, rows, (0, 1), (0, 1))

    def test_overruling_case_keeps_the_treated_cite_in_its_clause(self) -> None:
        text = (
            f"{self.earlier_case}; {self.actor_case} (overruling {self.anchor_case}); "
            f"see {self.later_case}."
        )
        rows = tuple(citation(text, case, ordinal=index, cluster=index + 1)
                     for index, case in enumerate((self.earlier_case, self.actor_case,
                                                   self.anchor_case, self.later_case)))
        self.assert_kept(text, rows, (0, 1, 2, 3), (2,))

    def test_overruling_case_without_an_anchor_is_unchanged(self) -> None:
        text = (
            f"After citing {self.earlier_case}, the panel explained its reasons for overruling "
            f"{self.anchor_case}; see {self.later_case}."
        )
        rows = tuple(citation(text, case, ordinal=index, cluster=index + 1)
                     for index, case in enumerate((self.earlier_case, self.anchor_case, self.later_case)))
        self.assert_kept(text, rows, (0, 1, 2), (0, 1, 2))

    def test_finding_before_excludes_a_performed_verb(self) -> None:
        for phrase in ("clearly erroneous", "clearly\nerroneous", "CLEARLY ERRONEOUS"):
            with self.subTest(phrase=phrase):
                text = f"The finding was {phrase} before it was overruled under {self.anchor_case}."
                self.assert_kept(text, (citation(text, self.anchor_case),), (0,), ())

    def test_finding_before_spares_a_cite_own_history(self) -> None:
        quoted = '("The finding was clearly erroneous on the record below.")'
        for text, cases, kept in (
            (f"{self.anchor_case} {quoted}, vacated and remanded, {self.actor_case}.",
             (self.anchor_case, self.actor_case), (0, 1)),
            (f"{self.earlier_case} {quoted}; {self.anchor_case}, 9 (1999), vacated and remanded.",
             (self.earlier_case, self.anchor_case), (1,)),
        ):
            with self.subTest(text=text):
                rows = tuple(citation(text, case, ordinal=index, cluster=index + 1)
                             for index, case in enumerate(cases))
                self.assert_kept(text, rows, (0, 1), kept)

    def test_finding_before_keeps_reported_verbs(self) -> None:
        text = f"Under {self.anchor_case}, the finding was clearly erroneous before it was overruled by {self.actor_case}."
        rows = (citation(text, self.anchor_case), citation(text, self.actor_case, ordinal=1, cluster=2))
        self.assert_kept(text, rows, (0,), (0,))

    def test_finding_before_keeps_verbs_without_the_preceding_phrase(self) -> None:
        for text in (
            f"The finding was reconsidered before it was overruled under {self.anchor_case}.",
            f"We overruled the finding described as clearly erroneous in {self.anchor_case}.",
        ):
            with self.subTest(text=text):
                self.assert_kept(text, (citation(text, self.anchor_case),), (0,), (0,))

    def test_later_verb_reads_a_cite_skipped_by_trailing_history(self) -> None:
        text = (
            f"{self.earlier_case}; {self.anchor_case}, overruled by {self.actor_case}, "
            "and we later disapproved its reasoning."
        )
        rows = (citation(text, self.earlier_case, cluster=3),
                citation(text, self.anchor_case, ordinal=1),
                citation(text, self.actor_case, ordinal=2, cluster=2))
        previous = findings(text, rows, rules=RULES_5)
        self.assertEqual(tuple((row.citation_id, row.treatment_signal, row.char_start) for row in previous), (
            (rows[0].citation_id, "overruled", text.index("overruled")),
            (rows[1].citation_id, "overruled", text.index("overruled")),
            (rows[2].citation_id, "disapproved", text.index("disapproved")),
        ))
        result = findings(text, rows, rules=RULES)
        self.assertEqual(tuple((row.citation_id, row.treatment_signal, row.char_start) for row in result), (
            (rows[0].citation_id, "disapproved", text.index("disapproved")),
            (rows[1].citation_id, "overruled", text.index("overruled")),
            (rows[2].citation_id, "disapproved", text.index("disapproved")),
        ))
        self.assertEqual(result[1:], previous[1:])

    def test_later_verb_reads_a_cite_skipped_by_overruling_case(self) -> None:
        text = f"{self.actor_case} (overruling {self.anchor_case}), and we later disapproved its reasoning."
        rows = (citation(text, self.actor_case, cluster=2), citation(text, self.anchor_case, ordinal=1))
        previous = findings(text, rows, rules=RULES_5)
        self.assertEqual(tuple((row.citation_id, row.treatment_signal, row.char_start) for row in previous), (
            (rows[0].citation_id, "overruled", text.index("overruling")),
            (rows[1].citation_id, "overruled", text.index("overruling")),
        ))
        result = findings(text, rows, rules=RULES)
        self.assertEqual(tuple((row.citation_id, row.treatment_signal, row.char_start) for row in result), (
            (rows[0].citation_id, "disapproved", text.index("disapproved")),
            (rows[1].citation_id, "overruled", text.index("overruling")),
        ))
        self.assertEqual(result[1], previous[1])

    def test_each_new_rule_in_isolation_and_all_three_off(self) -> None:
        examples = (
            ("trailing_history", f"{self.earlier_case}; {self.anchor_case}, overruled.",
             (self.earlier_case, self.anchor_case), (1,)),
            ("overruling_case", f"{self.actor_case} (overruling {self.anchor_case}).",
             (self.actor_case, self.anchor_case), (1,)),
            ("finding_before", f"The finding was clearly erroneous before it was overruled under {self.anchor_case}.",
             (self.anchor_case,), ()),
        )
        for shape, text, cases, kept in examples:
            rows = tuple(citation(text, case, ordinal=index, cluster=index + 1)
                         for index, case in enumerate(cases))
            baseline = findings(text, rows, rules=RULES_1)
            expected = tuple(baseline[index] for index in kept)
            with self.subTest(shape=shape, rule="all off"):
                self.assertEqual(tuple(row.citation_id for row in baseline),
                                 tuple(row.citation_id for row in rows))
                self.assertEqual(findings(text, rows, rules=RULES_5), baseline)
                self.assertEqual(findings(text, rows, rules=RULES), expected)
            for rule, changed in (
                ("trailing_history", replace(RULES_1, trailing_history=True)),
                ("overruling_case", replace(RULES_1, overruling_case=True)),
                ("finding_before", replace(RULES_1, finding_before=True)),
            ):
                with self.subTest(shape=shape, rule=rule):
                    self.assertEqual(findings(text, rows, rules=changed),
                                     expected if rule == shape else baseline)

    def test_tail_patterns_have_only_bounded_repeats(self) -> None:
        patterns = {name: value for name, value in vars(treatment).items()
                    if name.startswith("_TAIL_") and isinstance(value, re.Pattern)}
        self.assertTrue(patterns)
        for name, pattern in patterns.items():
            with self.subTest(name=name):
                # Escaped metacharacters include the literal star-page prefix.
                expression = re.sub(r"\\.", "", pattern.pattern)
                self.assertNotRegex(expression, r"(?:\*|\+|\{[0-9]+,\})")

    def test_tail_walk_handles_long_adversarial_fragments(self) -> None:
        for name, tail in (
            ("whitespace", " " * 20_000), ("digits", "9" * 20_000),
            ("dashes", "-–—" * 7_000), ("nested brackets", "([" * 10_000 + "])" * 10_000),
        ):
            with self.subTest(tail=name):
                text = f"{self.earlier_case}; {self.anchor_case}, {tail} overruled."
                rows = (citation(text, self.earlier_case, cluster=3),
                        citation(text, self.anchor_case, ordinal=1))
                rules = replace(RULES, window=len(text))
                started = time.perf_counter()
                result = findings(text, rows, rules=rules)
                self.assertLess(time.perf_counter() - started, 1.0)
                self.assertIn(rows[1].citation_id, tuple(row.citation_id for row in result))


class ReportedAgent(unittest.TestCase):
    cited_case = "Fictitious Quillwhistle, 11 Example 22"
    acting_case = "Imaginary Moonquill, 33 Example 44"
    earlier_actor = "Moonquill, 33 Example at 45"

    def test_picked_target_takes_the_standing_of_its_court(self) -> None:
        text = f"We overruled {self.cited_case}."
        edge = citation(text, self.cited_case, cluster=None)
        unresolved, = findings(text, (edge,), rules=RULES)
        self.assertEqual(unresolved.no_state_reason, "unresolved")
        targets = with_picks((edge,), (NewPick(edge.citation_id, DOC_ID, 1),))
        for cited, state in ((SAME_CIRCUIT, "negative"), (Geography("circuit", "ca5", None), "caution")):
            with self.subTest(cited=cited):
                hit, = findings(text, targets, cited=cited, rules=RULES)
                self.assertEqual((hit.citation_id, hit.state, hit.no_state_reason), (edge.citation_id, state, None))

    def test_picked_actor_skips_its_earlier_cite_and_identifies_the_acting_edge(self) -> None:
        text = f"After citing {self.earlier_actor}, we said {self.cited_case} was overruled by {self.acting_case}."
        earlier = citation(text, self.earlier_actor, cluster=2)
        cited = citation(text, self.cited_case, ordinal=1)
        acting = citation(text, self.acting_case, cluster=None, ordinal=2)
        rows = (earlier, cited, acting)
        self.assertIn(earlier.citation_id, [hit.citation_id for hit in findings(text, rows, rules=RULES)])
        targets = with_picks(rows, (NewPick(acting.citation_id, DOC_ID, 2),))
        hit, = findings(text, targets, rules=RULES)
        self.assertEqual((hit.citation_id, hit.actor_citation_id), (cited.citation_id, acting.citation_id))

    def test_synthetic_uses_worker_objects(self) -> None:
        self.assertIs(synthetic.direction_phrase, treatment.direction_phrase)
        self.assertIs(synthetic.reported_agent, treatment.reported_agent)
        self.assertIs(synthetic.Agent, treatment.Agent)
        self.assertIs(synthetic.PASSIVE_AGENT, treatment.PASSIVE_AGENT)
        self.assertIs(synthetic.COMMA_DIRECTION, treatment.COMMA_DIRECTION)
        self.assertIs(synthetic.NON_CASE_AGENTS, treatment.NON_CASE_AGENTS)

    def test_by_and_in_forms_record_the_acting_citation(self) -> None:
        for phrase in ("by", "in", "in part by", "in part in", "on other grounds by", "on other grounds in"):
            with self.subTest(phrase=phrase):
                text = f"{self.cited_case} was overruled {phrase} {self.acting_case}."
                cited = citation(text, self.cited_case)
                acting = citation(text, self.acting_case, cluster=2, ordinal=1)
                result = findings(text, (cited, acting), rules=RULES)
                self.assertEqual(
                    tuple((row.citation_id, row.actor_citation_id) for row in result),
                    ((cited.citation_id, acting.citation_id),),
                )

    def test_by_and_in_forms_skip_an_earlier_cite_of_the_actor(self) -> None:
        for preposition in ("by", "in"):
            for modifier, qualifier in (("", "none"), ("in part ", "in_part"),
                                        ("on other grounds ", "on_other_grounds")):
                phrase = f"{modifier}{preposition}"
                text = (
                    f"After citing {self.earlier_actor}, the panel said that {self.cited_case} "
                    f"was overruled {phrase} {self.acting_case}."
                )
                earlier = citation(text, self.earlier_actor, cluster=2)
                cited = citation(text, self.cited_case, ordinal=1)
                acting = citation(text, self.acting_case, cluster=2, ordinal=2)
                with self.subTest(phrase=phrase):
                    result = findings(text, (earlier, cited, acting), rules=RULES)
                    self.assertEqual(
                        tuple((row.citation_id, row.treatment_signal, row.qualifier,
                               row.actor_citation_id) for row in result),
                        ((cited.citation_id, "overruled", qualifier, acting.citation_id),),
                    )

    def test_comma_form_records_the_actor_and_skips_cites_after_the_verb(self) -> None:
        text = f"{self.cited_case} was overruled, {self.acting_case}."
        cited = citation(text, self.cited_case)
        acting = citation(text, self.acting_case, cluster=2, ordinal=1)
        previous_rules = replace(RULES, comma_skip=False, actor_skip=False)
        previous = findings(text, (cited, acting), rules=previous_rules)
        self.assertEqual(tuple(row.actor_citation_id for row in previous), (acting.citation_id, None))
        start = text.index("overruled")
        self.assertEqual(tuple(map(signal_without_actor_or_set, previous)), (
            NewSignal("", cited.citation_id, DOC_ID, "pattern", "", "overruled", "none",
                      "majority", "negative", None, start, start + len("overruled")),
            NewSignal("", acting.citation_id, DOC_ID, "pattern", "", "overruled", "none",
                      "majority", None, "unresolved", start, start + len("overruled")),
        ))
        self.assertEqual(findings(text, (cited, acting), rules=RULES), previous[:1])
        other_case = "Pretend Pebblewing, 55 Example 66"
        extended = f"{text.removesuffix('.')} and discussed in {other_case}."
        other = citation(extended, other_case, cluster=3, ordinal=2)
        self.assertEqual(findings(extended, (cited, acting, other), rules=RULES), previous[:1])

    def test_each_skip_rule_in_isolation(self) -> None:
        previous_rules = replace(RULES, comma_skip=False, actor_skip=False)
        for phrase, comma_form in ((" by ", False), (", ", True)):
            text = (
                f"After citing {self.earlier_actor}, the panel said that {self.cited_case} "
                f"was overruled{phrase}{self.acting_case}."
            )
            earlier = citation(text, self.earlier_actor, cluster=2)
            cited = citation(text, self.cited_case, ordinal=1)
            acting = citation(text, self.acting_case, cluster=2, ordinal=2)
            rows = (earlier, cited, acting)
            baseline = (earlier, cited, acting) if comma_form else (earlier, cited)
            for rules, expected in (
                (previous_rules, baseline),
                (replace(RULES_1, comma_skip=True), (earlier, cited)),
                (replace(RULES_1, actor_skip=True), baseline if comma_form else (cited,)),
                (RULES, (cited,)),
            ):
                with self.subTest(phrase=phrase, rules=rules):
                    self.assertEqual(
                        tuple(row.citation_id for row in findings(text, rows, rules=rules)),
                        tuple(row.citation_id for row in expected),
                    )
            with self.subTest(phrase=phrase):
                self.assertEqual(findings(text, rows, rules=previous_rules),
                                 findings(text, rows, rules=RULES_1))

    def test_actor_past_the_earlier_cite_window_is_read_in_the_verb_sentence(self) -> None:
        # The earlier cite's window ends inside the acting cite.
        filler = "and the panel then explained the point at considerable length " * 3 + "carefully "
        text = (
            f"After citing {self.earlier_actor}, {filler}it held that {self.cited_case} "
            f"was overruled by {self.acting_case}."
        )
        earlier = citation(text, self.earlier_actor, cluster=2)
        cited = citation(text, self.cited_case, ordinal=1)
        acting = citation(text, self.acting_case, cluster=2, ordinal=2)
        rows = (earlier, cited, acting)
        section = Section("body", "majority", 0, len(text))
        _, last = sentence(text, earlier.char_start, earlier.char_end, section, rows, RULES)
        self.assertLess(text.index(" by ") + len(" by "), last)
        self.assertLess(last, acting.char_end)
        self.assertEqual(
            tuple(row.citation_id for row in findings(text, rows, rules=replace(RULES, actor_skip=False))),
            (earlier.citation_id, cited.citation_id),
        )
        self.assertEqual(tuple(row.citation_id for row in findings(text, rows, rules=RULES)),
                         (cited.citation_id,))

    def test_a_verb_clipped_by_one_window_keeps_its_actor_for_another(self) -> None:
        head = "See Pretend Pebblewing, 55 Example 66, "
        middle = f" {self.earlier_actor} was cited before it was overruled by {self.acting_case}."
        clipped_at = head.index(", ", len("See Pretend Pebblewing, 55 Example ")) + 300
        filler = ("and so on " * 40)[:clipped_at - 8 - len(head) - middle.index("overruled")]
        text = head + filler + middle
        other = citation(text, "Pretend Pebblewing, 55 Example 66", cluster=3)
        earlier = citation(text, self.earlier_actor, cluster=2, ordinal=1)
        acting = citation(text, self.acting_case, cluster=2, ordinal=2)
        result = findings(text, (other, earlier, acting), rules=RULES)
        self.assertEqual(
            tuple((row.citation_id, row.char_end - row.char_start) for row in result),
            ((other.citation_id, len("overrule")),),
        )

    def test_later_verb_reads_the_earlier_cite_of_the_actor(self) -> None:
        text = (
            f"After citing {self.earlier_actor}, the panel said that {self.cited_case} "
            f"was overruled by {self.acting_case} and then disapproved its reasoning."
        )
        earlier = citation(text, self.earlier_actor, cluster=2)
        cited = citation(text, self.cited_case, ordinal=1)
        acting = citation(text, self.acting_case, cluster=2, ordinal=2)
        result = findings(text, (earlier, cited, acting), rules=RULES)
        self.assertEqual(tuple((row.citation_id, row.treatment_signal, row.char_start) for row in result), (
            (earlier.citation_id, "disapproved", text.index("disapproved")),
            (cited.citation_id, "overruled", text.index("overruled")),
            (acting.citation_id, "disapproved", text.index("disapproved")),
        ))

    def test_later_verb_reads_the_cite_skipped_by_the_comma_form(self) -> None:
        text = f"{self.cited_case} was overruled, {self.acting_case}, which we then disapproved."
        cited = citation(text, self.cited_case)
        acting = citation(text, self.acting_case, cluster=2, ordinal=1)
        result = findings(text, (cited, acting), rules=RULES)
        self.assertEqual(tuple((row.citation_id, row.treatment_signal, row.char_start) for row in result), (
            (cited.citation_id, "overruled", text.index("overruled")),
            (acting.citation_id, "disapproved", text.index("disapproved")),
        ))

    def test_gap_and_cluster_exclusions_leave_the_actor_null(self) -> None:
        for gap, acting_cluster in (
            ("the prior panel; consider ", 2),
            ("the statute discussed in ", 2),
            ("the rule discussed in ", 2),
            ("", None),
            ("", 1),
        ):
            with self.subTest(gap=gap, acting_cluster=acting_cluster):
                text = f"{self.cited_case} was overruled by {gap}{self.acting_case}."
                cited = citation(text, self.cited_case)
                acting = citation(text, self.acting_case, cluster=acting_cluster, ordinal=1)
                # A cite sharing its actor's cluster takes no signal under the
                # shipped rules, so its recorded actor is read with the skip off.
                rules = replace(RULES, actor_skip=False) if acting_cluster == 1 else RULES
                result = findings(text, (cited, acting), rules=rules)
                self.assertEqual(
                    tuple((row.citation_id, row.actor_citation_id) for row in result),
                    ((cited.citation_id, None),),
                )

    def test_actor_skip_requires_resolved_clusters_and_a_clear_gap(self) -> None:
        for gap, cited_cluster, acting_cluster in (
            ("", None, 2),
            ("", 2, None),
            ("the prior panel; consider ", 2, 2),
            ("the statute discussed in ", 2, 2),
        ):
            with self.subTest(gap=gap, cited_cluster=cited_cluster, acting_cluster=acting_cluster):
                text = f"{self.cited_case} was overruled by {gap}{self.acting_case}."
                cited = citation(text, self.cited_case, cluster=cited_cluster)
                acting = citation(text, self.acting_case, cluster=acting_cluster, ordinal=1)
                result = findings(text, (cited, acting), rules=RULES)
                self.assertEqual(
                    tuple((row.citation_id, row.treatment_signal, row.actor_citation_id) for row in result),
                    ((cited.citation_id, "overruled", None),),
                )

    def test_comma_without_an_immediate_case_cite_skips_nothing(self) -> None:
        text = f"{self.cited_case} was overruled, as noted in {self.acting_case}."
        cited = citation(text, self.cited_case)
        following = citation(text, self.acting_case, cluster=2, ordinal=1)
        result = findings(text, (cited, following), rules=RULES)
        self.assertEqual(tuple((row.citation_id, row.actor_citation_id) for row in result), (
            (cited.citation_id, None), (following.citation_id, None),
        ))

    def test_performed_treatment_has_no_actor_citation(self) -> None:
        text = f"We overrule {self.cited_case}."
        cited = citation(text, self.cited_case)
        result = findings(text, (cited,), rules=RULES)
        self.assertEqual(tuple((row.citation_id, row.actor_citation_id) for row in result),
                         ((cited.citation_id, None),))

    def test_performed_treatment_keeps_cites_on_both_sides_of_the_verb(self) -> None:
        text = f"After citing {self.earlier_actor}, we overrule {self.cited_case}."
        earlier = citation(text, self.earlier_actor)
        cited = citation(text, self.cited_case, ordinal=1)
        result = findings(text, (earlier, cited), rules=RULES)
        self.assertEqual(tuple((row.citation_id, row.treatment_signal, row.actor_citation_id) for row in result), (
            (earlier.citation_id, "overruled", None), (cited.citation_id, "overruled", None),
        ))

    def test_unresolved_cited_case_has_no_actor_citation(self) -> None:
        text = f"{self.cited_case} was overruled by {self.acting_case}."
        cited = citation(text, self.cited_case, cluster=None)
        acting = citation(text, self.acting_case, cluster=2, ordinal=1)
        result = findings(text, (cited, acting), rules=RULES)
        self.assertEqual(tuple((row.citation_id, row.no_state_reason, row.actor_citation_id) for row in result),
                         ((cited.citation_id, "unresolved", None),))

    def test_multiple_cited_cases_share_the_acting_citation(self) -> None:
        other_case = "Pretend Pebblewing, 55 Example 66"
        text = f"{self.cited_case} and {other_case} were overruled by {self.acting_case}."
        cited = citation(text, self.cited_case)
        other = citation(text, other_case, cluster=3, ordinal=1)
        acting = citation(text, self.acting_case, cluster=2, ordinal=2)
        result = findings(text, (cited, other, acting), rules=RULES)
        self.assertEqual(tuple((row.citation_id, row.actor_citation_id) for row in result), (
            (cited.citation_id, acting.citation_id),
            (other.citation_id, acting.citation_id),
        ))
        self.assertEqual(result, findings(text, (cited, other, acting), rules=RULES_5))

    def test_fragment_whitespace_preserves_the_actor(self) -> None:
        text = f"{self.cited_case} was overruled by {self.acting_case}."
        leading = " \t"
        padded = f"{leading}{text}\t \n"
        cited = citation(text, self.cited_case)
        acting = citation(text, self.acting_case, cluster=2, ordinal=1)
        result = findings(text, (cited, acting), rules=RULES)
        padded_result = findings(padded, (
            citation(padded, self.cited_case),
            citation(padded, self.acting_case, cluster=2, ordinal=1),
        ), rules=RULES)
        self.assertEqual(tuple(row.actor_citation_id for row in padded_result), (acting.citation_id,))
        self.assertEqual(tuple(replace(row, char_start=row.char_start - len(leading),
                                       char_end=row.char_end - len(leading)) for row in padded_result), result)

    def test_footnote_without_state_records_the_actor(self) -> None:
        text = f"{self.cited_case} was overruled by {self.acting_case}."
        note = Section("note", "footnote", 0, len(text))
        cited = citation(text, self.cited_case, section=note)
        acting = citation(text, self.acting_case, section=note, cluster=2, ordinal=1)
        result = findings(text, (cited, acting), (note,), rules=RULES)
        self.assertEqual(
            tuple((row.citation_id, row.effective_section, row.state,
                   row.no_state_reason, row.actor_citation_id) for row in result),
            ((cited.citation_id, "footnote", None, "non_holding", acting.citation_id),),
        )


class SentenceRule(unittest.TestCase):
    def test_paragraph_and_soft_newlines(self) -> None:
        for gap in ("\n", "\n\n"):
            text = f"We have not{gap}overruled Bricker, 1 U.S. 2."
            result = findings(text)
            self.assertEqual(len(result), 0 if gap == "\n" else 1)
        text = "We have not\noverruled Bricker, 1 U.S. 2."
        self.assertEqual(findings(text), ())

    def test_terminators_quotes_and_citation_periods(self) -> None:
        for terminator in (". ", "? ", "! ", ".\" ", "!) "):
            text = f"We overruled a different matter{terminator}Bricker, 1 U.S. 2 remains."
            self.assertEqual(findings(text), (), terminator)
        text = "We overruled Bricker, 1 U.S. 2. Other reasons followed."
        row = citation(text)
        start, end = sentence(text, row.char_start, row.char_end,
                              Section("body", "majority", 0, len(text)), (row,), RULES_1)
        self.assertIn("overruled", text[start:end])
        self.assertNotIn("Other reasons", text[start:end])

    def test_abbreviations_and_initial(self) -> None:
        for prefix in ("v.", "Id.", "id.", "e.g.", "i.e.", "cf.",
                       "et al.", "Inc.", "Co.", "Corp.", "Ltd.", "No.",
                       "Nos.", "Mr.", "Mrs.", "Ms.", "Dr.", "Jr.", "Sr.",
                       "St.", "Ct.", "Cir.", "Dist.", "App.", "Div.",
                       "Supp.", "Fed.", "Crim.", "Civ.", "Ann.", "Stat.",
                       "Sec.", "Art.", "Ch.", "Pt.", "Vol.", "J."):
            text = f"We overruled {prefix} Bricker, 1 U.S. 2."
            self.assertEqual(len(findings(text)), 1, prefix)
        self.assertEqual(findings("Id. at 5. We overrule it. Bricker, 1 U.S. 2."), ())
        text = "The court said no. We overruled Bricker, 1 U.S. 2."
        row = citation(text)
        start, _ = sentence(text, row.char_start, row.char_end,
                            Section("body", "majority", 0, len(text)), (row,), RULES_1)
        self.assertEqual(start, text.index("We overruled"))

    def test_window_edges_and_section_boundary(self) -> None:
        text = "overruled " + "x" * 310 + " Bricker, 1 U.S. 2"
        self.assertEqual(findings(text), ())
        text = "Bricker, 1 U.S. 2 " + "x" * 310 + " overruled"
        self.assertEqual(findings(text), ())
        for text in ("overruled Bricker, 1 U.S. 2", "Bricker, 1 U.S. 2 overruled"):
            row = citation(text)
            self.assertEqual(sentence(text, row.char_start, row.char_end,
                                      Section("body", "majority", 0, len(text)),
                                      (row,), RULES_1), (0, len(text)))
        text = "We overruled another matter. Bricker, 1 U.S. 2"
        cut = text.index("Bricker")
        body = Section("body", "majority", 0, cut)
        note = Section("note", "footnote", cut, len(text), "body")
        row = citation(text, section=note)
        self.assertEqual(sentence(text, row.char_start, row.char_end, note, (row,), RULES_1)[0],
                         cut)
        self.assertEqual(findings(text, (row,), (body, note)), ())


class PatternRule(unittest.TestCase):
    def test_inflections_and_participles(self) -> None:
        forms = {
            "overruled": ("overrule", "overrules", "overruled", "overruling"),
            "abrogated": ("abrogate", "abrogates", "abrogated", "abrogating"),
            "superseded": ("supersede", "supersedes", "superseded", "superseding"),
            "disapproved": ("disapprove", "disapproves", "disapproved", "disapproving"),
            "reversed": ("reversed",),
            "vacated": ("vacated",),
        }
        for signal, variants in forms.items():
            for verb in variants:
                text = f"We {verb} Bricker, 1 U.S. 2."
                with self.subTest(verb=verb):
                    self.assertEqual(findings(text)[0].treatment_signal, signal)
        for verb in ("reverse", "reverses", "vacate", "vacates", "overruleable"):
            self.assertEqual(findings(f"We {verb} Bricker, 1 U.S. 2."), ())

    def test_exclusions_and_surviving_occurrence(self) -> None:
        phrases = (
            "declined to overrule", "did not overrule", "has not been overruled",
            "whether Bricker, 1 U.S. 2 was overruled", "would overrule",
            "urges us to overrule", "need not overrule", "never overruled",
            "nor overruled", "neither overruled", "no case overruled",
            "should overrule", "could overrule", "might overrule",
            "may overrule", "must overrule", "asks us to overrule",
        )
        for phrase in phrases:
            text = phrase if "Bricker" in phrase else f"We {phrase} Bricker, 1 U.S. 2."
            with self.subTest(phrase=phrase):
                self.assertEqual(findings(text), ())
        text = "We did not overrule one case, but overruled Bricker, 1 U.S. 2."
        self.assertEqual(findings(text)[0].char_start, text.rindex("overruled"))

    def test_direction_qualifier_order_and_one_row(self) -> None:
        bricker = "Bricker, 1 U.S. 2"
        hall = "Hall, 3 U.S. 4"
        for phrase, qualifier in (("overruled by", "none"),
                                  ("overruled in part by", "in_part"),
                                  ("abrogated on other grounds by", "on_other_grounds"),
                                  ("disapproved in", "none")):
            text = f"{bricker} was {phrase} {hall}."
            rows = (citation(text, bricker), citation(text, hall, ordinal=1))
            result = findings(text, rows)
            with self.subTest(phrase=phrase):
                self.assertEqual([item.citation_id for item in result], [rows[0].citation_id])
                self.assertEqual(result[0].qualifier, qualifier)
        text = f"In {hall}, we overruled {bricker}."
        rows = (citation(text, hall), citation(text, bricker, ordinal=1))
        self.assertEqual(len(findings(text, rows)), 2)
        text = f"We overruled {bricker} in part and on other grounds."
        self.assertEqual(findings(text)[0].qualifier, "in_part")
        text = f"We overruled {bricker} on other grounds and in part."
        self.assertEqual(findings(text)[0].qualifier, "on_other_grounds")
        text = f"We overruled in part {bricker}."
        self.assertEqual(findings(text)[0].qualifier, "in_part")
        text = f"{bricker} was overruled on\nother grounds by {hall}."
        rows = (citation(text, bricker), citation(text, hall, ordinal=1))
        self.assertEqual(len(findings(text, rows)), 1)
        self.assertEqual(findings(text, rows)[0].qualifier, "on_other_grounds")
        for text in (f"We overruled and abrogated {bricker}.",
                     f"We overruled and overruled {bricker}."):
            result = findings(text)
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0].char_start, text.index("overruled"))
        self.assertEqual(findings(f"{bricker} was superseded by statute." )[0].state,
                         "negative")


class StandingAndBinding(unittest.TestCase):
    def test_section_types_and_footnote_parent(self) -> None:
        for kind in ("majority", "per_curiam", "plurality", "syllabus", "headmatter",
                     "concurrence", "dissent", "concurrence_dissent", "appendix",
                     "order", "unknown"):
            text = "Bricker, 1 U.S. 2 is overruled."
            section = Section("body", kind, 0, len(text))
            row = citation(text, section=section)
            result = findings(text, (row,), (section,))[0]
            self.assertEqual(result.effective_section, kind)
            self.assertEqual(result.state == "negative", kind in {"majority", "per_curiam"})
            self.assertEqual(result.no_state_reason,
                             None if kind in {"majority", "per_curiam"} else "non_holding")
        for parent_kind in ("majority", "dissent", None):
            text = "Bricker, 1 U.S. 2 is overruled."
            parent = Section("parent", parent_kind or "majority", 0, len(text))
            note = Section("note", "footnote", 0, len(text),
                           "parent" if parent_kind else None)
            row = citation(text, section=note)
            result = findings(text, (row,), (parent, note))[0]
            self.assertEqual(effective_section(row, {"parent": parent, "note": note}),
                             parent_kind or "footnote")
            self.assertEqual(result.no_state_reason,
                             None if parent_kind == "majority" else "non_holding")

    def test_binding_court_geography(self) -> None:
        supreme = Geography("scotus", None, None)
        circuit = Geography("circuit", "ca6", None)
        district = Geography("district", "ca6", None)
        other_circuit = Geography("circuit", "ca5", None)
        state = Geography("state_supreme", "ca6", "IL")
        appellate = Geography("state_appellate", "ca6", "IL")
        for cited in (supreme, circuit, district, other_circuit, state, appellate):
            self.assertTrue(binds(supreme, cited))
        for cited, expected in ((circuit, True), (district, True),
                                (other_circuit, False), (state, False)):
            self.assertEqual(binds(circuit, cited), expected)
        self.assertTrue(binds(state, appellate))
        self.assertTrue(binds(state, state))
        self.assertFalse(binds(state, district))
        for citing in (district, appellate, Geography("other", None, None)):
            self.assertFalse(binds(citing, circuit))

    def test_geography_grammar_and_levels(self) -> None:
        self.assertEqual(LEVELS, HOST_LEVELS)
        self.assertEqual(
            {first + second for first in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
             for second in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
             if STATE_PATTERN.fullmatch(first + second)},
            set(STATE_CODES),
        )
        candidates = {f"ca{number}" for number in range(100)} | {
            f"ca{letters}" for letters in ("dc", "fc", "aa", "zz")
        }
        self.assertEqual(
            {item for item in candidates if CIRCUIT_PATTERN.fullmatch(item)}, set(CIRCUITS),
        )
        self.assertEqual(parse_geography({"level": "circuit", "circuit": "ca6",
                                          "state": None}), Geography("circuit", "ca6", None))
        for value in (None, {}, {"level": "circuit"},
                      {"level": "imaginary", "circuit": None, "state": None},
                      {"level": "circuit", "circuit": "ca12", "state": None},
                      {"level": "circuit", "circuit": None, "state": "zz"},
                      {"level": "circuit", "circuit": None, "state": "ZZ"},
                      {"level": "circuit", "circuit": 6, "state": None}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_geography(value)


class SignalRows(unittest.TestCase):
    def test_states_reasons_identity_offsets_and_order(self) -> None:
        texts = (
            "Bricker, 1 U.S. 2 is overruled.",
            "Bricker, 1 U.S. 2 is abrogated.",
            "Bricker, 1 U.S. 2 is overruled.",
            "Bricker, 1 U.S. 2 was reversed.",
            "Bricker, 1 U.S. 2 is overruled.",
        )
        cases = (
            (Geography("circuit", "ca6", None), "majority", 1, "overruled", "negative", None),
            (Geography("circuit", "ca5", None), "majority", 1, "abrogated", "caution", None),
            (Geography("circuit", "ca6", None), "dissent", 1, "overruled", None, "non_holding"),
            (Geography("circuit", "ca6", None), "majority", 1, "reversed", None,
             "lineage_unverified"),
            (Geography("circuit", "ca6", None), "majority", None, "overruled", None, "unresolved"),
        )
        for text, (citing, kind, cluster, verb, state, reason) in zip(texts, cases, strict=True):
            with self.subTest(text=text, citing=citing, kind=kind, cluster=cluster):
                section = Section("body", kind, 0, len(text))
                row = citation(text, section=section, cluster=cluster)
                result = findings(text, (row,), (section,), citing, rules=RULES)
                start = text.index(verb)
                self.assertEqual(tuple(map(signal_without_actor_or_set, result)), (
                    NewSignal("", row.citation_id, DOC_ID, "pattern", "", verb, "none",
                              kind, state, reason, start, start + len(verb)),
                ))
                self.assertEqual(result[0].pattern_set, PATTERN_SET_ID)
                self.assertEqual(result[0].signal_id, hashlib.sha256(
                    f"{row.citation_id}\npattern\n{PATTERN_SET_ID}".encode()
                ).hexdigest())
        text = "We overruled Bricker, 1 U.S. 2 and Hall, 3 U.S. 4."
        rows = (citation(text, "Bricker, 1 U.S. 2", ordinal=1),
                citation(text, "Hall, 3 U.S. 4", ordinal=0))
        result = findings(text, rows)
        self.assertEqual(tuple(item.citation_id for item in result),
                         (rows[1].citation_id, rows[0].citation_id))
        self.assertEqual(len(result), 2)
        self.assertEqual(findings(text, (citation(text, kind="law_cite"),)), ())
        with self.assertRaises(ValueError):
            findings(text, (citation(text),), (Section("elsewhere", "majority", 0,
                                                  len(text)),))
