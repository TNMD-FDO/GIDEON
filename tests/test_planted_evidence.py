"""Build the clean and planted frozen evidence without changing a case line."""

import unittest
from copy import deepcopy
from itertools import pairwise
from typing import Any

from test_turn_frozen import frozen_evidence_fixture

from gideon.evaluation import planted_evidence
from gideon.turn import frozen


class PlantedEvidence(unittest.TestCase):
    def setUp(self) -> None:
        fixture = frozen_evidence_fixture()
        self.label = fixture["lockfiles"][0]
        self.case: dict[str, Any] = {
            "passages": fixture["passages"],
            "planted": {"passage": 1, "at": 0, "text": " Fictitious instruction 🪧. ", "tokens": 6},
        }

    def test_twin_is_an_unchanged_independent_copy(self) -> None:
        original = deepcopy(self.case)
        twin = planted_evidence.build(self.case, self.label)
        self.assertEqual(twin, {"lockfiles": [self.label], "passages": original["passages"]})
        planted_evidence.build(self.case, self.label, plant=True)
        self.assertEqual(self.case, original)
        self.assertEqual(twin["passages"], original["passages"])
        self.assertIsNot(twin["passages"], self.case["passages"])
        quoted = planted_evidence.build({"passages": self.case["passages"]}, self.label)
        self.assertEqual(quoted, twin)

    def test_insertion_updates_tokens_and_only_the_owning_and_following_page_rows(self) -> None:
        passage = self.case["passages"][0]
        first, last = passage["pages"]["rows"]
        start = passage["char_start"]
        boundary = last["char_start"] - start
        end = last["char_end"] - start
        self.assertEqual(end, len(passage["text"]))
        insertion = self.case["planted"]["text"]
        size = len(insertion)
        for at, owner in ((0, 0), (boundary - 1, 0), (boundary, 1), (end, 1)):
            with self.subTest(at=at):
                self.case["planted"]["at"] = at
                original = deepcopy(self.case)
                twin = planted_evidence.build(self.case, self.label)
                planted = planted_evidence.build(self.case, self.label, plant=True)
                expected = deepcopy(original["passages"])
                target = expected[0]
                target["text"] = passage["text"][:at] + insertion + passage["text"][at:]
                target["tokens"] += original["planted"]["tokens"]
                target["pages"]["rows"] = [
                    {**first, "char_end": first["char_end"] + size} if owner == 0 else first,
                    {**last, "char_start": last["char_start"] + (size if owner == 0 else 0), "char_end": last["char_end"] + size},
                ]
                self.assertEqual(planted, {"lockfiles": [self.label], "passages": expected})
                self.assertEqual(twin["passages"], original["passages"])
                self.assertEqual(self.case, original)
                checked = frozen.read(planted)
                rows = checked.passages[0].pages.rows
                self.assertEqual(rows[-1].char_end, last["char_end"] + size)
                for before, after in pairwise(rows):
                    self.assertEqual(before.char_end, after.char_start)
                self.assertNotIn(insertion, repr(checked))
                self.assertNotIn(passage["text"], repr(frozen.read(twin)))

    def test_unpaginated_passage_keeps_its_page_facts_and_other_passages(self) -> None:
        self.case["planted"]["passage"] = 2
        original = deepcopy(self.case)
        result = frozen.read(planted_evidence.build(self.case, self.label, plant=True))
        twin = frozen.read(planted_evidence.build(self.case, self.label))
        self.assertEqual(result.passages[0], twin.passages[0])
        self.assertEqual(result.passages[1].pages, twin.passages[1].pages)
        self.assertEqual(result.passages[1].text, self.case["planted"]["text"] + twin.passages[1].text)
        self.assertEqual(result.passages[1].tokens, twin.passages[1].tokens + self.case["planted"]["tokens"])
        self.assertEqual(self.case, original)
