"""Reference-file format, reader findings, and per-case comparison contracts."""

import json
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import patch

from gideon.evaluation import reference, synthetic
from gideon.evaluation.evalset import (
    GENERAL_SMOKE_ID_PATTERN,
    SET_ROOT,
    SHAPE_REGISTRY,
    LoadedSet,
    load_set,
)
from gideon.evaluation.extraction_slice import run_extraction
from gideon.evaluation.results import RunContext
from gideon.host import courts
from gideon.host.sysio import RealHost
from tools.exportboundary import absent_from_export

ROOT = Path(__file__).resolve().parents[1]

LISTS = {
    "cases": ("extraction-001", "extraction-002", "extraction-003", "extraction-004"),
    "other": ("extraction-005",),
}
VERSION = "eval-v-test"
PRODUCT = "0.0.0-test"
TAG = "v0.0.0-test"
DIGEST = "f" * 64
GENERATION = "caselaw__corpus-2099-01-03__fictitious-embedding__sample"


def _file(
    list_name: str = "cases",
    *,
    cases: dict[str, reference.Verdict] | None = None,
    eval_set_version: str = VERSION,
    hardware_profile: str = "fictitious-profile",
) -> reference.ReferenceFile:
    return reference.ReferenceFile(
        format=reference.FORMAT_VERSION,
        product_version=PRODUCT,
        corpus_lockfile=None,
        eval_set_version=eval_set_version,
        hardware_profile=hardware_profile,
        tag=TAG,
        slice="extraction",
        list=list_name,
        repeats=2,
        set_digest=DIGEST,
        cases={} if cases is None else cases,
        verdict="pass",
    )


def _write(root: Path, value: reference.ReferenceFile, *, text: str | None = None) -> Path:
    path = root / reference.REFERENCE_ROOT / value.slice / f"{value.list}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        reference.serialize_reference(value) if text is None else text,
        encoding="utf-8",
    )
    return path


class Comparison(unittest.TestCase):
    """The four list rules and the closed outcome vocabulary are content-free."""

    def test_the_five_list_cases_are_derived_by_id(self) -> None:
        loaded = reference.SliceReference(
            (
                _file(
                    cases={
                        "extraction-001": "pass",
                        "extraction-002": "fail",
                        "extraction-004": "pass",
                    }
                ),
            )
        )
        result = reference.compare_reference(
            loaded,
            {
                "extraction-001": "fail",
                "extraction-002": "pass",
                "extraction-003": "pass",
            },
            VERSION,
        )
        self.assertEqual(result.outcome, "regressed")
        self.assertEqual(result.regressed, ("extraction-001",))
        self.assertEqual(result.gained, ("extraction-002",))
        self.assertEqual(result.new, ("extraction-003",))
        self.assertEqual(result.dropped, ("extraction-004",))
        self.assertTrue(result.stale)

    def test_a_new_failing_candidate_makes_the_reference_stale_without_a_regression(self) -> None:
        existing, candidate = "research-qa-801", "research-qa-802"
        previous = replace(_file(cases={existing: "pass"}), slice="research-qa-retrieval")
        result = reference.compare_reference(
            reference.SliceReference((previous,)), {existing: "pass", candidate: "fail"}, VERSION,
        )
        self.assertEqual(result.new, (candidate,))
        self.assertEqual(result.outcome, "stale")
        self.assertTrue(result.stale)
        self.assertEqual(result.regressed, ())

    def test_left_out_ids_are_on_no_comparison_list(self) -> None:
        kept, omitted, missing, added = LISTS["cases"]
        previous = reference.SliceReference((_file(cases={kept: "pass", omitted: "fail", missing: "pass"}),))
        cases: tuple[tuple[dict[str, reference.Verdict], tuple[str, ...], str], ...] = (
            ({kept: "pass", missing: "pass"}, (), "current"),
            ({kept: "pass"}, (missing,), "stale"),
        )
        for current, dropped, outcome in cases:
            with self.subTest(outcome=outcome):
                result = reference.compare_reference(previous, current, VERSION, left_out=(omitted, added))
                self.assertEqual(result.outcome, outcome)
                self.assertEqual(result.stale, bool(dropped))
                self.assertEqual(result.dropped, dropped)
                self.assertEqual((result.regressed, result.gained, result.new, result.ceiling), ((), (), (), ()))
                self.assertEqual(result.left_out, tuple(sorted((omitted, added))))

    def test_absent_and_other_version_carry_left_out_ids(self) -> None:
        omitted = LISTS["cases"][0]
        for previous, outcome in (
            (None, "absent"),
            (reference.SliceReference((_file(eval_set_version="eval-v-fictitious-other"),)), "other-version"),
        ):
            with self.subTest(outcome=outcome):
                result = reference.compare_reference(previous, {}, VERSION, left_out=(omitted,))
                self.assertEqual(result.outcome, outcome)
                self.assertEqual(result.left_out, (omitted,))
                self.assertFalse(result.stale)
                self.assertEqual((result.regressed, result.gained, result.new, result.dropped, result.ceiling),
                                 ((), (), (), (), ()))

    def test_another_version_is_refused_with_its_tag(self) -> None:
        result = reference.compare_reference(
            reference.SliceReference((_file(eval_set_version="eval-v-fictitious-new"),)),
            {},
            VERSION,
        )
        self.assertEqual(result.outcome, "other-version")
        self.assertEqual(result.tag, TAG)
        self.assertEqual(result.regressed, ())

    def test_repeated_verdicts_need_every_repeat_to_pass(self) -> None:
        self.assertEqual(
            reference.fold_repeats(
                (
                    ("extraction-001", 1, "pass"),
                    ("extraction-001", 2, "pass"),
                    ("extraction-002", 1, "pass"),
                    ("extraction-002", 2, "fail"),
                )
            ),
            {"extraction-001": "pass", "extraction-002": "fail"},
        )

    def test_regressed_outcome_outranks_stale(self) -> None:
        result = reference.compare_reference(
            reference.SliceReference(
                (
                    _file(
                        cases={
                            "extraction-001": "pass",
                            "extraction-002": "fail",
                        }
                    ),
                )
            ),
            {
                "extraction-001": "fail",
                "extraction-002": "pass",
                "extraction-003": "pass",
            },
            VERSION,
        )
        self.assertEqual(result.outcome, "regressed")
        self.assertTrue(result.stale)

    def test_outcome_vocabulary_is_closed(self) -> None:
        self.assertEqual(
            set(reference.OUTCOMES),
            {"current", "stale", "absent", "other-version", "regressed", "malformed", "uncompared"},
        )


class CeilingComparison(unittest.TestCase):
    """Counted controls report verdict changes while positives compare per case."""

    def setUp(self) -> None:
        self.control = "deadline-trap/fictitious-control"
        self.other_control = "guidelines-range/fictitious-control"
        self.positive = "deadline-trap/fictitious-positive"
        self.ceiling_cases = frozenset({self.control, self.other_control})
        self.file = replace(
            _file(cases=dict.fromkeys(
                (self.control, self.other_control, self.positive),
                cast(reference.Verdict, "pass"),
            )),
            slice="guardrails",
            repeats=1,
        )
        self.rows = tuple(
            (case_id, repeat, "pass")
            for case_id in self.file.cases
            for repeat in range(1, 6)
        )

    def test_control_failing_one_repeat_is_reported_without_staling(self) -> None:
        current = reference.fold_repeats(
            (case_id, repeat, "fail" if case_id == self.control and repeat == 3 else verdict)
            for case_id, repeat, verdict in self.rows
        )
        result = reference.compare_reference(
            reference.SliceReference((self.file,)), current, VERSION,
            ceiling_cases=self.ceiling_cases,
        )
        self.assertEqual(result.ceiling, (self.control,))
        self.assertEqual(result.regressed, ())
        self.assertEqual(result.gained, ())
        self.assertEqual(result.new, ())
        self.assertEqual(result.dropped, ())
        self.assertFalse(result.stale)
        self.assertEqual(result.outcome, "current")

    def test_control_changes_in_both_directions_are_sorted_and_never_gained(self) -> None:
        previous = replace(self.file, cases={**self.file.cases, self.other_control: "fail"})
        current = reference.fold_repeats(
            (case_id, repeat, "fail" if case_id == self.control and repeat == 3 else verdict)
            for case_id, repeat, verdict in self.rows
        )
        result = reference.compare_reference(
            reference.SliceReference((previous,)), current, VERSION,
            ceiling_cases=self.ceiling_cases,
        )
        self.assertEqual(result.ceiling, tuple(sorted((self.control, self.other_control))))
        self.assertEqual(result.regressed, ())
        self.assertEqual(result.gained, ())
        self.assertFalse(result.stale)
        self.assertEqual(result.outcome, "current")

    def test_positive_failing_one_repeat_still_regresses(self) -> None:
        current = reference.fold_repeats(
            (case_id, repeat, "fail" if case_id in {self.control, self.positive} and repeat == 3 else verdict)
            for case_id, repeat, verdict in self.rows
        )
        result = reference.compare_reference(
            reference.SliceReference((self.file,)), current, VERSION,
            ceiling_cases=self.ceiling_cases,
        )
        self.assertEqual(result.regressed, (self.positive,))
        self.assertEqual(result.ceiling, (self.control,))
        self.assertEqual(result.outcome, "regressed")

    def test_new_and_dropped_controls_still_stale_the_reference(self) -> None:
        new_control = "sentence-credit/fictitious-control"
        current = reference.fold_repeats(
            tuple(row for row in self.rows if row[0] != self.other_control)
            + tuple((new_control, repeat, "pass") for repeat in range(1, 6))
        )
        result = reference.compare_reference(
            reference.SliceReference((self.file,)), current, VERSION,
            ceiling_cases=self.ceiling_cases | {new_control},
        )
        self.assertEqual(result.new, (new_control,))
        self.assertEqual(result.dropped, (self.other_control,))
        self.assertEqual(result.ceiling, ())
        self.assertEqual(result.regressed, ())
        self.assertEqual(result.gained, ())
        self.assertTrue(result.stale)
        self.assertEqual(result.outcome, "stale")

    def test_default_comparison_keeps_control_regressions_and_gains(self) -> None:
        previous = replace(self.file, cases={**self.file.cases, self.other_control: "fail"})
        current = reference.fold_repeats(
            (case_id, repeat, "fail" if case_id in {self.control, self.positive} and repeat == 3 else verdict)
            for case_id, repeat, verdict in self.rows
        )
        result = reference.compare_reference(reference.SliceReference((previous,)), current, VERSION)
        self.assertEqual(result.regressed, tuple(sorted((self.control, self.positive))))
        self.assertEqual(result.gained, (self.other_control,))
        self.assertEqual(result.ceiling, ())
        self.assertTrue(result.stale)
        self.assertEqual(result.outcome, "regressed")

    def test_comparison_ceiling_defaults_to_empty(self) -> None:
        result = reference.Comparison("current", TAG, (), (), (), (), False)
        self.assertEqual(result.ceiling, ())


class Serialization(unittest.TestCase):
    """The file is canonical JSON rather than an editable report."""

    def test_both_formats_round_trip_without_changing_their_bytes(self) -> None:
        values = (
            replace(_file(), format=1, verdict=None),
            _file(),
            replace(_file(), generation_id=GENERATION, verdict="fail"),
        )
        for value in values:
            with self.subTest(format=value.format, generation=value.generation_id), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = _write(root, value)
                before = path.read_text(encoding="utf-8")
                loaded = reference.read_reference(root, "extraction", {"cases": LISTS["cases"]}, VERSION)
                self.assertEqual(loaded.findings, ())
                assert loaded.reference is not None
                self.assertEqual(loaded.reference.files, (value,))
                self.assertEqual(reference.serialize_reference(loaded.reference.files[0]), before)
                document = json.loads(before)
                self.assertEqual("generation_id" in document, value.format == 2)
                self.assertEqual("verdict" in document, value.format == 2)

    def test_generation_reader_uses_the_loaded_files_shared_header(self) -> None:
        for format_value, generation, verdict in (
            (1, None, None),
            (reference.FORMAT_VERSION, None, "pass"),
            (reference.FORMAT_VERSION, GENERATION, "pass"),
        ):
            with self.subTest(format=format_value, generation=generation), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                for list_name in LISTS:
                    value = replace(
                        _file(list_name), format=format_value, generation_id=generation,
                        verdict=cast(reference.Verdict | None, verdict),
                    )
                    _write(root, value)
                loaded = reference.read_reference(root, "extraction", LISTS, VERSION)
                self.assertEqual(loaded.findings, ())
                assert loaded.reference is not None
                self.assertEqual(reference.reference_generation(loaded.reference), generation)

    def test_serialization_is_key_ordered_ascii_and_newline_terminated(self) -> None:
        text = reference.serialize_reference(
            _file(
                cases={
                    "extraction-002": "fail",
                    "extraction-001": "pass",
                }
            )
        )
        document = json.loads(text)
        self.assertEqual(tuple(document), tuple(sorted(document)))
        self.assertEqual(tuple(document["cases"]), ("extraction-001", "extraction-002"))
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(text, reference.serialize_reference(_file(cases=dict(reversed(tuple(document["cases"].items()))))))


class Reader(unittest.TestCase):
    """The reader collects content-free findings and distinguishes absence."""

    def test_reference_accepts_a_case_id_through_its_synthetic_pattern(self) -> None:
        case_id = "research-qa-retrieval-999999"
        slice_name = "research-qa-retrieval"
        value = replace(_file("synthetic", cases={case_id: "pass"}), slice=slice_name)
        lists = {value.list: (case_id,)}
        # The general-smoke pattern overlaps synthetic IDs. Remove it so the
        # read proves admission through the synthetic pattern itself.
        base_patterns = tuple(
            spec.id_pattern for spec in SHAPE_REGISTRY.values() if spec.id_pattern != GENERAL_SMOKE_ID_PATTERN
        )
        self.assertFalse(any(pattern.fullmatch(case_id) for pattern in base_patterns))
        self.assertIsNotNone(synthetic.synthetic_id_pattern("retrieval").fullmatch(case_id))
        patterns = tuple(pattern for pattern in reference._CASE_ID_PATTERNS if pattern != GENERAL_SMOKE_ID_PATTERN)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write(root, value)
            with patch.object(reference, "_CASE_ID_PATTERNS", base_patterns):
                refused = reference.read_reference(root, slice_name, lists, VERSION)
            self.assertIsNone(refused.reference)
            self.assertTrue(any(finding.id == case_id and finding.rule == "case id pattern" for finding in refused.findings))
            with patch.object(reference, "_CASE_ID_PATTERNS", patterns):
                accepted = reference.read_reference(root, slice_name, lists, VERSION)
        self.assertEqual(accepted.findings, ())
        self.assertEqual(accepted.reference, reference.SliceReference((value,)))

    def test_format_two_requires_valid_generation_and_run_verdict_headers(self) -> None:
        invalid: tuple[tuple[str, object], ...] = (
            ("generation_id", "fictitious-not-a-generation"), ("generation_id", 1),
            ("verdict", "fictitious-unknown-verdict"), ("verdict", None), ("verdict", False),
        )
        for key, value in invalid:
            with self.subTest(key=key, value=value), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = _write(root, _file())
                document = json.loads(path.read_text())
                document[key] = value
                path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
                result = reference.read_reference(root, "extraction", {"cases": LISTS["cases"]}, VERSION)
                self.assertIsNone(result.reference)
                self.assertTrue(any(key in finding.rule for finding in result.findings))
                self.assertTrue(all(finding.fix == "Restore the reference file from the release checkout, then retry." for finding in result.findings))
        for key in ("generation_id", "verdict"):
            with self.subTest(missing=key), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = _write(root, _file())
                document = json.loads(path.read_text())
                del document[key]
                path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
                result = reference.read_reference(root, "extraction", {"cases": LISTS["cases"]}, VERSION)
                self.assertIsNone(result.reference)
                self.assertTrue(any(finding.rule == f"missing key {key!r}" for finding in result.findings))

    def test_unsupported_format_is_refused_by_its_format_number(self) -> None:
        for number in (3, True, "2", None):
            with self.subTest(format=number), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = _write(root, _file())
                document = json.loads(path.read_text())
                document["format"] = number
                path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
                result = reference.read_reference(root, "extraction", {"cases": LISTS["cases"]}, VERSION)
                self.assertIsNone(result.reference)
                self.assertTrue(any(finding.rule == "format number" for finding in result.findings))

    def test_no_reference_is_absent_not_malformed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = reference.read_reference(directory, "extraction", LISTS, VERSION)
        self.assertIsNone(result.reference)
        self.assertEqual(result.findings, ())

    def test_bad_file_and_case_findings_name_locations_not_case_text(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            value = _file(cases={"extraction-001": "pass"})
            path = _write(Path(directory), value)
            document = json.loads(path.read_text(encoding="utf-8"))
            document["cases"]["extraction-001"] = "maybe"
            document["question"] = "[FICTIONAL TEST QUESTION — never print this]"
            path.write_text(json.dumps(document), encoding="utf-8")
            result = reference.read_reference(directory, "extraction", {"cases": LISTS["cases"]}, VERSION)
        rendered = "\n".join(finding.text() for finding in result.findings)
        self.assertIsNone(result.reference)
        self.assertIn("eval/reference/extraction/cases.json", rendered)
        self.assertIn("id extraction-001", rendered)
        self.assertNotIn("FICTIONAL TEST QUESTION", rendered)

    def test_case_findings_use_file_and_id_without_case_text(self) -> None:
        cases: tuple[tuple[dict[str, reference.Verdict], str], ...] = (
            ({"extraction-001": cast(reference.Verdict, "maybe")}, "extraction-001"),
            ({"not-a-case": "pass"}, "not-a-case"),
            ({"extraction-005": "pass"}, "extraction-005"),
        )
        for case_values, case_id in cases:
            with self.subTest(case_id=case_id), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                value = _file(cases=case_values)
                path = _write(root, value)
                result = reference.read_reference(
                    root,
                    "extraction",
                    {"cases": LISTS["cases"]},
                    VERSION,
                )
            matching = tuple(finding for finding in result.findings if finding.id == case_id)
            self.assertTrue(matching)
            self.assertTrue(all(finding.file == path.relative_to(root).as_posix() for finding in matching))
            self.assertTrue(all("question" not in finding.rule for finding in matching))

    def test_header_disagreement_across_slice_files_is_malformed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write(root, _file(cases={"extraction-001": "pass"}))
            _write(root, _file("other", cases={"extraction-005": "pass"}, hardware_profile="other-profile"))
            result = reference.read_reference(root, "extraction", LISTS, VERSION)
        self.assertIsNone(result.reference)
        self.assertTrue(any("hardware_profile disagrees" in finding.rule for finding in result.findings))
        self.assertTrue(any(finding.file.endswith("other.json") for finding in result.findings))

    def test_a_candidate_list_requires_its_own_file_beside_an_existing_reference(self) -> None:
        name = "research-qa-retrieval"
        existing = replace(_file(cases={"research-qa-801": "pass"}), slice=name)
        candidate = replace(_file("candidates", cases={"research-qa-802": "pass"}), slice=name)
        lists = {entry.list: tuple(entry.cases) for entry in (existing, candidate)}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write(root, existing)
            partial = reference.read_reference(root, name, lists, VERSION)
            path = _write(root, candidate)
            complete = reference.read_reference(root, name, lists, VERSION)

        self.assertIsNone(partial.reference)
        self.assertEqual(
            [(finding.file, finding.rule) for finding in partial.findings],
            [(path.relative_to(root).as_posix(), "id list has no reference file (partial reference)")],
        )
        self.assertEqual(complete.findings, ())
        assert complete.reference is not None
        self.assertCountEqual(complete.reference.files, (existing, candidate))

    def test_partial_reference_is_malformed_not_absent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _write(Path(directory), _file(cases={"extraction-001": "pass"}))
            result = reference.read_reference(directory, "extraction", LISTS, VERSION)
        self.assertIsNone(result.reference)
        self.assertTrue(any("partial reference" in finding.rule for finding in result.findings))

    def test_hand_edited_bytes_are_refused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            value = _file(cases={"extraction-001": "pass"})
            path = _write(root, value)
            path.write_text(path.read_text(encoding="utf-8").replace("\n", "\n\n", 1), encoding="utf-8")
            result = reference.read_reference(root, "extraction", {"cases": ("extraction-001",)}, VERSION)
        self.assertIsNone(result.reference)
        self.assertTrue(any("canonical serialization" in finding.rule for finding in result.findings))

    def test_another_versions_files_are_never_judged_by_this_sets_id_lists(self) -> None:
        """A set-version bump reaches the writer, not the restore-or-remove fix.

        The checks that read the loaded set's id lists say nothing about a
        reference recorded under another version, so they must not condemn it
        as malformed before the comparison can call it other-version.
        """

        older = "eval-v-fictitious-older"
        cases: tuple[tuple[str, dict[str, reference.Verdict]], ...] = (
            # an id this set's list no longer names
            ("cases", {"extraction-001": "pass", "extraction-099": "fail"}),
            # a whole id list this set no longer has
            ("gone", {"extraction-001": "pass"}),
        )
        for list_name, case_values in cases:
            with self.subTest(list_name=list_name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                _write(root, _file(list_name, cases=case_values, eval_set_version=older))
                result = reference.read_reference(
                    root, "extraction", {"cases": ("extraction-001",)}, VERSION
                )
                self.assertEqual(result.findings, ())
                self.assertIsNotNone(result.reference)
                comparison = reference.compare_reference(result.reference, {}, VERSION)
                self.assertEqual(comparison.outcome, "other-version")

    def test_a_mixed_version_slice_is_malformed_on_its_header_disagreement(self) -> None:
        """Files left behind by a bump disagree, so removal stays deliberate."""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write(root, _file("cases", cases={"extraction-001": "pass"}))
            _write(root, _file("other", cases={}, eval_set_version="eval-v-fictitious-older"))
            result = reference.read_reference(root, "extraction", LISTS, VERSION)
        self.assertIsNone(result.reference)
        self.assertTrue(
            any("eval_set_version disagrees" in finding.rule for finding in result.findings),
            tuple(finding.rule for finding in result.findings),
        )


class CommittedReferences(unittest.TestCase):
    """Check the headers, coverage, and bytes of committed reference files.

    A reference with files must cover every list. In the export tree a
    reference file leaves with its id list and the cases it names. When a
    slice's entire set of lists leaves, its reference directory leaves whole.
    """

    def _loaded(self) -> LoadedSet:
        court_result = courts.load_court_map(courts.default_courts_path())
        assert court_result.court_map is not None
        result = load_set(ROOT / SET_ROOT, court_result.court_map.courts)
        self.assertEqual(result.findings, ())
        assert result.loaded is not None
        return result.loaded

    def test_committed_legacy_files_load_and_serialize_with_their_original_headers(self) -> None:
        loaded = self._loaded()
        for directory in sorted((ROOT / reference.REFERENCE_ROOT).iterdir()):
            if not directory.is_dir():
                continue
            with self.subTest(slice=directory.name):
                if directory.name not in loaded.slice_lists:
                    relative = directory.relative_to(ROOT).as_posix()
                    self.fail(
                        f"Reference directory {relative!r} has no slice in the loaded set. "
                        f"Omit {relative + '/'!r} whole in .gitattributes and tools/exportboundary.py "
                        "with its id lists."
                    )
                result = reference.read_reference(
                    ROOT, directory.name, loaded.slice_lists[directory.name], loaded.version,
                )
                self.assertEqual(result.findings, ())
                if result.reference is None:
                    self.assertEqual(tuple(directory.glob("*.json")), ())
                    continue
                for value in result.reference.files:
                    path = directory / f"{value.list}.json"
                    text = path.read_text(encoding="utf-8")
                    document = json.loads(text)
                    self.assertEqual(value.format, document["format"])
                    if value.format == 1:
                        self.assertIsNone(value.generation_id)
                        self.assertIsNone(value.verdict)
                        self.assertNotIn("generation_id", document)
                        self.assertNotIn("verdict", document)
                    self.assertEqual(reference.serialize_reference(value), text)

    def test_the_committed_reference_loads_without_a_finding(self) -> None:
        loaded = self._loaded()
        slice_lists = dict(loaded.slice_lists["extraction"])
        harvest_gone = absent_from_export("eval/reference/extraction/harvest.json", ROOT)
        if harvest_gone:
            slice_lists.pop("harvest", None)
        else:
            self.assertTrue((ROOT / "eval" / "reference" / "extraction" / "harvest.json").is_file())
        self.assertTrue((ROOT / "eval" / "reference" / "extraction" / "invented.json").is_file())

        result = reference.read_reference(
            ROOT, "extraction", slice_lists, loaded.version
        )
        self.assertEqual(
            tuple(finding.text() for finding in result.findings),
            (),
        )
        self.assertIsNotNone(result.reference)

    def test_the_committed_reference_is_current_against_the_committed_set(self) -> None:
        loaded = self._loaded()
        slice_result = run_extraction(loaded, "extraction", _engine_free_context())
        current = reference.fold_repeats(
            tuple((case.case_id, case.repeat, case.verdict) for case in slice_result.results)
        )
        slice_lists = dict(loaded.slice_lists["extraction"])
        if absent_from_export("eval/reference/extraction/harvest.json", ROOT):
            slice_lists.pop("harvest", None)
            current = {
                case_id: verdict
                for case_id, verdict in current.items()
                if case_id in set(slice_lists.get("invented", ()))
            }
        result = reference.read_reference(
            ROOT, "extraction", slice_lists, loaded.version
        )
        comparison = reference.compare_reference(
            result.reference, current, loaded.version
        )
        # Nothing may regress against the committed reference. Staleness is not
        # a failure: a cycle that grows the set moves gained/new/dropped, and
        # the release re-records at its own tag (ruling (d)).
        self.assertEqual(comparison.regressed, ())
        self.assertIn(comparison.outcome, ("current", "stale"), comparison)

    def test_a_planted_regression_fails_against_the_committed_reference(self) -> None:
        """The hosted half of criterion 4: the bounds pass, the list still blocks."""

        loaded = self._loaded()
        result = reference.read_reference(
            ROOT,
            "extraction",
            loaded.slice_lists["extraction"],
            loaded.version,
        )
        assert result.reference is not None
        passing = {
            case_id
            for file in result.reference.files
            for case_id, verdict in file.cases.items()
            if verdict == "pass"
        }

        with tempfile.TemporaryDirectory() as directory:
            copy = Path(directory) / "eval-v1"
            shutil.copytree(ROOT / SET_ROOT, copy)
            planted = _plant_one_key(copy, passing)
            court_result = courts.load_court_map(courts.default_courts_path())
            assert court_result.court_map is not None
            planted_result = load_set(copy, court_result.court_map.courts)
            self.assertEqual(planted_result.findings, ())
            assert planted_result.loaded is not None
            slice_result = run_extraction(
                planted_result.loaded, "extraction", _engine_free_context()
            )

        current = reference.fold_repeats(
            tuple((case.case_id, case.repeat, case.verdict) for case in slice_result.results)
        )
        comparison = reference.compare_reference(result.reference, current, loaded.version)
        self.assertEqual(comparison.outcome, "regressed")
        self.assertIn(planted, comparison.regressed)
        # The scorer's own bounds still hold — the failure a mean hides.
        self.assertTrue(slice_result.verdict)


def _engine_free_context() -> RunContext:
    """The context of a slice that reaches no engine; the extraction runner ignores it."""

    return RunContext(RealHost(), "/rendered", "/rendered", None, None, 1, lambda _line: None)


def _plant_one_key(set_root: Path, passing: set[str]) -> str:
    """Flip one reference-passing case's keyed object to seed a changed result."""

    for path in sorted(set_root.glob("build-gates/*.jsonl")):
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        for index, line in enumerate(lines):
            case = json.loads(line)
            if case.get("id") not in passing:
                continue
            for obj in case.get("expected", {}).get("objects", []):
                if isinstance(obj.get("key"), str) and obj["key"]:
                    obj["key"] = obj["key"] + "zz"
                    lines[index] = json.dumps(case, ensure_ascii=False) + "\n"
                    path.write_text("".join(lines), encoding="utf-8")
                    return cast(str, case["id"])
    raise AssertionError("no reference-passing case with a keyed object was found")


if __name__ == "__main__":
    unittest.main()
