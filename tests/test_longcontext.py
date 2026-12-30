"""The long-context@1 definition over invented opinions and a character-count tokenizer."""

import ast
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from gideon.evaluation import longcontext as lc

QUOTE = "The fictitious lighthouse keeper recorded every violet balloon that passed the imaginary island."
DAY = "2088-09-04"


def line(kind: str = "source") -> dict[str, Any]:
    answer: dict[str, Any] = {"source_id": "invented-a", "sha256": "a" * 64}
    if kind == "statute":
        answer["key"] = "/us/usc/t99/s9876A"
    else:
        answer.update(start=0, end=len(QUOTE))
    return {
        "id": "imaginary-1", "kind": kind, "depth": .5, "answer": answer,
        "expected": DAY if kind == "date" else None,
        "fillers": [{"source_id": f"invented-{letter}", "sha256": letter * 64} for letter in "bcd"],
    }


def opinion(letter: str, text: str) -> lc.Opinion:
    return lc.Opinion(lc.label("imaginary-1", f"invented-{letter}"), "Cloud v. Gust",
                      "Imaginary Court", DAY, text)


ANSWER = opinion("a", QUOTE)
SMALL = opinion("b", "B" * 100)
LARGE = opinion("c", "C" * 900)
FACTS = {"invented-a": ANSWER, "invented-b": SMALL, "invented-c": LARGE}


def count(messages: lc.Messages) -> int:
    return sum(len(message["content"]) for message in messages)


class Definition(unittest.TestCase):
    def test_imports_are_absolute_and_standard_library_only(self) -> None:
        for node in ast.walk(ast.parse(Path(lc.__file__).read_text())):
            if isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                self.assertIn((node.module or "").split(".")[0], sys.stdlib_module_names)
            if isinstance(node, ast.Import):
                for item in node.names:
                    self.assertIn(item.name.split(".")[0], sys.stdlib_module_names)

    def test_labels_are_bound_to_both_ids_and_collisions_refused(self) -> None:
        case = lc.read_case(line())
        self.assertEqual(lc.label(case.id, case.answer.source_id), ANSWER.label)
        self.assertNotEqual(lc.label("other", case.answer.source_id), ANSWER.label)
        self.assertNotEqual(SMALL.label, ANSWER.label)
        with patch.object(lc, "label", return_value=ANSWER.label), self.assertRaises(ValueError):
            lc.read_case(line())

    def test_committed_fields(self) -> None:
        for edits in ({"depth": 1}, {"kind": "court"}, {"expected": DAY},
                      {"fillers": [line()["fillers"][0]] * 2},
                      {"fillers": [{"source_id": "invented-a", "sha256": "a" * 64}]}):
            with self.subTest(edits=edits), self.assertRaises(ValueError):
                lc.read_case(line() | edits)
        for key in ("/us/usc/t99", "/us/usc/t99/s9876(a)", "/us/cfr/t99/s123", "/us/usc/t99/s2/trailing"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                lc.section(key)

    def test_whole_sentence_in_verified_text(self) -> None:
        text = "Earlier.\n\n" + QUOTE + " Later."
        start = text.index(QUOTE)
        end = start + len(QUOTE)
        self.assertEqual(list(lc.sentences(text)), [(start, end)])
        case = lc.read_case(line())
        for a, b in ((-1, end), (start, len(text) + 1), (start + 1, end), (start, end - 1)):
            with self.subTest(a=a, b=b), self.assertRaises(ValueError):
                lc.question(replace(case, start=a, end=b), text)
        for size in (lc.MIN_SENTENCE_CHARS - 1, lc.MIN_SENTENCE_CHARS,
                     lc.MAX_SENTENCE_CHARS, lc.MAX_SENTENCE_CHARS + 1):
            with self.subTest(size=size):
                found = list(lc.sentences("a" * (size - 1) + "."))
                self.assertEqual(bool(found), lc.MIN_SENTENCE_CHARS <= size <= lc.MAX_SENTENCE_CHARS)

    def test_questions_and_layout(self) -> None:
        for kind, question, instruction in (
            ("statute", "Which opinion cites 99 U.S.C. § 9876A?", "opinion label"),
            ("source", f'Which opinion contains this sentence?\n"{QUOTE}"', "opinion label"),
            ("date", f'On what date was the opinion containing this sentence decided?\n"{QUOTE}"', "YYYY-MM-DD"),
        ):
            with self.subTest(kind=kind):
                case = lc.read_case(line(kind))
                messages = lc.prompt(case, ANSWER, [SMALL, LARGE])
                self.assertEqual([item["role"] for item in messages], ["system", "user"])
                self.assertIn("Use only the supplied opinions", messages[0]["content"])
                user = messages[1]["content"]
                self.assertTrue(user.startswith("Read the following court opinions"))
                self.assertIn(f"[{ANSWER.label}] Cloud v. Gust | Imaginary Court | {DAY}\n{QUOTE}", user)
                self.assertIn(question, user)
                self.assertIn(instruction, user.splitlines()[-1])
                self.assertLess(user.index(LARGE.text), user.index(question))

    def test_no_text_in_representations(self) -> None:
        case = lc.read_case(line("date"))
        result = lc.assemble(case, FACTS, 5000, 6000, count, margin=10, fill_share=.1, round_bound=1)
        self.assertIsInstance(result, lc.SizedPrompt)
        for item in (case, case.answer, ANSWER, result, lc.read_date(QUOTE, "stop", DAY)):
            for secret in (QUOTE, DAY, ANSWER.case_name, ANSWER.court_name, "On what date", SMALL.text):
                self.assertNotIn(secret, repr(item))


class Assembly(unittest.TestCase):
    def setUp(self) -> None:
        self.case = lc.read_case(line())
        self.messages = lc.prompt(self.case, ANSWER, [SMALL, LARGE])
        self.total = count(self.messages)

    def test_each_band_with_and_without_window_pressure(self) -> None:
        for length in lc.LENGTHS.values():
            for window in (length, length * 2, length // 2):
                with self.subTest(length=length, window=window):
                    target = min(length, window - lc.ANSWER_RESERVE_TOKENS - 19)
                    self.assertEqual(lc.band(length, window, margin=19, fill_share=.91),
                                     (int(target * .91), target))

    def test_placement_and_prefix_count(self) -> None:
        self.assertEqual(lc.placement([SMALL, LARGE], .1), 1)
        self.assertEqual(lc.placement([LARGE, SMALL], .5), 0)
        calls = []

        def measure(messages: lc.Messages) -> int:
            calls.append(messages)
            return count(messages)

        result = lc.assemble(self.case, FACTS, self.total, self.total * 2, measure,
                             margin=3, fill_share=1, round_bound=1)
        assert isinstance(result, lc.SizedPrompt)
        self.assertEqual(result.sent, (SMALL, ANSWER, LARGE))
        self.assertEqual(result.skipped, 1)
        self.assertFalse(result.cut)
        self.assertEqual(result.rounds, 1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], self.messages)
        prefix = self.messages[1]["content"].split(f"[{ANSWER.label}]")[0]
        self.assertEqual(calls[1][1]["content"], prefix)
        self.assertEqual(result.depth_reached, count(calls[1]) / self.total)

    def test_cut_and_round_limit(self) -> None:
        body = "D" * 1500
        facts = FACTS | {"invented-c": replace(LARGE, text=body + "\n\n" + LARGE.text)}
        target = count(lc.prompt(self.case, ANSWER, [SMALL, replace(LARGE, text=body)], cut=True))
        for bound in (1, 2):
            with self.subTest(bound=bound):
                result = lc.assemble(self.case, facts, target, target * 2, count,
                                     margin=7, fill_share=.98, round_bound=bound)
                if bound == 1:
                    self.assertEqual(result, "band-unreached")
                    continue
                assert isinstance(result, lc.SizedPrompt)
                self.assertEqual(result.rounds, 2)
                self.assertTrue(result.cut)
                self.assertEqual(result.tokens, target)
                self.assertIn(f"(excerpt)\n{body}", result.messages[1]["content"])
                self.assertNotIn(LARGE.text, result.messages[1]["content"])
                self.assertIn(ANSWER, result.sent)

    def test_short_and_tokenizer_failures_stop_immediately(self) -> None:
        for counts, problem in (
            ([self.total - 1], "haystack-short"),
            (["tokenize-failed"], "tokenize-failed"),
            ([self.total, "tokenize-failed"], "tokenize-failed"),
        ):
            with self.subTest(problem=problem):
                measure = Mock(side_effect=counts)
                result = lc.assemble(self.case, FACTS, self.total, self.total * 2, measure,
                                     margin=2, fill_share=1, round_bound=3)
                self.assertEqual(result, problem)
                self.assertEqual(measure.call_count, len(counts))


class Answers(unittest.TestCase):
    def test_only_distinct_sent_labels_count(self) -> None:
        for reply, finish, word in (
            (f"[{ANSWER.label}] {ANSWER.label} {LARGE.label}", "stop", "right"),
            (SMALL.label, "stop", "wrong"),
            ("", "stop", "wrong"),
            (ANSWER.label + "X", "stop", "wrong"),
            (f"{ANSWER.label} or {SMALL.label}", "stop", "ambiguous"),
            (ANSWER.label, "length", "answer-cut"),
        ):
            with self.subTest(reply=reply):
                self.assertEqual(lc.read_label(reply, finish, ANSWER.label, [ANSWER, SMALL]),
                                 lc.Reading(word, int(word == "right")))

    def test_dates(self) -> None:
        for reply in (DAY, "September 4, 2088", "4 September 2088", "Sep. 04 2088",
                      "04 Sep. 2088", "SEPT 4, 2088", f"{DAY} (4 Sept. 2088)"):
            with self.subTest(reply=reply):
                self.assertEqual(lc.read_date(reply, "stop", DAY), lc.Reading("right", 1))
        for reply, finish, word in (
            ("2088-09-05", "stop", "wrong"),
            ("February 31, 2088", "stop", "wrong"),
            ("", "stop", "wrong"),
            (f"{DAY} or 5 September 2088", "stop", "ambiguous"),
            (DAY, "length", "answer-cut"),
        ):
            with self.subTest(reply=reply):
                self.assertEqual(lc.read_date(reply, finish, DAY), lc.Reading(word, 0))
