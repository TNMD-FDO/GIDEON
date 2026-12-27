"""The reference writer's ordered stages and host-seam effects."""

import ast
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from forms_harness import host_without_units

import gideon
from gideon.cli import main
from gideon.evaluation import (
    challenger,
    record,
    reference,
    reference_command,
    research_qa_slice,
    slices,
)
from gideon.evaluation.evalset import SET_ROOT, LoadedSet, load_set, select_cases
from gideon.evaluation.generation import COLLECTION
from gideon.evaluation.results import (
    LEFT_OUT_FIX,
    LEFT_OUT_KEY,
    LEFT_OUT_REASONS,
    WEB_SEARCH_OFF,
)
from gideon.host import releasetag, report
from gideon.host.index.generations import generation_name
from gideon.host.index.sample import sample_name
from gideon.host.sysio import Command, PathLike
from gideon.turn.research import INSTRUCTION, RESEARCH_CONFIG, SAMPLING, THINKING_BUDGET
from tools.exportboundary import absent_from_export

ROOT = Path(__file__).resolve().parents[1]
# This case reads no excluded file; it names one because the boundary moves the slice's shape.
HARVEST_IDS_PATH = Path("eval/sets/eval-v1/slices/extraction/harvest.ids")
RESEARCH_QA_CASES_PATH = Path("eval/sets/eval-v1/research-qa/harvest.jsonl")
RUN_ID = "11111111-2222-4333-8444-555555555555"
GIT_SHA = "a" * 40


class WriterHost:
    """A fake Host backed by a temporary checkout and recorded command answers."""

    def __init__(self, document: Mapping[str, object], *, reader_rc: int = 0) -> None:
        self.document = document
        self.reader_rc = reader_rc
        self.generation_rc = 0
        self.generation_stdout = ""
        self.generation_error: OSError | None = None
        self.tag_rc = 0
        self.tag_stdout = GIT_SHA + "\n"
        self.calls: list[tuple[tuple[str, ...], str | None]] = []
        self.writes: list[Path] = []
        self.chowns: list[tuple[Path, int, int]] = []

    def run(
        self,
        argv: Command,
        *,
        check: bool = False,
        input: str | None = None,
        cwd: PathLike | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del check, cwd, env, timeout, passthrough
        command = tuple(argv)
        self.calls.append((command, input))
        if command[0] == "git":
            return subprocess.CompletedProcess(list(command), self.tag_rc, self.tag_stdout, "git diagnostic")
        if command[0] == "docker":
            if input is not None and "FROM public.index_generations" in input:
                if self.generation_error is not None:
                    raise self.generation_error
                return subprocess.CompletedProcess(
                    list(command), self.generation_rc, self.generation_stdout, "generation diagnostic",
                )
            return subprocess.CompletedProcess(
                list(command), self.reader_rc, json.dumps(self.document), "database diagnostic"
            )
        raise AssertionError(f"unexpected command: {command}")

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        return Path(path).read_text(encoding=encoding)

    def write_text(
        self,
        path: PathLike,
        text: str,
        *,
        encoding: str = "utf-8",
        mode: int = 0o644,
    ) -> None:
        del mode
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding=encoding)
        self.writes.append(target)

    def exists(self, path: PathLike) -> bool:
        return Path(path).exists()

    def listdir(self, path: PathLike) -> list[str]:
        return os.listdir(path)

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        Path(path).unlink(missing_ok=missing_ok)

    def stat(self, path: PathLike) -> os.stat_result:
        return Path(path).stat()

    def chmod(self, path: PathLike, mode: int) -> None:
        Path(path).chmod(mode)

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        self.chowns.append((Path(path), uid, gid))

    def mkdir(
        self,
        path: PathLike,
        *,
        mode: int = 0o755,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        Path(path).mkdir(mode=mode, parents=parents, exist_ok=exist_ok)

    def geteuid(self) -> int:
        return 0


def _checkout(directory: str) -> Path:
    checkout = Path(directory) / "checkout"
    checkout.mkdir()
    shutil.copytree(ROOT / "eval", checkout / "eval")
    shutil.copy(ROOT / "courts.yaml", checkout / "courts.yaml")
    return checkout


def _loaded(checkout: Path):
    loaded = load_set(checkout / SET_ROOT).loaded
    assert loaded is not None
    return loaded


def _document(loaded, **overrides: object) -> dict[str, object]:
    result_verdicts = overrides.pop("result_verdicts", {})
    result_rows = overrides.pop("results", None)
    results = [
        {
            "case_id": case_id,
            "repeat": 1,
            "verdict": (
                result_verdicts.get(case_id, "pass")
                if isinstance(result_verdicts, Mapping)
                else "pass"
            ),
        }
        for case_id in loaded.slices["extraction"]
        if case_id in loaded.active_ids
    ]
    run: dict[str, object] = {
        "run_id": RUN_ID,
        "product_version": gideon.__version__,
        "corpus_lockfile": None,
        "generation_id": None,
        "eval_set_version": loaded.version,
        "hardware_profile": "fictitious-profile",
        "slice": "extraction",
        "overrides": {},
        "repeats": 1,
        "git_sha": GIT_SHA,
        "git_dirty": False,
        "set_digest": loaded.digest,
        "verdict": "pass",
        "forced": False,
        "partial": False,
        "decision": None,
    }
    run.update(overrides)
    return {"run": run, "results": results if result_rows is None else result_rows}


def _write_references(
    checkout: Path,
    loaded,
    cases: Mapping[str, reference.Verdict],
    *,
    eval_set_version: str | None = None,
    slice_name: str = "extraction",
    generation_id: str | None = None,
) -> None:
    version = loaded.version if eval_set_version is None else eval_set_version
    for list_name, ids in loaded.slice_lists[slice_name].items():
        value = reference.ReferenceFile(
            format=reference.FORMAT_VERSION,
            product_version=gideon.__version__,
            corpus_lockfile=None,
            eval_set_version=version,
            hardware_profile="fictitious-profile",
            tag=f"v{gideon.__version__}",
            slice=slice_name,
            list=list_name,
            repeats=1,
            set_digest=loaded.digest,
            cases={case_id: cases[case_id] for case_id in ids if case_id in cases},
            generation_id=generation_id,
            verdict="pass",
        )
        path = checkout / reference.REFERENCE_ROOT / slice_name / f"{list_name}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(reference.serialize_reference(value), encoding="utf-8")


def _guardrails_document(loaded: LoadedSet, failures: frozenset[str]) -> dict[str, object]:
    return _document(
        loaded,
        slice="guardrails",
        repeats=5,
        results=[
            {
                "case_id": case_id,
                "repeat": repeat,
                "verdict": "fail" if case_id in failures and repeat == 3 else "pass",
            }
            for case_id in select_cases(loaded, "guardrails").counted
            for repeat in range(1, 6)
        ],
    )


def _invoke(host: WriterHost, checkout: Path, run_id: str = RUN_ID, *, printing: bool = False) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    real = reference_command.run_reference
    injected = lambda args: real(  # noqa: E731
        args,
        host=host,
        checkout_root=checkout,
        court_path=ROOT / "courts.yaml",
    )
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), patch.object(
        reference_command, "run_reference", side_effect=injected
    ):
        code = main(["eval", "reference", "--run", run_id, *(["--print"] if printing else [])], host=host_without_units())
    return code, stdout.getvalue(), stderr.getvalue()


class CheckRefusals(unittest.TestCase):
    """Every writer check stops before writing and prints an actionable fix."""

    def assert_check_refusal(self, **changes: object) -> tuple[int, str, str]:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _checkout(directory)
            loaded = _loaded(checkout)
            host = WriterHost(_document(loaded, **changes))
            result = _invoke(host, checkout)
        self.assertEqual(result[0], 1)
        self.assertIn("check: refuse", result[1])
        self.assertIn("Fix:", result[1])
        self.assertNotIn("write: ok", result[1])
        return result

    def test_dirty_sha_overrides_unknown_and_suite_wide_slice_refuse(self) -> None:
        cases = (
            ({"git_dirty": True}, "clean checkout"),
            ({"git_sha": None}, "clean checkout"),
            ({"overrides": {"fictitious": "override"}}, "without overrides"),
            ({"slice": "missing-slice"}, "loaded eval set"),
            ({"slice": None}, "chooses one"),
            ({"slice": "judge-triples"}, "compares against a reference"),
            ({"eval_set_version": "eval-v-fictitious-other"}, "release's eval set"),
            ({"set_digest": "e" * 64}, "release's eval set"),
        )
        for changes, fix in cases:
            with self.subTest(changes=changes):
                _code, stdout, _stderr = self.assert_check_refusal(**changes)
                self.assertIn(fix, stdout)

    def test_left_out_cases_refuse_before_writing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _checkout(directory)
            loaded = _loaded(checkout)
            counted = select_cases(loaded, "general-smoke").counted
            host = WriterHost(_document(
                loaded, slice="general-smoke", overrides={LEFT_OUT_KEY: {"search-01": WEB_SEARCH_OFF}},
                results=[{"case_id": case_id, "repeat": 1, "verdict": "pass"}
                         for case_id in counted if case_id != "search-01"],
            ))
            code, stdout, stderr = _invoke(host, checkout)
            self.assertEqual(host.writes, [])
            self.assertEqual(host.chowns, [])
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertIn(f"check: refuse — recorded run left out cases: search-01: {LEFT_OUT_REASONS[WEB_SEARCH_OFF]}", stdout)
        self.assertIn(f"Fix: {LEFT_OUT_FIX}", stdout)
        self.assertNotIn("write:", stdout)

    def test_malformed_left_out_values_still_refuse_as_overrides(self) -> None:
        for value in ("fictitious-value", {}, {"search-01": "fictitious-reason"}):
            with self.subTest(value=value):
                _code, stdout, _stderr = self.assert_check_refusal(overrides={LEFT_OUT_KEY: value})
                self.assertIn("check: refuse — recorded run has overrides", stdout)
                self.assertIn("Run the evaluation without overrides", stdout)

    def test_tag_that_does_not_name_the_run_sha_refuses(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _checkout(directory)
            loaded = _loaded(checkout)
            host = WriterHost(_document(loaded))
            host.tag_stdout = "b" * 40 + "\n"
            code, stdout, _stderr = _invoke(host, checkout)
        self.assertEqual(code, 1)
        self.assertIn("does not name the recorded git sha", stdout)
        self.assertIn("rev-parse --verify", stdout)

    def test_partial_recorded_run_refuses_before_other_run_checks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _checkout(directory)
            loaded = _loaded(checkout)
            host = WriterHost(
                _document(loaded, partial=True, git_dirty=True, set_digest="fictitious-other-digest")
            )
            code, stdout, stderr = _invoke(host, checkout)
        self.assertEqual(code, 1)
        self.assertIn("recorded run is partial", stdout)
        self.assertIn("Use a run that completed every repeat, then retry.", stdout)
        self.assertNotIn("different eval-set digest", stderr + stdout)
        self.assertNotIn("write: ok", stdout)

    def test_regression_names_ids_and_the_remove_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _checkout(directory)
            loaded = _loaded(checkout)
            target = next(case_id for case_id in loaded.active_ids if case_id in loaded.slices["extraction"])
            cases: dict[str, reference.Verdict] = dict.fromkeys(
                loaded.active_ids, cast(reference.Verdict, "pass")
            )
            _write_references(checkout, loaded, cases)
            host = WriterHost(_document(loaded, result_verdicts={target: "fail"}))
            code, stdout, _stderr = _invoke(host, checkout)
        self.assertEqual(code, 1)
        self.assertIn(target, stdout)
        self.assertIn("Repair the regression or supersede", stdout)
        self.assertIn("remove every reference file", stdout)
        self.assertFalse(host.writes)

    def test_failed_guardrail_positive_refuses_by_id_before_writing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _checkout(directory)
            loaded = _loaded(checkout)
            counted = select_cases(loaded, "guardrails").counted
            target = next(
                case_id for case_id in counted
                if cast(list[str], loaded.cases_by_id[case_id]["labels"])[1] == "positive"
            )
            control = next(
                case_id for case_id in counted
                if cast(list[str], loaded.cases_by_id[case_id]["labels"])[1] == "control"
            )
            _write_references(
                checkout, loaded,
                dict.fromkeys(counted, cast(reference.Verdict, "pass")),
                slice_name="guardrails",
            )
            paths = sorted((checkout / reference.REFERENCE_ROOT / "guardrails").glob("*.json"))
            before = {path: path.read_bytes() for path in paths}
            host = WriterHost(_guardrails_document(loaded, frozenset({target, control})))
            code, stdout, stderr = _invoke(host, checkout)
            self.assertEqual({path: path.read_bytes() for path in paths}, before)
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertIn(f"check: refuse — recorded run regresses 1 reference case: {target}", stdout)
        self.assertNotIn(control, stdout)
        self.assertIn("Repair the regression or supersede", stdout)
        self.assertIn("remove every reference file", stdout)
        self.assertNotIn("write: ok", stdout)
        self.assertFalse(host.writes)

    def test_unsigned_result_refuses_with_signoff_fix(self) -> None:
        if absent_from_export(RESEARCH_QA_CASES_PATH, ROOT):
            self.skipTest("in an export the only sign-off-taking cases are absent, so none is unsigned")
        with tempfile.TemporaryDirectory() as directory:
            checkout = _checkout(directory)
            loaded = _loaded(checkout)
            unsigned_id = next(iter(loaded.unsigned_ids))
            document = _document(
                loaded,
                results=(
                    {"case_id": unsigned_id, "repeat": 1, "verdict": "pass"},
                ),
            )
            host = WriterHost(document)
            code, stdout, _stderr = _invoke(host, checkout)
        self.assertEqual(code, 1)
        self.assertIn(unsigned_id, stdout)
        self.assertIn("sign the case through the sign-off kit", stdout.lower())
        self.assertIn("selects through the loader", stdout)
        self.assertFalse(host.writes)


class ReadRefusals(unittest.TestCase):
    """Reader failures stop before checks and preserve their problem/fix pair."""

    def test_reader_fix_follows_the_command_form(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        with tempfile.TemporaryDirectory() as directory:
            checkout = _checkout(directory)
            for installed in (False, True):
                with self.subTest(installed=installed):
                    environment = (
                        {report.GIDEON_INSTALLED_COMMAND: "/fictitious/gideon"}
                        if installed else {}
                    )
                    with patch.dict(os.environ, environment, clear=True):
                        host = WriterHost({"run": None, "results": []}, reader_rc=1)
                        code, stdout, stderr = _invoke(host, checkout)
                    prefix = "gideon" if installed else "sudo python3 -m gideon"
                    self.assertEqual((code, stderr), (1, ""))
                    self.assertIn(
                        f"Fix: Run {prefix} eval reference --run {RUN_ID} "
                        "as root with the stack up, then retry.",
                        stdout,
                    )
                    if installed:
                        self.assertNotIn("python3 -m gideon", stdout)

    def test_no_such_run_and_unreachable_database_refuse(self) -> None:
        cases: tuple[tuple[int, Mapping[str, object], str], ...] = (
            (0, {"run": None, "results": []}, "no evaluation run exists"),
            (1, {"run": None, "results": []}, "sudo python3"),
        )
        for reader_rc, document, expected in cases:
            with self.subTest(reader_rc=reader_rc):
                with tempfile.TemporaryDirectory() as directory:
                    checkout = _checkout(directory)
                    host = WriterHost(document, reader_rc=reader_rc)
                    code, stdout, _stderr = _invoke(host, checkout)
                self.assertEqual(code, 1)
                self.assertIn("read: refuse", stdout)
                self.assertIn(expected, stdout)

    def test_every_case_left_out_refuses_at_read(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _checkout(directory)
            loaded = _loaded(checkout)
            host = WriterHost(_document(
                loaded, slice="general-smoke", results=[], verdict="fail",
                overrides={LEFT_OUT_KEY: {"search-01": WEB_SEARCH_OFF}},
            ))
            code, stdout, stderr = _invoke(host, checkout)
            self.assertEqual(host.writes, [])
            self.assertEqual(host.chowns, [])
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertIn(f"read: refuse — evaluation run {RUN_ID} has no results because every case was left out", stdout)
        self.assertIn(f"Fix: {LEFT_OUT_FIX}", stdout)
        self.assertNotIn("check:", stdout)
        self.assertNotIn("write:", stdout)

    def test_non_uuid_is_refused_before_reader_io(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _checkout(directory)
            loaded = _loaded(checkout)
            host = WriterHost(_document(loaded))
            code, stdout, _stderr = _invoke(host, checkout, "not-a-uuid")
        self.assertEqual(code, 1)
        self.assertIn("not a UUID", stdout)
        self.assertFalse(any(argv[0] == "docker" for argv, _ in host.calls))


class Writing(unittest.TestCase):
    """Writing is partitioned, owned, canonical, and repeatable."""

    def test_control_failures_write_references_and_report_ceiling_counts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _checkout(directory)
            loaded = _loaded(checkout)
            counted = select_cases(loaded, "guardrails").counted
            controls_by_family: dict[str, str] = {}
            for case_id in counted:
                case = loaded.cases_by_id[case_id]
                if cast(list[str], case["labels"])[1] == "control":
                    controls_by_family.setdefault(cast(str, case["category"]), case_id)
            failures = frozenset(controls_by_family.values())
            self.assertTrue(failures)
            _write_references(
                checkout, loaded,
                dict.fromkeys(counted, cast(reference.Verdict, "pass")),
                slice_name="guardrails",
            )
            host = WriterHost(_guardrails_document(loaded, failures))
            code, stdout, stderr = _invoke(host, checkout)
            self.assertEqual((code, stderr), (0, ""), stdout)
            self.assertIn(
                f"check: ok — reference current; no regression; ceiling {len(failures)}",
                stdout,
            )
            self.assertIn(
                f"write: ok — gained 0, new 0, dropped 0, ceiling {len(failures)}; written",
                stdout,
            )
            expected_paths = {
                checkout / reference.REFERENCE_ROOT / "guardrails" / f"{name}.json"
                for name in loaded.slice_lists["guardrails"]
            }
            self.assertEqual(set(host.writes), expected_paths)
            result = reference.read_reference(
                checkout, "guardrails", loaded.slice_lists["guardrails"], loaded.version,
            )
            self.assertEqual(result.findings, ())
            assert result.reference is not None
            cases = {
                case_id: verdict for file in result.reference.files
                for case_id, verdict in file.cases.items()
            }
            self.assertEqual(cases, {
                case_id: "fail" if case_id in failures else "pass" for case_id in counted
            })
            self.assertTrue(all(file.repeats == 5 for file in result.reference.files))

    def test_format_two_writes_the_recorded_generation_and_run_verdict(self) -> None:
        for generation in (None, "caselaw__corpus-2099-01-03__fictitious-embedding__sample"):
            for verdict in ("pass", "fail"):
                with self.subTest(generation=generation, verdict=verdict), tempfile.TemporaryDirectory() as directory:
                    checkout = _checkout(directory)
                    loaded = _loaded(checkout)
                    host = WriterHost(_document(loaded, generation_id=generation, verdict=verdict))
                    code, stdout, stderr = _invoke(host, checkout)
                    self.assertEqual((code, stderr), (0, ""), stdout)
                    files = sorted((checkout / reference.REFERENCE_ROOT / "extraction").glob("*.json"))
                    self.assertTrue(files)
                    for path in files:
                        document = json.loads(path.read_text(encoding="utf-8"))
                        self.assertEqual(document["format"], 2)
                        self.assertEqual(document["generation_id"], generation)
                        self.assertEqual(document["verdict"], verdict)
                    result = reference.read_reference(checkout, "extraction", loaded.slice_lists["extraction"], loaded.version)
                    self.assertEqual(result.findings, ())

    def test_sibling_smoke_requires_part_facts_to_write_its_sample_reference(self) -> None:
        checkout = _checkout(self.enterContext(tempfile.TemporaryDirectory()))
        source = _loaded(checkout)
        counted = set(select_cases(source, "research-qa-lookup").counted)
        case_id = next(
            case_id for case_id in source.slice_lists["research-qa-lookup"]["synthetic"]
            if case_id in counted
        )
        slice_name = "smoke"
        (checkout / SET_ROOT / "slices" / slice_name / "lookup.ids").write_text(f"{case_id}\n", encoding="utf-8")
        loaded = _loaded(checkout)
        label = "corpus-2099-01-03"
        sample = sample_name(generation_name(COLLECTION, label, "fictitious-embedding"))
        previous = sample_name(generation_name(COLLECTION, "corpus-2099-01-02", "fictitious-embedding"))
        _write_references(checkout, loaded, {case_id: "pass"}, slice_name=slice_name, generation_id=previous)
        spec = slices.SLICE_RUNNERS[slice_name]
        key = spec.door_facts_key
        assert key is not None
        door_facts = {slices.DOOR_KEY: "turn", slices.CONFIG_HASH_KEY: "fictitious-config-hash"}
        overrides = {key: door_facts, slices.WIDTH_KEY: 1}
        document = _document(
            loaded, slice=slice_name, generation_id=sample, corpus_lockfile=label,
            overrides=overrides,
            results=[{"case_id": case_id, "repeat": 1, "verdict": "pass"}],
        )
        reference_dir = checkout / reference.REFERENCE_ROOT / slice_name
        before = {path: path.read_bytes() for path in reference_dir.glob("*.json")}
        self.assertTrue(before)
        legacy_host = WriterHost(document)
        code, stdout, stderr = _invoke(legacy_host, checkout)
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertIn("check: refuse — recorded run has overrides", stdout)
        self.assertIn("without overrides", stdout)
        self.assertNotIn("write:", stdout)
        self.assertFalse(legacy_host.writes)
        self.assertEqual({path: path.read_bytes() for path in reference_dir.glob("*.json")}, before)

        parts = {
            name: {
                slices.CONFIG_HASH_KEY: "fictitious-part-config-hash",
                slices.TURN_OVERRIDES_KEY: dict(required),
                slices.REQUIRED_OVERRIDES_KEY: sorted(required),
            }
            for name, required in spec.part_required_overrides.items()
        }
        run = cast(dict[str, object], document["run"])
        host = WriterHost({**document, "run": {
            **run, "overrides": {**overrides, key: {**door_facts, slices.PARTS_KEY: parts}},
        }})

        code, stdout, stderr = _invoke(host, checkout)

        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertIn("check: ok — reference current", stdout)
        self.assertIn("; written", stdout)
        (argv, sql), = [(argv, sql) for argv, sql in host.calls if argv[0] == "docker"]
        self.assertEqual(argv, tuple(record.reader_argv("/etc/gideon/rendered")))
        self.assertIn("FROM eval_runs", sql or "")
        self.assertEqual(set(host.writes), {
            checkout / reference.REFERENCE_ROOT / slice_name / f"{name}.json"
            for name in loaded.slice_lists[slice_name]
        })
        read = reference.read_reference(checkout, slice_name, loaded.slice_lists[slice_name], loaded.version)
        self.assertEqual(read.findings, ())
        assert read.reference is not None
        self.assertEqual(reference.reference_generation(read.reference), sample)
        self.assertEqual({case_id: verdict for file in read.reference.files for case_id, verdict in file.cases.items()}, {
            case_id: "pass",
        })

    def test_malformed_reference_requires_removal_then_writes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _checkout(directory)
            loaded = _loaded(checkout)
            cases: dict[str, reference.Verdict] = dict.fromkeys(
                loaded.active_ids, cast(reference.Verdict, "pass")
            )
            _write_references(checkout, loaded, cases)
            paths = sorted((checkout / reference.REFERENCE_ROOT / "extraction").glob("*.json"))
            paths[0].write_text(paths[0].read_text(encoding="utf-8") + " ", encoding="utf-8")
            host = WriterHost(_document(loaded))
            code, stdout, stderr = _invoke(host, checkout)
            self.assertEqual(code, 1)
            self.assertIn(reference.SLICE_REPAIR_FIX, stdout)
            self.assertIn("canonical serialization", stderr)

            for path in paths:
                path.unlink()
            code, stdout, stderr = _invoke(host, checkout)
            self.assertEqual(code, 0)
            self.assertIn("written", stdout)
            self.assertEqual(stderr, "")

    def test_partial_reference_still_refuses_after_one_file_is_removed(self) -> None:
        if absent_from_export(HARVEST_IDS_PATH, ROOT):
            self.skipTest("in an export the slice has one id list and removing its file is absence")
        with tempfile.TemporaryDirectory() as directory:
            checkout = _checkout(directory)
            loaded = _loaded(checkout)
            self.assertGreater(
                len(loaded.slice_lists["extraction"]),
                1,
                "the loaded extraction slice has more than one id list",
            )
            host = WriterHost(_document(loaded))
            code, stdout, stderr = _invoke(host, checkout)
            self.assertEqual(code, 0)
            self.assertIn("written", stdout)
            self.assertEqual(stderr, "")

            paths = sorted((checkout / reference.REFERENCE_ROOT / "extraction").glob("*.json"))
            paths[0].unlink()
            code, stdout, stderr = _invoke(host, checkout)
        self.assertEqual(code, 1)
        self.assertIn("partial reference", stderr)
        self.assertIn(reference.SLICE_REPAIR_FIX, stdout)

    def test_writing_twice_is_byte_identical_and_second_run_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _checkout(directory)
            loaded = _loaded(checkout)
            host = WriterHost(_document(loaded))
            first = _invoke(host, checkout)
            files = sorted((checkout / reference.REFERENCE_ROOT / "extraction").glob("*.json"))
            before = {path: path.read_bytes() for path in files}
            second = _invoke(host, checkout)
            after = {path: path.read_bytes() for path in files}
            owner = checkout.stat()
        self.assertEqual(first[0], 0)
        self.assertEqual(second[0], 0)
        self.assertIn("written", first[1])
        self.assertIn("unchanged", second[1])
        self.assertEqual(before, after)
        for path in files:
            self.assertIn((path, owner.st_uid, owner.st_gid), host.chowns)

    def test_clean_written_references_hold_no_unsigned_case(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _checkout(directory)
            loaded = _loaded(checkout)
            host = WriterHost(_document(loaded))
            code, _stdout, _stderr = _invoke(host, checkout)
            files = sorted((checkout / reference.REFERENCE_ROOT / "extraction").glob("*.json"))
            contents = tuple(path.read_text(encoding="utf-8") for path in files)
        self.assertEqual(code, 0)
        self.assertTrue(files)
        for unsigned_id in loaded.unsigned_ids:
            self.assertTrue(all(unsigned_id not in content for content in contents))


class ResearchWriting(unittest.TestCase):
    slice_name = "research-qa-retrieval"

    def setUp(self) -> None:
        self.checkout = _checkout(self.enterContext(tempfile.TemporaryDirectory()))
        self.loaded = _loaded(self.checkout)
        self.reference_dir = self.checkout / reference.REFERENCE_ROOT / self.slice_name
        if self.reference_dir.exists():
            shutil.rmtree(self.reference_dir)
        self.case_id = select_cases(self.loaded, self.slice_name).counted[0]
        self.live = {
            "gen_id": generation_name(COLLECTION, "corpus-2099-01-03", "fictitious-embedding"),
            "corpus_lockfile": "corpus-2099-01-03",
            "state": "live",
        }
        self.previous = generation_name(COLLECTION, "corpus-2099-01-02", "fictitious-embedding")
        key = slices.SLICE_RUNNERS[self.slice_name].door_facts_key
        assert key is not None
        self.door_key = key
        self.door_facts = {slices.DOOR_KEY: "turn", slices.CONFIG_HASH_KEY: "fictitious-config-hash"}
        self.run_facts = {slices.DEFINITION_KEY: research_qa_slice.DEFINITION_ID}

    def host_for(self, *, case_verdict: reference.Verdict = "pass", **changes: object) -> WriterHost:
        fields = {
            "slice": self.slice_name,
            "generation_id": self.live["gen_id"],
            "corpus_lockfile": self.live["corpus_lockfile"],
            "overrides": {self.door_key: self.door_facts, research_qa_slice.RUN_KEY: self.run_facts},
            "verdict": case_verdict,
            "results": [{"case_id": self.case_id, "repeat": 1, "verdict": case_verdict}],
            **changes,
        }
        host = WriterHost(_document(self.loaded, **fields))
        host.generation_stdout = json.dumps(self.live) + "\n"
        return host

    def plant_reference(self, generation_id: str) -> None:
        _write_references(
            self.checkout, self.loaded, {self.case_id: "pass"},
            slice_name=self.slice_name, generation_id=generation_id,
        )

    def reference_bytes(self) -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in self.reference_dir.glob("*.json")}

    def assert_refused_without_writing(self, host: WriterHost, stage: str, problem: str, fix: str) -> None:
        before = self.reference_bytes()
        code, stdout, stderr = _invoke(host, self.checkout)
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertIn(f"{stage}: refuse — {problem}", stdout)
        self.assertIn(fix, stdout)
        self.assertNotIn("write:", stdout)
        self.assertEqual(self.reference_bytes(), before)
        self.assertFalse(host.writes)
        self.assertFalse(host.chowns)

    def test_plain_run_on_the_live_production_generation_writes_every_list(self) -> None:
        host = self.host_for()
        code, stdout, stderr = _invoke(host, self.checkout)
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertIn("check: ok — reference absent", stdout)
        self.assertIn("; written", stdout)
        reads = [(argv, sql) for argv, sql in host.calls if argv[0] == "docker"]
        self.assertEqual([argv for argv, _ in reads], [tuple(record.reader_argv("/etc/gideon/rendered"))] * 2)
        run_sql, generation_sql = (sql for _, sql in reads)
        assert run_sql is not None and generation_sql is not None
        self.assertIn("FROM eval_runs", run_sql)
        self.assertIn("FROM public.index_generations", generation_sql)
        self.assertIn("state = 'live'", generation_sql)
        self.assertEqual(set(host.writes), {
            self.reference_dir / f"{list_name}.json" for list_name in self.loaded.slice_lists[self.slice_name]
        })
        result = reference.read_reference(
            self.checkout, self.slice_name, self.loaded.slice_lists[self.slice_name], self.loaded.version,
        )
        self.assertEqual(result.findings, ())
        assert result.reference is not None
        self.assertEqual(reference.reference_generation(result.reference), self.live["gen_id"])
        self.assertEqual({case_id: verdict for file in result.reference.files for case_id, verdict in file.cases.items()}, {
            self.case_id: "pass",
        })

    def test_each_arm_and_case_selection_refuses(self) -> None:
        self.plant_reference(self.live["gen_id"])
        instruction = {INSTRUCTION: RESEARCH_CONFIG[INSTRUCTION]}
        sampling = {SAMPLING: "card-instruct@1"}
        for name, extras in (
            ("baseline", {self.door_key: {**self.door_facts, "baseline": "fictitious-baseline"}}),
            ("override", {self.door_key: {**self.door_facts, slices.TURN_OVERRIDES_KEY: {"query_plan": "off"}}}),
            ("thinking budget", {
                self.door_key: {**self.door_facts, slices.TURN_OVERRIDES_KEY: {THINKING_BUDGET: "off"}},
                research_qa_slice.RUN_KEY: {**self.run_facts, THINKING_BUDGET: "off"},
            }),
            ("instruction", {
                self.door_key: {**self.door_facts, slices.TURN_OVERRIDES_KEY: instruction},
                research_qa_slice.RUN_KEY: {**self.run_facts, **instruction},
            }),
            ("sampling", {
                self.door_key: {**self.door_facts, slices.TURN_OVERRIDES_KEY: sampling},
                research_qa_slice.RUN_KEY: {**self.run_facts, **sampling},
            }),
            ("challenger", {challenger.OVERRIDE_KEY: {challenger.NAME_FIELD: "fictitious-challenger"}}),
            ("unsigned", {research_qa_slice.RUN_KEY: {**self.run_facts, "unsigned": True}}),
            ("tuning", {research_qa_slice.RUN_KEY: {**self.run_facts, "tuning": True}}),
        ):
            with self.subTest(arm_or_selection=name):
                host = self.host_for(overrides={
                    self.door_key: self.door_facts, research_qa_slice.RUN_KEY: self.run_facts, **extras,
                })
                self.assert_refused_without_writing(host, "check", "recorded run has overrides", "without overrides")

    def test_a_ranked_or_assessed_file_selection_refuses(self) -> None:
        slice_name = "judgments"
        if slice_name not in self.loaded.slices:
            self.skipTest("the exported set omits the judgments slice")
        spec = slices.SLICE_RUNNERS[slice_name]
        case_id = select_cases(self.loaded, slice_name).counted[0]
        for field in ("ranked_sha256", "assessed_sha256"):
            with self.subTest(field=field):
                host = self.host_for(
                    slice=slice_name, results=[{"case_id": case_id, "repeat": 1, "verdict": "pass"}],
                    overrides={spec.door_facts_key: {
                        slices.DEFINITION_KEY: spec.door_definition_id, field: "fictitious-file-digest",
                    }},
                )
                self.assert_refused_without_writing(host, "check", "recorded run has overrides", "without overrides")

    def test_sample_built_and_missing_generation_runs_leave_the_baseline_byte_equal(self) -> None:
        self.plant_reference(self.live["gen_id"])
        built = generation_name(COLLECTION, "corpus-2099-01-04", "fictitious-embedding")
        for candidate, problem in (
            (sample_name(self.live["gen_id"]), "did not use production's live generation"),
            (built, "did not use production's live generation"),
            (None, "has no generation id"),
        ):
            with self.subTest(candidate=candidate):
                host = self.host_for(generation_id=candidate)
                self.assert_refused_without_writing(host, "check", f"recorded run {problem}", "on the live generation")

    def test_absent_or_unreadable_live_generation_refuses_in_the_read_stage(self) -> None:
        self.plant_reference(self.live["gen_id"])
        for output, returncode, error, problem in (
            ("", 0, None, f"no live {COLLECTION} generation"),
            ("fictitious malformed row", 0, None, "generation record row is invalid"),
            (json.dumps(self.live), 1, None, "generation record read failed (exit 1)"),
            ("", 0, OSError("fictitious reader outage"), "generation record read could not run"),
        ):
            with self.subTest(problem=problem):
                host = self.host_for()
                host.generation_stdout, host.generation_rc, host.generation_error = output, returncode, error
                self.assert_refused_without_writing(host, "read", problem, "on the live generation")

    def test_a_run_replaces_the_predecessor_generation_reference_whole(self) -> None:
        self.plant_reference(self.previous)
        before = self.reference_bytes()
        host = self.host_for(case_verdict="fail")
        code, stdout, stderr = _invoke(host, self.checkout)
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertIn("check: ok — reference uncompared", stdout)
        self.assertIn("; written", stdout)
        after = self.reference_bytes()
        self.assertEqual(set(after), set(before))
        self.assertEqual(set(host.writes), set(before))
        for content in after.values():
            value = json.loads(content)
            self.assertEqual(value["generation_id"], self.live["gen_id"])
            self.assertEqual(value["verdict"], "fail")
        self.assertEqual({case_id: verdict for content in after.values() for case_id, verdict in json.loads(content)["cases"].items()}, {
            self.case_id: "fail",
        })

    def test_a_regression_on_the_same_generation_refuses_for_a_report_only_slice(self) -> None:
        self.plant_reference(self.live["gen_id"])
        self.assert_refused_without_writing(
            self.host_for(case_verdict="fail", verdict="pass"), "check",
            f"recorded run regresses 1 reference case: {self.case_id}", reference.REGRESSION_FIX,
        )


class Imports(unittest.TestCase):
    """The new evaluation modules stay within the standard-library boundary."""

    def test_reference_modules_import_only_allowed_tops(self) -> None:
        allowed = set(sys.stdlib_module_names) | {"gideon", "yaml"}
        for path in (ROOT / "gideon/evaluation/reference.py", ROOT / "gideon/evaluation/reference_command.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = tuple(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and not node.level:
                    names = (node.module or "",)
                else:
                    continue
                for name in names:
                    self.assertIn(name.split(".", 1)[0], allowed, path)


if __name__ == "__main__":
    unittest.main()



class PrintedReference(unittest.TestCase):
    def test_frames_match_writer_bytes_and_compared_digest_without_writes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _checkout(directory)
            loaded = _loaded(checkout)
            # Begin with no compared reference; write the same run through the ordinary writer.
            shutil.rmtree(checkout / reference.REFERENCE_ROOT, ignore_errors=True)
            for compared in (False, True):
                with self.subTest(compared=compared):
                    before = {path: path.read_bytes() for path in (checkout / reference.REFERENCE_ROOT).rglob("*.json")}
                    host = WriterHost(_document(loaded))
                    code, stdout, stderr = _invoke(host, checkout, printing=True)
                    self.assertEqual((code, stderr), (0, ""), stdout + stderr)
                    frames = [json.loads(line) for line in stdout.splitlines() if line.startswith("{")]
                    self.assertEqual(len(frames), len(loaded.slice_lists["extraction"]))
                    self.assertIn(f"print: ok — {len(frames)} reference files", stdout)
                    self.assertEqual((host.writes, host.chowns), ([], []))
                    self.assertEqual({path: path.read_bytes() for path in (checkout / reference.REFERENCE_ROOT).rglob("*.json")}, before)
                    if not compared:
                        self.assertTrue(all(frame["compared"] is None for frame in frames))
                        self.assertEqual(_invoke(WriterHost(_document(loaded)), checkout)[0], 0)
                    for frame in frames:
                        self.assertEqual(set(frame), {"path", "sha256", "text", "compared"})
                        expected = (checkout / reference.REFERENCE_ROOT / frame["path"]).read_bytes()
                        self.assertEqual(frame["text"].encode(), expected)
                        digest = hashlib.sha256(expected).hexdigest()
                        self.assertEqual(frame["sha256"], digest)
                        self.assertEqual(frame["compared"], digest if compared else None)

    def test_compared_digest_is_of_the_bytes_the_check_judged(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _checkout(directory)
            loaded = _loaded(checkout)
            shutil.rmtree(checkout / reference.REFERENCE_ROOT, ignore_errors=True)
            self.assertEqual(_invoke(WriterHost(_document(loaded)), checkout)[0], 0)
            paths = sorted((checkout / reference.REFERENCE_ROOT).rglob("*.json"))
            judged = {hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
            real_compare = reference.compare_reference

            def replaced_after_the_read(*args: Any, **kwargs: Any) -> reference.Comparison:
                for path in paths:
                    path.write_text("a fictitious newer reference")
                return real_compare(*args, **kwargs)

            with patch.object(reference, "compare_reference", side_effect=replaced_after_the_read):
                code, stdout, stderr = _invoke(WriterHost(_document(loaded)), checkout, printing=True)
            self.assertEqual((code, stderr), (0, ""), stdout)
            frames = [json.loads(line) for line in stdout.splitlines() if line.startswith("{")]
            self.assertEqual({frame["compared"] for frame in frames}, judged)

    def test_marker_supplies_tag_and_commit_without_git(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _checkout(directory)
            loaded = _loaded(checkout)
            marker = checkout / releasetag.MARKER
            checkout.chmod(0o755)
            real_read = releasetag.read_marker
            for tag, commit, expected in (
                (f"v{gideon.__version__}", GIT_SHA, None),
                ("v9875.0.0", GIT_SHA, "does not hold product tag"),
                (f"v{gideon.__version__}", "b" * 40, "does not name the recorded git sha"),
            ):
                with self.subTest(tag=tag, commit=commit):
                    marker.write_text(f"{tag}\n{commit}\n")
                    marker.chmod(0o644)
                    host = WriterHost(_document(loaded))
                    with patch.object(releasetag, "read_marker", side_effect=lambda path: real_read(path, root=os.getuid())):
                        code, stdout, stderr = _invoke(host, checkout, printing=True)
                    self.assertEqual(code, int(expected is not None), stdout + stderr)
                    self.assertFalse(any(argv[0] == "git" for argv, _ in host.calls))
                    self.assertEqual((host.writes, host.chowns), ([], []))
                    if expected is not None:
                        self.assertIn(expected, stdout)

    def test_run_answer_text_is_absent_from_both_streams(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _checkout(directory)
            loaded = _loaded(checkout)
            sentinel = "fictitious private result content"
            document = _document(loaded)
            rows = document["results"]
            assert isinstance(rows, list)
            rows[0]["answer"] = sentinel
            host = WriterHost(document)
            code, stdout, stderr = _invoke(host, checkout, printing=True)
            self.assertEqual((code, stderr), (0, ""), stdout)
            self.assertNotIn(sentinel, stdout + stderr)
            self.assertEqual((host.writes, host.chowns), ([], []))
