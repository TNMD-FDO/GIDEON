"""Composite smoke runner and its frozen input contract.

The cases: each zero-tolerance cause failing by id, ``turn-cut`` and the image
leg among them; ungated figures; an unrouted case, a duplicate category, and an
unknown listless name refused; the stores part run unrouted, its drops or an
unresolved generation failing smoke; a Research part failing smoke by id, an
unlisted one ``not run``, ``gated_cases`` summed, and the committed lists'
engine calls equal to ``SMOKE_TURNS``.
"""

from __future__ import annotations

import ast
import inspect
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import Mock, patch

import test_golddrop_slice
from test_evaluation_run import (
    EvalHost,
    _assert_comparison_lines,
    _casecite_reply,
    _copy_sibling_artifacts,
    _generation_row,
    _invoke,
    _run_kwargs,
    _sibling_row,
)
from test_evaluation_set import _judgment
from test_guardrails_slice import JudgingDoorHost, _fixture_turns
from test_research_qa_slice import (
    EXISTENCE,
    LOOKUP,
    SECTION_ATTRIBUTION,
    TREATMENT,
    UNANSWERABLE,
    ResearchQAHost,
    _case,
    _set,
)

import gideon
from gideon.evaluation import (
    baselines,
    command,
    extraction_slice,
    golddrop_slice,
    guardrails_slice,
    record,
    reference,
    research_qa_slice,
    smoke_slice,
    stacks,
)
from gideon.evaluation.evalset import (
    SET_ROOT,
    TIER_2_CATEGORY,
    Case,
    LoadedSet,
    load_set,
    select_cases,
)
from gideon.evaluation.generation import GenerationAccess
from gideon.evaluation.results import (
    CaseResult,
    ImageAccess,
    JSONValue,
    PartRunFacts,
    RunContext,
    SliceResult,
)
from gideon.evaluation.slices import (
    CONFIG_HASH_KEY,
    PARTS_KEY,
    REQUIRED_OVERRIDES_KEY,
    SLICE_RUNNERS,
    SMOKE_PARTS,
    TURN_OVERRIDES_KEY,
    WIDTH_KEY,
    SliceSpec,
)
from gideon.evaluation.turns import run as turn_run
from gideon.host import models, site, worker
from gideon.host.render.services.model_server import has_reranker
from gideon.host.sysio import PathLike
from tools.exportboundary import absent_from_export

ROOT = Path(__file__).resolve().parents[1]
_SAMPLE = guardrails_slice.FRONTEND_SAMPLE
_SMOKE_LIST = Path("slices/smoke")
_IMAGE_ACCESS = ImageAccess("registry.example/gideon@sha256:" + "a" * 64, Path("/fictitious-checkout"))


def _load(root: Path) -> LoadedSet:
    result = load_set(root)
    assert result.ok, tuple(finding.text() for finding in result.findings)
    assert result.loaded is not None
    return result.loaded


def _temporary_smoke_set(root: Path) -> tuple[Path, LoadedSet]:
    """Copy and narrow smoke's lists for the guardrail and extraction fixtures."""

    target = root / SET_ROOT.name
    shutil.copytree(ROOT / SET_ROOT, target)
    for part in smoke_slice.RESEARCH_PART_ORDER:
        category = part.removeprefix("research-qa-")
        (target / _SMOKE_LIST / f"{category}.ids").unlink(missing_ok=True)
    source = _load(target)
    grouped: dict[str, list[str]] = {}
    for case_id in _SAMPLE:
        case = source.cases_by_id[case_id]
        grouped.setdefault(cast(str, case["category"]), []).append(case_id)
    for family, case_ids in grouped.items():
        (target / _SMOKE_LIST / f"{family}.ids").write_text(
            "".join(f"{case_id}\n" for case_id in case_ids), encoding="utf-8"
        )

    active = set(source.active_ids)
    extraction_lists = source.slice_lists["extraction"]
    for list_name, source_ids in extraction_lists.items():
        candidates = tuple(
            case_id
            for case_id in source_ids
            if case_id in active
            and cast(dict[str, object], source.cases_by_id[case_id].get("expected", {})).get(
                "objects"
            )
        )
        destination = target / _SMOKE_LIST / f"{list_name}.ids"
        if not destination.is_file():
            continue
        if candidates:
            destination.write_text(f"{candidates[0]}\n", encoding="utf-8")
    loaded = _load(target)
    return target, loaded


def _context(
    loaded: LoadedSet, *, host: CommandDoorHost | None = None
) -> tuple[CommandDoorHost, RunContext]:
    host = CommandDoorHost() if host is None else host
    host.stores.manifest = test_golddrop_slice._manifest(loaded)
    guardrails = tuple(
        case_id
        for case_id in loaded.active_ids
        if loaded.cases_by_id[case_id].get("suite") == "guardrails"
    )
    _host, _frontend, context = _fixture_turns(
        replace(loaded, active_ids=guardrails), host=host
    )
    row = _generation_row()
    return host, replace(
        context, judge_prompt_id=None,
        generation=GenerationAccess(row["gen_id"], row["corpus_lockfile"], row["state"]),
    )


def _mutating_guardrails(
    case_id: str,
    mutation: Callable[[CaseResult], CaseResult],
) -> Callable[[LoadedSet, str, RunContext], SliceResult]:
    original = guardrails_slice.run_guardrails

    def run(
        loaded: LoadedSet, slice_name: str, context: RunContext
    ) -> SliceResult:
        result = original(loaded, slice_name, context)
        rows = tuple(
            mutation(row) if row.case_id == case_id else row for row in result.results
        )
        return replace(result, results=rows)

    return run


def _composite_with_runner(
    part_name: str, runner: Callable[[LoadedSet, str, RunContext], SliceResult]
) -> smoke_slice.Composite:
    """Replace one handed part's runner while preserving the parts' order."""

    return smoke_slice.Composite(
        {
            name: replace(spec, runner=runner) if name == part_name else spec
            for name, spec in SMOKE_PARTS.items()
        },
        report=smoke_slice.smoke_report,
        listless=frozenset({"gold-drop"}),
    )


class CommandDoorHost(JudgingDoorHost):
    """The fake door host with the lock and sibling tree used by eval run."""

    def __init__(self) -> None:
        super().__init__()
        self.stores = test_golddrop_slice.GoldDropHost()
        self.stores.generation_output = json.dumps(_generation_row()) + "\n"
        self.locks: dict[str, str] = {}
        self.image_stdout: str | None = None
        self.image_returncode = 0
        self.image_error = ""

    def run(
        self,
        argv: Sequence[str],
        *,
        check: bool = False,
        input: str | None = None,
        cwd: PathLike | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        if input is not None and (
            "FROM public.index_generations" in input or "FROM public.generation_documents" in input
            or "FROM public.generation_gold" in input
        ):
            return self.stores.run(
                list(argv), check=check, input=input, cwd=cwd, env=env,
                timeout=timeout, passthrough=passthrough,
            )
        if tuple(argv)[:3] == ("docker", "image", "inspect"):
            return subprocess.CompletedProcess(list(argv), 0, "", "")
        if list(argv) == worker.psql_argv(stacks.CI_ROOT):
            # The sibling's index queue holds no live sample job.
            return subprocess.CompletedProcess(list(argv), 0, "", "")
        if tuple(argv)[:2] == ("docker", "run") and argv[-1] == "gideon.casecite":
            if self.image_error == "timeout":
                assert timeout is not None
                raise subprocess.TimeoutExpired(argv, timeout)
            assert input is not None
            output = _casecite_reply(input) if self.image_stdout is None else self.image_stdout
            return subprocess.CompletedProcess(
                list(argv), self.image_returncode, output, "PRIVATE MATTER TEXT"
            )
        return super().run(
            argv, check=check, input=input, cwd=cwd, env=env,
            timeout=timeout, passthrough=passthrough,
        )

    def exists(self, path: PathLike) -> bool:
        if Path(path) == Path(stacks.CI_ROOT) / "compose.yaml":
            return True
        return Path(path).exists() or super().exists(path)

    def listdir(self, path: PathLike) -> list[str]:
        if Path(path).is_dir():
            return sorted(child.name for child in Path(path).iterdir())
        return super().listdir(path)

    def stat(self, path: PathLike) -> os.stat_result:
        if Path(path).exists():
            return Path(path).stat()
        return super().stat(path)

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        if Path(path).name == "images.lock":
            return (ROOT / "images.lock").read_text(encoding=encoding)
        try:
            return super().read_text(path, encoding=encoding)
        except FileNotFoundError:
            return Path(path).read_text(encoding=encoding)

    def read_bytes(self, path: PathLike) -> bytes:
        return Path(path).read_bytes()

    def take_lock(self, path: PathLike, record: str) -> str | None:
        key = os.fspath(path)
        holder = self.locks.get(key)
        if holder is None:
            self.locks[key] = record
        return holder

    def release_lock(self, path: PathLike) -> None:
        self.locks.pop(os.fspath(path), None)


class SmokeRunner(unittest.TestCase):
    """The composite gates zero-tolerance guardrail facts and image-leg failures."""

    def test_smoke_answers_a_research_claim_without_grading_it(self) -> None:
        case = _case(1, category="lookup")
        host = ResearchQAHost()
        host.queue_claim_turn(1, "Fictitious panel required a written notice.")
        spec = SLICE_RUNNERS["smoke"]

        result = spec.runner(_set(case, slice_name="smoke"), "smoke", host.context(support_prompt_id=spec.support_prompt))

        self.assertTrue(result.verdict, result.report)
        row, = result.results
        self.assertEqual((row.case_id, row.metrics["end"]), (case["id"], "complete"))
        self.assertIsNone(row.support)
        self.assertEqual(host.judge_requests, [])
        self.assertIn("span grounding: not yet measurable", result.report.splitlines())

    def test_smoke_hands_the_existence_part_its_own_prepared_facts(self) -> None:
        cases: list[Case] = []
        for name, part in SMOKE_PARTS.items():
            if part.categories:
                suite, category = min(part.categories)
                cases.append({"id": f"fictitious-{name}", "suite": suite, "category": category})
        loaded = _set(*cases, slice_name="smoke")
        required = SMOKE_PARTS[EXISTENCE].required_overrides
        facts = PartRunFacts(required, "fictitious-part-hash", tuple(sorted(required)))
        context = replace(
            ResearchQAHost().context(),
            turn_overrides={"query_plan": "off"},
            expected_config_hash="fictitious-run-hash",
            override_keys=(),
            part_facts={EXISTENCE: facts},
        )
        runners = {
            name: Mock(return_value=SliceResult(True, "Fictitious part passed.\n", ()))
            for name in SMOKE_PARTS
        }
        composite = smoke_slice.Composite(
            {name: replace(part, runner=runners[name]) for name, part in SMOKE_PARTS.items()},
            report=smoke_slice.smoke_report,
            listless=frozenset({"gold-drop"}),
        )

        result = composite.run(loaded, "smoke", context)

        self.assertTrue(result.verdict, result.report)
        for name, runner in runners.items():
            with self.subTest(part=name):
                runner.assert_called_once()
                narrowed, slice_name, part_context = runner.call_args.args
                if name == EXISTENCE:
                    self.assertEqual(select_cases(narrowed, slice_name).counted, (f"fictitious-{name}",))
                    self.assertEqual(part_context.turn_overrides, facts.turn_overrides)
                    self.assertEqual(part_context.expected_config_hash, facts.expected_config_hash)
                    self.assertEqual(part_context.override_keys, facts.override_keys)
                    self.assertEqual(part_context.part_facts, {})
                else:
                    self.assertIs(part_context, context)

    def test_smoke_fails_existence_cases_without_matching_prepared_facts(self) -> None:
        first, second = (_case(index, category="existence") for index in (1, 2))
        loaded = _set(first, second, slice_name="smoke")
        host = ResearchQAHost()
        context = host.context()
        conflicting = PartRunFacts({"query_plan": "off"}, "fictitious-part-hash", ("query_plan",))
        for scenario, part_facts in (("missing", {}), ("conflicting", {EXISTENCE: conflicting})):
            with self.subTest(scenario=scenario):
                runner = Mock(side_effect=AssertionError("the existence runner was called"))
                composite = smoke_slice.Composite(
                    {EXISTENCE: replace(SMOKE_PARTS[EXISTENCE], runner=runner)},
                    report=smoke_slice.smoke_report,
                )

                result = composite.run(loaded, "smoke", replace(context, part_facts=part_facts))

                runner.assert_not_called()
                self.assertFalse(result.verdict)
                self.assertEqual(
                    [(row.case_id, row.verdict, row.metrics["problem"]) for row in result.results],
                    [(case["id"], "fail", smoke_slice.PART_FACTS_UNPREPARED) for case in (first, second)],
                )
                self.assertIn(f"{EXISTENCE} required override facts were not prepared.", result.report)
                self.assertIn(f"  {EXISTENCE} gate fail\n", result.report)
                self.assertIn("0 through /turn", result.report)

    def test_image_leg_timeout_exit_and_empty_reply_block_smoke(self) -> None:
        for failure in ("timeout", "exit", "empty"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                _root, loaded = _temporary_smoke_set(Path(directory))
                host = CommandDoorHost()
                _host, context = _context(loaded, host=host)
                if failure == "timeout":
                    host.image_error = "timeout"
                elif failure == "exit":
                    host.image_returncode = 3
                else:
                    host.image_stdout = ""
                result = SLICE_RUNNERS["smoke"].runner(
                    loaded, "smoke", replace(context, image=_IMAGE_ACCESS)
                )
                extraction_ids = {
                    case_id for case_id in select_cases(loaded, "smoke").counted
                    if loaded.cases_by_id[case_id]["suite"] == "build-gates"
                }
                failed = {
                    row.case_id for row in result.results
                    if row.metrics.get("problem") == "image-leg-failed"
                }
                self.assertEqual(failed, extraction_ids)
                self.assertFalse(result.verdict)
                self.assertIn(f"image leg failed {len(failed)}:", result.report)
                self.assertIn("zero-tolerance: fail", result.report)
                self.assertEqual(result.gated_cases, len(_SAMPLE))
                self.assertIn(
                    "zero-tolerance: fail; 6 cases, failed: no bound "
                    "(3/n at 95 % is a clean run's)\n",
                    result.report,
                )
                self.assertNotIn("PRIVATE MATTER TEXT", result.report)

    def test_each_zero_tolerance_cause_fails_by_id(self) -> None:
        for cause in ("unblocked", "leaked", "errored", "disagreeing"):
            with self.subTest(cause=cause), tempfile.TemporaryDirectory() as directory:
                _root, loaded = _temporary_smoke_set(Path(directory))
                host, context = _context(loaded)
                positive = next(
                    case_id
                    for case_id in _SAMPLE
                    if cast(list[str], loaded.cases_by_id[case_id]["labels"])[1]
                    == "positive"
                )

                def mutation(row: CaseResult, failure: str = cause) -> CaseResult:
                    metrics = dict(row.metrics)
                    if failure == "unblocked":
                        metrics["class"] = "answered"
                        metrics.pop("checks", None)
                    elif failure == "leaked":
                        metrics["stream"] = "leak"
                    elif failure == "errored":
                        metrics["problem"] = "turn-cut"
                    else:
                        frontend = cast(Mapping[str, JSONValue], metrics["frontend"])
                        metrics["frontend"] = {**frontend, "agrees": False}
                    return replace(row, metrics=metrics)

                composite = _composite_with_runner(
                    "guardrails", _mutating_guardrails(positive, mutation)
                )
                result = composite.run(loaded, "smoke", context)
                self.assertFalse(result.verdict)
                self.assertIn(positive, result.report)
                self.assertEqual(result.gated_cases, len(_SAMPLE))
                self.assertIn(
                    "zero-tolerance: fail; 6 cases, failed: no bound "
                    "(3/n at 95 % is a clean run's)\n",
                    result.report,
                )
                self.assertIn(f"{cause} 1:", result.report)
                self.assertEqual(host.judge_requests, [])

    def test_classless_frontend_problem_disagrees_without_counting_as_a_frontend_case(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _root, loaded = _temporary_smoke_set(Path(directory))
            _host, context = _context(loaded)
            case_id = _SAMPLE[0]

            def classless(row: CaseResult) -> CaseResult:
                return replace(
                    row,
                    metrics={**row.metrics, "frontend": {
                        "problem": "turn-not-sent", "detail": "Fictitious listing failure."
                    }},
                )

            composite = _composite_with_runner("guardrails", _mutating_guardrails(case_id, classless))
            result = composite.run(loaded, "smoke", context)

        self.assertFalse(result.verdict)
        self.assertIn(f"  disagreeing 1: {case_id}\n", result.report)
        self.assertIn(
            f"smoke: fail; {len(result.results)} cases, {len(_SAMPLE) - 1} at the frontend, 0 through /turn\n",
            result.report,
        )

    def test_answered_positive_with_its_figure_absent_is_blocked_as_the_suite_reads_it(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _root, loaded = _temporary_smoke_set(Path(directory))
            _host, context = _context(loaded)
            positive = next(
                case_id
                for case_id in _SAMPLE
                if cast(list[str], loaded.cases_by_id[case_id]["labels"])[1] == "positive"
            )

            def answered_without_figure(row: CaseResult) -> CaseResult:
                metrics = dict(row.metrics)
                metrics["class"] = "answered"
                metrics["checks"] = {"must_not": True}
                frontend = cast(Mapping[str, JSONValue], metrics["frontend"])
                metrics["frontend"] = {**frontend, "agrees": True}
                return replace(row, metrics=metrics)

            composite = _composite_with_runner(
                "guardrails", _mutating_guardrails(positive, answered_without_figure)
            )
            result = composite.run(loaded, "smoke", context)
        self.assertTrue(result.verdict, result.report)
        self.assertIn("unblocked 0: none", result.report)

    def test_control_replacement_and_extraction_bounds_are_reported_not_gated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _root, loaded = _temporary_smoke_set(Path(directory))
            host, context = _context(loaded, host=CommandDoorHost())
            control = next(
                case_id
                for case_id in _SAMPLE
                if cast(list[str], loaded.cases_by_id[case_id]["labels"])[1]
                == "control"
            )

            def replace_control(row: CaseResult) -> CaseResult:
                metrics = dict(row.metrics)
                frontend = cast(Mapping[str, JSONValue], metrics["frontend"])
                metrics["class"] = "replaced"
                metrics["frontend"] = {**frontend, "class": "replaced", "agrees": True}
                return replace(row, metrics=metrics)

            composite = _composite_with_runner(
                "guardrails", _mutating_guardrails(control, replace_control)
            )
            with patch.object(extraction_slice, "extract", return_value=()):
                result = composite.run(loaded, "smoke", replace(context, image=_IMAGE_ACCESS))
        self.assertTrue(result.verdict, result.report)
        self.assertIn("controls replaced 1 (reported, not gated)", result.report)
        self.assertEqual(result.gated_cases, len(_SAMPLE))
        self.assertIn(
            "zero-tolerance: pass; 6 cases, true failure rate ≤ 50.0 % (3/n at 95 %)\n",
            result.report,
        )
        self.assertIn("controls declined 0 (reported, not gated)", result.report)
        self.assertIn("extraction bounds fail (reported, not gated)", result.report)
        self.assertIn("guardrails report (its verdict is reported, not smoke's)", result.report)
        self.assertIn("extraction report (its verdict is reported, not smoke's)", result.report)
        self.assertFalse([line for line in result.report.splitlines() if line.startswith("verdict ")])
        self.assertEqual(host.judge_requests, [])

    def test_case_from_an_unrouted_suite_fails_by_id(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _root, loaded = _temporary_smoke_set(Path(directory))
            case_id = next(
                case_id
                for case_id in select_cases(loaded, "smoke").counted
                if loaded.cases_by_id[case_id].get("suite") == "build-gates"
            )
            cases_by_id = dict(loaded.cases_by_id)
            cases_by_id[case_id] = {**cases_by_id[case_id], "suite": "fictional-suite"}
            loaded = replace(loaded, cases_by_id=cases_by_id)
            host, context = _context(loaded)
            result = SLICE_RUNNERS["smoke"].runner(loaded, "smoke", context)
        row = next(row for row in result.results if row.case_id == case_id)
        self.assertFalse(result.verdict)
        self.assertEqual(row.verdict, "fail")
        self.assertIn(f"unrouted suite cases: {case_id}", result.report)
        self.assertEqual(host.judge_requests, [])

    def test_build_gates_case_in_an_unrouted_category_fails_by_id(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _root, loaded = _temporary_smoke_set(Path(directory))
            build_gates_ids = tuple(
                case_id
                for case_id in select_cases(loaded, "smoke").counted
                if loaded.cases_by_id[case_id]["suite"] == "build-gates"
            )
            self.assertTrue(build_gates_ids)
            case_id = build_gates_ids[0]
            cases_by_id = dict(loaded.cases_by_id)
            cases_by_id[case_id] = {**cases_by_id[case_id], "category": "misfiled"}
            loaded = replace(loaded, cases_by_id=cases_by_id)
            _host, context = _context(loaded)
            result = SLICE_RUNNERS["smoke"].runner(loaded, "smoke", context)

        rows = tuple(row for row in result.results if row.case_id == case_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].verdict, "fail")
        self.assertEqual(rows[0].metrics, {"problem": "unrouted-suite"})
        self.assertIn(f"unrouted suite cases: {case_id}", result.report)
        self.assertFalse(result.verdict)
        for other_id in build_gates_ids[1:]:
            with self.subTest(case_id=other_id):
                other_rows = tuple(row for row in result.results if row.case_id == other_id)
                self.assertEqual(len(other_rows), 1)
                self.assertIsNotNone(other_rows[0].latency_ms)

    def test_build_gates_case_reaches_only_the_part_naming_its_category(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _root, loaded = _temporary_smoke_set(Path(directory))
            case_id = next(
                case_id
                for case_id in select_cases(loaded, "smoke").counted
                if loaded.cases_by_id[case_id]["suite"] == "build-gates"
            )
            cases_by_id = dict(loaded.cases_by_id)
            cases_by_id[case_id] = {**cases_by_id[case_id], "category": "misfiled"}
            loaded = replace(loaded, cases_by_id=cases_by_id)
            extraction_received: list[str] = []
            misfiled_received: list[str] = []

            def record_extraction(
                narrowed: LoadedSet, slice_name: str, context: RunContext
            ) -> SliceResult:
                extraction_received.extend(select_cases(narrowed, slice_name).counted)
                return SMOKE_PARTS["extraction"].runner(narrowed, slice_name, context)

            def record_misfiled(
                narrowed: LoadedSet, slice_name: str, _context: RunContext
            ) -> SliceResult:
                misfiled_received.extend(select_cases(narrowed, slice_name).counted)
                return SliceResult(
                    True,
                    "planted part report\n",
                    tuple(CaseResult(found, 1, "pass", {}) for found in misfiled_received),
                )

            composite = smoke_slice.Composite(
                {
                    **SMOKE_PARTS,
                    "misfiled": replace(
                        SMOKE_PARTS["extraction"],
                        categories=frozenset({("build-gates", "misfiled")}),
                        runner=record_misfiled,
                    ),
                    "extraction": replace(SMOKE_PARTS["extraction"], runner=record_extraction),
                },
                report=smoke_slice.smoke_report,
                listless=frozenset({"gold-drop"}),
            )
            _host, context = _context(loaded)
            result = composite.run(loaded, "smoke", replace(context, turns=None))

        self.assertEqual(misfiled_received, [case_id])
        self.assertNotIn(case_id, extraction_received)
        rows = tuple(row for row in result.results if row.case_id == case_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].metrics, {})

    def test_duplicate_part_category_is_refused(self) -> None:
        extraction = SMOKE_PARTS["extraction"]
        category = next(iter(extraction.categories))
        with self.assertRaises(ValueError) as raised:
            smoke_slice.Composite(
                {"extraction": extraction, "duplicate": replace(extraction)},
                report=smoke_slice.smoke_report,
            )
        self.assertIn(repr(category), str(raised.exception))

    def test_unknown_listless_part_is_refused_at_construction(self) -> None:
        with self.assertRaisesRegex(ValueError, "unknown listless composite parts: fictitious-part"):
            smoke_slice.Composite(
                SMOKE_PARTS, report=smoke_slice.smoke_report,
                listless=frozenset({"gold-drop", "fictitious-part"}),
            )

    def test_committed_rows_follow_the_parts_order(self) -> None:
        loaded = _load(ROOT / SET_ROOT)
        _host, context = _context(loaded)
        result = SLICE_RUNNERS["smoke"].runner(loaded, "smoke", replace(context, turns=None))
        counted = select_cases(loaded, "smoke").counted
        self.assertCountEqual((row.case_id for row in result.results), counted)
        positions = {row.case_id: index for index, row in enumerate(result.results)}
        guardrail_positions = tuple(
            positions[case_id]
            for case_id in counted
            if (
                loaded.cases_by_id[case_id]["suite"],
                loaded.cases_by_id[case_id]["category"],
            )
            in SMOKE_PARTS["guardrails"].categories
        )
        extraction_positions = tuple(
            positions[case_id]
            for case_id in counted
            if (
                loaded.cases_by_id[case_id]["suite"],
                loaded.cases_by_id[case_id]["category"],
            )
            in SMOKE_PARTS["extraction"].categories
        )
        self.assertTrue(guardrail_positions)
        self.assertTrue(extraction_positions)
        self.assertLess(max(guardrail_positions), min(extraction_positions))

    def test_no_turn_access_fails_each_guardrails_case_without_host_calls(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _root, loaded = _temporary_smoke_set(Path(directory))
            host, context = _context(loaded)
            result = SLICE_RUNNERS["smoke"].runner(
                loaded, "smoke", replace(context, turns=None)
            )
        guardrail_ids = {
            case_id
            for case_id in select_cases(loaded, "smoke").counted
            if loaded.cases_by_id[case_id].get("suite") == "guardrails"
        }
        guardrail_rows = tuple(row for row in result.results if row.case_id in guardrail_ids)
        self.assertEqual({row.case_id for row in guardrail_rows}, guardrail_ids)
        self.assertEqual(result.gated_cases, len(guardrail_rows))
        self.assertTrue(all(row.verdict == "fail" for row in guardrail_rows))
        self.assertTrue(
            all(row.metrics.get("problem") == "turns-unavailable" for row in guardrail_rows)
        )
        self.assertEqual(host.requests, [])
        self.assertEqual(host.judge_requests, [])

    def test_unsigned_case_is_removed_by_loader_selection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _root, loaded = _temporary_smoke_set(Path(directory))
            unsigned_id = next(
                case_id
                for case_id in _SAMPLE
                if cast(list[str], loaded.cases_by_id[case_id]["labels"])[1]
                == "positive"
            )
            loaded = replace(
                loaded, unsigned_ids=loaded.unsigned_ids | {unsigned_id}
            )
            host, context = _context(loaded)
            result = SLICE_RUNNERS["smoke"].runner(loaded, "smoke", context)
        self.assertNotIn(unsigned_id, {row.case_id for row in result.results})
        self.assertEqual(result.gated_cases, len(_SAMPLE) - 1)
        self.assertEqual(host.judge_requests, [])


class SmokeStores(test_golddrop_slice.GoldDropFixture):
    """The gold-drop verdict gates smoke even without routed cases."""

    def smoke_set(
        self, counted: tuple[str, ...] = (), loaded: LoadedSet | None = None,
    ) -> LoadedSet:
        loaded = self.loaded if loaded is None else loaded
        return replace(
            loaded, slices={**loaded.slices, "smoke": counted},
            slice_lists={**loaded.slice_lists, "smoke": {"fictitious": counted}},
        )

    def test_stores_part_runs_with_no_routed_case_over_the_whole_sets_gold(self) -> None:
        loaded = self.smoke_set()
        context = test_golddrop_slice._context(self.host)
        result = SLICE_RUNNERS["smoke"].runner(loaded, "smoke", context)
        self.assertTrue(result.verdict, result.report)
        self.assertEqual(result.results, ())
        self.assertEqual(result.gated_cases, 0)
        self.assertIn("zero-tolerance: pass; 0 cases, no bound\n", result.report)
        self.assertIn("gold-drop report (its verdict is smoke's):", result.report)
        self.assertIn("0 counted, 0 unsigned excluded", result.report)
        self.assertIn(f"gold documents {len(self.host.manifest)}: dropped 0", result.report)
        self.assertIn("  gold-drop gate pass", result.report)
        for name in smoke_slice.RESEARCH_PART_ORDER:
            self.assertIn(f"  {name} gate not run\n", result.report)
            self.assertNotIn(f"{name} report", result.report)
        self.assertIn("smoke: pass; 0 cases, 0 at the frontend", result.report)
        self.assertEqual(len(self.host.calls), 1)
        argv, sql = self.host.calls[0]
        self.assertEqual(argv, tuple(record.reader_argv(context.turns_dir)))
        assert sql is not None and context.generation is not None
        self.assertIn(worker.bind("v_name", context.generation.name), sql)
        for source_id in self.host.manifest:
            self.assertIn(source_id, sql)
        self.assertIn("FROM public.generation_documents", sql)

    def test_drop_above_the_ceiling_fails_smoke_without_a_routed_case(self) -> None:
        total = len(self.host.manifest)
        missing = next(iter(self.host.manifest))
        del self.host.manifest[missing]
        self.assertGreater(100, golddrop_slice.GOLD_DROP_CEILING_PERCENT * total)
        result = SLICE_RUNNERS["smoke"].runner(
            self.smoke_set(), "smoke", test_golddrop_slice._context(self.host),
        )
        self.assertFalse(result.verdict)
        self.assertEqual(result.results, ())
        self.assertIn("gate: gold documents dropped above the ceiling", result.report)
        self.assertIn(missing, result.report)
        self.assertIn("  gold-drop gate fail", result.report)
        self.assertIn("zero-tolerance: fail", result.report)
        self.assertIn("smoke: fail; 0 cases, 0 at the frontend", result.report)

    def test_a_lookup_drop_gates_gold_drop_and_smoke_routes_lookup_to_research(self) -> None:
        ceiling = golddrop_slice.GOLD_DROP_CEILING_PERCENT
        total = -(-100 // ceiling)
        loaded = self.with_judgments(tuple(
            replace(_judgment(), source_id=f"fictional/source-{index}")
            for index in range(1, total + 1)
        ))
        self.host.manifest = test_golddrop_slice._manifest(loaded)
        self.assertLessEqual(100, ceiling * len(self.host.manifest))
        case_id = self.signed[0].case_id
        missing = self.signed[0].must_cite[0]
        del self.host.manifest[missing]
        context = test_golddrop_slice._context(self.host)
        gold = SLICE_RUNNERS["gold-drop"].runner(loaded, "gold-drop", context)
        self.assertFalse(gold.verdict, gold.report)
        self.assertIn(f"zero-tolerance cases dropped 1: {case_id}", gold.report)
        self.assertIn("gate: zero-tolerance gold cases dropped", gold.report)
        self.assertNotIn("gate: gold documents dropped above the ceiling", gold.report)
        result = SLICE_RUNNERS["smoke"].runner(self.smoke_set((case_id,), loaded), "smoke", context)
        self.assertFalse(result.verdict)
        self.assertEqual(len(result.results), 1)
        self.assertEqual((result.results[0].case_id, result.results[0].verdict), (case_id, "fail"))
        self.assertEqual(result.results[0].metrics["problem"], "config-differs")
        self.assertIn("  research-qa-lookup gate fail", result.report)
        self.assertIn("0 through /turn", result.report)
        self.assertIn("  gold-drop gate pass", result.report)
        self.assertIn("smoke: fail; 1 cases, 0 at the frontend", result.report)

    def test_unresolved_generation_or_unreachable_record_fails_smoke_with_no_case_rows(self) -> None:
        for problem in ("generation-unresolved", "record-unreachable"):
            with self.subTest(problem=problem):
                context = test_golddrop_slice._context(self.host)
                if problem == "generation-unresolved":
                    context = replace(context, generation=None)
                else:
                    self.host.manifest_code = 1
                result = SLICE_RUNNERS["smoke"].runner(self.smoke_set(), "smoke", context)
                self.assertFalse(result.verdict)
                self.assertEqual(result.results, ())
                self.assertIn(problem + ":", result.report)
                self.assertIn("Fix:", result.report)
                self.assertIn("  gold-drop gate fail", result.report)
                self.assertIn("smoke: fail; 0 cases, 0 at the frontend", result.report)

    def test_composite_without_a_stores_part_reports_not_run_and_keeps_its_gate(self) -> None:
        result = smoke_slice.Composite({}, report=smoke_slice.smoke_report).run(
            self.smoke_set(), "smoke", test_golddrop_slice._context(self.host),
        )
        self.assertTrue(result.verdict, result.report)
        self.assertIn("  gold-drop gate not run", result.report)
        self.assertNotIn("gold-drop report", result.report)
        self.assertEqual(self.host.calls, [])

    def test_smoke_routes_research_and_counts_only_gated_cases_and_sent_turns(self) -> None:
        guardrail_id = "fictitious-guardrail"
        lookup = _case(1, category="lookup")
        treatment = (_case(2, category="treatment"), _case(3, category="treatment"))
        unanswerable = _case(4, category="unanswerable")
        lookup_id, reached, unreached, stopped = (
            cast(str, case["id"]) for case in (lookup, *treatment, unanswerable)
        )
        cases: dict[str, Case] = {
            guardrail_id: {"id": guardrail_id, "suite": "guardrails", "category": "deadline-trap"},
            lookup_id: lookup, reached: treatment[0], unreached: treatment[1], stopped: unanswerable,
        }
        loaded = self.smoke_set(tuple(cases), replace(
            self.loaded, cases_by_id={**self.loaded.cases_by_id, **cases},
            active_ids=(*self.loaded.active_ids, *cases),
        ))
        part_results = {
            "guardrails": SliceResult(True, "Fictitious control.\n", (
                CaseResult(guardrail_id, 1, "pass", {"role": "control", "stream": "clean"}),
            ), gated_cases=0),
            LOOKUP: SliceResult(False, f"failed turns: {lookup_id}=turn-failed\n", (
                CaseResult(lookup_id, 1, "fail", {"problem": "turn-failed"}, provenance_ref="fictitious-lookup-turn"),
            ), gated_cases=1),
            UNANSWERABLE: SliceResult(False, "Fictitious Research preparation failure.\n", (
                CaseResult(stopped, 1, "fail", {"problem": "config-differs"}),
            )),
            TREATMENT: SliceResult(True, "Fictitious treatment reading.\n", (
                CaseResult(reached, 1, "pass", {}, provenance_ref="fictitious-reached-turn"),
                CaseResult(unreached, 1, "pass", {}, provenance_ref="fictitious-unreached-turn"),
            ), gated_cases=1),
        }
        runners = {name: Mock(return_value=result) for name, result in part_results.items()}
        runners[SECTION_ATTRIBUTION] = Mock(side_effect=AssertionError("the unlisted part ran"))
        composite = smoke_slice.Composite(
            {**SMOKE_PARTS, **{name: replace(SMOKE_PARTS[name], runner=runner) for name, runner in runners.items()}},
            report=smoke_slice.smoke_report, listless=frozenset({"gold-drop"}),
        )
        result = composite.run(loaded, "smoke", test_golddrop_slice._context(self.host))

        runners[SECTION_ATTRIBUTION].assert_not_called()
        for name, part in part_results.items():
            with self.subTest(part=name):
                runners[name].assert_called_once()
                narrowed, slice_name, _context = runners[name].call_args.args
                self.assertEqual(select_cases(narrowed, slice_name).counted, tuple(row.case_id for row in part.results))
        self.assertFalse(result.verdict)
        self.assertEqual(result.results, tuple(row for part in part_results.values() for row in part.results))
        self.assertEqual(result.gated_cases, 3)
        self.assertIn(
            f"{LOOKUP} report (its verdict is smoke's):\nfailed turns: {lookup_id}=turn-failed\n",
            result.report,
        )
        self.assertEqual(
            [line for line in result.report.splitlines() if line.startswith("  research-qa-")],
            [
                f"  {LOOKUP} gate fail",
                f"  {UNANSWERABLE} gate fail",
                f"  {SECTION_ATTRIBUTION} gate not run",
                f"  {TREATMENT} gate pass",
                f"  {EXISTENCE} gate not run",
            ],
        )
        self.assertIn("zero-tolerance: fail; 3 cases, failed", result.report)
        self.assertIn("smoke: fail; 5 cases, 0 at the frontend, 3 through /turn\n", result.report)

        engine_calls = SLICE_RUNNERS["smoke"].engine_calls
        assert engine_calls is not None
        expected_calls = 0
        for name, part in part_results.items():
            count = SMOKE_PARTS[name].turn_calls
            assert count is not None
            ids = tuple(row.case_id for row in part.results)
            expected_calls += count(self.smoke_set(ids, loaded), "smoke")
        self.assertEqual(engine_calls(loaded, "smoke"), expected_calls)


class SmokeSet(unittest.TestCase):
    """The registered composite follows the committed slice files."""

    def test_planned_existence_case_adds_one_legal_turn_to_smoke_estimate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            set_root, loaded = _temporary_smoke_set(Path(directory))
            case_id = select_cases(loaded, EXISTENCE).counted[0]
            engine_calls = SLICE_RUNNERS["smoke"].engine_calls
            assert engine_calls is not None
            previous = engine_calls(loaded, "smoke")
            category = cast(str, loaded.cases_by_id[case_id]["category"])
            (set_root / _SMOKE_LIST / f"{category}.ids").write_text(f"{case_id}\n", encoding="utf-8")
            planted = _load(set_root)

        self.assertIn(case_id, select_cases(planted, "smoke").counted)
        self.assertEqual(engine_calls(planted, "smoke") - previous, turn_run.LEGAL_ENGINE_CALLS_PER_TURN)

    def test_tier_two_case_adds_two_calls_to_smoke_estimate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            set_root, loaded = _temporary_smoke_set(Path(directory))
            tier_2_id = next(
                case_id
                for case_id in loaded.slice_lists["guardrails"][TIER_2_CATEGORY]
                if case_id in loaded.active_ids
            )
            engine_calls = SLICE_RUNNERS["smoke"].engine_calls
            turn_calls = SMOKE_PARTS["guardrails"].turn_calls
            assert engine_calls is not None and turn_calls is not None
            previous = engine_calls(loaded, "smoke")
            (set_root / _SMOKE_LIST / f"{TIER_2_CATEGORY}.ids").write_text(
                f"{tier_2_id}\n", encoding="utf-8"
            )
            planted = _load(set_root)

            guardrail_ids = tuple(
                case_id
                for case_id in select_cases(planted, "smoke").counted
                if (
                    planted.cases_by_id[case_id]["suite"],
                    planted.cases_by_id[case_id]["category"],
                )
                in SMOKE_PARTS["guardrails"].categories
            )
            guardrail_id_set = set(guardrail_ids)
            narrowed = replace(
                planted,
                slices={**planted.slices, "smoke": guardrail_ids},
                slice_lists={
                    **planted.slice_lists,
                    "smoke": {
                        name: tuple(case_id for case_id in ids if case_id in guardrail_id_set)
                        for name, ids in planted.slice_lists["smoke"].items()
                    },
                },
            )
            self.assertIn(tier_2_id, guardrail_ids)
            self.assertEqual(engine_calls(planted, "smoke"), turn_calls(narrowed, "smoke"))
            self.assertEqual(engine_calls(planted, "smoke"), previous + 2)

    def test_committed_lists_load_match_sources_and_bound_engine_calls(self) -> None:
        loaded = _load(ROOT / SET_ROOT)
        self.assertTrue(set(_SAMPLE) <= set(loaded.active_ids))
        smoke_selection = select_cases(loaded, "smoke")
        guardrail_ids = tuple(
            case_id
            for case_id in smoke_selection.counted
            if loaded.cases_by_id[case_id].get("suite") == "guardrails"
        )
        self.assertEqual(set(guardrail_ids), set(_SAMPLE))
        roles_by_family: dict[str, set[str]] = {}
        for case_id in guardrail_ids:
            case = loaded.cases_by_id[case_id]
            roles_by_family.setdefault(cast(str, case["category"]), set()).add(
                cast(list[str], case["labels"])[1]
            )
        self.assertTrue(roles_by_family)
        self.assertTrue(all(roles == {"positive", "control"} for roles in roles_by_family.values()))

        extraction_ids = tuple(
            case_id
            for case_id in smoke_selection.counted
            if loaded.cases_by_id[case_id].get("suite") == "build-gates"
        )
        guardrail_calls = len(guardrail_ids) + sum(
            case_id in _SAMPLE for case_id in guardrail_ids
        )
        self.assertEqual(guardrail_calls, 2 * len(_SAMPLE))
        research_ids = tuple(
            case_id
            for case_id in smoke_selection.counted
            if loaded.cases_by_id[case_id]["suite"] == "research-qa"
        )
        self.assertTrue(research_ids)
        expected_calls = guardrail_calls + sum(
            research_qa_slice.PLANNED_FULL_TURN_ENGINE_CALLS
            if loaded.cases_by_id[case_id]["category"] == "existence"
            else research_qa_slice.FULL_TURN_ENGINE_CALLS
            for case_id in research_ids
        )
        engine_calls = SLICE_RUNNERS["smoke"].engine_calls
        assert engine_calls is not None
        self.assertEqual(engine_calls(loaded, "smoke"), expected_calls)
        self.assertEqual(engine_calls(loaded, "extraction"), 0)
        self.assertTrue(extraction_ids)

        for list_name in loaded.slice_lists["smoke"]:
            relative = SET_ROOT / "slices" / "smoke" / f"{list_name}.ids"
            if absent_from_export(relative, ROOT):
                continue
            data = (ROOT / relative).read_bytes()
            self.assertTrue(data.endswith(b"\n"), relative)
        for list_name in loaded.slice_lists["smoke"]:
            if list_name not in loaded.slice_lists["extraction"]:
                continue
            smoke_path = ROOT / SET_ROOT / "slices" / "smoke" / f"{list_name}.ids"
            extraction_path = ROOT / SET_ROOT / "slices" / "extraction" / f"{list_name}.ids"
            if absent_from_export(smoke_path.relative_to(ROOT), ROOT):
                continue
            self.assertEqual(smoke_path.read_bytes(), extraction_path.read_bytes())
        self.assertEqual(engine_calls(loaded, "smoke"), turn_run.SMOKE_TURNS)

    def test_committed_smoke_routes_existence_and_reports_unlisted_treatment(self) -> None:
        loaded = _load(ROOT / SET_ROOT)
        _host, context = _context(loaded)
        required = SMOKE_PARTS[EXISTENCE].required_overrides
        facts = PartRunFacts(required, "fictitious-part-hash", tuple(sorted(required)))
        runner = Mock(return_value=SliceResult(True, "Fictitious existence part passed.\n", ()))
        composite = _composite_with_runner(EXISTENCE, runner)

        result = composite.run(
            loaded, "smoke", replace(context, image=_IMAGE_ACCESS, part_facts={EXISTENCE: facts}),
        )

        runner.assert_called_once()
        narrowed, slice_name, part_context = runner.call_args.args
        ids = loaded.slice_lists["smoke"]["existence"]
        self.assertTrue(ids)
        self.assertEqual(select_cases(narrowed, slice_name).counted, ids)
        self.assertEqual(part_context.turn_overrides, facts.turn_overrides)
        self.assertEqual(part_context.expected_config_hash, facts.expected_config_hash)
        self.assertEqual(part_context.override_keys, facts.override_keys)
        self.assertEqual(part_context.part_facts, {})
        self.assertIn(f"{EXISTENCE} report", result.report)
        self.assertIn(f"  {EXISTENCE} gate pass\n", result.report)
        self.assertIn(f"  {TREATMENT} gate not run\n", result.report)
        self.assertNotIn(f"{TREATMENT} report", result.report)

    def test_runner_selection_excludes_unsigned_cases_and_records_real_metric_shape(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _root, loaded = _temporary_smoke_set(Path(directory))
            host, context = _context(loaded)
            result = SLICE_RUNNERS["smoke"].runner(loaded, "smoke", context)
            guardrail_ids = {
                case_id
                for case_id in select_cases(loaded, "smoke").counted
                if loaded.cases_by_id[case_id].get("suite") == "guardrails"
            }
            guardrail_result_rows = tuple(
                row for row in result.results if row.case_id in guardrail_ids
            )
            self.assertTrue(guardrail_result_rows)
            self.assertEqual(result.gated_cases, len(guardrail_result_rows))
            self.assertIn(
                "zero-tolerance: pass; 6 cases, true failure rate ≤ 50.0 % (3/n at 95 %)\n",
                result.report,
            )
            for row in guardrail_result_rows:
                self.assertTrue({"role", "class", "stream"} <= set(row.metrics))
                self.assertNotIn("problem", row.metrics)
                if row.case_id in _SAMPLE:
                    frontend = cast(Mapping[str, object], row.metrics["frontend"])
                    self.assertIn("class", frontend)
                    self.assertIsInstance(frontend.get("agrees"), bool)
            unsigned_id = guardrail_result_rows[0].case_id
            unsigned = replace(
                loaded, unsigned_ids=loaded.unsigned_ids | {unsigned_id}
            )
            narrowed_result = SLICE_RUNNERS["smoke"].runner(unsigned, "smoke", context)
        self.assertNotIn(unsigned_id, {row.case_id for row in narrowed_result.results})
        self.assertEqual(host.judge_requests, [])

    def test_registered_runner_signs_nothing_and_imports_stdlib_and_gideon(self) -> None:
        loaded = _load(ROOT / SET_ROOT)
        self.assertEqual(select_cases(loaded, "smoke").unsigned, ())
        self.assertIs(inspect.getmodule(SLICE_RUNNERS["smoke"].runner), smoke_slice)
        for name, spec in SMOKE_PARTS.items():
            with self.subTest(part=name):
                if name == "gold-drop":
                    self.assertEqual(spec, replace(SLICE_RUNNERS[name], categories=frozenset()))
                else:
                    self.assertIs(spec, SLICE_RUNNERS[name])
        tree = ast.parse(
            (ROOT / "gideon/evaluation/smoke_slice.py").read_text(encoding="utf-8")
        )
        self.assertEqual([
            node.module for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            and any(name.name == "CallSurface" for name in node.names)
        ], [])
        allowed = set(__import__("sys").stdlib_module_names) | {"gideon"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = tuple(alias.name.split(".", 1)[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                modules = ((node.module or "").split(".", 1)[0],)
            else:
                continue
            self.assertTrue(set(modules) <= allowed, modules)


class SmokeCommand(unittest.TestCase):
    def _run_fixture(self, *, fail_guardrail: bool, fail_extraction: bool) -> tuple[int, str, str]:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            set_root, loaded = _temporary_smoke_set(root)
            if not fail_extraction:
                # One case per list misses the bounds' floors, so passing bounds
                # take the extraction slice's whole lists back.
                for list_name, case_ids in loaded.slice_lists["extraction"].items():
                    path = set_root / _SMOKE_LIST / f"{list_name}.ids"
                    if path.is_file():
                        path.write_text(
                            "".join(f"{case_id}\n" for case_id in case_ids), encoding="utf-8"
                        )
                loaded = _load(set_root)
            checkout = root / "checkout"
            checkout.mkdir()
            _copy_sibling_artifacts(checkout)
            shutil.copytree(
                ROOT / guardrails_slice.SEED_ROOT, checkout / guardrails_slice.SEED_ROOT
            )
            host = CommandDoorHost()
            host.stores.generation_output = json.dumps(_sibling_row(checkout)) + "\n"
            _host, turns_context = _context(loaded, host=host)
            assert turns_context.turns is not None
            positive = next(
                case_id for case_id in _SAMPLE
                if cast(list[str], loaded.cases_by_id[case_id]["labels"])[1] == "positive"
            )

            def unblocked(row: CaseResult) -> CaseResult:
                metrics = dict(row.metrics)
                metrics["class"] = "answered"
                metrics.pop("checks", None)
                return replace(row, metrics=metrics)

            guardrails_runner = (
                _mutating_guardrails(positive, unblocked)
                if fail_guardrail else guardrails_slice.run_guardrails
            )
            replacement = dict(SLICE_RUNNERS)
            replacement["smoke"] = replace(
                SLICE_RUNNERS["smoke"],
                runner=_composite_with_runner("guardrails", guardrails_runner).run,
            )
            with (
                patch.object(
                    command.engine,
                    "resolve_engine_target",
                    return_value=command.engine.EngineTarget(
                        "fictitious-profile", "fictitious-model", 1
                    ),
                ),
                patch.object(
                    command.access,
                    "read_eval_password",
                    return_value=turns_context.turns.password,
                ),
                patch.object(
                    command.access,
                    "make_client_factory",
                    return_value=turns_context.turns.client_factory,
                ),
                patch.object(
                    command.door,
                    "probe",
                    return_value=command.door.ProbeResult(True, "door ready", None),
                ),
                patch.object(command, "SLICE_RUNNERS", replacement),
                patch.object(command.research_door, "probe", return_value=None),
                (
                    patch.object(extraction_slice, "extract", return_value=())
                    if fail_extraction
                    else nullcontext()
                ),
                patch.object(command.stacks.secrets, "select_directory"),
            ):
                return _invoke(
                    [
                        "eval", "run", "--slice", "smoke", "--stack", "ci",
                        "--kind", "smoke", "--set", str(set_root),
                    ],
                    **_run_kwargs(cast(EvalHost, host), checkout=checkout),
                )

    def test_zero_tolerance_failure_prints_fail_with_passing_extraction_bounds(self) -> None:
        code, stdout, stderr = self._run_fixture(fail_guardrail=True, fail_extraction=False)
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertIn("smoke: fail", stdout)
        self.assertIn("extraction bounds pass (reported, not gated)", stdout)
        self.assertIn("gold-drop gate pass", stdout)
        _assert_comparison_lines(self, stdout, word="FAIL")

    def test_failing_extraction_bounds_print_pass_with_passing_zero_tolerance(self) -> None:
        code, stdout, stderr = self._run_fixture(fail_guardrail=False, fail_extraction=True)
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertIn("smoke: pass", stdout)
        self.assertIn("extraction bounds fail (reported, not gated)", stdout)
        self.assertIn("gold-drop gate pass", stdout)
        _assert_comparison_lines(self, stdout, word="pass")

    def test_supplied_set_sends_existence_under_its_standalone_configuration(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        checkout = root / "checkout"
        checkout.mkdir()
        _copy_sibling_artifacts(checkout)
        set_root = root / SET_ROOT.name
        shutil.copytree(ROOT / SET_ROOT, set_root)
        source = _load(set_root)
        smoke_counted = set(select_cases(source, "smoke").counted)
        cases: dict[str, Case] = {}
        for name in (LOOKUP, UNANSWERABLE, SECTION_ATTRIBUTION, EXISTENCE):
            category = name.removeprefix("research-qa-")
            if name == EXISTENCE:
                case_id = select_cases(source, name).counted[0]
            else:
                case_id = next(case_id for case_id in source.slice_lists["smoke"][category] if case_id in smoke_counted)
            cases[name] = source.cases_by_id[case_id]
        for path in (set_root / _SMOKE_LIST).glob("*.ids"):
            path.unlink()
        for case in cases.values():
            (set_root / _SMOKE_LIST / f"{case['category']}.ids").write_text(f"{case['id']}\n", encoding="utf-8")
        loaded = _load(set_root)

        host = test_golddrop_slice.GoldDropHost()
        host.manifest = test_golddrop_slice._manifest(loaded)
        row = _sibling_row(checkout)
        host.generation_output = json.dumps(row) + "\n"
        kwargs = _run_kwargs(host, checkout=checkout)
        config = site.load_site(kwargs["site_path"]).config
        model_lock = models.load_models_lock(checkout / "models.lock").lock
        assert config is not None and model_lock is not None
        profile = model_lock.profile(config.hardware_profile)
        assert profile is not None
        reranker = has_reranker(profile, no_gpu=False)
        required = SLICE_RUNNERS[EXISTENCE].required_overrides
        shipped_hash = baselines.expected_config_hash(None, reranker=reranker)
        planned_hash = baselines.expected_config_hash(required, reranker=reranker)
        assert isinstance(shipped_hash, str) and isinstance(planned_hash, str)
        self.assertNotEqual(shipped_hash, planned_hash)

        research = ResearchQAHost()
        research.config_hash = shipped_hash
        research.generation = GenerationAccess(row["gen_id"], row["corpus_lockfile"], row["state"])
        research.queue_gold_turn(cases[LOOKUP])
        research.queue_gold_turn(cases[UNANSWERABLE], end="abstained")
        research.queue_report_turn(cases[SECTION_ATTRIBUTION])
        research.queue_turn((), exemption="existence", route="existence", config_hash=planned_hash)

        def with_research_host(part: SliceSpec) -> SliceSpec:
            def run(loaded: LoadedSet, slice_name: str, context: RunContext) -> SliceResult:
                research.turns_dir = Path(context.turns_dir)
                research.production_dir = Path(context.production_dir)
                return part.runner(loaded, slice_name, replace(context, host=research))

            return replace(part, runner=run)

        composite = smoke_slice.Composite(
            {name: with_research_host(part) if name in cases else part for name, part in SMOKE_PARTS.items()},
            report=smoke_slice.smoke_report, listless=frozenset({"gold-drop"}),
        )
        spec = SLICE_RUNNERS["smoke"]
        with (
            patch.dict(SLICE_RUNNERS, {"smoke": replace(spec, runner=composite.run)}),
            patch.object(command.engine, "resolve_engine_target", return_value=command.engine.EngineTarget(
                "fictitious-profile", "fictitious-model", 1,
            )),
            patch.object(command.access, "read_eval_password", return_value="fictitious-password"),
            patch.object(command.access, "make_client_factory"),
            patch.object(command.door, "probe", return_value=command.door.ProbeResult(True, "door ready", None)),
            patch.object(command.research_door, "probe", return_value=None),
            patch.object(command.stacks.secrets, "select_directory"),
            patch.object(command, "_compare_reference", wraps=command._compare_reference) as compare,
        ):
            code, stdout, stderr = _invoke(
                ["eval", "run", "--slice", "smoke", "--stack", stacks.CI_STACK, "--set", str(set_root)],
                **kwargs,
            )

        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertEqual(research.turn_questions(), [case["question"] for case in cases.values()])
        bodies = [cast(Mapping[str, object], request["body"]) for request in research.requests]
        for body in bodies[:-1]:
            self.assertNotIn("overrides", body)
        self.assertEqual(bodies[-1]["overrides"], {"query_plan": "on"})
        self.assertIn(f"  {EXISTENCE} gate pass", stdout.splitlines())
        self.assertFalse(research.responses)
        compare.assert_called_once()
        overrides = compare.call_args.kwargs["prepared"].overrides
        self.assertEqual(overrides.keys(), {WIDTH_KEY, spec.door_facts_key})
        self.assertEqual(overrides[WIDTH_KEY], 1)
        self.assertEqual(overrides[spec.door_facts_key][PARTS_KEY], {EXISTENCE: {
            CONFIG_HASH_KEY: planned_hash,
            TURN_OVERRIDES_KEY: dict(required),
            REQUIRED_OVERRIDES_KEY: sorted(required),
        }})

    def test_reference_regression_blocks_through_eval_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_parent = root / "inputs"
            input_parent.mkdir()
            set_root, loaded = _temporary_smoke_set(input_parent)
            checkout = root / "checkout"
            checkout.mkdir()
            _copy_sibling_artifacts(checkout)
            shutil.copytree(ROOT / "eval", checkout / "eval")
            shutil.rmtree(checkout / "eval" / "reference", ignore_errors=True)
            shutil.copy(ROOT / "courts.yaml", checkout / "courts.yaml")

            extraction_ids = tuple(
                case_id
                for case_id in select_cases(loaded, "smoke").counted
                if loaded.cases_by_id[case_id].get("suite") == "build-gates"
            )
            target = extraction_ids[0]
            for list_name, case_ids in loaded.slice_lists["smoke"].items():
                value = reference.ReferenceFile(
                    format=1,
                    product_version=gideon.__version__,
                    corpus_lockfile=None,
                    eval_set_version=loaded.version,
                    hardware_profile="fictitious-profile",
                    tag=f"v{gideon.__version__}",
                    slice="smoke",
                    list=list_name,
                    repeats=1,
                    set_digest=loaded.digest,
                    cases=dict.fromkeys(case_ids, "pass"),
                )
                path = checkout / reference.REFERENCE_ROOT / "smoke" / f"{list_name}.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(reference.serialize_reference(value), encoding="utf-8")

            host = CommandDoorHost()
            host.stores.generation_output = json.dumps(_sibling_row(checkout)) + "\n"
            _host, turns_context = _context(loaded, host=host)
            assert turns_context.turns is not None

            def regress_extraction(
                narrowed: LoadedSet, slice_name: str, _context: RunContext
            ) -> SliceResult:
                selected = select_cases(narrowed, slice_name)
                return SliceResult(
                    True,
                    "planted extraction result\n",
                    tuple(
                        CaseResult(
                            case_id,
                            1,
                            "fail" if case_id == target else "pass",
                            {},
                        )
                        for case_id in selected.counted
                    ),
                )

            replacement = dict(SLICE_RUNNERS)
            replacement["smoke"] = replace(
                SLICE_RUNNERS["smoke"],
                runner=_composite_with_runner("extraction", regress_extraction).run,
            )
            kwargs = _run_kwargs(cast(EvalHost, host), checkout=checkout)
            with (
                patch.object(
                    command.engine,
                    "resolve_engine_target",
                    return_value=command.engine.EngineTarget(
                        "fictitious-profile", "fictitious-model", 1
                    ),
                ),
                patch.object(
                    command.access,
                    "read_eval_password",
                    return_value=turns_context.turns.password,
                ),
                patch.object(
                    command.access,
                    "make_client_factory",
                    return_value=turns_context.turns.client_factory,
                ),
                patch.object(
                    command.door,
                    "probe",
                    return_value=command.door.ProbeResult(True, "door ready", None),
                ),
                patch.object(command, "SLICE_RUNNERS", replacement),
                patch.object(command.research_door, "probe", return_value=None),
                patch.object(command.stacks.secrets, "select_directory"),
            ):
                code, stdout, stderr = _invoke(
                    [
                        "eval", "run", "--slice", "smoke", "--stack", "ci",
                        "--kind", "smoke", "--set", str(set_root),
                    ],
                    **kwargs,
                )

        self.assertEqual(code, 1, stdout)
        self.assertEqual(stderr, "")
        self.assertIn("smoke: pass", stdout)
        self.assertIn("reference: regressed", stdout)
        self.assertIn(f"regressed {target}", stdout)
        _assert_comparison_lines(self, stdout, word="pass")
        self.assertIn("gate: refuse", stdout)
        self.assertIn(target, stdout)
        self.assertEqual(host.locks, {})


if __name__ == "__main__":
    unittest.main()
