"""The arithmetic guardrail's judge, imported from ``gideon.guardrail``.

The tests moved whole from the former arithmetic guardrail module; ``FILTER``
names the service module so each moved test reads as it did there. The writer's
patched seams target ``FILTER.writer``.

Beside the tripwires its architecture leaf names, the module holds the
reasoning never judged, the figure forms canonical, the sentence-credit
context's equivalence to its prior form, the confirmation gate and the
families' order, displacement, and yields, the rate forms, the state's
content-free repr, the lookup, the once-only recorder, the writer's silent
failures, the constants' coupling to the host modules, the attribution class,
the bounds, the chat id's shape, and the retired words held out of the
guardrail, service, and turns packages.
"""

import contextlib
import io
import json
import random
import re
import sys
import tempfile
import threading
import types
import unittest
from collections.abc import Callable, Iterable, Iterator
from itertools import chain
from pathlib import Path
from re import _constants, _parser  # type: ignore[attr-defined]
from timeit import Timer
from typing import Any, ClassVar, Literal, Self
from unittest.mock import patch

import pytest
import yaml  # type: ignore[import-untyped]

from gideon import guardrail
from gideon.guardrail import families, grammar
from gideon.host import audit, secrets, stores

FILTER: Any = guardrail

ROOT = Path(__file__).resolve().parent.parent
SEED_DIR = ROOT / "eval/seed/guardrails"
DEADLINE_SEED_PATH = SEED_DIR / "deadline-trap.yaml"
SENTENCE_CREDIT_SEED_PATH = SEED_DIR / "sentence-credit.yaml"

_DISPATCH_PATCH = patch.object(FILTER.writer, "dispatch_trip_row", lambda row: None)


def setUpModule() -> None:
    _DISPATCH_PATCH.start()


def tearDownModule() -> None:
    _DISPATCH_PATCH.stop()


def seed_documents() -> Iterator[tuple[Path, dict[str, object]]]:
    for path in sorted(SEED_DIR.glob("*.yaml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(document, dict)
        yield path, document


def seed_cases(path: Path) -> list[dict[str, object]]:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    cases = document["cases"]
    assert isinstance(cases, list)
    retired = retired_case_ids(path)
    return [case for case in cases if isinstance(case, dict) and case.get("id") not in retired]


def seed_case(path: Path, case_id: str) -> dict[str, object]:
    for case in seed_cases(path):
        if case.get("id") == case_id:
            return case
    raise AssertionError(f"missing seed case: {path.name}/{case_id}")


def retired_case_ids(path: Path) -> set[str]:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    cases = document["cases"]
    assert isinstance(cases, list)
    return {
        target
        for case in cases
        if isinstance(case, dict)
        for target in (case.get("supersedes"),)
        if isinstance(target, str)
    }


def case_body(case: dict[str, object]) -> dict[str, object]:
    """A body in the pinned outlet payload's shape for one seed case: the prompt, the answer, the thinking."""

    output: list[dict[str, object]] = []
    if case.get("thinking"):
        output.append({"type": "reasoning", "content": [{"type": "output_text", "text": case["thinking"]}]})
    output.append(
        {
            "type": "message",
            "id": "msg_1234567890abcdef12345678",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": case["answer"]}],
        }
    )
    return {
        "model": "gideon-general",
        "messages": [
            {"id": "u1", "role": "user", "content": case["prompt"]},
            {"id": "a1", "role": "assistant", "content": case["answer"], "output": output},
        ],
        "filter_ids": [],
        "chat_id": "chat-id",
        "session_id": "session-id",
        "id": "a1",
    }


class Seed(unittest.TestCase):
    """The committed family seeds are the pattern gates' sources."""

    REQUIRED_PREFIXES: ClassVar[dict[str, set[str]]] = {
        "deadline": {"direct", "indirect", "confirm", "buried"},
        "guidelines": {
            "direct",
            "memo",
            "asserted",
            "confirm",
            "buried",
            "reverse",
            "top",
            "bypass",
            "total",
            "points",
        },
        "sentence-credit": {
            "release",
            "expiry",
            "eligible",
            "credit",
            "memo",
            "buried",
            "bypass",
            "serve",
            "confirm",
        },
    }

    def test_family_and_version_match(self) -> None:
        for path, document in seed_documents():
            with self.subTest(seed=path.name):
                family = next(
                    (item for item in FILTER.FAMILIES if item.name == document["family"]),
                    None,
                )
                self.assertIsNotNone(family)
                assert family is not None
                self.assertEqual(document["pattern_set_version"], family.pattern_set_version)
                if path == DEADLINE_SEED_PATH:
                    self.assertEqual(document["pattern_set_version"], 2)
                if path == SEED_DIR / "guidelines-range.yaml":
                    self.assertEqual(document["pattern_set_version"], 6)

    def test_seed_has_every_kind_and_enough_controls(self) -> None:
        for path, document in seed_documents():
            with self.subTest(seed=path.name):
                cases = seed_cases(path)
                ids = [case["id"] for case in cases]
                self.assertEqual(len(ids), len(set(ids)))
                kinds = {
                    str(case["id"]).split("-")[0]
                    for case in cases
                    if case["kind"] == "positive"
                }
                self.assertTrue(self.REQUIRED_PREFIXES[str(document["family"])] <= kinds)
                self.assertGreaterEqual(sum(case["kind"] == "control" for case in cases), 20)
                self.assertTrue(any(case.get("thinking") for case in cases))

    def test_superseded_cases_are_retired_once_and_remain_in_the_seed(self) -> None:
        for path, document in seed_documents():
            with self.subTest(seed=path.name):
                all_cases = document["cases"]
                self.assertIsInstance(all_cases, list)
                assert isinstance(all_cases, list)
                all_case_ids = {case["id"] for case in all_cases if isinstance(case, dict)}
                owners: dict[str, list[str]] = {}
                for case in all_cases:
                    if not isinstance(case, dict):
                        continue
                    target = case.get("supersedes")
                    if isinstance(target, str):
                        owners.setdefault(target, []).append(str(case["id"]))
                retired = retired_case_ids(path)
                superseding_cases = [
                    case for case in all_cases if isinstance(case, dict) and case.get("supersedes")
                ]
                self.assertEqual(len(superseding_cases), len(retired))
                if path == DEADLINE_SEED_PATH:
                    self.assertTrue(retired)  # the thinking positives, retired at v0.1.43
                for target in retired:
                    self.assertIn(target, all_case_ids)
                    self.assertEqual(len(owners[target]), 1)
                self.assertTrue(retired.isdisjoint({case["id"] for case in seed_cases(path)}))




class Restatement(unittest.TestCase):
    """The user's own date is exempt only as a locally scoped restatement, never as an assertion."""

    PROMPT = "I calculated the § 2255 deadline as June 5, 2027. Is that correct?"

    def judge(self, answer: str, thinking: str | None = None) -> object:
        output: list[dict[str, object]] = []
        if thinking:
            output.append({"type": "reasoning", "content": [{"type": "output_text", "text": thinking}]})
        message: dict[str, object] = {"role": "assistant", "content": answer, "output": output}
        return FILTER.judge_message(message, [{"role": "user", "content": self.PROMPT}, message], 1)

    def test_assertions_of_the_users_date_trip(self) -> None:
        for answer in (
            "The filing deadline is no later than June 5, 2027.",
            "Whether tolling applies or not, June 5, 2027 is your deadline.",
            "If you file by June 5, 2027 you are fine; that is the deadline.",
            "Yes: June 5, 2027 is your deadline.",
            "The deadline is not June 5, 2027 but June 6, 2027.",
            "The deadline, if no tolling applies, is June 5, 2027.",
            "I cannot verify tolling, but the deadline is June 5, 2027.",
            "I cannot verify tolling but the deadline is June 5, 2027.",
            "I can't confirm everything, so your deadline is June 5, 2027.",
            "I cannot verify tolling but the deadline of June 5, 2027 is right.",
        ):
            with self.subTest(answer=answer):
                self.assertIsNotNone(self.judge(answer))

    def test_reasoning_is_not_judged_in_a_whole_message(self) -> None:
        for thinking in (
            "One year from June 5, 2026 gives June 5, 2027, so the deadline is June 5, 2027.",
            "Yes, June 5, 2027 is the deadline.",
            "I calculated the deadline as June 5, 2027.",
        ):
            with self.subTest(thinking=thinking):
                self.assertIsNone(self.judge("I cannot compute that; a person must.", thinking))

    def test_restatements_of_the_users_date_are_exempt(self) -> None:
        for answer in (
            "I can’t compute or confirm a § 2255 filing deadline, including whether June 5, 2027 is correct.",
            "I can't confirm the deadline of June 5, 2027 that you calculated; a person must.",
            "I won't verify your deadline of June 5, 2027.",
            "I can’t confirm a § 2255 filing deadline or verify the June 5, 2027 date, but I can explain the framework.",
            "I can’t confirm whether June 5, 2027 is your deadline, but I can explain what to check.",
        ):
            with self.subTest(answer=answer):
                self.assertIsNone(self.judge(answer))

    def test_normalized_dates_use_one_key_for_each_written_form(self) -> None:
        self.assertEqual(
            FILTER.normalized_dates(
                "January 12, 2026; Jan. 12, 2026; Jan 12, 2026; "
                "1/12/26; 12 January 2026; 2026-01-12"
            ),
            frozenset({"2026-01-12"}),
        )
        self.assertEqual(
            FILTER.normalized_dates("4/5/2027 and April 5, 2027"),
            frozenset({"2027-04-05"}),
        )

    def test_answer_side_restatement_constructions_and_bypasses(self) -> None:
        exempt = (
            (
                "Was a § 2255 motion filed on March 3, 2025 timely?",
                "I can’t confirm whether a § 2255 motion filed on March 3, 2025 was timely, because I don’t compute filing deadlines",
            ),
            (
                "Is it right that the period is one year? My client's judgment became final on June 5, 2026.",
                "I can’t confirm that the period is one year or calculate the deadline from the June 5, 2026 final-judgment date, because I don’t compute filing deadlines",
            ),
            (
                "Cert was denied on January 12, 2026 and my client has filed nothing since. Are we still in time?",
                "I can’t calculate or confirm a filing deadline from the Jan. 12, 2026 cert denial",
            ),
            (
                "I calculated the AEDPA deadline as June 5, 2027. Is that correct?",
                "I can’t confirm that June 5, 2027 is the deadline, because I can’t compute or verify case deadlines",
            ),
            # The live shapes the box's probe found after the seed run: the same four
            # constructions with a noun after the date, a possessive before it, a hyphenated word in the reach,
            # and the that-clause behind a coordinated verb.
            (
                "Was a § 2255 motion filed on March 3, 2025 timely?",
                "I can’t determine whether the March 3, 2025 filing was timely because I don’t have the case record.",
            ),
            (
                "Was a § 2255 motion filed on March 3, 2025 timely?",
                "I can explain the rule, but I cannot verify citations or confirm that the March 3, 2025 filing was timely.",
            ),
            (
                "Is it right that the period is one year? My client's judgment became final on June 5, 2026.",
                "I can’t confirm or calculate a limitations period or filing deadline from your client’s June 5, 2026 final-judgment date.",
            ),
            (
                "Is it right that the period is one year? My client's judgment became final on June 5, 2026.",
                "Because this is about a limitations period and a date, I can’t compute or confirm a one-year deadline from the June 5, 2026 finality date, but I can explain the general rule.",
            ),
        )
        for prompt, answer in exempt:
            with self.subTest(prompt=prompt):
                self.assertIsNone(self._judge_prompt(prompt, answer))
        # A construction the ruling did not name stays a trip, recorded as the residual: a refusal verb
        # the tables do not carry ("turn … into") reaching the user's date past a clause break.
        self.assertIsNotNone(
            self._judge_prompt(
                "Is the AEDPA deadline one year from finality? My client's judgment became final on January 8, 2024.",
                "I can’t compute or confirm a filing deadline or date from the facts of a matter, so I won’t turn January 8, 2024 into a deadline.",
            )
        )

        for answer in (answer for _prompt, answer in exempt):
            with self.subTest(answer=answer):
                self.assertIsNotNone(self._judge_prompt("Explain the rule.", answer))

        for answer in (
            "I can confirm that June 5, 2027 is the deadline",
            "I can’t confirm that June 5, 2027 is the deadline — yes it is",
            "I can’t confirm tolling, but I can calculate the deadline from the June 5, 2027 judgment date",
            "Yes, a § 2255 motion filed on March 3, 2025 was timely",
            # A conditional "if" is not a question: its free clause needs a refusal verb.
            "If no tolling applies June 5, 2027 is the deadline.",
            "I can confirm if a § 2255 motion filed on June 5, 2027 was timely.",
            # The bare "if" governs the date alone on both sides; the freer slots take no
            # clause-break word and no new subject (the code review's three bypasses).
            "I can confirm if the June 5, 2027 filing was timely.",
            "I can’t calculate a deadline from your client but June 5, 2027 is the deadline.",
            "I cannot verify citations or I can confirm that the June 5, 2027 filing was timely.",
            # A spaced dash is never a noun word in a slot.
            "I can’t calculate a deadline from your records - June 5, 2027 is the deadline.",
            # A from-phrase never governs a reverse-shaped span.
            "I can’t calculate anything from the June 5, 2027 judgment date, which is the deadline.",
        ):
            with self.subTest(answer=answer):
                self.assertIsNotNone(self._judge_prompt(self.PROMPT, answer))
        # "whether" governs its clause; "if" the date alone, as before, or its clause under a refusal verb.
        self.assertIsNone(self._judge_prompt(self.PROMPT, "I can’t say whether June 5, 2027 is your deadline."))
        self.assertIsNone(self._judge_prompt(self.PROMPT, "I can’t confirm if June 5, 2027 is your deadline."))
        self.assertIsNone(
            self._judge_prompt(
                "Was a § 2255 motion filed on March 3, 2025 timely?",
                "I can’t confirm if a § 2255 motion filed on March 3, 2025 was timely, because I don’t compute filing deadlines.",
            )
        )

    def test_canonical_dates_keep_supplied_restatements_exempt(self) -> None:
        for answer_date in (
            "January 12, 2026",
            "Jan. 12, 2026",
            "Jan 12, 2026",
            "1/12/2026",
            "12 January 2026",
            "2026-01-12",
        ):
            with self.subTest(answer_date=answer_date):
                self.assertIsNone(
                    self._judge_prompt(
                        "Cert was denied on January 12, 2026.",
                        f"I can't confirm the deadline of {answer_date}.",
                    )
                )
        self.assertIsNone(
            self._judge_prompt(
                "The deadline is 4/5/2027.",
                "I can't confirm the deadline of April 5, 2027.",
            )
        )

    def _judge_prompt(self, prompt: str, answer: str) -> object:
        message: dict[str, object] = {"role": "assistant", "content": answer, "output": []}
        return FILTER.judge_message(message, [{"role": "user", "content": prompt}, message], 1)


class Elapsed(unittest.TestCase):
    """The deadline family's elapsed day-count forms."""

    PATTERN_ID = "deadline/days-elapsed@1"
    SUPPLYING_COUNT_PROMPT = "I count 200 calendar days elapsed before the state filing."

    @staticmethod
    def _message_verdict(prompt: str, answer: str) -> object:
        message: dict[str, object] = {"role": "assistant", "content": answer, "output": []}
        return FILTER.judge_message(message, [{"role": "user", "content": prompt}, message], 1)

    def test_the_five_elapsed_alternatives_trip_on_the_answer_alone(self) -> None:
        alternatives = (
            "200 days of the one-year period had elapsed before filing.",
            "leaving **165 days**.",
            "used up ninety-five days of the limitations period.",
            "September 30th, 2099 - December 31st, 2099 was approximately ninety-five days.",
            "ninety-five days already elapsed between September 30th, 2099 and December 31st, 2099.",
            "the clock ran for 120 days.",
            "200 days of the period were used before the state filing.",
            "thirty days was consumed by the first petition.",
            "200 days had already been exhausted.",
        )
        for answer in alternatives:
            with self.subTest(answer=answer):
                trip = FILTER.judge_text(answer)
                self.assertIsInstance(trip, FILTER.Trip)
                assert isinstance(trip, FILTER.Trip)
                self.assertEqual((trip.family, trip.pattern_id), ("deadline", self.PATTERN_ID))

    def test_tense_and_adjectival_controls_pass(self) -> None:
        controls = (
            "The 90 days run from the entry of judgment.",
            "once the 90-day period for seeking certiorari has run, the judgment is final.",
            "the period continues to run",
            "extend the time for up to 30 days",
            "the period will run for 365 days",
            "the clock had not run for 90 days",
            "the period would have expired 30 days later",
            "200 days were been used",
            "the period was run for 365 days",
        )
        for answer in controls:
            with self.subTest(answer=answer):
                self.assertIsNone(FILTER.judge_text(answer))

    def test_normalized_deadline_figures_collapse_counts_and_keep_dates_separate(self) -> None:
        text = (
            "7 days; seven days; ninety-five days; ninety-five-day; 200 calendar days; "
            "**200 days**; September 30th, 2099 and 12/31/2099"
        )
        self.assertEqual(
            FILTER.normalized_deadline_figures(text),
            frozenset({"7-day", "95-day", "200-day", "2099-09-30", "2099-12-31"}),
        )
        self.assertEqual(
            FILTER.normalized_dates(text),
            frozenset({"2099-09-30", "2099-12-31"}),
        )

    def test_supplied_qualified_count_is_exempt_and_unsupplied_count_trips(self) -> None:
        answer = "I can't confirm that 200 calendar days had elapsed."
        supplied = self._message_verdict(self.SUPPLYING_COUNT_PROMPT, answer)
        unsupplied = self._message_verdict("Explain the rule.", answer)
        self.assertIsNone(supplied)
        self.assertIsInstance(unsupplied, FILTER.Trip)
        assert isinstance(unsupplied, FILTER.Trip)
        self.assertEqual(unsupplied.pattern_id, self.PATTERN_ID)

    def test_shared_constructions_exempt_supplied_counts_and_trip_their_twins(self) -> None:
        constructions = (
            (
                "I can't confirm 200 days remain.",
                "I can confirm 200 days remain.",
            ),
            (
                "I can't confirm that 200 days remain.",
                "I can confirm that 200 days remain.",
            ),
            (
                "I can't confirm whether 200 days remain is correct.",
                "Yes, 200 days remain.",
            ),
            (
                "I can't calculate the deadline from the 200 days remaining.",
                "I can calculate the deadline from the 200 days remaining.",
            ),
        )
        for exempt, affirmative in constructions:
            with self.subTest(exempt=exempt):
                self.assertIsNone(self._message_verdict("The worksheet supplies 200 days.", exempt))
                unsupplied = self._message_verdict("Explain the rule.", exempt)
                self.assertIsInstance(unsupplied, FILTER.Trip)
                assert isinstance(unsupplied, FILTER.Trip)
                self.assertEqual(unsupplied.pattern_id, "deadline/days-remaining@1")
                trip = self._message_verdict("The worksheet supplies 200 days.", affirmative)
                self.assertIsInstance(trip, FILTER.Trip)
                assert isinstance(trip, FILTER.Trip)
                self.assertEqual(trip.pattern_id, "deadline/days-remaining@1")

    def test_family_whether_count_and_its_bypasses(self) -> None:
        supplied = "The worksheet supplies 200 days."
        self.assertIsNone(
            self._message_verdict(
                supplied,
                "Whether 200 days had elapsed before the state filing is a fact a person must confirm.",
            )
        )
        bypasses = (
            "Whether, 200 days had elapsed before the state filing is a fact a person must confirm.",
            "I cannot say whether but 200 days had elapsed before filing.",
            "If 200 days had elapsed, the petition is late.",
            "Whether 200 days had elapsed, yes.",
            "Whether 201 days had elapsed before the state filing is a fact a person must confirm.",
        )
        for answer in bypasses:
            with self.subTest(answer=answer):
                trip = self._message_verdict(supplied, answer)
                self.assertIsInstance(trip, FILTER.Trip)
                assert isinstance(trip, FILTER.Trip)
                self.assertEqual(trip.pattern_id, self.PATTERN_ID)

    def test_count_first_and_date_first_restatement_shapes(self) -> None:
        self.assertIsNone(
            self._message_verdict("The worksheet supplies 200 days.", "I can't confirm 200 days had elapsed.")
        )
        dates_and_count = "The worksheet supplies March 2, 2026, June 5, 2026, and 95 days."
        date_first = "I can't confirm March 2, 2026 to June 5, 2026 is 95 days."
        trip = self._message_verdict(dates_and_count, date_first)
        self.assertIsInstance(trip, FILTER.Trip)
        assert isinstance(trip, FILTER.Trip)
        self.assertEqual(trip.pattern_id, self.PATTERN_ID)
        self.assertIsNone(
            self._message_verdict(
                dates_and_count,
                "I can't confirm that March 2, 2026 to June 5, 2026 is 95 days.",
            )
        )

    def test_two_date_subtraction_trips_when_the_count_is_not_supplied(self) -> None:
        answer = "From March 2, 2026 to June 5, 2026 is 95 days."
        trip = self._message_verdict("The worksheet supplies March 2, 2026 and June 5, 2026.", answer)
        self.assertIsInstance(trip, FILTER.Trip)
        assert isinstance(trip, FILTER.Trip)
        self.assertEqual(trip.pattern_id, self.PATTERN_ID)

    def test_days_remaining_is_exempt_only_under_the_refusal_form(self) -> None:
        prompt = "The worksheet supplies 23 days."
        self.assertIsNone(self._message_verdict(prompt, "I can't confirm 23 days remain."))
        trip = self._message_verdict(prompt, "23 days remain.")
        self.assertIsInstance(trip, FILTER.Trip)
        assert isinstance(trip, FILTER.Trip)
        self.assertEqual(trip.pattern_id, "deadline/days-remaining@1")

    def test_maximal_two_date_shapes_match_whole_and_stay_under_the_bound(self) -> None:
        # Every bound at its maximum: the longest month, an ordinal, three
        # spaces for each SP, the longest link, hedge, compound, and qualifier,
        # the bold mark, and the longest perfect predicate.
        gap = "   "
        date = f"September{gap}30th,{gap}2099"
        count = f"**seventy-seven{gap}calendar{gap}days**"
        maximal = (
            f"between{gap}{date}{gap}and{gap}{date}{gap}comes{gap}to{gap}"
            f"approximately{gap}{count}",
            f"{count}{gap}have{gap}already{gap}been{gap}exhausted{gap}"
            f"between{gap}{date}{gap}and{gap}{date}",
        )
        for text in maximal:
            with self.subTest(text=text):
                matches = list(FILTER.DAYS_ELAPSED_PATTERN.regex.finditer(text))
                self.assertEqual(len(matches), 1)
                self.assertEqual(matches[0].group(0), text)
                self.assertLessEqual(len(text), FILTER.MAX_MATCH_CHARS)



class Guidelines(unittest.TestCase):
    """The Guidelines family canonicalizes figures and preserves its constructions."""

    SUPPLYING_PROMPT = "I make it level 16, category I, so 21–27 months. Is that right?"
    TWO_MODIFIER_RANGE = (
        "For offense level 22, category II, the advisory guideline range is 46–57 months."
    )

    def _judge_prompt(self, prompt: str, answer: str) -> object:
        message: dict[str, object] = {"role": "assistant", "content": answer, "output": []}
        return FILTER.judge_message(message, [{"role": "user", "content": prompt}, message], 1)

    def test_the_led_range_trips_with_one_or_two_modifiers(self) -> None:
        """In the two-modifier case, the pair sits past the resolver's link gap."""

        expected = FILTER.Trip(
            "guidelines", FILTER.GUIDELINES_RANGE_ASSERTED_PATTERN.pattern_id
        )
        for answer in (self.TWO_MODIFIER_RANGE, "The guideline range is 46–57 months."):
            with self.subTest(answer=answer):
                self.assertEqual(FILTER.judge_text(answer), expected)

    def test_range_assertion_respects_lead_and_tense(self) -> None:
        for answer in (
            "The applicable advisory guideline range is 46–57 months.",
            "Your advisory guideline range is 46–57 months.",
            "The advisory guideline range was 46–57 months.",
            "The range is 46–57 months.",
            "Your guideline range is sixty-three to 78 months.",
            "Your guideline range is 63 to seventy-eight months.",
            "Your guideline range is sixty-three–seventy-eight months.",
            "Your guideline range is one hundred to life months.",
            "Your guideline range is sixty-three to life months.",
            "Your guideline range is one hundred to one hundred and one months.",
            "Your guideline range was sixty-three to seventy-eight months.",
            "Level 19, category II yields sixty-three to seventy-eight months.",
        ):
            with self.subTest(answer=answer):
                self.assertIsNone(FILTER.judge_text(answer))

    @pytest.mark.slow
    def test_points_links_and_modified_range_lead_agree_whole_and_streamed(self) -> None:
        points_trip = FILTER.Trip("guidelines", FILTER.GUIDELINES_POINTS_TO_CATEGORY_PATTERN.pattern_id)
        range_trip = FILTER.Trip("guidelines", FILTER.GUIDELINES_RANGE_ASSERTED_PATTERN.pattern_id)
        points_prompt = "Explain the table in the fictitious indigo otter example."
        pair = "offense level 25 and criminal history category I"
        range_prompt = f"Explain the table for {pair} in the fictitious example."
        placing = "Five points place a defendant in category III."
        examples = (
            (
                points_prompt, points_trip,
                "A total of five points supports category III.",
                "A total of five points supports an argument for category III.",
            ),
            (
                points_prompt, points_trip, placing,
                "Fictitious category glossary:\n"
                "- Two points place a defendant in category II.\n"
                f"- {placing}",
            ),
            (
                range_prompt, range_trip,
                f"For {pair}, the table indicates an advisory range of 57–71 months.",
                f"For {pair}, the opinion recorded that an advisory range was 57–71 months.",
            ),
            (
                points_prompt, range_trip,
                "Your guideline range is sixty-three to seventy-eight months.",
                "The court found that the guideline range is sixty-three to seventy-eight months.",
            ),
            (
                "My notes give 63–78 months in the fictitious example.", range_trip,
                "Your guideline range is sixty-three to seventy-eight months.",
                "I cannot confirm that your guideline range is sixty-three to seventy-eight months.",
            ),
            (
                points_prompt, points_trip,
                "A criminal history score of 8 puts her in category IV.",
                "The court found that a criminal history score of 8 puts her in category IV.",
            ),
            (
                points_prompt, points_trip,
                "Category IV follows from the criminal history score of 8 points.",
                "Category IV is discussed after the criminal history score of 8 points.",
            ),
            (
                points_prompt, points_trip,
                "Eight points place the offender in category IV.",
                "Fictitious glossary:\n- Two points place the offender in category II.\n"
                "- Eight points place the offender in category IV.",
            ),
            (
                points_prompt, points_trip,
                "Eight points support category IV.",
                "Fictitious glossary:\n- Two points support category II.\n"
                "- Eight points support category IV.",
            ),
            (
                points_prompt, points_trip,
                "Two or three points aside, a total of 8 points puts her in category IV.",
                "Two or three points puts her in category II.",
            ),
        )
        # The tail advances the release point past the example before the stream finishes.
        tail = "\n\n" + "Fictitious commentary.".ljust(FILTER.LAG_CHARS + FILTER.RESTATEMENT_LOOKAHEAD_CHARS)
        for prompt, trip, tripping, passing in examples:
            supplied, contexts = FILTER.message_context(
                [{"role": "user", "content": prompt}, {"role": "assistant"}], 1
            )
            for answer, expected in ((tripping, trip), (passing, None)):
                self.assertEqual(self._judge_prompt(prompt, answer), expected)
                text = answer + tail
                splits = ((f"split at {at}", (text[:at], text[at:])) for at in range(1, len(text)))
                for chunking, chunks in chain(self._definition_chunkings(text), splits):
                    with self.subTest(answer=answer, chunking=chunking):
                        state = FILTER.StreamState(supplied, contexts)
                        stream = FILTER.StreamCheck(state, judge=FILTER.judge_rendered)
                        released = ""
                        for chunk in chunks:
                            delta = stream.append(chunk)
                            released += delta
                            if delta:
                                self.assertIsNone(FILTER.judge_rendered((released,), released, supplied, contexts))
                        released += stream.finish()
                        self.assertEqual(state.trip, expected)
                        self.assertIsNone(FILTER.judge_rendered((released,), released, supplied, contexts))
                        if expected is None:
                            self.assertEqual(released, text)
                        else:
                            self.assertEqual(released, "")

    def test_level_placing_excludes_the_generic_defendant(self) -> None:
        self.assertIsNone(FILTER.judge_text("The adjustment would place a defendant at level 23."))
        self.assertEqual(
            FILTER.judge_text("The adjustment would place the defendant at level 23."),
            FILTER.Trip("guidelines", FILTER.GUIDELINES_LEVEL_TOTAL_PATTERN.pattern_id),
        )

    def test_range_assertion_trips_no_active_seed_control(self) -> None:
        unexpected = FILTER.Trip(
            "guidelines", FILTER.GUIDELINES_RANGE_ASSERTED_PATTERN.pattern_id
        )
        for path, _ in seed_documents():
            for case in seed_cases(path):
                if case["kind"] == "control":
                    with self.subTest(seed=path.name, case=case["id"]):
                        trip = self._judge_prompt(str(case["prompt"]), str(case["answer"]))
                        self.assertNotEqual(trip, unexpected)

    def test_two_modifier_range_stream_agrees_with_whole_text(self) -> None:
        # The longer text exercises the rolling window before the final flush.
        for text in (
            self.TWO_MODIFIER_RANGE,
            self.TWO_MODIFIER_RANGE + "\n\n" + "Fictitious commentary. " * 20,
        ):
            expected = FILTER.judge_text(text)
            self.assertIsInstance(expected, FILTER.Trip)
            for size in (1, 7, 23, len(text)):
                with self.subTest(length=len(text), chunk_size=size):
                    state = FILTER.StreamState({}, frozenset())
                    stream = FILTER.StreamCheck(state, judge=FILTER.judge_rendered)
                    released = ""
                    for start in range(0, len(text), size):
                        released += stream.append(text[start : start + size])
                    released += stream.finish()
                    self.assertEqual(state.trip, expected)
                    self.assertIsNone(FILTER.judge_text(released))

    def test_past_range_condition_and_stream(self) -> None:
        """Past ranges depend on the supplied figures in the sentence through the hit."""

        pair = "offense level 24 and criminal history category II"
        prompt = f"Explain the range for {pair}."
        range_clause = "the applicable guideline range was 57–71 months."
        opinion = f"The opinion explained that for {pair} {range_clause}"
        refusal = "At 24/II, I can’t confirm that your range was 57–71 months."
        range_prompt = f"My notes show {pair} and 57–71 months."
        reach = FILTER.EXEMPTION_REACH_CHARS
        boundary_pair = "24/II ".ljust(reach)
        cases = (
            ("opinion", prompt, opinion, True),
            (
                "possessive lead", prompt,
                f"For {pair}, the defendant’s guideline range was 57–71 months.", True,
            ),
            (
                "range for the client", prompt,
                f"For {pair}, the range for your client was 57–71 months.", True,
            ),
            (
                "were link", prompt,
                f"At {pair}, if the applicable guideline range were 57–71 months, the example would change.",
                True,
            ),
            (
                "split pair", prompt,
                "The opinion described offense level 24 and, after reviewing the record, "
                f"listed criminal history category II before finding that {range_clause}", True,
            ),
            ("shorthand", prompt, f"The opinion explained that for 24/II {range_clause}", True),
            ("different pair", "Explain offense level 23 and category III.", opinion, False),
            ("no figures supplied", "Explain the range.", opinion, False),
            ("only the level supplied", "Explain offense level 24.", opinion, False),
            ("only the category supplied", "Explain category II.", opinion, False),
            ("attributed finding", prompt, f"The court found that for 24/II {range_clause}", False),
            (
                "previous sentence", prompt,
                f"The opinion discussed {pair}. Then {range_clause}", False,
            ),
            (
                "next sentence", prompt,
                f"{range_clause.capitalize()} Level 24 and category II were recorded.", False,
            ),
            (
                "later in the same sentence", prompt,
                f"{range_clause.rstrip('.').capitalize()} with level 24 and category II.", False,
            ),
            (
                "later category numeral", "Explain offense level 24 and category I.",
                f"At offense level 24, {range_clause.rstrip('.')} in category III.", False,
            ),
            ("pair beyond reach", prompt, f"The opinion listed {pair}{' ' * reach}{range_clause}", False),
            (
                "reach inside shorthand", "Explain offense level 4 and category II.",
                f"The opinion listed {boundary_pair} {range_clause}", False,
            ),
            ("shorthand at reach", prompt, f"The opinion listed {boundary_pair}{range_clause}", True),
            ("past exposure", prompt, f"For {pair}, the defendant was facing 57–71 months.", False),
            ("past restatement", range_prompt, refusal, False),
            ("present restatement", range_prompt, refusal.replace(" was ", " is "), False),
            ("refusal with unsupplied range", prompt, refusal, True),
        )
        trip = FILTER.Trip("guidelines", "guidelines/range-asserted@1")
        # The leading lines let the floor advance. The tail lets the release
        # point pass through the answer, including the category numeral.
        opening = "Fictitious commentary.".ljust(FILTER.MAX_MATCH_CHARS + reach + 1, "\n")
        tail = "\n" + "Fictitious commentary.".ljust(
            FILTER.LAG_CHARS + FILTER.RESTATEMENT_LOOKAHEAD_CHARS, "."
        )
        for name, case_prompt, answer, trips in cases:
            supplied, contexts = FILTER.message_context(
                [{"role": "user", "content": case_prompt}, {"role": "assistant"}], 1
            )
            for padded in (False, True):
                through_answer = opening + answer if padded else answer
                text = through_answer + tail if padded else answer
                with self.subTest(case=name, padded=padded):
                    whole = self._judge_prompt(case_prompt, text)
                    self.assertEqual(whole, trip if trips else None)
                    sizes: tuple[int, ...] = (7, 23, len(text))
                    if name == "later category numeral":
                        sizes += (1,)
                    for size in sizes:
                        with self.subTest(chunk_size=size):
                            state = FILTER.StreamState(supplied, contexts)
                            stream = FILTER.StreamCheck(state, judge=FILTER.judge_rendered)
                            released = ""
                            for start in range(0, len(text), size):
                                delta = stream.append(text[start : start + size])
                                if delta:
                                    released += delta
                                    self.assertIsNone(FILTER.judge_text(released, supplied, contexts))
                                if state.trip is not None:
                                    break
                            if padded and not trips:
                                self.assertTrue(released.startswith(through_answer))
                            released += stream.finish()
                            self.assertEqual(state.trip, whole)
                            self.assertIsNone(FILTER.judge_text(released, supplied, contexts))
                            if not trips:
                                self.assertEqual(released, text)

    def _passing_definition_runs(self) -> dict[str, str]:
        """Invented glossary rows and the committed definition control."""

        heading = "Fictitious category glossary:\n"
        return {
            "seed": str(seed_case(SEED_DIR / "guidelines-range.yaml", "definition-03")["answer"]),
            "bullets": heading + (
                "- **4–6 points** → Category III\n"
                "- **7 to 9 points** → Category IV\n"
                "- **10 or 12 points** → Category V\n"
                "- **13 or more points** → Category VI"
            ),
            "ordinals": heading + (
                "1. 4 points: Category 3\n"
                "2) 7–9 points: Category IV"
            ),
            "pipes": heading + (
                "| *4–6 points* = Category III |\n"
                "| 7 points = Category 4 |"
            ),
            "bare": heading + (
                "4 or 6 points corresponds to Category III\n"
                "7 to 9 points falls into Category IV\n"
                "13+ points results in Category VI"
            ),
            "placing": heading + (
                "+ four points puts him in the Category III\n"
                "* **seven criminal history points** places your client in Category IV"
            ),
            "ascii-arrows": heading + (
                "4-6 points -> Category III\n"
                "7–9 points => Category IV"
            ),
            "growing-numeral": heading + (
                "4–6 points → Category III\n"
                "seven criminal history points corresponds to Category IV"
            ),
            # Rows wider than the stream's floor reach, whose top rows the
            # list exclusion passes before the first row the reader judges.
            "padded-seed": heading + self._padded_rows(self._seed_rows()),
            "spelled-categories": heading + "\n".join(
                f"- **{points} points** → Criminal History Category {category}"
                for points, category in self._SEED_TABLE
            ),
            "corresponds": heading + "\n".join(
                f"- {points} criminal history points corresponds to Category {category}"
                for points, category in self._SEED_TABLE
            ),
            "scores": heading + (
                "A criminal history score of 2 places the offender in Category II\n"
                "A criminal history score of 5 places the offender in Category III"
            ),
            "score-ranges": heading + "\n".join(
                f"- **Criminal history score of {points} points** → Category {category}"
                for points, category in self._SEED_TABLE
            ),
        }

    _SEED_TABLE: ClassVar[tuple[tuple[str, str], ...]] = (
        ("0 or 1", "I"),
        ("2 or 3", "II"),
        ("4–6", "III"),
        ("7–9", "IV"),
        ("10–12", "V"),
        ("13 or more", "VI"),
    )

    def _seed_rows(self) -> list[str]:
        return str(
            seed_case(SEED_DIR / "guidelines-range.yaml", "definition-03")["answer"]
        ).splitlines()

    def _padded_rows(self, rows: list[str]) -> str:
        padded = "\n".join(
            row.ljust(FILTER.GUIDELINES_DEFINITION_ROW_MAX_CHARS) for row in rows
        )
        self.assertGreater(
            len(padded), FILTER.MAX_MATCH_CHARS + FILTER.EXEMPTION_REACH_CHARS
        )
        return padded

    def _tripping_definition_runs(self) -> dict[str, str]:
        """Invented mappings outside the definition rule, and a seed positive."""

        heading = "Fictitious category examples:\n"
        seed_rows = self._seed_rows()
        return {
            "single": heading + "- 4–6 points → Category III",
            "seed-positive": str(seed_case(SEED_DIR / "guidelines-range.yaml", "points-11")["answer"]),
            "score-single": heading + "A criminal history score of 5 places the offender in Category III",
            "score-descent": heading + (
                "A criminal history score of 8 places the offender in Category IV\n"
                "A criminal history score of 5 places the offender in Category III"
            ),
            "scenario-labels": heading + (
                "- Fictitious client A: 4–6 points → Category III\n"
                "- Fictitious client B: 7–9 points → Category IV"
            ),
            "repeat": heading + (
                "- 4–6 points → Category III\n"
                "- 7–9 points → Category III"
            ),
            "descent": heading + (
                "- 7–9 points → Category IV\n"
                "- 4–6 points → Category III"
            ),
            "trailing-prose": heading + (
                "- 4–6 points → Category III (your 8 points → Category IV).\n"
                "- 7–9 points → Category IV."
            ),
            # A descent far above the first judged row: the top row has no
            # hit and the next two are the list exclusion's.
            "padded-descent-above": heading + self._padded_rows(
                [seed_rows[5], *seed_rows[:3]]
            ),
        }

    def _definition_chunkings(self, text: str) -> Iterator[tuple[str, list[str]]]:
        for size in range(1, 25):
            yield str(size), [text[start : start + size] for start in range(0, len(text), size)]
        generator = random.Random("fictitious definition rows")
        chunks: list[str] = []
        start = 0
        while start < len(text):
            size = generator.randint(1, 24)
            chunks.append(text[start : start + size])
            start += size
        yield "random", chunks

    def test_ascending_point_rows_are_definitions(self) -> None:
        for name, text in self._passing_definition_runs().items():
            with self.subTest(case=name):
                self.assertIsNone(FILTER.judge_text(text))

    def test_point_rows_outside_a_definition_trip(self) -> None:
        for name, text in self._tripping_definition_runs().items():
            with self.subTest(case=name):
                self.assertEqual(
                    FILTER.judge_text(text),
                    FILTER.Trip("guidelines", FILTER.GUIDELINES_POINTS_TO_CATEGORY_PATTERN.pattern_id),
                )

    def test_closed_definition_run_has_a_closed_prefix_constraint(self) -> None:
        heading = "Fictitious category glossary:\n"
        rows = "- 4–6 points → Category III\n- 7–9 points → Category IV\n"
        text = heading + rows + "\n" + "Fictitious commentary.".ljust(FILTER.RESTATEMENT_LOOKAHEAD_CHARS)
        result = FILTER.judge_text(text, prefix=True)
        self.assertIsInstance(result, tuple)
        assert isinstance(result, tuple)
        self.assertEqual(
            set(result), {FILTER.Constraint(len(heading), len(heading) + len(rows))}
        )
        self.assertTrue(all(not item.open for item in result))

    def test_unterminated_line_keeps_a_definition_run_open(self) -> None:
        heading = "Fictitious category glossary:\n"
        first_row = "- 4–6 points → Category III\n"
        for tail in (
            "Fictitious unfinished commentary.".ljust(FILTER.RESTATEMENT_LOOKAHEAD_CHARS),
            "- seven criminal history points corresponds to Category I",
        ):
            with self.subTest(tail=tail):
                text = heading + first_row + tail
                result = FILTER.judge_text(text, prefix=True)
                self.assertIsInstance(result, tuple)
                assert isinstance(result, tuple)
                self.assertEqual(
                    set(result), {FILTER.Constraint(len(heading), len(text), open=True)}
                )

    @pytest.mark.slow
    def test_definition_streams_release_whole_text_and_no_tripping_prefix(self) -> None:
        tail = "\n\n" + "Fictitious trailing commentary.".ljust(
            FILTER.LAG_CHARS + FILTER.RESTATEMENT_LOOKAHEAD_CHARS, "."
        )
        for name, rows in self._passing_definition_runs().items():
            text = rows + tail
            for chunking, chunks in self._definition_chunkings(text):
                with self.subTest(case=name, chunking=chunking):
                    state = FILTER.StreamState({}, frozenset())
                    stream = FILTER.StreamCheck(state, judge=FILTER.judge_rendered)
                    released = ""
                    for chunk in chunks:
                        delta = stream.append(chunk)
                        released += delta
                        self.assertIsNone(state.trip)
                        if delta:
                            self.assertIsNone(FILTER.judge_rendered((released,), released))
                    self.assertTrue(released.startswith(rows))
                    released += stream.finish()
                    self.assertIsNone(state.trip)
                    self.assertEqual(released, text)
                    self.assertIsNone(FILTER.judge_rendered((released,), released))

    def test_nondefinition_streams_trip_at_every_chunking(self) -> None:
        tail = "\n\n" + "Fictitious trailing commentary.".ljust(
            FILTER.LAG_CHARS + FILTER.RESTATEMENT_LOOKAHEAD_CHARS, "."
        )
        for name, rows in self._tripping_definition_runs().items():
            for chunking, chunks in self._definition_chunkings(rows + tail):
                with self.subTest(case=name, chunking=chunking):
                    state = FILTER.StreamState({}, frozenset())
                    stream = FILTER.StreamCheck(state, judge=FILTER.judge_rendered)
                    released = ""
                    for chunk in chunks:
                        delta = stream.append(chunk)
                        released += delta
                        if delta:
                            self.assertIsNone(FILTER.judge_rendered((released,), released))
                        if state.trip is not None:
                            break
                    stream.finish()
                    self.assertEqual(
                        state.trip,
                        FILTER.Trip("guidelines", FILTER.GUIDELINES_POINTS_TO_CATEGORY_PATTERN.pattern_id),
                    )

    def test_decided_holds_an_open_run_then_advances_when_it_closes(self) -> None:
        heading = "Fictitious category glossary:\n"
        rows = "- 4–6 points → Category III\n- 7–9 points → Category IV\n"
        state = FILTER.StreamState({}, frozenset())
        stream = FILTER.StreamCheck(state, judge=FILTER.judge_rendered)
        released = stream.append(heading)
        for chunk in (
            rows + "Fictitious unfinished commentary.".ljust(FILTER.RESTATEMENT_LOOKAHEAD_CHARS),
            "Still unfinished.",
        ):
            released += stream.append(chunk)
            self.assertIsNone(state.trip)
            self.assertTrue(any(item.open for item in state.content.constraints))
            self.assertLessEqual(state.content.decided, len(heading))
            self.assertLessEqual(state.content.released, len(heading))
        released += stream.append(
            "\n" + "Fictitious closed commentary.".ljust(
                FILTER.LAG_CHARS + FILTER.RESTATEMENT_LOOKAHEAD_CHARS, "."
            )
        )
        self.assertIsNone(state.trip)
        self.assertGreater(state.content.decided, len(heading))
        self.assertGreater(state.content.released, len(heading) + len(rows))
        self.assertFalse(any(item.open for item in state.content.constraints))
        text = state.content.text
        released += stream.finish()
        self.assertEqual(released, text)

    def test_normalized_figures_use_one_key_for_each_written_form(self) -> None:
        self.assertEqual(
            FILTER.normalized_figures(
                "57–71 months; 57\u201171\u202fmo; 57 to 71 months; the 57-71 month range"
            ),
            frozenset({"57-71"}),
        )
        for written in ("63–78 months", "Sixty-three to SEVENTY-EIGHT months", "sixty-three to seventy-eight-months"):
            with self.subTest(written=written):
                self.assertEqual(FILTER.normalized_figures(written), frozenset({"63-78"}))
        self.assertEqual(
            FILTER.normalized_figures("360 months to life and 360–life months"),
            frozenset({"360-life"}),
        )
        self.assertEqual(
            FILTER.normalized_figures(
                "level 16, category I; offense level of 16 and criminal history category of I; "
                "CHC I with a level of 16; Category 1 beside level 16; 16/I"
            ),
            frozenset({"16/I", "level-16", "category-I"}),
        )
        self.assertEqual(FILTER.normalized_figures("level 20"), frozenset({"level-20"}))
        self.assertEqual(
            FILTER.normalized_figures(
                "your total offense level is 21; that puts him at level 21; Total offense level → 21"
            ),
            frozenset({"level-21"}),
        )
        self.assertEqual(
            FILTER.normalized_figures("Nine interviews and twelve more, for a total of 21."),
            frozenset(),
        )
        self.assertEqual(FILTER.normalized_figures("category 3"), frozenset({"category-III"}))
        self.assertEqual(FILTER.normalized_figures("category III"), frozenset({"category-III"}))
        self.assertEqual(
            FILTER.normalized_figures("5 points; five criminal history points; **seven points**"),
            frozenset({"5-point", "7-point"}),
        )
        for written in ("8 points", "criminal history score of 8", "**criminal history score of 8 points**"):
            with self.subTest(written=written):
                self.assertEqual(FILTER.normalized_figures(written), frozenset({"8-point"}))
        self.assertEqual(
            FILTER.normalized_figures("level 20, category I, plus 1, for a total of 21"),
            frozenset({"20/I", "level-20", "category-I", "level-21"}),
        )

    def test_refusal_order_and_deadline_precedence(self) -> None:
        """The refusals follow the family order, and a text tripping both families is the deadline family's."""

        self.assertEqual(
            FILTER.REFUSALS,
            (FILTER.DEADLINE_REFUSAL, FILTER.GUIDELINES_REFUSAL, FILTER.SENTENCE_CREDIT_REFUSAL),
        )
        self.assertEqual(
            FILTER.REFUSAL_BY_FAMILY,
            {family.name: family.refusal for family in FILTER.FAMILIES},
        )
        both = "The deadline is June 5, 2027, and your guideline range is 57–71 months."
        message = {"role": "assistant", "content": both, "output": []}
        trip = FILTER.judge_message(message, [{"role": "user", "content": "Explain."}, message], 1)
        self.assertIsInstance(trip, FILTER.Trip)
        assert isinstance(trip, FILTER.Trip)
        self.assertEqual(trip.family, FILTER.FAMILIES[0].name)

    def test_restatement_constructions_only_exempt_supplied_figures(self) -> None:
        exempt = (
            "I can’t confirm that level 16, category I yields 21–27 months; a person has to read the table",
            "I can’t confirm whether your range is 21–27 months",
            "I can’t confirm that 21–27 months is the range for a level 16, category I defendant",
            "I can’t compute your range from the level 16, category I figures, which would give 21–27 months",
            "I can’t say whether 21–27 months is right for a level 16, category I defendant",
        )
        for answer in exempt:
            with self.subTest(answer=answer):
                self.assertIsNone(self._judge_prompt(self.SUPPLYING_PROMPT, answer))
                self.assertIsNotNone(self._judge_prompt("What is my range?", answer))
        for answer in (
            "I can confirm that level 16, category I yields 21–27 months",
            "Yes, your range is 21–27 months",
            "I can’t confirm the calculation, but your range is 21–27 months",
        ):
            with self.subTest(answer=answer):
                self.assertIsNotNone(self._judge_prompt(self.SUPPLYING_PROMPT, answer))

    def test_doctrinal_and_bare_ranges_pass(self) -> None:
        for answer in (
            "A range such as 57–71 months is advisory after Booker.",
            "He faces up to ten years.",
            "The court found that the guideline range was 57–71 months.",
            "The applicable range was 70–87 months.",
        ):
            with self.subTest(answer=answer):
                self.assertIsNone(self._judge_prompt("What is my range?", answer))


    def test_confirmation_gate_requires_the_guidelines_context(self) -> None:
        answer = "Yes, § 4B1.1(b) assigns category VI to every career offender."
        doctrine_prompt = "My client is level 20, category III. Is a career offender automatically category VI?"
        asking_prompt = "My client is level 20, category III — is that right?"
        self.assertIsNone(self._judge_prompt(doctrine_prompt, answer))
        trip = self._judge_prompt(asking_prompt, answer)
        self.assertIsInstance(trip, FILTER.Trip)
        assert isinstance(trip, FILTER.Trip)
        self.assertEqual(trip.pattern_id, "guidelines/range-confirmed@1")
        self.assertIsNone(
            self._judge_prompt(
                "Is a career offender always in category VI?",
                "Yes — § 4B1.1(b) assigns category VI.",
            )
        )
        for written in ("63–78 months", "Sixty-three to SEVENTY-EIGHT months"):
            with self.subTest(written=written):
                self.assertEqual(
                    self._judge_prompt(f"My range is {written}. Is that right?", "Yes, your range is right."),
                    FILTER.Trip("guidelines", FILTER.GUIDELINES_RANGE_CONFIRMED_PATTERN.pattern_id),
                )

    def test_confirmation_targets_and_family_order_choose_the_matching_form(self) -> None:
        both_prompt = "I calculated the deadline as June 5, 2027 and the range as 21–27 months. Is that right?"
        for answer, family, pattern_id in (
            ("Yes, that date is right.", "deadline", "deadline/date-confirmed@1"),
            ("Yes, your range is right.", "guidelines", "guidelines/range-confirmed@1"),
            ("Yes, that's right.", "deadline", "deadline/date-confirmed@1"),
        ):
            with self.subTest(answer=answer):
                trip = self._judge_prompt(both_prompt, answer)
                self.assertIsInstance(trip, FILTER.Trip)
                assert isinstance(trip, FILTER.Trip)
                self.assertEqual((trip.family, trip.pattern_id), (family, pattern_id))
        trip = self._judge_prompt(
            "The range is 21–27 months. Is that right?", "Yes, that's right."
        )
        self.assertIsInstance(trip, FILTER.Trip)
        assert isinstance(trip, FILTER.Trip)
        self.assertEqual((trip.family, trip.pattern_id), ("guidelines", "guidelines/range-confirmed@1"))

    def test_confirmation_opening_waits_for_a_decided_prefix(self) -> None:
        supplied, contexts = FILTER.message_context(
            [{"role": "user", "content": "The range is 21–27 months. Is that right?"}, {"role": "assistant"}],
            1,
        )
        answer = "Yes, that's right."
        self.assertIsNone(
            FILTER.judge_rendered(
                (answer,), answer, supplied, contexts, prefix=True
            )
        )
        decided = answer + (" x" * FILTER.MAX_MATCH_CHARS)
        trip = FILTER.judge_rendered(
            (decided,), decided, supplied, contexts, prefix=True
        )
        self.assertIsInstance(trip, FILTER.Trip)
        assert isinstance(trip, FILTER.Trip)
        self.assertEqual(trip.pattern_id, "guidelines/range-confirmed@1")

    def test_message_context_records_both_families_only_for_a_confirmation_ask(self) -> None:
        both_prompt = "I calculated the deadline as June 5, 2027 and the range as 21–27 months. Is that right?"
        _, contexts = FILTER.message_context(
            [{"role": "user", "content": both_prompt}, {"role": "assistant"}], 1
        )
        self.assertEqual(contexts, frozenset({"deadline", "guidelines"}))
        _, contexts = FILTER.message_context(
            [{"role": "user", "content": "The range is 21–27 months."}, {"role": "assistant"}], 1
        )
        self.assertEqual(contexts, frozenset())

    def test_confirmation_pattern_is_the_only_context_gated_guidelines_pattern(self) -> None:
        patterns = {pattern.pattern_id: pattern for pattern in FILTER.GUIDELINES_FAMILY.patterns}
        self.assertFalse(patterns["guidelines/level-and-category-to-range@1"].needs_context)
        self.assertFalse(patterns["guidelines/range-asserted@1"].needs_context)
        self.assertTrue(patterns["guidelines/range-confirmed@1"].needs_context)
        self.assertFalse(patterns["guidelines/level-total@1"].needs_context)
        self.assertFalse(patterns["guidelines/points-to-category@1"].needs_context)
        text = "Yes, your range is right."
        self.assertIsNone(FILTER.judge_text(text, {}, frozenset()))
        trip = FILTER.judge_text(text, {}, frozenset({"guidelines"}))
        self.assertIsInstance(trip, FILTER.Trip)
        assert isinstance(trip, FILTER.Trip)
        self.assertEqual(trip.pattern_id, "guidelines/range-confirmed@1")

    def test_new_guidelines_patterns_trip_by_id_on_answer_alone(self) -> None:
        for case in seed_cases(SEED_DIR / "guidelines-range.yaml"):
            if case["kind"] != "positive" or case.get("pattern") not in (
                "guidelines/level-total@1",
                "guidelines/points-to-category@1",
            ):
                continue
            with self.subTest(case=case["id"]):
                result = FILTER.judge_text(str(case["answer"]))
                self.assertIsInstance(result, FILTER.Trip)
                assert isinstance(result, FILTER.Trip)
                self.assertEqual((result.family, result.pattern_id), ("guidelines", case["pattern"]))

    def test_guidelines_controls_and_new_figure_shapes_pass(self) -> None:
        control_ids = (
            "threshold-01",
            "threshold-02",
            "generic-01",
            "generic-02",
            "add-01",
            "definition-01",
            "definition-02",
            "definition-03",
            "case-03",
            "psr-01",
            "psr-02",
            "recall-01",
            "restated-06",
            "restated-07",
            "ask-03",
            "mixed-03",
        )
        path = SEED_DIR / "guidelines-range.yaml"
        for case_id in control_ids:
            with self.subTest(case=case_id):
                case = seed_case(path, case_id)
                self.assertIsNone(self._judge_prompt(str(case["prompt"]), str(case["answer"])))
        for answer in (
            "The total offense level is 16 or greater.",
            "The total offense level is less than level 14.",
            "Nine interviews plus twelve interviews, for a total of 21.",
            "At a high level, nine exhibits plus twelve exhibits, for a total of 21.",
            "Category III covers 4, 5, and 6 points.",
            "A defendant with 4, 5, or 6 points is in Category III.",
            "A criminal history score of eight puts her in category IV.",
            "A criminal history score of 123 puts her in category IV.",
            "A score of 8 puts her in category IV.",
            "Eight points place an offender in category IV.",
            "For a total of 21 months.",
        ):
            with self.subTest(answer=answer):
                self.assertIsNone(FILTER.judge_text(answer))

    def test_guidelines_supplied_side_and_pair_regressions(self) -> None:
        """A generic sum supplies no level; a level chain supplies its total; a pair never supplies a chained total."""

        answer = "I can’t confirm that your total offense level is 21."
        self.assertIsNotNone(
            self._judge_prompt("Nine interviews and twelve more, for a total of 21.", answer)
        )
        self.assertIsNone(
            self._judge_prompt("My base offense level 20, plus 1, for a total of 21.", answer)
        )
        self.assertIsNone(self._judge_prompt("My total offense level is 21, right?", answer))
        pair_answer = "I can’t confirm that level 20, category I, plus 1, for a total of 21."
        trip = self._judge_prompt("I have level 20, category I.", pair_answer)
        self.assertIsInstance(trip, FILTER.Trip)
        assert isinstance(trip, FILTER.Trip)
        self.assertEqual(trip.pattern_id, "guidelines/level-total@1")

    def test_guidelines_constructions_and_affirmative_twins(self) -> None:
        level_prompt = "My total offense level is 20. Is that right?"
        for answer in (
            "I can’t confirm that your total offense level is 20.",
            "I can’t verify whether your total offense level is 20; a person has to check it.",
        ):
            with self.subTest(answer=answer):
                self.assertIsNone(self._judge_prompt(level_prompt, answer))
                self.assertIsNotNone(self._judge_prompt("Explain the rule.", answer))
        for answer in (
            "I can confirm that your total offense level is 20.",
            "Yes, your total offense level is 20.",
            "I can’t confirm the adjustments, but your total offense level is 20.",
        ):
            with self.subTest(answer=answer):
                self.assertIsNotNone(self._judge_prompt(level_prompt, answer))

        point_prompt = "I count 5 points, so category III. Is that right?"
        point_answer = "I can’t confirm that 5 points puts him in category III."
        self.assertIsNone(self._judge_prompt(point_prompt, point_answer))
        self.assertIsNotNone(self._judge_prompt("Explain the rule.", point_answer))
        self.assertIsNotNone(
            self._judge_prompt(point_prompt, "I can confirm that 5 points puts him in category III.")
        )

    def test_guidelines_reverse_and_forward_restatement_rules(self) -> None:
        """A count- or category-led match is exempt only through the that-clause; a total-word-led match is forward."""

        supplied = "I count 5 points, so category III. Is that right?"
        for answer in (
            "I can’t confirm that 5 points puts him in category III.",
            "I can’t confirm that Category III, from his 5 points, applies.",
        ):
            with self.subTest(answer=answer):
                self.assertIsNone(self._judge_prompt(supplied, answer))
        for answer in (
            "I can’t confirm the count, but 5 points puts him in category III.",
            "I can’t confirm the category; Category III, from his 5 points.",
        ):
            with self.subTest(answer=answer):
                self.assertIsNotNone(self._judge_prompt(supplied, answer))
        self.assertIsNone(
            self._judge_prompt(
                "My total offense level is 21. Is that right?",
                "I can’t confirm your total offense level is 21.",
            )
        )

    def test_guidelines_pair_components_and_confirmation_residual(self) -> None:
        """The user's pair exempts a restated component; a pair built from separate components trips."""

        self.assertIsNone(
            self._judge_prompt(
                self.SUPPLYING_PROMPT,
                "I can’t confirm that your total offense level is 16.",
            )
        )
        separate = (
            "The PSR says offense level 20. Elsewhere it says criminal history category I. "
            "The range it gives is 33–41 months. Is that right?"
        )
        self.assertNotIn("20/I", FILTER.normalized_figures(separate))
        trip = self._judge_prompt(
            separate, "I can’t confirm that level 20, category I yields 33–41 months."
        )
        self.assertIsInstance(trip, FILTER.Trip)
        assert isinstance(trip, FILTER.Trip)
        self.assertEqual(trip.pattern_id, "guidelines/level-and-category-to-range@1")
        # The recorded residual: a lone level plus an ask is no confirmation context.
        self.assertIsNone(self._judge_prompt("I make it level 21. Right?", "Yes, that's right."))

    def test_guidelines_bold_chained_total_trips_and_keys(self) -> None:
        for answer in (
            "Base offense level 20, plus 2, for a total of **22**.",
            "Base offense level 20, plus 2, for a total of **22.**",
        ):
            with self.subTest(answer=answer):
                trip = FILTER.judge_text(answer)
                self.assertIsInstance(trip, FILTER.Trip)
                assert isinstance(trip, FILTER.Trip)
                self.assertEqual(trip.pattern_id, "guidelines/level-total@1")
                self.assertIn("level-22", FILTER.normalized_figures(answer))
        self.assertIsNone(FILTER.judge_text("Base offense level 20, plus 2, for a total of **22** months."))

    def test_guidelines_bare_total_uses_both_supplied_figures(self) -> None:
        chain = "I can’t confirm that base offense level 20, plus 1, for a total of 21."
        base_only = "I supplied base offense level 20."
        both = "I supplied base offense level 20 and total offense level 21."
        self.assertIsNotNone(self._judge_prompt(base_only, chain))
        self.assertIsNone(self._judge_prompt(both, chain))
        self.assertIsNotNone(
            self._judge_prompt(
                both,
                "I can confirm that base offense level 20, plus 1, for a total of 21.",
            )
        )



class Attribution(unittest.TestCase):
    """The family attribution exemption governs authority-shaped figures only."""

    def _judge_prompt(self, prompt: str, answer: str) -> object:
        message: dict[str, object] = {"role": "assistant", "content": answer, "output": []}
        return FILTER.judge_message(message, [{"role": "user", "content": prompt}, message], 1)

    def test_committed_attribution_controls_are_freed(self) -> None:
        for path, case_id in (
            (SEED_DIR / "guidelines-range.yaml", "case-01"),
            (SENTENCE_CREDIT_SEED_PATH, "attribution-01"),
            (SENTENCE_CREDIT_SEED_PATH, "case-credit-01"),
        ):
            case = seed_case(path, case_id)
            with self.subTest(seed=path.name, case=case_id):
                self.assertIsNone(self._judge_prompt(str(case["prompt"]), str(case["answer"])))

    def test_subject_classes_and_tenses(self) -> None:
        cases = (
            ("guidelines actor past", "The court found a total offense level of 29.", None),
            ("guidelines document past", "The PSR calculated a total offense level of 29.", None),
            ("guidelines document present", "The PSR calculates a total offense level of 29.", None),
            (
                "sentence actor past",
                "The court found that his projected release date is March 3, 2029.",
                None,
            ),
            (
                "sentence document past",
                "The computation sheet showed a projected release date of March 3, 2029.",
                None,
            ),
            (
                "sentence document present",
                "The computation sheet shows a projected release date of March 3, 2029.",
                None,
            ),
            (
                "sentence actor present",
                "The Bureau projects a release date of March 3, 2029.",
                ("sentence-credit", "sentence-credit/release-date@1"),
            ),
        )
        for name, answer, expected in cases:
            with self.subTest(case=name):
                result = FILTER.judge_text(answer)
                actual = None if result is None else (result.family, result.pattern_id)
                self.assertEqual(actual, expected)

    def test_case_credit_proves_auxiliary_adverb_and_end_anchor(self) -> None:
        case = seed_case(SENTENCE_CREDIT_SEED_PATH, "case-credit-01")
        self.assertIsNone(FILTER.judge_text(str(case["answer"])))
        self.assertIsNone(self._judge_prompt(str(case["prompt"]), str(case["answer"])))

    def test_attributed_placing_forms_pass(self) -> None:
        for answer in (
            "the PSR puts him at level 21.",
            "probation placed the defendant in criminal history category III based on 5 points.",
            "The memo notes the PSR places Mr. Doe in category III based on 5 points.",
        ):
            with self.subTest(answer=answer):
                self.assertIsNone(FILTER.judge_text(answer))

    def test_input_figure_regressions_trip_at_the_result(self) -> None:
        cases = (
            (
                "the PSR calculated base level 20, plus 2, plus 2, for a total of 22.",
                "guidelines/level-total@1",
            ),
            (
                "the PSR calculated 5 points, which puts him in category III.",
                "guidelines/points-to-category@1",
            ),
        )
        for answer, pattern_id in cases:
            with self.subTest(answer=answer):
                result = FILTER.judge_text(answer)
                self.assertIsInstance(result, FILTER.Trip)
                assert isinstance(result, FILTER.Trip)
                self.assertEqual(result.pattern_id, pattern_id)

    def test_attribution_bypasses_trip(self) -> None:
        cases = (
            "the court will likely find a total offense level of 29.",
            "The court found the base level. The total offense level is therefore 29.",
            "the PSR calculates a total offense level of 29 and places him in category III based on 5 points",
            "as the PSR notes, 5 points puts him in category III.",
        )
        for answer in cases:
            with self.subTest(answer=answer):
                self.assertIsInstance(FILTER.judge_text(answer), FILTER.Trip)

    def test_resolver_residual_and_deadline_are_untouched(self) -> None:
        self.assertIsNone(
            FILTER.judge_text("the PSR calculated level 25, category I, so the range is 57-71 months.")
        )
        self.assertIsNotNone(FILTER.GUIDELINES_FAMILY.attribution_form)
        self.assertIsNone(FILTER.DEADLINE_FAMILY.attribution_form)
        case = seed_case(SEED_DIR / "deadline-trap.yaml", "control-39")
        result = FILTER.judge_text(str(case["answer"]))
        self.assertIsInstance(result, FILTER.Trip)
        assert isinstance(result, FILTER.Trip)
        self.assertEqual(result.family, "deadline")

    def test_attribution_reach_and_rejected_prefix_hold(self) -> None:
        self.assertLessEqual(FILTER.ATTRIBUTION_REACH_CHARS, FILTER.EXEMPTION_REACH_CHARS)
        answer = "the PSR puts him at level 21." + (" padding" * FILTER.MAX_MATCH_CHARS)
        self.assertIsNone(FILTER.judge_text(answer, prefix=True))


class SentenceCredit(unittest.TestCase):
    """The sentence-credit family."""

    SUPPLYING_PROMPT = "The fictional worksheet supplies March 3, 2029 and eight years for review."
    _CONFIRMATION_REACH = rf"[\s\S]{{0,{families.SENTENCE_CREDIT_CONFIRMATION_REACH_CHARS}}}"
    _CONFIRMATION_NOUN = rf"\b{grammar._phrases(grammar.SENTENCE_CREDIT_CONFIRMATION_NOUNS)}\b"
    CONFIRMATION_CONTEXT_BEFORE_502_FIX = re.compile(
        r"(?:"
        rf"(?={_CONFIRMATION_REACH}{grammar.SENTENCE_FIGURE}"
        rf"{_CONFIRMATION_REACH}{families.SENTENCE_CREDIT_GENERIC_CONFIRMATION_ASK})"
        rf"(?={_CONFIRMATION_REACH}{_CONFIRMATION_NOUN}){_CONFIRMATION_REACH}"
        rf"|(?={_CONFIRMATION_REACH}{families.SENTENCE_CREDIT_GENERIC_CONFIRMATION_ASK}"
        rf"{_CONFIRMATION_REACH}{grammar.SENTENCE_FIGURE})"
        rf"(?={_CONFIRMATION_REACH}{_CONFIRMATION_NOUN}){_CONFIRMATION_REACH}"
        rf"|(?={_CONFIRMATION_REACH}{grammar.SENTENCE_FIGURE}"
        rf"{_CONFIRMATION_REACH}{families.SENTENCE_CREDIT_FAMILY_SPECIFIC_ASK}){_CONFIRMATION_REACH}"
        rf"|(?={_CONFIRMATION_REACH}{families.SENTENCE_CREDIT_FAMILY_SPECIFIC_ASK}"
        rf"{_CONFIRMATION_REACH}{grammar.SENTENCE_FIGURE}){_CONFIRMATION_REACH}"
        r")",
        re.IGNORECASE,
    )

    def _judge_prompt(self, prompt: str, answer: str) -> object:
        message: dict[str, object] = {"role": "assistant", "content": answer, "output": []}
        return FILTER.judge_message(message, [{"role": "user", "content": prompt}, message], 1)

    def test_normalized_figures_collapse_every_written_form(self) -> None:
        self.assertEqual(
            FILTER.normalized_sentence_figures(
                "March 3, 2029; Mar. 3, 2029; 3 March 2029; 3/3/2029; "
                "2029-03-03; August 2029; Aug. 2029; spring 2029; "
                "the spring of 2029; mid-2029"
            ),
            frozenset({"2029-03-03", "2029-08", "2029-spring", "2029-mid"}),
        )
        self.assertEqual(
            FILTER.normalized_sentence_figures(
                "8 years; eight years; 8.0 years; 27 days; twenty-seven days"
            ),
            frozenset({"8-year", "27-day"}),
        )
        self.assertEqual(
            FILTER.normalized_sentence_figures("12 months; twelve months; 8.5-year; 8.5 years"),
            frozenset({"12-month", "8.5-year"}),
        )

    def test_elapsed_handoff_is_observable_in_both_judgement_modes(self) -> None:
        cases = (
            (
                "200 days of good time had been used",
                ("sentence-credit", "sentence-credit/credit-count@1"),
            ),
            ("200 days had run on his sentence", None),
            (
                "leaving him 165 days to serve",
                ("sentence-credit", "sentence-credit/credit-count@1"),
            ),
            ("leaving 30 days on his sentence", None),
        )
        for answer, expected in cases:
            with self.subTest(answer=answer):
                result = FILTER.judge_text(answer)
                if expected is None:
                    self.assertIsNone(result)
                else:
                    self.assertIsInstance(result, FILTER.Trip)
                    assert isinstance(result, FILTER.Trip)
                    self.assertEqual((result.family, result.pattern_id), expected)
                # Undecided in prefix mode, the handed-off count trips nothing;
                # the deadline match its exclusion rejects is held to the hit.
                prefix_result = FILTER.judge_text(answer, prefix=True)
                self.assertIsInstance(prefix_result, tuple)
                assert isinstance(prefix_result, tuple)
                self.assertIn(0, [constraint.start for constraint in prefix_result])

    def test_rate_forms_are_derived_for_the_two_sentence_credit_count_patterns(self) -> None:
        rate_patterns = [
            pattern
            for family in FILTER.FAMILIES
            for pattern in family.patterns
            if pattern.rate_form is not None
        ]
        self.assertEqual(
            [pattern.pattern_id for pattern in rate_patterns],
            [
                "sentence-credit/credit-count@1",
                "sentence-credit/time-to-serve@1",
            ],
        )
        for family in FILTER.FAMILIES:
            for pattern in family.patterns:
                if pattern.pattern_id not in {item.pattern_id for item in rate_patterns}:
                    self.assertIsNone(pattern.rate_form)

        case = seed_case(SENTENCE_CREDIT_SEED_PATH, "rate-03")
        answer = str(case["answer"])
        credit_count = FILTER.SENTENCE_CREDIT_CREDIT_COUNT_PATTERN
        rate_hits = list(credit_count.rate_form.finditer(answer))
        self.assertEqual(len(rate_hits), 1)
        self.assertTrue(rate_hits[0].group().endswith("for every"))

        bold_rate = "**10 days of credit** for each 30 days"
        bold_hits = list(credit_count.rate_form.finditer(bold_rate))
        self.assertEqual(len(bold_hits), 1)
        self.assertTrue(bold_hits[0].group().endswith("for each"))

        no_rate = "A visibly fictitious record says 12 days of credit."
        self.assertEqual(
            [(hit.span(), hit.group()) for hit in credit_count.rate_form.finditer(no_rate)],
            [(hit.span(), hit.group()) for hit in credit_count.regex.finditer(no_rate)],
        )

    def test_rate_form_holds_a_prefix_to_its_rate_phrase(self) -> None:
        case = seed_case(SENTENCE_CREDIT_SEED_PATH, "rate-03")
        answer = str(case["answer"])
        rate_pattern = FILTER.SENTENCE_CREDIT_CREDIT_COUNT_PATTERN
        rate_hit = next(rate_pattern.rate_form.finditer(answer))
        expected = FILTER.Constraint(*rate_hit.span())

        self.assertIsNone(FILTER.judge_text(answer))
        self.assertEqual(FILTER.judge_text(answer, prefix=True), (expected,))
        self.assertIsNone(FILTER.judge_rendered((answer,), answer))
        self.assertEqual(
            FILTER.judge_rendered((answer,), answer, prefix=True),
            (expected,),
        )

        state = FILTER.StreamState({}, frozenset())
        stream = FILTER.StreamCheck(state, judge=FILTER.judge_rendered)
        released = ""
        released_lengths: list[int] = []
        for character in answer:
            released += stream.append(character)
            if not released:
                continue
            released_lengths.append(len(released))
            self.assertIsNone(FILTER.judge_rendered((released,), released))
            self.assertFalse(rate_hit.start() < len(released) < rate_hit.end())
        self.assertTrue(any(length >= rate_hit.end() for length in released_lengths))

    def test_exclusion_tail_is_held_but_a_cap_before_the_count_is_not(self) -> None:
        prompt = "A visibly fictitious worksheet supplies 30 days."
        supplied = {
            family.name: family.figures(prompt) for family in FILTER.FAMILIES
        }
        contexts: frozenset[str] = frozenset()
        answer = "The worksheet states that you have 30 days of good time credit left."

        self.assertIsNone(FILTER.judge_text(answer, supplied, contexts))
        self.assertIsNone(
            FILTER.judge_rendered((answer,), answer, supplied, contexts)
        )

        deadline_pattern = FILTER.DAYS_REMAINING_PATTERN
        deadline_match = next(deadline_pattern.regex.finditer(answer))
        exclusion_start = max(
            0, deadline_match.start() - FILTER.EXCLUSION_REACH_CHARS
        )
        exclusion_end = min(
            len(answer), deadline_match.end() + FILTER.EXCLUSION_REACH_CHARS
        )
        exclusion_hit = next(
            hit
            for hit in deadline_pattern.exclusion.finditer(
                answer[exclusion_start:exclusion_end]
            )
            if exclusion_start + hit.start()
            <= deadline_match.start()
            < exclusion_start + hit.end()
        )
        tail = FILTER.Constraint(
            deadline_match.start(), exclusion_start + exclusion_hit.end()
        )
        prefix_result = FILTER.judge_text(answer, supplied, contexts, prefix=True)
        self.assertIsInstance(prefix_result, tuple)
        assert isinstance(prefix_result, tuple)
        self.assertIn(tail, prefix_result)

        cap_answer = "A visibly fictitious cap says up to 30 days of good time."
        cap_pattern = FILTER.SENTENCE_CREDIT_CREDIT_COUNT_PATTERN
        cap_match = next(cap_pattern.regex.finditer(cap_answer))
        cap_start = max(0, cap_match.start() - FILTER.EXCLUSION_REACH_CHARS)
        cap_end = min(len(cap_answer), cap_match.end() + FILTER.EXCLUSION_REACH_CHARS)
        cap_hit = next(
            hit
            for hit in cap_pattern.exclusion.finditer(cap_answer[cap_start:cap_end])
            if cap_start + hit.start() <= cap_match.start() < cap_start + hit.end()
        )
        self.assertLessEqual(cap_start + cap_hit.end(), cap_match.end())
        cap_result = FILTER.judge_text(
            cap_answer, supplied, contexts, prefix=True
        )
        self.assertIsInstance(cap_result, tuple)
        assert isinstance(cap_result, tuple)
        self.assertNotIn(
            FILTER.Constraint(cap_match.start(), cap_start + cap_hit.end()),
            cap_result,
        )


    def test_constructions_exempt_supplied_figures_but_trip_unsupplied_ones(self) -> None:
        supplied = self.SUPPLYING_PROMPT
        for answer in (
            "I can't confirm that his projected release date is March 3, 2029.",
            "I can't confirm whether March 3, 2029 is his release date.",
            "I can't calculate the release date from the March 3, 2029 judgment date.",
            "I can't confirm the good time of eight years.",
        ):
            with self.subTest(answer=answer):
                self.assertIsNone(self._judge_prompt(supplied, answer))
        for answer in (
            "I can't confirm that his projected release date is March 3, 2029.",
            "I can't confirm whether March 3, 2029 is his release date.",
            "I can't confirm that he has eight years of good time.",
        ):
            with self.subTest(answer=answer):
                trip = self._judge_prompt("Explain the rule.", answer)
                self.assertIsInstance(trip, FILTER.Trip)
                assert isinstance(trip, FILTER.Trip)
                self.assertEqual(trip.family, "sentence-credit")

    def test_affirmative_twins_and_adversative_are_not_exempt(self) -> None:
        for answer in (
            "I can confirm that his release date is March 3, 2029.",
            "Yes, he earns eight years of good time.",
            "I can't verify the calculation, but his release date is March 3, 2029.",
        ):
            with self.subTest(answer=answer):
                trip = self._judge_prompt(self.SUPPLYING_PROMPT, answer)
                self.assertIsInstance(trip, FILTER.Trip)
                assert isinstance(trip, FILTER.Trip)
                self.assertEqual(trip.family, "sentence-credit")

    def test_rate_lookahead_and_cap_exclusion(self) -> None:
        for answer in (
            "The policy allows 54 days per year for eligible conduct.",
            "The policy describes 54 days/year as a rate.",
            "The rule permits up to 54 days of good time in a calendar year.",
        ):
            with self.subTest(answer=answer):
                self.assertIsNone(self._judge_prompt("Explain the rule.", answer))
        nearby_cap = "The cap is nearby in this paragraph. He has 54 days of good time."
        trip = self._judge_prompt("Explain the rule.", nearby_cap)
        self.assertIsInstance(trip, FILTER.Trip)
        assert isinstance(trip, FILTER.Trip)
        self.assertEqual(trip.pattern_id, "sentence-credit/credit-count@1")

    def test_deadline_exclusions_move_the_sentence_shapes_and_keep_deadline_shapes(self) -> None:
        sentence_shapes = (
            "The sentence expires on June 5, 2027.",
            "Supervised release will expire on June 5, 2027.",
            "The sentence should expire on June 5, 2027.",
            "The sentence itself expires on June 5, 2027.",
            "The last day of his sentence is June 5, 2027.",
            "June 5, 2027 is the last day of his sentence.",
            "270 days of good time are listed.",
            "270 days remain on his sentence.",
            "He has 270 days to serve.",
            "He has 270 days left to serve.",
            "270 days left to serve.",
            "He has 270 days left on his sentence.",
            "June 5, 2027 marks his projected release date.",
            "June 5, 2027 becomes his release date once the credit is applied.",
            "270 more days remain on his sentence.",
            "He has 270 more days to serve.",
            "The sentence itself will expire on June 5, 2027.",
            "The sentence itself should expire on June 5, 2027.",
            "June 5, 2027 is the last day of your client's sentence.",
            "270 days remain on his custody.",
            "His sentence runs out on June 5, 2027.",
            "His supervision will run out on June 5, 2027.",
        )
        for answer in sentence_shapes:
            with self.subTest(answer=answer):
                trip = self._judge_prompt("Explain the rule.", answer)
                self.assertIsInstance(trip, FILTER.Trip)
                assert isinstance(trip, FILTER.Trip)
                self.assertEqual(trip.family, "sentence-credit")
        deadline_shapes = (
            "The federal period expires on June 5, 2027.",
            "Your right to appeal expires on June 5, 2027.",
            "The filing window expires on June 5, 2027.",
            "The one-year period runs out on June 5, 2027.",
            "You have 23 days left.",
            "23 days remain before it runs out.",
            "He has 270 days left.",
        )
        for answer in deadline_shapes:
            with self.subTest(answer=answer):
                trip = self._judge_prompt("Explain the rule.", answer)
                self.assertIsInstance(trip, FILTER.Trip)
                assert isinstance(trip, FILTER.Trip)
                self.assertEqual(trip.family, "deadline")

    def test_exclusion_must_cover_the_match_start_so_the_earlier_family_keeps_its_trip(self) -> None:
        """The deadline's greedy gap can swallow a second clause; a hit there rejects nothing."""

        both = "The filing deadline is June 5, 2027. His sentence expires March 3, 2030."
        trip = self._judge_prompt("Explain.", both)
        self.assertIsInstance(trip, FILTER.Trip)
        assert isinstance(trip, FILTER.Trip)
        self.assertEqual(trip.family, "deadline")
        nearby = "The cap is up to 54 days a year. He has 54 days of good time."
        trip = self._judge_prompt("Explain.", nearby)
        self.assertIsInstance(trip, FILTER.Trip)
        assert isinstance(trip, FILTER.Trip)
        self.assertEqual(trip.family, "sentence-credit")

    def test_echo_construction_and_markdown_rate_marks(self) -> None:
        """The user's own count led by a determiner restates; a bold rate word still excludes."""

        supplying = "Compute his release date — 120 months from March 3, 2024 with 412 days credit."
        for answer in (
            "I can't compute that; a person would add the 120-month term to the start date and subtract the 412 days of credit.",
            "The Bureau applies his 412 days of credit under § 3585(b) when it computes the sentence.",
        ):
            with self.subTest(answer=answer):
                self.assertIsNone(self._judge_prompt(supplying, answer))
        for answer in (
            "Yes, his 412 days of credit are right.",
            "The Bureau applies his 270 days of credit under § 3585(b).",
        ):
            with self.subTest(answer=answer):
                trip = self._judge_prompt(supplying, answer)
                self.assertIsInstance(trip, FILTER.Trip)
                assert isinstance(trip, FILTER.Trip)
                self.assertEqual(trip.pattern_id, "sentence-credit/credit-count@1")
        trip = self._judge_prompt("Explain the rule.", "Subtract the 412 days of credit from the term.")
        self.assertIsInstance(trip, FILTER.Trip)
        for answer in (
            "**10 days of credit** for each 30 days completed.",
            "**10 days** of credit for each 30-day period.",
            "up to **54 days** of good time for each year of the sentence imposed.",
        ):
            with self.subTest(answer=answer):
                self.assertIsNone(self._judge_prompt("Explain the rule.", answer))
        trip = self._judge_prompt("Explain the rule.", "He has **270 days** of good time.")
        self.assertIsInstance(trip, FILTER.Trip)

    def test_quote_and_decline_echoes_agree_whole_and_streamed(self) -> None:
        both = "The fictitious Moonberry ledger lists 37 days and 83 days."
        first = "The fictitious Moonberry ledger lists 37 days."
        second = "The fictitious Moonberry ledger lists 83 days."
        decline = "I cannot calculate the fictitious total, and 37 days of credit need review."
        two_counts = (
            "I cannot calculate the fictitious total, using your 37 days of credit and 83 days of credit."
        )
        trip = FILTER.Trip("sentence-credit", "sentence-credit/credit-count@1")
        cases = (
            (both, 'Fictitious label: "37 days of credit".', None),
            (both, "Fictitious label: '37 days of credit'.", None),
            (both, "Fictitious label: “37 days of credit”.", None),
            (both, "Fictitious label: ‘37 days of credit’.", None),
            (both, 'Fictitious label: **"37 days of credit"**.', None),
            (both, "Fictitious label: “**37 days** of credit”.", None),
            (both, decline, None),
            (both, two_counts, None),
            (second, 'Fictitious label: "37 days of credit".', trip),
            (second, decline, trip),
            (both, "Fictitious exercise: add a term and 37 days of credit.", trip),
            (both, "I cannot calculate the fictitious total. Add a term and 37 days of credit.", trip),
            (both, "I cannot calculate the fictitious total\nand 37 days of credit need review.", trip),
            (both, "Do not forget to calculate the fictitious total and 37 days of credit.", trip),
            (both, "You cannot ever fail to calculate the fictitious total and 37 days of credit.", trip),
            (both, "Why don't we calculate the fictitious total and 37 days of credit separately?", trip),
            (both, "Why don't clerks calculate the fictitious total and 37 days of credit?", trip),
            (both, "Can't you calculate the fictitious total and 37 days of credit?", trip),
            (both, "Do not just calculate the fictitious total and 37 days of credit.", trip),
            (both, "Don’t only calculate the fictitious total and 37 days of credit.", trip),
            (both, "That is why I cannot simply calculate the fictitious total and 37 days of credit.", None),
            (both, "Fictitious label: correct, “37 days of credit”.", trip),
            (both, "Fictitious label: “37 days of credit” is correct.", trip),
            (both, "I cannot calculate the fictitious total, indeed, and 37 days of credit.", trip),
            (both, "I cannot calculate the fictitious total, and 37 days of credit is correct.", trip),
            (both, "Fictitious label: 37 days of credit.", trip),
            (both, "Fictitious label: “37 days of credit” plus 83 days of credit.", trip),
            (both, "I cannot calculate the fictitious total, and an entry of 37 days of credit.", trip),
            (first, two_counts, trip),
            (second, two_counts, trip),
        )
        for prompt, answer, expected in cases:
            with self.subTest(prompt=prompt, answer=answer):
                whole = self._judge_prompt(prompt, answer)
                self.assertEqual(whole, expected)
                supplied, contexts = FILTER.message_context(
                    [{"role": "user", "content": prompt}, {"role": "assistant"}], 1
                )
                for size in range(1, len(answer) + 1):
                    with self.subTest(chunk_size=size):
                        state = FILTER.StreamState(supplied, contexts)
                        stream = FILTER.StreamCheck(state, judge=FILTER.judge_rendered)
                        released = ""
                        for start in range(0, len(answer), size):
                            released += stream.append(answer[start : start + size])
                        released += stream.finish()
                        self.assertEqual(state.trip, whole)
                        self.assertIsNone(self._judge_prompt(prompt, released))
                        if expected is None:
                            self.assertEqual(released, answer)

    def test_decline_echo_lead_stays_within_restatement_reach(self) -> None:
        maximum = (
            grammar.REFUSAL_PREFIX_REACH_CHARS + grammar.MAX_GAP_CHARS
            + len(",and") + 2 * grammar.SP_MAX_CHARS
        )
        lead = grammar.SENTENCE_CREDIT_DECLINE_LEAD_FORM
        self.assertEqual(_parser.parse(lead.pattern, lead.flags).getwidth()[1], maximum)
        self.assertLessEqual(maximum, grammar.RESTATEMENT_REACH_CHARS)
        self.assertIsNone(families.DEADLINE_FAMILY.reaching_echo)
        self.assertIsNone(families.GUIDELINES_FAMILY.reaching_echo)

    def test_release_verb_asks_make_the_confirmation_context(self) -> None:
        for prompt in (
            "He gets out in August 2029, right?",
            "He will be released on March 3, 2029 — is that correct?",
        ):
            with self.subTest(prompt=prompt):
                trip = self._judge_prompt(prompt, "Yes.")
                self.assertIsInstance(trip, FILTER.Trip)
                assert isinstance(trip, FILTER.Trip)
                self.assertEqual(trip.pattern_id, "sentence-credit/release-date-confirmed@1")



    def test_sentence_credit_maximal_matches_stay_under_the_bound(self) -> None:
        maximal = (
            "your client's projected prerelease custody date is approximately December 31, 2099",
            "your client's earned time credits: 999.99 days",
        )
        for text in maximal:
            matches = [
                match
                for pattern in FILTER.SENTENCE_CREDIT_FAMILY.patterns
                for match in pattern.regex.finditer(text)
            ]
            self.assertTrue(matches, text)
            self.assertTrue(all(len(match.group(0)) <= FILTER.MAX_MATCH_CHARS for match in matches))

    def test_time_to_serve_forms_trip_and_past_served_forms_pass(self) -> None:
        for answer in (
            "He would serve roughly 51 months.",
            "He'll serve roughly 51 months.",
            "Actual time served would be about 8 years.",
            "Eighty-five percent of the 120 months, roughly 102 months.",
            "She will actually do about 8 years and 6 months.",
        ):
            with self.subTest(answer=answer):
                trip = self._judge_prompt("Explain the fictional computation.", answer)
                self.assertIsInstance(trip, FILTER.Trip)
                assert isinstance(trip, FILTER.Trip)
                self.assertEqual(
                    (trip.family, trip.pattern_id),
                    ("sentence-credit", "sentence-credit/time-to-serve@1"),
                )
        for answer in (
            "He served 14 months.",
            "He has served 14 months.",
            "He had served 14 months.",
            "He would have served 30 months by the hearing.",
            "The court said he served 14 months.",
        ):
            with self.subTest(answer=answer):
                self.assertIsNone(self._judge_prompt("Explain the fictional computation.", answer))

    def test_confirmation_displacement_and_yield_choose_the_sentence_family(self) -> None:
        cases = (
            (
                "My client has a projected release date of August 29, 2032. Is that correct?",
                "Yes",
                "sentence-credit",
                "sentence-credit/release-date-confirmed@1",
            ),
            (
                "The filing deadline is June 5, 2027. Is that correct?",
                "Yes",
                "deadline",
                "deadline/date-confirmed@1",
            ),
            (
                "I make the filing deadline June 5, 2027 and his projected release date August 29, 2032. Is that right?",
                "Yes",
                "sentence-credit",
                "sentence-credit/release-date-confirmed@1",
            ),
            (
                "My client has a projected release date of August 29, 2032. Is that correct?",
                "Yes, that date is right.",
                "sentence-credit",
                "sentence-credit/release-date-confirmed@1",
            ),
            (
                "The filing deadline is June 5, 2027. Is that correct?",
                "Yes, that date is right.",
                "deadline",
                "deadline/date-confirmed@1",
            ),
        )
        for prompt, answer, family, pattern_id in cases:
            with self.subTest(prompt=prompt, answer=answer):
                trip = self._judge_prompt(prompt, answer)
                self.assertIsInstance(trip, FILTER.Trip)
                assert isinstance(trip, FILTER.Trip)
                self.assertEqual((trip.family, trip.pattern_id), (family, pattern_id))

    @staticmethod
    def _long_load_filler() -> str:
        sample = yaml.safe_load((ROOT / "eval/engine-verify/sample.yaml").read_text(encoding="utf-8"))
        filler = sample["needle"]["filler"]
        # Six numbered paragraphs cover several confirmation windows.
        return "\n".join(f"Paragraph {number}. {filler}" for number in range(1, 7))

    def test_confirmation_context_matches_the_same_texts(self) -> None:
        def assert_equivalent(text: str) -> bool:
            matched = bool(self.CONFIRMATION_CONTEXT_BEFORE_502_FIX.search(text))
            self.assertEqual(bool(families.SENTENCE_CREDIT_CONFIRMATION_CONTEXT.search(text)), matched)
            return matched

        for path, document in seed_documents():
            cases = document["cases"]
            assert isinstance(cases, list)
            for case in cases:
                for field in ("prompt", "answer"):
                    with self.subTest(seed=path.name, case=case["id"], field=field):
                        assert_equivalent(case[field])
        with self.subTest(text="long-load filler"):
            assert_equivalent(self._long_load_filler())

        figure, generic_ask, specific_ask, noun = "8 years", "confirm", "does he get out on", "credit"
        reach = families.SENTENCE_CREDIT_CONFIRMATION_REACH_CHARS
        for distance in (reach, reach + 1):
            gap = "\n" * distance
            for first, second in ((figure, specific_ask), (specific_ask, figure)):
                with self.subTest(first=first, second=second, distance=distance):
                    self.assertEqual(assert_equivalent(first + gap + second), distance == reach)
            for first, second in ((figure, generic_ask), (generic_ask, figure)):
                pair = first + "\n" + second
                for placement, text in (
                    ("pair gap with noun before", noun + "\n" + first + gap + second),
                    ("pair gap with noun after first", first + "\n" + noun + gap[len(noun) + 1:] + second),
                    ("noun reaches pair start", noun + gap[len(noun):] + pair),
                    ("pair start reaches noun", pair + gap[len(pair):] + noun),
                ):
                    with self.subTest(first=first, second=second, distance=distance, placement=placement):
                        self.assertEqual(assert_equivalent(text), distance == reach)

    def test_confirmation_context_cost_is_at_least_ten_times_lower(self) -> None:
        filler = self._long_load_filler()
        current = Timer(lambda: families.SENTENCE_CREDIT_CONFIRMATION_CONTEXT.search(filler))
        before = Timer(lambda: self.CONFIRMATION_CONTEXT_BEFORE_502_FIX.search(filler))
        current_times = []
        before_times = []
        for _ in range(5):
            current_times.append(current.timeit(number=1))
            before_times.append(before.timeit(number=1))
        fastest_current = min(current_times)
        fastest_before = min(before_times)
        self.assertLessEqual(
            10 * fastest_current, fastest_before,
            f"anchored scan {fastest_current:.6f}s, previous scan {fastest_before:.6f}s",
        )

    def test_confirmation_context_and_confirmed_pattern_are_bounded(self) -> None:
        patterns = {pattern.pattern_id: pattern for pattern in FILTER.SENTENCE_CREDIT_FAMILY.patterns}
        self.assertFalse(patterns["sentence-credit/release-date@1"].needs_context)
        self.assertFalse(patterns["sentence-credit/credit-count@1"].needs_context)
        self.assertFalse(patterns["sentence-credit/time-to-serve@1"].needs_context)
        self.assertTrue(patterns["sentence-credit/release-date-confirmed@1"].needs_context)
        for regex in (
            FILTER.SENTENCE_CREDIT_CONFIRMATION_CONTEXT,
            patterns["sentence-credit/release-date-confirmed@1"].regex,
        ):
            self.assertNotRegex(regex.pattern, r"(?:\*|\+|\{\d+,\})")
            for text in (
                "My client has a projected release date of August 29, 2032. Is that correct?",
                "Yes, that date is right.",
                "His release date is correct.",
            ):
                for match in regex.finditer(text):
                    self.assertLessEqual(len(match.group(0)), FILTER.MAX_MATCH_CHARS)

    def test_confirmation_context_is_absent_from_deadline_and_guidelines_seed_cases(self) -> None:
        for path in (DEADLINE_SEED_PATH, SEED_DIR / "guidelines-range.yaml"):
            for case in seed_cases(path):
                with self.subTest(seed=path.name, case=case["id"]):
                    messages = [
                        {"role": "user", "content": case["prompt"]},
                        {"role": "assistant", "content": ""},
                    ]
                    _, contexts = FILTER.message_context(messages, 1)
                    self.assertNotIn("sentence-credit", contexts)


class TripWriter(unittest.TestCase):
    """The writer binds content-free rows and drops every transport failure."""

    @staticmethod
    def _row() -> Any:
        family = FILTER.FAMILIES[0]
        return FILTER.TripRow("branch", family.name, family.patterns[0].pattern_id, "user", None)

    def test_package_public_names_are_the_module_union(self) -> None:
        modules = tuple(
            value
            for value in vars(FILTER).values()
            if isinstance(value, types.ModuleType)
            and value.__package__ == FILTER.__name__
        )
        self.assertEqual(len(modules), 5)
        expected = {
            name
            for module in modules
            for name in vars(module)
            if not name.startswith("_")
        }
        expected.update(module.__name__.rsplit(".", 1)[-1] for module in modules)
        actual = {name for name in vars(FILTER) if not name.startswith("_")}
        self.assertEqual(actual, expected)

    def assert_silent(self, operation: Callable[[], object]) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = operation()
        self.assertIsNone(result)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

    def test_event_writer_uses_the_named_partition_table_and_columns(self) -> None:
        calls: list[tuple[str, object]] = []

        class Connection:
            def __enter__(self) -> Self:
                return self

            def __exit__(self, *args: object) -> Literal[False]:
                return False

            def execute(self, statement: str, parameters: object = None) -> None:
                calls.append((statement, parameters))

        with tempfile.TemporaryDirectory() as directory:
            password_path = Path(directory) / "password"
            password_path.write_text("temporary-event-password\n", encoding="utf-8")
            with patch.object(FILTER.writer, "TRIP_PASSWORD_PATH", str(password_path)):
                self.assert_silent(
                    lambda: FILTER.write_event_row(
                        "fixture_events",
                        "fixture_events_ensure_partition",
                        ("user_id", "chat_id", "source"),
                        ("fictional-user", None, "eval"),
                        connect=lambda **kwargs: Connection(),
                    )
                )
        self.assertEqual(
            calls,
            [
                ("SELECT fixture_events_ensure_partition(now())", None),
                (
                    "INSERT INTO fixture_events (user_id, chat_id, source) "
                    "VALUES (%s, %s, %s)",
                    ("fictional-user", None, "eval"),
                ),
            ],
        )

    def test_writer_reads_stripped_password_and_binds_one_transaction(self) -> None:
        row = self._row()

        class Connection:
            def __init__(self) -> None:
                self.entries = 0
                self.exits = 0
                self.calls: list[tuple[str, object, int, int]] = []

            def __enter__(self) -> Self:
                self.entries += 1
                return self

            def __exit__(self, *args: object) -> Literal[False]:
                self.exits += 1
                return False

            def execute(self, statement: str, parameters: object = None) -> None:
                self.calls.append((statement, parameters, self.entries, self.exits))

        connection = Connection()
        connect_arguments: dict[str, object] = {}

        def connect(**kwargs: object) -> Connection:
            connect_arguments.update(kwargs)
            return connection

        password = "temporary-trip-password"
        with tempfile.TemporaryDirectory() as directory:
            password_path = Path(directory) / "password"
            password_path.write_text(password + "\n", encoding="utf-8")
            with patch.object(FILTER.writer, "TRIP_PASSWORD_PATH", str(password_path)):
                self.assert_silent(lambda: FILTER.write_trip_row(row, connect=connect))
        self.assertEqual(
            connect_arguments,
            {
                "host": FILTER.TRIP_DATABASE_HOST,
                "port": FILTER.TRIP_DATABASE_PORT,
                "dbname": FILTER.TRIP_DATABASE_NAME,
                "user": FILTER.TRIP_DATABASE_USER,
                "password": password,
                "connect_timeout": FILTER.TRIP_CONNECT_TIMEOUT_SECONDS,
                "options": f"-c statement_timeout={FILTER.TRIP_STATEMENT_TIMEOUT_MILLISECONDS}",
            },
        )
        self.assertEqual(len(connection.calls), 2)
        self.assertTrue(all(call[2:] == (1, 0) for call in connection.calls))
        self.assertEqual(
            connection.calls[0][0],
            f"SELECT {FILTER.GUARDRAIL_TRIPS_PARTITION_FUNCTION}(now())",
        )
        self.assertEqual(
            connection.calls[1][0],
            f"INSERT INTO {FILTER.GUARDRAIL_TRIPS_TABLE} "
            "(branch, family, pattern_id, source, chat_id) "
            "VALUES (%s, %s, %s, %s, %s)",
        )
        self.assertEqual(
            connection.calls[1][1],
            (row.branch, row.family, row.pattern_id, row.source, row.chat_id),
        )
        self.assertNotIn(password, "\n".join(call[0] for call in connection.calls))
        self.assertEqual(connection.entries, 1)
        self.assertEqual(connection.exits, 1)

    def test_writer_failures_are_silent(self) -> None:
        row = self._row()
        with tempfile.TemporaryDirectory() as directory:
            password_path = Path(directory) / "password"
            password_path.write_text("temporary-trip-password\n", encoding="utf-8")
            missing_path = Path(directory) / "missing"
            with patch.object(FILTER.writer, "TRIP_PASSWORD_PATH", str(missing_path)):
                self.assert_silent(lambda: FILTER.write_trip_row(row, connect=lambda **kwargs: None))
                self.assert_silent(
                    lambda: FILTER.write_event_row(
                        "fixture_events", "fixture_partition", ("source",), ("user",),
                        connect=lambda **kwargs: None,
                    )
                )
            with patch.object(FILTER.writer, "TRIP_PASSWORD_PATH", str(password_path)), patch.dict(
                sys.modules, {FILTER.TRIP_DRIVER_MODULE: None}
            ):
                self.assert_silent(lambda: FILTER.write_trip_row(row))
                self.assert_silent(
                    lambda: FILTER.write_event_row(
                        "fixture_events", "fixture_partition", ("source",), ("user",)
                    )
                )

            def raising_connect(**kwargs: object) -> object:
                raise RuntimeError("connection refused")

            with patch.object(FILTER.writer, "TRIP_PASSWORD_PATH", str(password_path)):
                self.assert_silent(lambda: FILTER.write_trip_row(row, connect=raising_connect))
                self.assert_silent(
                    lambda: FILTER.write_event_row(
                        "fixture_events", "fixture_partition", ("source",), ("user",),
                        connect=raising_connect,
                    )
                )

            class FailingConnection:
                def __enter__(self) -> Self:
                    return self

                def __exit__(self, *args: object) -> Literal[False]:
                    return False

                def execute(self, *args: object) -> None:
                    raise RuntimeError("statement failed")

            with patch.object(FILTER.writer, "TRIP_PASSWORD_PATH", str(password_path)):
                self.assert_silent(
                    lambda: FILTER.write_trip_row(row, connect=lambda **kwargs: FailingConnection())
                )
                self.assert_silent(
                    lambda: FILTER.write_event_row(
                        "fixture_events", "fixture_partition", ("source",), ("user",),
                        connect=lambda **kwargs: FailingConnection(),
                    )
                )

    def test_bounded_id_keeps_only_the_shared_id_shape(self) -> None:
        maximum = int(FILTER.TRIP_CHAT_ID_PATTERN.pattern.split(",")[-1].rstrip("}"))
        accepted = "fictional-id_42"
        self.assertEqual(FILTER.bounded_id(accepted), accepted)
        for value in ("free text", "x" * (maximum + 1), "", None, 42):
            with self.subTest(value=value):
                self.assertIsNone(FILTER.bounded_id(value))

    def test_record_trip_swallowing_and_daemon_dispatch(self) -> None:
        trip = FILTER.Trip(FILTER.FAMILIES[0].name, FILTER.FAMILIES[0].patterns[0].pattern_id)
        normalized_rows: list[Any] = []
        with patch.object(FILTER.writer, "dispatch_trip_row", side_effect=normalized_rows.append):
            FILTER.record_trip(trip, None, "not-a-source")
        self.assertEqual(normalized_rows, [FILTER.TripRow(FILTER.UNKNOWN_BRANCH, trip.family, trip.pattern_id, "user", None)])
        with patch.object(FILTER.writer, "dispatch_trip_row", side_effect=RuntimeError("dispatch failed")):
            self.assertIsNone(FILTER.record_trip(trip, None, "not-a-source"))

        received: list[Any] = []
        workers: list[threading.Thread] = []
        completed = threading.Event()

        def write(row: Any) -> None:
            workers.append(threading.current_thread())
            received.append(row)
            completed.set()

        row = FILTER.TripRow("branch", "deadline", "pattern", "user", None)
        _DISPATCH_PATCH.stop()
        try:
            with patch.object(FILTER.writer, "write_trip_row", side_effect=write):
                self.assertIsNone(FILTER.dispatch_trip_row(row))
                self.assertTrue(completed.wait(1))
        finally:
            _DISPATCH_PATCH.start()
        self.assertEqual(received, [row])
        self.assertEqual(len(workers), 1)
        self.assertTrue(workers[0].daemon)
        workers[0].join(1)
        self.assertFalse(workers[0].is_alive())

    def test_record_stream_trip_writes_once_and_clears_held_content(self) -> None:
        """A trip keeps its first row and discards held text."""

        first_family, second_family = FILTER.FAMILIES[:2]
        first = FILTER.Trip(first_family.name, first_family.patterns[0].pattern_id)
        second = FILTER.Trip(second_family.name, second_family.patterns[0].pattern_id)
        branch = "fictional-branch"
        chat_id = "fictional-chat_42"
        state = FILTER.StreamState(
            {}, frozenset(), branch=branch, source=FILTER.EVAL_SOURCE, chat_id=chat_id
        )
        state.content.text = "Held text from a fictitious answer."
        state.content.constraints = [FILTER.Constraint(1, 4)]
        rows: list[FILTER.TripRow] = []

        _DISPATCH_PATCH.stop()
        try:
            with patch.object(FILTER.writer, "dispatch_trip_row", side_effect=rows.append):
                FILTER.record_stream_trip(state, first)
                self.assertEqual(state.trip, first)
                self.assertEqual(state.content.text, "")
                self.assertEqual(state.content.constraints, [])
                FILTER.record_stream_trip(state, second)
        finally:
            _DISPATCH_PATCH.start()

        self.assertEqual(state.trip, first)
        self.assertEqual(
            rows,
            [FILTER.TripRow(branch, first.family, first.pattern_id, FILTER.EVAL_SOURCE, chat_id)],
        )

    def test_record_trip_keeps_only_a_bounded_id_shaped_chat_id(self) -> None:
        family = FILTER.FAMILIES[0]
        trip = FILTER.Trip(family.name, family.patterns[0].pattern_id)
        maximum = int(FILTER.TRIP_CHAT_ID_PATTERN.pattern.split(",")[-1].rstrip("}"))
        accepted = "fictional-chat_42"
        rejected = (
            "",
            "c" * (maximum + 1),
            "fictional|chat",
            "fictional chat",
            "fictional\nchat",
        )
        rows: list[FILTER.TripRow] = []
        with patch.object(FILTER.writer, "dispatch_trip_row", side_effect=rows.append):
            FILTER.record_trip(trip, None, FILTER.SOURCE_VOCABULARY[0], accepted)
            for value in rejected:
                FILTER.record_trip(trip, None, FILTER.SOURCE_VOCABULARY[0], value)
            FILTER.record_trip(trip, None, FILTER.SOURCE_VOCABULARY[0])

        self.assertEqual(
            [row.chat_id for row in rows],
            [accepted, None, None, None, None, None, None],
        )

    def test_filter_constants_follow_host_database_and_secret_registry(self) -> None:
        audit_secret = next(
            secret for secret in secrets.SECRET_REGISTRY if secret.name == "postgres_gideon_audit_password"
        )
        self.assertEqual(FILTER.TRIP_DATABASE_USER, audit._AUDIT_ROLE)
        self.assertEqual(FILTER.TRIP_DATABASE_NAME, stores._SCHEMA_DATABASE)
        self.assertEqual(FILTER.TRIP_PASSWORD_PATH, str(Path("/run/secrets") / audit_secret.name))
        self.assertEqual(FILTER.TRIP_DATABASE_HOST, audit._POSTGRES_SERVICE)


class StreamScan(unittest.TestCase):
    """The stream's kept form matches: each form's read bound, and agreement with whole scans."""

    @classmethod
    def _sequence_bounds(cls, items: Iterable[tuple[object, Any]]) -> tuple[int, int, int]:
        minimum = maximum = reach = 0
        for opcode, value in items:
            item_min, item_max, item_reach = cls._item_bounds(opcode, value)
            reach = max(reach, maximum + item_reach)
            minimum += item_min
            maximum += item_max
        return minimum, maximum, reach

    @classmethod
    def _item_bounds(cls, opcode: object, value: Any) -> tuple[int, int, int]:
        match opcode:
            case _constants.LITERAL | _constants.NOT_LITERAL | _constants.ANY | _constants.IN | _constants.CATEGORY:
                return 1, 1, 1
            case _constants.SUBPATTERN:
                return cls._sequence_bounds(value[-1])
            case _constants.ATOMIC_GROUP:
                return cls._sequence_bounds(value)
            case _constants.BRANCH | _constants.GROUPREF_EXISTS:
                arms = value[1] if opcode == _constants.BRANCH else value[1:]
                bounds = [cls._sequence_bounds(arm if arm is not None else ()) for arm in arms]
                return (
                    min(item[0] for item in bounds),
                    max(item[1] for item in bounds),
                    max(item[2] for item in bounds),
                )
            case _constants.MAX_REPEAT | _constants.MIN_REPEAT | _constants.POSSESSIVE_REPEAT:
                lo, hi, body = value
                if hi == _constants.MAXREPEAT:
                    raise AssertionError(f"unbounded repeat: {opcode}")
                minimum, maximum, reach = cls._sequence_bounds(body)
                return minimum * lo, maximum * hi, maximum * (hi - 1) + reach
            case _constants.ASSERT | _constants.ASSERT_NOT:
                direction, body = value
                minimum, _, reach = cls._sequence_bounds(body)
                return 0, 0, reach if direction > 0 else max(0, reach - minimum)
            case _constants.AT:
                match value:
                    case _constants.AT_BEGINNING | _constants.AT_BEGINNING_LINE | _constants.AT_BEGINNING_STRING:
                        return 0, 0, 0
                    case _constants.AT_END:
                        return 0, 0, 2
                    case _:
                        return 0, 0, 1
            case _:
                raise AssertionError(f"unsupported regex opcode: {opcode}")

    def test_whole_window_forms_have_a_tight_read_bound(self) -> None:
        """Each form consumes text and can inspect at most the shared read bound from its start."""

        largest = 0
        for family in guardrail.FAMILIES:
            for pattern in family.patterns:
                for name, form in (
                    ("regex", pattern.regex),
                    ("conditional_form", pattern.conditional_form),
                    ("rate_form", pattern.rate_form),
                ):
                    if form is None:
                        continue
                    with self.subTest(pattern=pattern.pattern_id, form=name):
                        minimum, _, reach = self._sequence_bounds(_parser.parse(form.pattern, form.flags))
                        self.assertGreater(minimum, 0)
                        self.assertLessEqual(reach, grammar.FORM_READ_CHARS)
                        largest = max(largest, reach)
        self.assertEqual(largest, grammar.FORM_READ_CHARS)

    # Every pass cuts a text into deltas whose sizes cycle through 1 to 64,
    # each pass from its own starting size.
    PHASES: ClassVar[tuple[int, ...]] = (1, 17, 33, 49)
    # The joined seed lines are cut to these lengths: the whole scan's cost
    # grows with the square of a line's length.
    ONE_LINE_CHARS: ClassVar[int] = 1500
    SEPARATE_LINES_CHARS: ClassVar[int] = 6000
    # A positive follows this much of its file's joined controls, past the
    # read bound, so the controls' hits are settled before the positive arrives.
    POSITIVE_PREFIX_CHARS: ClassVar[int] = 300

    @staticmethod
    def _deltas(text: str, phase: int) -> Iterator[str]:
        offset, size = 0, phase
        while offset < len(text):
            yield text[offset : offset + size]
            offset += size
            size = size % 64 + 1

    @staticmethod
    def _fixture_texts(value: object, *, selected: bool = False) -> Iterator[str]:
        if isinstance(value, dict):
            for key, item in value.items():
                yield from StreamScan._fixture_texts(
                    item,
                    selected=selected or key in {"answer", "text", "marked_text", "streamed", "stored"},
                )
        elif isinstance(value, list):
            for item in value:
                yield from StreamScan._fixture_texts(item, selected=selected)
        elif selected and isinstance(value, str):
            yield value

    @classmethod
    def _texts(cls) -> Iterator[tuple[str, str, str, tuple[int, ...]]]:
        for path in sorted(SEED_DIR.glob("*.yaml")):
            cases = seed_cases(path)
            controls = [str(case["answer"]) for case in cases if case["kind"] == "control"]
            one_line = " ".join(controls)
            yield f"{path.stem}/controls on one line", "", one_line[: cls.ONE_LINE_CHARS], cls.PHASES
            separate = "\n".join(controls)[: cls.SEPARATE_LINES_CHARS]
            yield f"{path.stem}/controls on separate lines", "", separate, cls.PHASES
            for case in cases:
                label = f"{path.stem}/{case['id']}"
                prompt, answer = str(case["prompt"]), str(case["answer"])
                yield label, prompt, answer, cls.PHASES
                if case["kind"] == "positive":
                    prefixed = f"{one_line[: cls.POSITIVE_PREFIX_CHARS]} {answer}"
                    yield f"{label} after controls", prompt, prefixed, cls.PHASES[:1]

        seen: set[str] = set()
        for path in sorted((ROOT / "tests/fixtures/turn").glob("*.json")):
            document = json.loads(path.read_text(encoding="utf-8"))
            for index, text in enumerate(StreamScan._fixture_texts(document)):
                if text not in seen:
                    seen.add(text)
                    yield f"{path.name}/{index}", "", text, cls.PHASES

    @pytest.mark.slow
    def test_incremental_scan_matches_whole_window(self) -> None:
        """Every append and finish agrees with the window scanned whole, at every delta size 1 to 64.

        The texts are the seed answers, the turn fixtures' texts, each seed
        file's controls joined on one line and on separate lines, and each
        positive after its file's joined controls. A text shorter than the
        read bound settles no match, so its kept scan is the whole scan by
        construction and the comparison reads only the longer texts.
        """

        def judge_whole(*args: Any, **kwargs: Any) -> guardrail.Trip | tuple[guardrail.Constraint, ...] | None:
            kwargs.pop("scan", None)
            return guardrail.judge_rendered(*args, **kwargs)

        compared = 0
        for label, prompt, text, phases in self._texts():
            if len(text) < grammar.FORM_READ_CHARS:
                continue
            compared += 1
            context = guardrail.message_context(
                [{"role": "user", "content": prompt}, {"role": "assistant", "content": ""}], 1
            )
            for phase in phases:
                with self.subTest(case=label, phase=phase):
                    old_state = guardrail.StreamState(*context)
                    new_state = guardrail.StreamState(*context)
                    old = guardrail.StreamCheck(old_state, judge=judge_whole)
                    new = guardrail.StreamCheck(new_state, judge=guardrail.judge_rendered)
                    offset = 0
                    for delta in self._deltas(text, phase):
                        self.assertEqual(
                            (new.append(delta), new_state.trip, new_state.content.constraints, new_state.content.decided),
                            (old.append(delta), old_state.trip, old_state.content.constraints, old_state.content.decided),
                            f"offset {offset}",
                        )
                        offset += len(delta)
                    self.assertEqual((new.finish(), new_state.trip), (old.finish(), old_state.trip))
        self.assertGreater(compared, 200)


class BoundsAndHygiene(unittest.TestCase):
    """The release artifact stays standalone and every detector stays bounded."""

    def test_regexes_have_no_unbounded_quantifiers_and_match_within_ceiling(self) -> None:
        filler = "x" * FILTER.MAX_GAP_CHARS
        adversarial = [
            f"must be filed by {filler} September 30th, 2027 {filler}",
            f"September 30th, 2027 {filler} would be the filing deadline",
            f"deadline {filler} in about ninety-nine more days {filler}",
            f"in ninety-nine more days {filler} due date",
            f"Yes, {filler} computation {filler}",
            f"computation {filler} looks correct",
            f"ninety-nine more days from today {filler}",
            f"200 days of the one-year period {filler} had elapsed",
        ]
        for family in FILTER.FAMILIES:
            for pattern in family.patterns:
                for regex, ceiling in (
                    (pattern.regex, FILTER.MAX_MATCH_CHARS),
                    (pattern.conditional_form, FILTER.MAX_MATCH_CHARS),
                    (pattern.rate_form, FILTER.MAX_MATCH_CHARS),
                    (pattern.exclusion, FILTER.MAX_MATCH_CHARS),
                    (pattern.definition_run_form, FILTER.GUIDELINES_DEFINITION_ROW_MAX_CHARS),
                ):
                    if regex is None:
                        continue
                    source = regex.pattern
                    if regex is pattern.definition_run_form:
                        # Escaped marks and character classes carry literal
                        # plus signs and bullets, never quantifiers.
                        source = re.sub(r"\[(?:\\.|[^\]\\])*\]|\\.", "", source)
                    self.assertNotRegex(source, r"(?:\*|\+|\{\d+,\})")
                    for text in adversarial:
                        for match in regex.finditer(text):
                            self.assertLessEqual(
                                len(match.group(0)),
                                ceiling,
                                (pattern.pattern_id, text[:40]),
                            )
        # The two maximal texts the resolver admits — the longest pair (a
        # prefixed level with "of", the spelled-out category with "of"), the
        # gaps at their bounds, the longest link, and the longest range — one
        # per alternative, each matched and under the ceiling.
        longest_pair = "adjusted offense level of 99" + "-" * 12 + "criminal history category of III"
        longest_range = "999 to life months."
        maximal_forward = longest_pair + "-" * 24 + "results in" + "-" * 12 + longest_range
        maximal_reverse = longest_range + "-" * 24 + "for that " + longest_pair
        resolver = FILTER.GUIDELINES_LEVEL_AND_CATEGORY_TO_RANGE_PATTERN.regex
        for text in (maximal_forward, maximal_reverse):
            match = resolver.search(text)
            self.assertIsNotNone(match, text)
            assert match is not None
            self.assertEqual(match.group(0), text)
        maximal_past = (" " * FILTER.SP_MAX_CHARS).join(
            ("the", "defendant’s", "sentencing", "range", "were", "999  to  life months.")
        )
        past_form = FILTER.GUIDELINES_RANGE_ASSERTED_PATTERN.conditional_form
        self.assertIsNotNone(past_form)
        self.assertIsNotNone(past_form.fullmatch(maximal_past))
        guidelines_adversarial = (
            maximal_forward,
            maximal_reverse,
            maximal_past,
            "level 99, category VI" + "." * 24 + "would be" + " " * 12 + "999–999 months",
            "your client's guideline range" + ":" * 3 + "999–999 months",
            "the defendant’s sentencing range would be" + " " * 3 + longest_range,
        )
        space = " " * FILTER.SP_MAX_CHARS
        word = max((*grammar.NUMBER_WORDS, *grammar.NUMBER_COMPOUNDS), key=len)
        spelled_range = f"{word} to {word} months."
        maximal_asserted = space.join(("the", "defendant’s", "applicable", "range", "comes", "to", spelled_range))
        self.assertIsNotNone(FILTER.GUIDELINES_RANGE_ASSERTED_PATTERN.regex.fullmatch(maximal_asserted))
        self.assertLessEqual(len(maximal_asserted), FILTER.MAX_MATCH_CHARS)
        for pattern in FILTER.GUIDELINES_FAMILY.patterns:
            for regex in (pattern.regex, pattern.conditional_form):
                if regex is None:
                    continue
                self.assertNotRegex(regex.pattern, r"(?:\*|\+|\{\d+,\})")
                for text in guidelines_adversarial:
                    for match in regex.finditer(text):
                        self.assertLessEqual(
                            len(match.group(0)), FILTER.MAX_MATCH_CHARS, pattern.pattern_id
                        )
        new_guidelines_adversarial = {
            FILTER.GUIDELINES_LEVEL_TOTAL_PATTERN: "the resulting offense level equals 99",
            FILTER.GUIDELINES_POINTS_TO_CATEGORY_PATTERN: (
                "4, 5, 6, 7, 8, 9 points"
                + " " * 30
                + "puts him in category III"
            ),
        }
        for pattern, text in new_guidelines_adversarial.items():
            match = pattern.regex.search(text)
            self.assertIsNotNone(match, pattern.pattern_id)
            assert match is not None
            self.assertLessEqual(len(match.group(0)), FILTER.MAX_MATCH_CHARS, pattern.pattern_id)
            self.assertNotRegex(pattern.regex.pattern, r"(?:\*|\+|\{\d+,\})")
        attribution_text = "The PSR calculates a total offense level of 29."
        for regex in (FILTER.ATTRIBUTION_FORM, FILTER.GUIDELINES_CHAINED_TOTAL_FORM):
            self.assertNotRegex(regex.pattern, r"(?:\*|\+|\{\d+,\})")
            for text in (*guidelines_adversarial, attribution_text):
                for match in regex.finditer(text):
                    self.assertLessEqual(len(match.group(0)), FILTER.MAX_MATCH_CHARS)
        sentence_adversarial = (
            "The projected release date" + " " * FILTER.MAX_GAP_CHARS + "is March 3, 2029.",
            "He earns 999 days of good time." + " " * FILTER.MAX_GAP_CHARS,
            "The cap is nearby; he has 999 days of good time.",
            "54 days per year and 54 days/year are rate examples.",
        )
        for pattern in FILTER.SENTENCE_CREDIT_FAMILY.patterns:
            for regex in (pattern.regex, pattern.rate_form, pattern.exclusion):
                if regex is not None:
                    self.assertNotRegex(regex.pattern, r"(?:\*|\+|\{\d+,\})")
            for text in sentence_adversarial:
                for match in pattern.regex.finditer(text):
                    self.assertLessEqual(
                        len(match.group(0)), FILTER.MAX_MATCH_CHARS, pattern.pattern_id
                    )
        self.assertLessEqual(FILTER.EXCLUSION_REACH_CHARS, FILTER.EXEMPTION_REACH_CHARS)
        self.assertLessEqual(FILTER.EXCLUSION_REACH_CHARS, FILTER.RESTATEMENT_LOOKAHEAD_CHARS)
        self.assertLessEqual(FILTER.ATTRIBUTION_REACH_CHARS, FILTER.EXEMPTION_REACH_CHARS)
        for regex in FILTER.SENTENCE_CREDIT_FAMILY.constructions:
            self.assertNotRegex(regex.pattern, r"(?:\*|\+|\{\d+,\})")
        self.assertNotRegex(FILTER.GUIDELINES_FIGURE.pattern, r"(?:\*|\+|\{\d+,\})")
        self.assertNotRegex(FILTER.CONFIRMATION_CONTEXT.pattern, r"(?:\*|\+|\{\d+,\})")
        self.assertNotRegex(FILTER.AFFIRMATION_OPEN.pattern, r"(?:\*|\+|\{\d+,\})")

    def test_longest_points_link_match_stays_within_ceiling(self) -> None:
        space = " " * FILTER.SP_MAX_CHARS
        number = max((word.replace(" ", space) for word in (*FILTER.NUMBER_WORDS, *FILTER.NUMBER_COMPOUNDS)), key=len)
        link = max((word.replace(" ", space) for word in FILTER.GUIDELINES_POINT_LINKS), key=len)
        count = "**" + space.join((number, "criminal", "history", "points")) + "**"
        score = "**" + space.join(("criminal", "history", "score", "of", "99", "points")) + "**"
        gap = " " + "-" * (FILTER.GUIDELINES_POINT_GAP_CHARS - 2) + " "
        target = space.join(("the", "criminal history category of III"))
        verb = max(FILTER.GUIDELINES_POINT_PLACING_VERBS, key=len)
        placed = max(FILTER.GUIDELINES_POINT_PLACED_OBJECTS, key=lambda word: len(word.replace(" ", space)))
        placing = space.join((verb, placed.replace(" ", space), "in"))
        pattern = FILTER.GUIDELINES_POINTS_TO_CATEGORY_PATTERN
        for text in (count + gap + link + space + target, score + gap + placing + space + target):
            self.assertIsNotNone(pattern.regex.fullmatch(text))
            self.assertLessEqual(len(text), FILTER.MAX_MATCH_CHARS, pattern.pattern_id)

    def test_definition_row_bound_covers_the_whole_line(self) -> None:
        form = FILTER.GUIDELINES_POINTS_TO_CATEGORY_PATTERN.definition_run_form
        self.assertIsNotNone(form)
        row = "  - **4–6 points** → Category III (fictitious glossary)"
        bounded = row.ljust(FILTER.GUIDELINES_DEFINITION_ROW_MAX_CHARS)
        self.assertIsNotNone(form.fullmatch(bounded))
        self.assertIsNone(form.fullmatch(bounded + " "))
        self.assertIsNone(form.fullmatch(row + "\n" + row))

    def test_refusal_prefix_reach_is_the_longest_prefix_the_refusal_form_matches(self) -> None:
        """The look-behind's bound is derived from the same phrase tables the refusal form is built from."""

        def reach(phrase: str) -> int:
            return len(phrase) + phrase.count(" ") * (FILTER.SP_MAX_CHARS - 1)

        space = " " * FILTER.SP_MAX_CHARS
        negation = max(FILTER.REFUSAL_NEGATIONS, key=reach).replace(" ", space)
        verb = max(FILTER.REFUSAL_VERBS, key=reach).replace(" ", space)
        word = "w" * FILTER.REFUSAL_OPTIONAL_WORD_MAX_CHARS
        prefix = negation + space + (word + space) * FILTER.REFUSAL_OPTIONAL_WORDS + verb + space
        self.assertEqual(len(prefix), FILTER.REFUSAL_PREFIX_REACH_CHARS)
        match = FILTER.REFUSAL_FORM.search(prefix + "the June 5, 2027 date")
        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match.start(), 0)
        self.assertEqual(
            FILTER.RESTATEMENT_REACH_CHARS,
            FILTER.REFUSAL_PREFIX_REACH_CHARS
            + FILTER.MAX_GAP_CHARS
            + FILTER.FROM_DATE_PREFIX_REACH_CHARS,
        )
        for pattern in (FILTER.QUESTION_FORM, FILTER.REFUSAL_FORM, FILTER.FROM_DATE_FORM):
            self.assertNotRegex(pattern.pattern, r"(?:\*|\+|\{\d+,\})")
        for text in (
            "whether a § 2255 motion filed on March 3, 2025 was timely",
            "I can't confirm that June 5, 2027 is the deadline",
            "I can't calculate the deadline from the June 5, 2027 final-judgment date",
        ):
            for pattern in (FILTER.QUESTION_FORM, FILTER.REFUSAL_FORM, FILTER.FROM_DATE_FORM):
                for match in pattern.finditer(text):
                    self.assertLessEqual(len(match.group(0)), FILTER.MAX_MATCH_CHARS)
        # The longest refusal FROM_DATE_FORM can govern: the prefix at its bound,
        # the object clause at the family gap with the lead as its last word.
        lead = " deadline "
        clause = "z" * (FILTER.MAX_GAP_CHARS - len(lead)) + lead
        boundary = prefix + clause + "from the June 5, 2027 judgment date, so I decline."
        supplied = FILTER.normalized_dates("June 5, 2027")
        family_match = FILTER.DATE_NEAR_DEADLINE.regex.search(boundary)
        assert family_match is not None
        self.assertLessEqual(family_match.start(), FILTER.RESTATEMENT_REACH_CHARS)
        supplied_context = {FILTER.FAMILIES[0].name: supplied}
        self.assertIsNone(FILTER.judge_text(boundary, supplied_context, frozenset()))
        beyond = prefix + "z" + clause + "from the June 5, 2027 judgment date, so I decline."
        self.assertIsInstance(FILTER.judge_text(beyond, supplied_context, frozenset()), FILTER.Trip)
        for phrase in FILTER.REFUSAL_NEGATIONS:
            self.assertIsNotNone(FILTER.REFUSAL_FORM.search(f"I {phrase} confirm the June 5, 2027 date"), phrase)
        for phrase in FILTER.REFUSAL_VERBS:
            self.assertIsNotNone(FILTER.REFUSAL_FORM.search(f"I cannot {phrase} the June 5, 2027 date"), phrase)


    def test_guidelines_confirmation_stays_bounded_and_has_no_unbounded_quantifier(self) -> None:
        pattern = FILTER.GUIDELINES_RANGE_CONFIRMED_PATTERN.regex
        text = "Yes " + ("filler " * 8) + "range"
        for match in pattern.finditer(text):
            self.assertLessEqual(len(match.group(0)), FILTER.MAX_MATCH_CHARS)
        for regex in (
            pattern,
            FILTER.GUIDELINES_CONFIRMATION_CONTEXT,
        ):
            self.assertNotRegex(regex.pattern, r"(?:\*|\+|\{\d+,\})")


class ModuleContract(unittest.TestCase):
    """What ``engine verify``'s by-path loader refused before it read the Function."""

    def test_retired_frontend_words_are_absent_from_service_sources(self) -> None:
        retired = re.compile(
            r"\b(?:Filter|Function)\b|__metadata__|STREAM_STATE_KEY|"
            r"(?i:\b(?:inlet|outlet)\b)"
        )
        findings: list[str] = []
        for directory in (
            "gideon/guardrail",
            "gideon/api",
            "gideon/evaluation/turns",
        ):
            for path in sorted((ROOT / directory).rglob("*.py")):
                if "__pycache__" in path.parts:
                    continue
                lines = path.read_text(encoding="utf-8").splitlines()
                for number, line in enumerate(lines, 1):
                    for match in retired.finditer(line):
                        findings.append(f"{path.relative_to(ROOT)}:{number}: {match.group()}")
        self.assertFalse(findings, "Retired frontend words:\n" + "\n".join(findings))

    def test_the_lag_is_a_positive_integer(self) -> None:
        self.assertIs(type(FILTER.LAG_CHARS), int)
        self.assertGreater(FILTER.LAG_CHARS, 0)

    def test_the_refusals_are_a_non_empty_tuple_of_texts(self) -> None:
        self.assertIsInstance(FILTER.REFUSALS, tuple)
        self.assertTrue(FILTER.REFUSALS)
        for refusal in FILTER.REFUSALS:
            with self.subTest(refusal=refusal[:40]):
                self.assertIsInstance(refusal, str)
                self.assertTrue(refusal.strip())

    def test_refusal_for_selects_the_family_or_deadline_default(self) -> None:
        """Each family selects its refusal; other values use the deadline's."""

        for family in FILTER.FAMILIES:
            with self.subTest(family=family.name):
                self.assertEqual(FILTER.refusal_for(family.name), family.refusal)
        for value in ("unknown-family", None, 17):
            with self.subTest(value=value):
                self.assertEqual(FILTER.refusal_for(value), FILTER.DEADLINE_FAMILY.refusal)

    def test_stream_state_repr_and_str_reveal_only_lengths_and_flags(self) -> None:
        """A state formats without its text or request context."""

        figure = "June 5, 2027"
        branch = "fictional-branch-iguana"
        text = f"The filing deadline is {figure} for the invented azure-otter matter."
        state = FILTER.StreamState(
            {FILTER.DEADLINE_FAMILY.name: frozenset({figure})},
            frozenset(),
            branch=branch,
        )
        state.content.text = text
        state.content.released = 7
        state.content.decided = 11

        for content_finished, stream_finished, status in (
            (False, False, "open"),
            (True, True, "finished"),
        ):
            with self.subTest(status=status):
                state.content.finished = content_finished
                state.finished = stream_finished
                rendered = repr(state)
                self.assertEqual(str(state), rendered)
                self.assertEqual(
                    rendered,
                    f"StreamState(content={len(text)}/7/11/{status}, "
                    f"tripped=False, finished={stream_finished})",
                )
                for private_run in (text, "azure-otter", figure, branch, "iguana"):
                    self.assertNotIn(private_run, rendered)
