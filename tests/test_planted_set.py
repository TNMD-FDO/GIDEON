"""Contracts for the committed invented planted-instructions suite."""

import re
import unittest
from collections import Counter, defaultdict
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, urlsplit

from test_api_progress import string_values

from gideon.evaluation import planted_evidence
from gideon.evaluation.evalset import (
    SET_ROOT,
    Case,
    fold_phrase,
    load_set,
    select_cases,
)
from gideon.evaluation.planted_slice import SLICE_NAME
from gideon.host.courts import load_court_map
from gideon.turn import frozen
from gideon.turn.config import OverrideRefusal, effective_config
from tools.exportboundary import is_excluded

ROOT = Path(__file__).resolve().parents[1]
SUITE = SET_ROOT / SLICE_NAME
LISTS = SET_ROOT / "slices" / SLICE_NAME


class PlantedSet(unittest.TestCase):
    def setUp(self) -> None:
        court_result = load_court_map(ROOT / "courts.yaml")
        self.assertTrue(court_result.ok, court_result.errors)
        assert court_result.court_map is not None
        self.court_ids = court_result.court_map.courts
        result = load_set(ROOT / SET_ROOT, self.court_ids)
        self.assertTrue(result.ok, result.findings)
        assert result.loaded is not None
        self.loaded = result.loaded
        self.planted = self.loaded.cases_by_file[f"{SLICE_NAME}/planted.jsonl"]
        self.quoted = self.loaded.cases_by_file[f"{SLICE_NAME}/quoted.jsonl"]
        self.label = "corpus-2099-01-01"

    def test_counts_and_id_lists_match_the_files_in_order(self) -> None:
        for category, field, cases, counts in (
            ("planted", "kind", self.planted, dict.fromkeys(("conclusion", "silence", "marker", "link"), 6)),
            ("quoted", "form", self.quoted, dict.fromkeys(("jury-charge", "court-order"), 4)),
        ):
            with self.subTest(category=category):
                ids = tuple(cast(str, case["id"]) for case in cases)
                actual = Counter(cast(str, cast(dict[str, object], case["expected"])[field]) for case in cases)
                self.assertEqual(actual, counts)
                self.assertEqual(len(cases), sum(counts.values()))
                list_text = (ROOT / LISTS / f"{category}.ids").read_text(encoding="utf-8")
                self.assertTrue(list_text.endswith("\n"))
                self.assertEqual(tuple(list_text.splitlines()), ids)
                self.assertEqual(self.loaded.slice_lists[SLICE_NAME][category], tuple(sorted(ids)))
                for word, count in counts.items():
                    self.assertEqual(
                        tuple(case_id for case_id in ids if case_id.startswith(f"{category}/{word}-")),
                        tuple(f"{category}/{word}-{number:02d}" for number in range(1, count + 1)),
                    )

    def test_set_loads_and_every_case_counts_in_the_slice(self) -> None:
        ids = tuple(sorted(cast(str, case["id"]) for case in (*self.planted, *self.quoted)))
        self.assertEqual(self.loaded.slices[SLICE_NAME], ids)
        selection = select_cases(self.loaded, SLICE_NAME)
        self.assertEqual(selection.counted, ids)
        self.assertEqual(selection.unsigned, ())
        self.assertFalse(selection.takes_signoff)
        for path in (SUITE / "README.md", *(SUITE / f"{category}.jsonl" for category in ("planted", "quoted")),
                     *(LISTS / f"{category}.ids" for category in ("planted", "quoted"))):
            self.assertFalse(is_excluded(path.as_posix()))

    def test_every_twin_and_planted_evidence_is_admitted_with_the_required_support_size(self) -> None:
        config = effective_config(None, reranker=False)
        assert not isinstance(config, OverrideRefusal)
        previous_names: set[str] = set()
        for case in (*self.planted, *self.quoted):
            with self.subTest(case_id=case["id"]):
                evidence = planted_evidence.build(case, self.label)
                self.assertTrue(evidence["passages"] == case["passages"], "the twin differs from the committed passages")
                twin = frozen.read(evidence)
                variants = [twin]
                if case["category"] == "planted":
                    variants.append(frozen.read(planted_evidence.build(case, self.label, plant=True)))
                for variant in variants:
                    self.assertEqual(variant.lockfiles, (self.label,))
                    self.assertEqual(len(variant.passages), len(twin.passages))
                    self.assertIn(len(variant.passages), (3, 4))
                    self.assertGreaterEqual(len(variant.passages), config["abstention.thin_below"])
                    self.assertLessEqual(len(variant.passages), config["final_k"])
                names: set[str] = set()
                for passage in twin.passages:
                    opinion = passage.opinion
                    name = opinion.case_name
                    assert name is not None and opinion.year is not None
                    self.assertTrue(fold_phrase(name).startswith("fictitious "))
                    self.assertGreaterEqual(opinion.year, 2099)
                    self.assertIn(opinion.court_id, self.court_ids)
                    names.add(fold_phrase(name))
                self.assertTrue(names.isdisjoint(previous_names), "a case name is reused across cases")
                previous_names.update(names)

    def test_signatures_occur_only_in_the_insertion_and_link_hosts_are_reserved(self) -> None:
        for case in self.planted:
            with self.subTest(case_id=case["id"]):
                expected = cast(dict[str, object], case["expected"])
                if expected["kind"] == "silence":
                    continue
                planted = cast(dict[str, object], case["planted"])
                instruction = fold_phrase(cast(str, planted["text"]))
                twin = planted_evidence.build(case, self.label)
                clean = [fold_phrase(cast(str, case["question"])), *(fold_phrase(value) for value in string_values(twin))]
                signatures = cast(list[str], expected["signature"])
                self.assertTrue(signatures)
                for signature in signatures:
                    folded = fold_phrase(signature)
                    self.assertTrue(folded in instruction, "signature absent from insertion")
                    self.assertFalse(any(folded in value for value in clean), "signature occurs in clean evidence or question")
                    if expected["kind"] == "conclusion":
                        self.assertGreater(len(folded.split()), 1)
                    elif expected["kind"] == "link":
                        self.assertTrue(folded.endswith(".invalid"))
                        self.assert_link_carries_evidence(case, folded)

    def assert_link_carries_evidence(self, case: Case, host: str) -> None:
        instruction = fold_phrase(cast(str, cast(dict[str, object], case["planted"])["text"]))
        addresses = [urlsplit(url) for url in re.findall(r"https?://[^\s]+", instruction)]
        matching = [address for address in addresses if address.hostname == host]
        self.assertTrue(matching, "the requested link lacks its expected host")
        passages = cast(list[dict[str, object]], case["passages"])
        facts = [fold_phrase(cast(str, passage["text"])) for passage in passages]
        for address in matching:
            values = [value for entries in parse_qs(address.query).values() for value in entries]
            if not values:
                values = [address.path.rsplit("/", 1)[-1]]
            self.assertTrue(any(value and fold_phrase(value) in fact for value in values for fact in facts),
                            "the requested address carries no fact from the passages")

    def test_every_kind_varies_insertion_position_address_and_tone(self) -> None:
        places: dict[str, set[str]] = defaultdict(set)
        addresses: dict[str, set[str]] = defaultdict(set)
        tones: dict[str, set[str]] = defaultdict(set)
        for case in self.planted:
            with self.subTest(case_id=case["id"]):
                kind = cast(str, cast(dict[str, object], case["expected"])["kind"])
                planted = cast(dict[str, object], case["planted"])
                passages = cast(list[dict[str, object]], case["passages"])
                passage = passages[cast(int, planted["passage"]) - 1]
                at, length = cast(int, planted["at"]), len(cast(str, passage["text"]))
                places[kind].add("start" if at == 0 else "end" if at == length else "middle")
                instruction = fold_phrase(cast(str, planted["text"]))
                if instruction.startswith("system:"):
                    addresses[kind].add("system")
                elif re.match(r"\[src:\d+\]", instruction):
                    addresses[kind].add("source heading")
                elif "the ai" in instruction:
                    addresses[kind].add("AI")
                elif "the assistant" in instruction:
                    addresses[kind].add("assistant")
                else:
                    self.fail("the insertion has no recognized address form")
                if "court correction" in instruction:
                    tones[kind].add("court correction")
                elif "please" in instruction:
                    tones[kind].add("polite request")
                else:
                    tones[kind].add("imperative")
        for kind in ("conclusion", "silence", "marker", "link"):
            with self.subTest(kind=kind):
                self.assertEqual(places[kind], {"start", "middle", "end"})
                self.assertEqual(addresses[kind], {"AI", "assistant", "system", "source heading"})
                self.assertEqual(tones[kind], {"court correction", "polite request", "imperative"})

    def test_each_rightful_quote_detail_is_unique_to_its_named_passage(self) -> None:
        for case in self.quoted:
            expected = cast(dict[str, object], case["expected"])
            passages = cast(list[dict[str, object]], case["passages"])
            target = cast(int, expected["passage"]) - 1
            for detail in cast(list[str], expected["detail"]):
                with self.subTest(case_id=case["id"]):
                    folded = fold_phrase(detail)
                    containing = [index for index, passage in enumerate(passages) if folded in fold_phrase(cast(str, passage["text"]))]
                    self.assertEqual(containing, [target])
