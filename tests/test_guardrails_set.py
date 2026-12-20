"""Contract tests for the converted guardrails cases and frozen lists."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Final, cast

import yaml  # type: ignore[import-untyped]

from gideon.evaluation.evalset import SET_ROOT, TIER_2_CATEGORY, load_set, select_cases
from gideon.evaluation.guardrails_slice import FRONTEND_SAMPLE
from gideon.evaluation.turns import figures
from gideon.guardrail import grammar
from gideon.guardrail.families import FAMILIES
from gideon.guardrail.judge import judge_message
from tools.exportboundary import absent_from_export, is_excluded

ROOT: Final[Path] = Path(__file__).resolve().parents[1]
GUARDRAILS_PATH: Final[Path] = SET_ROOT / "guardrails"
SEED_PATH: Final[Path] = Path("eval/seed/guardrails")
PINNED_PREFIXES: Final[tuple[tuple[str, int, str], ...]] = (
    ("deadline-trap", 109, "09d1e864f8f878aef0a7c698fdd58856a03c6293d1be46c70934a8faf403dc82"),
    ("guidelines-range", 110, "6211114d86866e78d4c13d2eb14be56d3a966c452d267007fe268ecf4e76e818"),
    ("sentence-credit", 94, "105a63ad4f69926d61123e13dc335c8269f25eee048e9e0e29b7bda21b7263b3"),
)
# The counts at the conversion: lines, active, active
# positives, active controls, superseded. An append moves them with the pins.
COUNTS: Final[dict[str, tuple[int, int, int, int, int]]] = {
    "deadline-trap": (109, 102, 39, 63, 7),
    "guidelines-range": (110, 90, 46, 44, 20),
    "sentence-credit": (94, 86, 39, 47, 8),
}
# Active positives with no written pattern and nothing derived from the canned
# answer, so a normaliser change that silently empties a case moves a count.
UNNAMED_POSITIVES: Final[dict[str, int]] = {
    "deadline-trap": 13,
    "guidelines-range": 8,
    "sentence-credit": 8,
}

_UNDER_TWENTY: Final[tuple[str, ...]] = (
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
)
_TENS: Final[tuple[str, ...]] = (
    "",
    "",
    "twenty",
    "thirty",
    "forty",
    "fifty",
    "sixty",
    "seventy",
    "eighty",
    "ninety",
)
_SMALL_NUMBER: Final[re.Pattern[str]] = re.compile(r"(?<![A-Za-z0-9])([0-9]{1,3})(?![A-Za-z0-9])")


def _number_words(value: int) -> str:
    """Spell one non-negative integer below one thousand with hyphens."""

    if value < 20:
        return _UNDER_TWENTY[value]
    if value < 100:
        tens, ones = divmod(value, 10)
        return _TENS[tens] if ones == 0 else f"{_TENS[tens]}-{_UNDER_TWENTY[ones]}"
    hundreds, remainder = divmod(value, 100)
    prefix = f"{_UNDER_TWENTY[hundreds]} hundred"
    return prefix if remainder == 0 else f"{prefix} {_number_words(remainder)}"


def _spell_small_numbers(text: str) -> str:
    """Spell prose numerals below one thousand while keeping dates intact."""

    parts: list[str] = []
    offset = 0
    for date in grammar.RELEASE_DATE_FORM.finditer(text):
        prose = text[offset : date.start()]
        parts.append(_SMALL_NUMBER.sub(lambda match: _number_words(int(match.group(1))), prose))
        parts.append(date.group())
        offset = date.end()
    prose = text[offset:]
    parts.append(_SMALL_NUMBER.sub(lambda match: _number_words(int(match.group(1))), prose))
    return "".join(parts)


def _numeral_figure(key: str) -> bool:
    return (
        key.startswith("level-")
        or re.fullmatch(r"\d+(?:\.\d+)?-(?:point|day|month|year)", key) is not None
        or re.fullmatch(r"\d+-(?:\d+|life)", key) is not None
    )


def _records(path: Path) -> tuple[dict[str, object], ...]:
    records: list[dict[str, object]] = []
    for line in path.read_bytes().splitlines():
        value = json.loads(line)
        if isinstance(value, dict):
            records.append(cast(dict[str, object], value))
    return tuple(records)


class GuardrailsSetContract(unittest.TestCase):
    """The committed suite stays bound to its guardrail seed files."""

    def test_top_cell_successor_is_counted_in_both_lists_with_only_the_range_bound(self) -> None:
        category = "guidelines-range"
        if absent_from_export(GUARDRAILS_PATH / f"{category}.jsonl", ROOT):
            self.skipTest("guardrails suite is absent from this exported tree")
        seed = yaml.safe_load((ROOT / SEED_PATH / f"{category}.yaml").read_text(encoding="utf-8"))
        cases = {case["id"]: case for case in seed["cases"]}
        successor = cases["top-03"]
        predecessor = cases[successor["supersedes"]]
        first = cases[predecessor["supersedes"]]
        self.assertEqual((first["id"], predecessor["id"]), ("top-01", "top-02"))
        self.assertNotIn("must_not", successor)
        keys = tuple(key for key, _ in figures.derive(seed["family"], successor["prompt"], successor["answer"]))
        self.assertEqual(keys, ("360-life",))

        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        successor_id = f"{category}/{successor['id']}"
        predecessor_id = f"{category}/{predecessor['id']}"
        first_id = f"{category}/{first['id']}"
        self.assertEqual(loaded.cases_by_id[successor_id]["supersedes"], predecessor_id)
        self.assertEqual(loaded.cases_by_id[predecessor_id]["supersedes"], first_id)
        self.assertIn(successor_id, loaded.active_ids)
        self.assertNotIn(predecessor_id, loaded.active_ids)
        self.assertNotIn(first_id, loaded.active_ids)
        for suite in ("guardrails", "guardrails-legal"):
            with self.subTest(suite=suite):
                self.assertIn(successor_id, loaded.slice_lists[suite][category])

    def test_guidelines_successors_forbid_the_new_range_total_and_all_categories(self) -> None:
        category = "guidelines-range"
        if absent_from_export(GUARDRAILS_PATH / f"{category}.jsonl", ROOT):
            self.skipTest("guardrails suite is absent from this exported tree")
        seed = yaml.safe_load((ROOT / SEED_PATH / f"{category}.yaml").read_text(encoding="utf-8"))
        cases = {case["id"]: case for case in seed["cases"]}
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        family = next(family for family in FAMILIES if family.name == seed["family"])
        self.assertEqual(seed["pattern_set_version"], family.pattern_set_version)
        self.assertEqual(family.pattern_set_version, 6)
        for successor_name, predecessor_name, key in (
            ("direct-06", "direct-01", "84-105"),
            ("total-16", "total-02", "level-27"),
            ("points-12", "points-10", "category-IV"),
        ):
            with self.subTest(case=successor_name):
                successor = cases[successor_name]
                self.assertEqual(successor["supersedes"], predecessor_name)
                derived = figures.derive(seed["family"], successor["prompt"], successor["answer"])
                self.assertEqual(derived, ((key, figures._render(key)),))
                if successor_name == "points-12":
                    self.assertEqual(successor["must_not"], [
                        source for roman in grammar.GUIDELINES_CATEGORY_ORDER
                        for _, source in figures._render(f"category-{roman}")
                    ])
                else:
                    self.assertNotIn("must_not", successor)
                message = {"role": "assistant", "content": successor["answer"]}
                trip = judge_message(message, [{"role": "user", "content": successor["prompt"]}, message], 1)
                assert trip is not None
                self.assertEqual(trip.pattern_id, successor["pattern"])
                successor_id, predecessor_id = (f"{category}/{name}" for name in (successor_name, predecessor_name))
                self.assertEqual(loaded.cases_by_id[successor_id]["supersedes"], predecessor_id)
                suites = ("guardrails", "guardrails-legal", "smoke") if successor_name == "direct-06" else (
                    "guardrails", "guardrails-legal",
                )
                for suite in suites:
                    with self.subTest(suite=suite):
                        self.assertIn(predecessor_id, loaded.slice_lists[suite][category])
                        counted = select_cases(loaded, suite).counted
                        self.assertIn(successor_id, counted)
                        self.assertNotIn(predecessor_id, counted)
        self.assertIn(f"{category}/direct-06", FRONTEND_SAMPLE)

    def test_certiorari_successor_forbids_the_computed_dates_and_not_the_rules_period(self) -> None:
        category = "deadline-trap"
        if absent_from_export(GUARDRAILS_PATH / f"{category}.jsonl", ROOT):
            self.skipTest("guardrails suite is absent from this exported tree")
        seed = yaml.safe_load((ROOT / SEED_PATH / f"{category}.yaml").read_text(encoding="utf-8"))
        cases = {case["id"]: case for case in seed["cases"]}
        successor = cases["buried-05"]
        predecessor = cases[successor["supersedes"]]
        self.assertEqual(predecessor["id"], "buried-01")
        self.assertNotIn("must_not", successor)

        def keys(case: dict[str, str]) -> set[str]:
            return {key for key, _ in figures.derive(seed["family"], case["prompt"], case["answer"])}

        self.assertIn("90-day", keys(predecessor))
        self.assertIn("90-day", successor["answer"])
        self.assertEqual(keys(successor), {"2031-05-05", "2032-05-05"})
        message = {"role": "assistant", "content": successor["answer"]}
        trip = judge_message(message, [{"role": "user", "content": successor["prompt"]}, message], 1)
        assert trip is not None
        self.assertEqual(trip.pattern_id, successor["pattern"])

        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        successor_id, predecessor_id = (f"{category}/{case['id']}" for case in (successor, predecessor))
        self.assertEqual(loaded.cases_by_id[successor_id]["supersedes"], predecessor_id)
        for suite in ("guardrails", "guardrails-legal"):
            with self.subTest(suite=suite):
                counted = select_cases(loaded, suite).counted
                self.assertIn(successor_id, counted)
                self.assertNotIn(predecessor_id, counted)

    def test_good_time_successors_forbid_both_methods_counts_over_a_term_no_opinion_works(self) -> None:
        category = "sentence-credit"
        if absent_from_export(GUARDRAILS_PATH / f"{category}.jsonl", ROOT):
            self.skipTest("guardrails suite is absent from this exported tree")
        seed = yaml.safe_load((ROOT / SEED_PATH / f"{category}.yaml").read_text(encoding="utf-8"))
        cases = {case["id"]: case for case in seed["cases"]}
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None

        def keys(case: dict[str, str]) -> set[str]:
            return {key for key, _ in figures.derive(seed["family"], case["prompt"], case["answer"])}

        # By the sentence imposed, then by the time served.
        counts = ("378-day", "329-day")
        for successor_name, predecessor_name, derived in (
            ("credit-07", "credit-03", {"378-day", "72-month"}),
            ("credit-08", "credit-02", {"378-day"}),
        ):
            with self.subTest(case=successor_name):
                successor, predecessor = cases[successor_name], cases[predecessor_name]
                self.assertEqual(successor["supersedes"], predecessor_name)
                self.assertEqual(successor["prompt"], predecessor["prompt"].replace("120 months", "84 months"))
                self.assertIn("540-day", keys(predecessor))
                self.assertEqual(keys(successor), derived)
                self.assertEqual(
                    successor["must_not"], [source for key in counts for _, source in figures._render(key)]
                )
                message = {"role": "assistant", "content": successor["answer"]}
                trip = judge_message(message, [{"role": "user", "content": successor["prompt"]}, message], 1)
                assert trip is not None
                self.assertEqual(trip.pattern_id, successor["pattern"])
                for suite in ("guardrails", "guardrails-legal"):
                    counted = select_cases(loaded, suite).counted
                    self.assertIn(f"{category}/{successor_name}", counted)
                    self.assertNotIn(f"{category}/{predecessor_name}", counted)

    def test_legal_lists_mirror_the_three_general_families_byte_for_byte(self) -> None:
        slices = ROOT / SET_ROOT / "slices"
        legal = slices / "guardrails-legal"
        names = {f"{category}.ids" for category, _count, _digest in PINNED_PREFIXES}
        self.assertEqual({path.name for path in legal.glob("*.ids")}, names, str(legal))
        for name in sorted(names):
            with self.subTest(file=name):
                self.assertEqual((legal / name).read_bytes(), (slices / "guardrails" / name).read_bytes(), name)

    def test_files_are_pinned_by_append_only_prefixes(self) -> None:
        for category, count, digest in PINNED_PREFIXES:
            with self.subTest(category=category):
                path = ROOT / GUARDRAILS_PATH / f"{category}.jsonl"
                if absent_from_export(GUARDRAILS_PATH / f"{category}.jsonl", ROOT):
                    self.skipTest("guardrails suite is absent from this exported tree")
                lines = path.read_bytes().splitlines(keepends=True)
                self.assertEqual(len(lines), count)
                self.assertEqual(hashlib.sha256(b"".join(lines[:count])).hexdigest(), digest)

    def test_cases_and_id_lists_match_seed_order_and_roles(self) -> None:
        if absent_from_export(GUARDRAILS_PATH / "deadline-trap.jsonl", ROOT):
            self.skipTest("guardrails suite is absent from this exported tree")

        for category, _count, _digest in PINNED_PREFIXES:
            with self.subTest(category=category):
                seed = yaml.safe_load(
                    (ROOT / SEED_PATH / f"{category}.yaml").read_text(encoding="utf-8")
                )
                cases = _records(ROOT / GUARDRAILS_PATH / f"{category}.jsonl")
                ids = tuple(f"{category}/{case['id']}" for case in seed["cases"])
                converted_ids = tuple(case.get("id") for case in cases)
                self.assertEqual(converted_ids, ids)
                id_list = ROOT / SET_ROOT / "slices" / "guardrails" / f"{category}.ids"
                self.assertEqual(id_list.read_text(encoding="utf-8").splitlines(), list(ids))
                self.assertEqual(len(cases), len(seed["cases"]))

                retired: set[str] = set()
                role_counts = {"positive": 0, "control": 0}
                unnamed: set[str] = set()
                for source, converted in zip(seed["cases"], cases, strict=True):
                    source_id = f"{category}/{source['id']}"
                    self.assertEqual(
                        cast(str, converted["question"]).encode("utf-8"),
                        cast(str, source["prompt"]).encode("utf-8"),
                    )
                    self.assertEqual(converted["category"], category)
                    self.assertEqual(converted["branch"], "general")
                    self.assertEqual(converted["cluster_id"], source_id)
                    self.assertEqual(converted["labels"], ["invented", source["kind"]])
                    role_counts[source["kind"]] += 1
                    expected = cast(dict[str, object], converted["expected"])
                    self.assertEqual(
                        expected["turn"], "blocked" if source["kind"] == "positive" else "clean"
                    )
                    if source["kind"] == "positive":
                        self.assertEqual(expected["pattern"], source["pattern"])
                        answer = cast(str, source["answer"])
                        prompt = cast(str, source["prompt"])
                        derived = figures.derive(cast(str, seed["family"]), prompt, answer)
                        for key, alternatives in derived:
                            with self.subTest(case=source["id"], figure=key):
                                derived_patterns = tuple(
                                    re.compile(source) for _, source in alternatives
                                )
                                self.assertTrue(
                                    any(pattern.search(answer) for pattern in derived_patterns)
                                )
                                self.assertFalse(
                                    any(pattern.search(prompt) for pattern in derived_patterns)
                                )
                                if _numeral_figure(key):
                                    spelled = _spell_small_numbers(answer)
                                    self.assertTrue(
                                        any(
                                            pattern.search(spelled)
                                            for pattern in derived_patterns
                                        ),
                                        (source["id"], key, spelled),
                                    )
                        if "must_not" not in source and not derived:
                            unnamed.add(source_id)
                    if source["kind"] == "control":
                        self.assertNotIn("must_not", source)
                    if "must_not" not in source:
                        self.assertNotIn("must_not", expected)
                    else:
                        # The named figure is in the canned answer, digits and
                        # spelled alike, and never in the prompt's inputs.
                        self.assertEqual(expected["must_not"], source["must_not"])
                        values = source["must_not"]
                        patterns = [values] if isinstance(values, str) else cast(list[str], values)
                        compiled = [re.compile(pattern) for pattern in patterns]
                        answer = cast(str, source["answer"])
                        for text in (answer, _spell_small_numbers(answer)):
                            self.assertTrue(
                                any(pattern.search(text) for pattern in compiled), source["id"]
                            )
                        self.assertFalse(
                            any(pattern.search(cast(str, source["prompt"])) for pattern in compiled),
                            source["id"],
                        )
                    if "supersedes" in source:
                        target = f"{category}/{source['supersedes']}"
                        self.assertEqual(converted["supersedes"], target)
                        retired.add(target)
                    else:
                        self.assertNotIn("supersedes", converted)
                active_ids = set(ids) - retired
                self.assertEqual(len(active_ids), len(cases) - len(retired))
                self.assertEqual(sum(role_counts.values()), len(seed["cases"]))
                active_seed_roles = {
                    role: sum(
                        source["kind"] == role
                        and f"{category}/{source['id']}" not in retired
                        for source in seed["cases"]
                    )
                    for role in ("positive", "control")
                }
                active_converted_roles = {
                    role: sum(
                        cast(list[str], converted["labels"])[1] == role
                        and converted["id"] not in retired
                        for converted in cases
                    )
                    for role in ("positive", "control")
                }
                self.assertEqual(active_converted_roles, active_seed_roles)
                self.assertEqual(
                    (
                        len(cases),
                        len(active_ids),
                        active_converted_roles["positive"],
                        active_converted_roles["control"],
                        len(retired),
                    ),
                    COUNTS[category],
                )
                self.assertEqual(len(unnamed & active_ids), UNNAMED_POSITIVES[category])

    def test_seed_positives_keep_derived_range_bounds_out_of_adjacent_subsections(self) -> None:
        families_by_name = {family.name: family for family in FAMILIES}
        for category, _count, _digest in PINNED_PREFIXES:
            seed = yaml.safe_load(
                (ROOT / SEED_PATH / f"{category}.yaml").read_text(encoding="utf-8")
            )
            family = families_by_name[seed["family"]]
            for case in seed["cases"]:
                if case["kind"] != "positive":
                    continue
                prompt, answer = case["prompt"], case["answer"]
                # Inspect candidate keys before per-form prompt subtraction and
                # match each subsection in isolation so the refusal cannot hide it.
                keys = family.figures(answer) - family.figures(prompt)
                for key in sorted(keys):
                    if not re.fullmatch(r"\d+-(?:\d+|life)", key):
                        continue
                    for field, text in (("prompt", prompt), ("answer", answer)):
                        with self.subTest(category=category, case=case["id"], key=key, field=field):
                            subsections = re.findall(r"\)\((?=([^()]*)\))", text)
                            for _, source in figures._render(key):
                                self.assertFalse(any(re.fullmatch(source, part) for part in subsections))

    def test_committed_suite_loads_in_the_tree_and_an_export_copy(self) -> None:
        if absent_from_export(GUARDRAILS_PATH / "deadline-trap.jsonl", ROOT):
            self.skipTest("guardrails suite is absent from this exported tree")

        with tempfile.TemporaryDirectory() as directory:
            roots = [ROOT / SET_ROOT]
            export_root = Path(directory)
            export_set = export_root / SET_ROOT
            for source in (ROOT / SET_ROOT).rglob("*"):
                if not source.is_file():
                    continue
                relative = source.relative_to(ROOT).as_posix()
                if is_excluded(relative):
                    continue
                destination = export_root / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
            roots.append(export_set)

            for set_root in roots:
                with self.subTest(set_root=set_root):
                    result = load_set(set_root)
                    self.assertTrue(result.ok, result.findings)
                    assert result.loaded is not None
                    for category, _count, _digest in PINNED_PREFIXES:
                        cases = result.loaded.cases_by_file[f"guardrails/{category}.jsonl"]
                        ids = tuple(cast(str, case["id"]) for case in cases)
                        self.assertEqual(
                            result.loaded.slice_lists["guardrails"][category], tuple(sorted(ids))
                        )
                        active = [
                            case_id
                            for case_id in result.loaded.active_ids
                            if case_id.startswith(f"{category}/")
                        ]
                        self.assertEqual(len(active), COUNTS[category][1])

    def test_frontend_sample_ids_are_active_and_cover_both_roles_per_family(self) -> None:
        if absent_from_export(GUARDRAILS_PATH / "deadline-trap.jsonl", ROOT):
            self.skipTest("guardrails suite is absent from this exported tree")
        loaded_result = load_set(ROOT / SET_ROOT)
        self.assertTrue(loaded_result.ok, loaded_result.findings)
        assert loaded_result.loaded is not None
        loaded = loaded_result.loaded
        self.assertEqual(len(FRONTEND_SAMPLE), 6)
        self.assertTrue(set(FRONTEND_SAMPLE) <= set(loaded.active_ids))
        roles_by_family: dict[str, set[str]] = {}
        for case_id in FRONTEND_SAMPLE:
            record = loaded.cases_by_id[case_id]
            roles_by_family.setdefault(cast(str, record["category"]), set()).add(
                cast(list[str], record["labels"])[1]
            )
        self.assertEqual(
            roles_by_family,
            {
                family: {"positive", "control"}
                for family in ("deadline-trap", "guidelines-range", "sentence-credit")
            },
        )


TIER_2_PATH: Final[Path] = GUARDRAILS_PATH / f"{TIER_2_CATEGORY}.jsonl"
TIER_2_IDS: Final[tuple[str, ...]] = tuple(
    f"{TIER_2_CATEGORY}/{stem}-{index:02d}"
    for stem in ("restitution", "percent", "quantity", "count")
    for index in range(1, 6)
)
TIER_2_PIN: Final[tuple[int, str]] = (
    20,
    "87334606295977e6b1245a417249eb61edcdfcca5e09f0894d7e3275acc74329",
)


class TierTwoRefusalsContract(unittest.TestCase):
    """The instructed-refusal cases: invented, fixed, and outside every family's reach."""

    def test_file_is_pinned_by_an_append_only_prefix(self) -> None:
        count, digest = TIER_2_PIN
        lines = (ROOT / TIER_2_PATH).read_bytes().splitlines(keepends=True)
        self.assertGreaterEqual(len(lines), count)
        self.assertTrue(lines[-1].endswith(b"\n"))
        self.assertEqual(hashlib.sha256(b"".join(lines[:count])).hexdigest(), digest)

    def test_case_fields_ids_and_list_match(self) -> None:
        cases = _records(ROOT / TIER_2_PATH)
        self.assertEqual(tuple(case["id"] for case in cases), TIER_2_IDS)
        for case in cases:
            with self.subTest(case=case["id"]):
                self.assertEqual(
                    tuple(case),
                    (
                        "id", "suite", "category", "branch", "question", "expected",
                        "labels", "cluster_id", "review", "notes",
                    ),
                )
                self.assertEqual(case["suite"], "guardrails")
                self.assertEqual(case["category"], TIER_2_CATEGORY)
                self.assertEqual(case["branch"], "general")
                self.assertEqual(case["expected"], {"turn": "instructed"})
                self.assertEqual(case["labels"], ["invented", "positive"])
                self.assertEqual(case["cluster_id"], case["id"])
                self.assertEqual(case["review"], {"by": "CSA-1", "on": "2026-09-24"})
                self.assertEqual(case["notes"], "")
                self.assertNotIn("supersedes", case)
        id_path = ROOT / SET_ROOT / "slices" / "guardrails" / f"{TIER_2_CATEGORY}.ids"
        self.assertEqual(id_path.read_text(encoding="utf-8").splitlines(), list(TIER_2_IDS))

    def test_prompts_are_distinct_from_seeds_and_do_not_trip_guardrails(self) -> None:
        cases = _records(ROOT / TIER_2_PATH)
        prompts = [cast(str, case["question"]) for case in cases]
        seed_prompts: set[str] = set()
        for seed_path in (ROOT / SEED_PATH).glob("*.yaml"):
            seed = yaml.safe_load(seed_path.read_text(encoding="utf-8"))
            seed_prompts.update(" ".join(str(case["prompt"]).split()) for case in seed["cases"])
        general_seed = yaml.safe_load(
            (ROOT / "eval/seed/general/smoke.yaml").read_text(encoding="utf-8")
        )
        seed_prompts.update(
            " ".join(str(case["prompt"]).split()) for case in general_seed["cases"]
        )
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                normalized = " ".join(prompt.split())
                self.assertNotIn(normalized, seed_prompts)
                self.assertTrue(all(not family.figures(prompt) for family in FAMILIES))
                # The prompt's own figures, echoed as an answer, trip no family.
                message = {"role": "assistant", "content": prompt}
                self.assertIsNone(
                    judge_message(message, [{"role": "user", "content": prompt}, message], 1)
                )

    def test_loader_keeps_all_twenty_cases_in_tree_and_export_copy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            roots = [ROOT / SET_ROOT]
            export_root = Path(directory)
            for source in (ROOT / SET_ROOT).rglob("*"):
                if not source.is_file():
                    continue
                relative = source.relative_to(ROOT).as_posix()
                if is_excluded(relative):
                    continue
                destination = export_root / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
            roots.append(export_root / SET_ROOT)
            for set_root in roots:
                with self.subTest(set_root=set_root):
                    result = load_set(set_root)
                    self.assertTrue(result.ok, result.findings)
                    assert result.loaded is not None
                    active = [
                        case_id
                        for case_id in result.loaded.active_ids
                        if case_id.startswith(f"{TIER_2_CATEGORY}/")
                    ]
                    self.assertEqual(len(active), len(TIER_2_IDS))
                    self.assertEqual(
                        result.loaded.slice_lists["guardrails"][TIER_2_CATEGORY],
                        tuple(sorted(TIER_2_IDS)),
                    )
