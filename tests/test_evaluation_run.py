"""Evaluation runner and CLI contracts.

The runner and the command run in-process through ``cli.main`` over a fake
``Host``: every stage's and every mode's outcomes and refusals with their
fixes — the skips, the engine lock released on every path, the window's waiver
and a forced start, a run aborted at its deadline recorded partial, the
nightly's wait, the challenger pair's two passes, one lock, and stop rule, and
every mode fix parsed back through the parser.

The registry's flags are held entry by entry: its categories within the shape
registry and owned once per composite, each committed slice's counted cases within its
entry's, every ``smoke`` case routed to a part, every engine-naming part owning
a ``turn_calls``, every directory under ``eval/reference/`` naming a comparing
slice, and ``--stack ci``'s refusals derived from the registry. The engine's
checks are skipped for an image-only entry and kept for ``smoke``.

Tripwires: the package's imports by AST, ``turns/`` included (the browser
driver's Playwright the one exemption, held by its own test); every entry of
``SLICE_RUNNERS``, enumerated, run over a copy of its slice with one unsigned
case planted and returning no result for it, so a future runner that filters
for itself turns red; no runner module holding a ``Fix:`` constant, nor either
turn-driving runner a cleanup code, ``ApiTurnDriver``, or ``frontend_turn``;
the ``verdict `` and ``reference:`` lines' invariant on every path; the command
docstring's synopsis, flags, printed prefixes and row names held to its parser
and source; and no stack-name literal in ``cli.py``, the package,
``tools/turns/``, or ``tools/cistack/``.

The record stage reads the engine's conditions once per engine-reaching pass,
over that pass's own span, and binds both figures or both nulls; a non-engine,
held, or skipped record reads nothing.
"""

import argparse
import ast
import contextlib
import hashlib
import inspect
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, wait
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from typing import Any, cast
from unittest.mock import ANY, Mock, patch
from uuid import UUID
from zoneinfo import ZoneInfo

from forms_harness import assert_logs_fix, host_without_units
from test_evaluation_baselines import OVERRIDE_REFUSALS
from test_evaluation_record import read_psql_set
from test_evaluation_sampling import REPOSITORY, REVISION
from test_evaluation_set import _case
from test_judge import (
    PREMISE_CORRECTION_PROMPT,
    engine_output,
    premise_correction_content,
    valid_content,
)
from test_preflight import FakeHost
from test_research_qa_slice import (
    ANSWER,
    EXISTENCE,
    EXISTENCE_REACH,
    LOOKUP,
    PASSAGE,
    POISONED_PREMISE,
    QUESTION,
    REFERENCE,
    REPORTED_SLICES,
    RETRIEVAL,
    SECTION_ATTRIBUTION,
    SYNTHESIS,
    TRAP,
    TREATMENT,
    UNANSWERABLE,
    ResearchQAHost,
    _coordinate,
    _reported_case,
    _set,
    _synthesis_case,
    signed_must_cite,
)

import gideon
from gideon.cli import build_parser, main
from gideon.evaluation import (
    answer_gates,
    challenger,
    command,
    cross_judge,
    decision,
    evalset,
    judge,
    keeping,
    kept_answers,
    kepthome,
    lastmile_slice,
    longcontext_slice,
    planted_slice,
    pool_coordinates,
    reference,
    research_qa_slice,
    results,
    runlists,
    sampling,
    signoffs,
    smoke_slice,
    span_grounding,
    stacks,
    treeconfig,
    window,
)
from gideon.evaluation.bound import bound_text
from gideon.evaluation.conditions import ConditionsReader, EngineConditions
from gideon.evaluation.evalset import SET_ROOT, LoadedSet, load_set, select_cases
from gideon.evaluation.extraction_slice import run_extraction
from gideon.evaluation.results import (
    LEFT_OUT_FIX,
    LEFT_OUT_KEY,
    WEB_SEARCH_OFF,
    CaseResult,
    RunContext,
    SliceResult,
)
from gideon.evaluation.slices import (
    BUILD_GATES_PARTS,
    CONFIG_HASH_KEY,
    PARTS_KEY,
    QUERY_PLAN_KEY,
    REQUIRED_OVERRIDES_KEY,
    SLICE_RUNNERS,
    SMOKE_PARTS,
    TURN_OVERRIDES_KEY,
    WIDTH_KEY,
    CallSurface,
    is_plain_run,
    render_gate_fix,
)
from gideon.extraction import KEYED_TYPES, SECTION_TYPES, ExactObject, extract
from gideon.extraction.scoring import MIN_RECALL
from gideon.host import (
    backuplock,
    backupset,
    models,
    nogpu,
    releasetag,
    report,
    site,
    stack,
    weights,
)
from gideon.host.corpus.lockfile import read_lockfile_directory
from gideon.host.corpus.sources import SOURCES
from gideon.host.index.generations import generation_name
from gideon.host.index.sample import sample_name
from gideon.host.render.api import API_SERVICE_NAME
from gideon.host.render.engine import GENERATOR, RERANK
from gideon.host.render.owui import GENERAL_MODEL_ID
from gideon.host.render.services.prometheus import PROMETHEUS_LOOPBACK_ADDRESS
from gideon.host.render.stackroots import CI_ROOT, CI_STACK, PRODUCTION_STACK
from gideon.host.sysio import Host, PathLike
from gideon.turn import config as turn_config
from gideon.turn import research as turn_research
from gideon.turn.research import (
    INSTRUCTION,
    INSTRUCTION_IDS,
    RESEARCH_CONFIG,
    SAMPLING,
    SAMPLING_IDS,
    THINKING_BUDGET,
    turn_hash,
    valid_sampling,
)
from tools.exportboundary import absent_from_export

ROOT = Path(__file__).resolve().parents[1]
LOCAL_RESEARCH_DETAIL = f", sampling {RESEARCH_CONFIG[SAMPLING]}, instruction {RESEARCH_CONFIG[INSTRUCTION]}"
EVALUATION = ROOT / "gideon" / "evaluation"
RESEARCH_QA_CASES_PATH = Path("eval/sets/eval-v1/research-qa/harvest.jsonl")


NOW = datetime(2026, 9, 19, 12, 0, tzinfo=UTC)
RUN_ID = "11111111-2222-4333-8444-555555555555"


def fixture_judge_retry() -> sampling.HeldSet:
    repository, revision = "example/fictitious-eval-judge", "e" * 40
    config = weights.snapshot_path(repository, revision, "generation_config.json")
    host = FakeHost(files={str(config): json.dumps(dict(sampling.THINKING_SAMPLING))})
    retry = sampling.hold(host, repository, revision, sampling.DEFAULT_SEED)
    assert isinstance(retry, sampling.HeldSet), retry
    return retry


@lru_cache(maxsize=1)
def _casecite_labels() -> dict[str, list[dict[str, object]]]:
    """Read citation replies from the committed set used by command fakes."""

    loaded = load_set(ROOT / SET_ROOT).loaded
    assert loaded is not None
    replies: dict[str, list[dict[str, object]]] = {}
    for case_id, case in loaded.cases_by_id.items():
        expected = case.get("expected")
        labels = expected.get("objects") if isinstance(expected, dict) else None
        if not isinstance(labels, list):
            continue
        replies[case_id] = [
            {
                **label,
                "key": None,
                "pattern_id": None,
                "subsections": [],
            }
            for label in labels
            if isinstance(label, dict) and label.get("type") == "case_cite"
        ]
    return replies


def _casecite_reply(input_text: str) -> str:
    """Reply to the entry's JSON lines with labels read from the set."""

    labels = _casecite_labels()
    return "".join(
        json.dumps({"id": request["id"], "objects": labels.get(request["id"], [])}) + "\n"
        for request in (json.loads(line) for line in input_text.splitlines())
    )


def _generation_row(*, state: str = "live") -> dict[str, str]:
    """A visibly fictitious generation record, independent of the box's pins."""

    label = "corpus-2099-01-03"
    return {
        "gen_id": f"{command.generation.COLLECTION}__{label}__fictitious-embedding",
        "corpus_lockfile": label,
        "state": state,
    }


def _copy_sibling_artifacts(checkout: Path) -> None:
    """Give an owned checkout the committed inputs used to name the sibling sample."""

    shutil.copytree(ROOT / "corpus/lockfiles", checkout / "corpus/lockfiles")
    shutil.copy2(ROOT / "models.lock", checkout / "models.lock")


def _sibling_row(checkout: Path, site_path: Path = ROOT / "config/site.example.yaml") -> dict[str, str]:
    """Derive the fake's sample row from the checkout's loaded artifacts."""

    directory = read_lockfile_directory(
        checkout / "corpus/lockfiles", known_sources={source.name: source for source in SOURCES},
    )
    assert not directory.errors
    loaded_site = site.load_site(site_path)
    assert loaded_site.config is not None
    loaded_models = models.load_models_lock(checkout / "models.lock")
    assert loaded_models.lock is not None
    profile = models.select_profile(loaded_models.lock, loaded_site.config.hardware_profile)
    assert isinstance(profile, models.HardwareProfile) and profile.embedding_space is not None
    newest = directory.newest_on(profile.corpus_line)
    assert newest is not None
    return {
        "gen_id": sample_name(generation_name(
            command.generation.COLLECTION, newest.label, profile.embedding_space.id,
        )),
        "corpus_lockfile": newest.label,
        "state": "built",
    }


class EvalHost:
    def __init__(
        self,
        *,
        probe_rc: int = 0,
        write_rc: int = 0,
        commit_rc: int = 0,
        commit_stdout: str = "a" * 40 + "\n",
        status_rc: int = 0,
        status_stdout: str = "",
        no_git: bool = False,
        ci_stack_present: bool = True,
        effective_uid: int = 0,
        no_gpu: bool = False,
    ) -> None:
        self.probe_rc = probe_rc
        self.write_rc = write_rc
        self.commit_rc = commit_rc
        self.commit_stdout = commit_stdout
        self.status_rc = status_rc
        self.status_stdout = status_stdout
        self.no_git = no_git
        self.ci_stack_present = ci_stack_present
        self.effective_uid = effective_uid
        self.no_gpu = no_gpu
        self.image_lock_text = (ROOT / "images.lock").read_text(encoding="utf-8")
        self.image_probe_rc = 0
        self.calls: list[tuple[tuple[str, ...], str | None]] = []
        self.locks: dict[str, str] = {}
        self.lock_records: list[tuple[str, str]] = []
        self.queue_output = ""
        self.queue_code = 0
        self.queue_locks: list[dict[str, str]] = []
        self.generation_output = ""
        self.generation_code = 0
        self.generation_error: OSError | subprocess.SubprocessError | None = None

    def run(
        self,
        argv: tuple[str, ...] | list[str],
        *,
        check: bool = False,
        input: str | None = None,
        cwd: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del check, cwd, env, timeout, passthrough
        command_argv = tuple(argv)
        self.calls.append((command_argv, input))
        if command_argv[:3] == ("docker", "image", "inspect"):
            return subprocess.CompletedProcess(list(command_argv), self.image_probe_rc, "", "image diagnostic")
        if command_argv[:2] == ("docker", "run") and command_argv[-1] == "gideon.casecite":
            assert input is not None
            return subprocess.CompletedProcess(list(command_argv), 0, _casecite_reply(input), "")
        if command_argv[0] == "docker":
            if input is not None and "FROM public.index_generations" in input:
                if self.generation_error is not None:
                    raise self.generation_error
                return subprocess.CompletedProcess(
                    list(command_argv), self.generation_code, self.generation_output,
                    "fictitious generation diagnostic",
                )
            if input is not None and "SELECT id FROM procrastinate_jobs" in input:
                self.queue_locks.append(dict(self.locks))
                return subprocess.CompletedProcess(list(command_argv), self.queue_code, self.queue_output, "")
            rc = self.probe_rc if input == "SELECT 1;\n" else self.write_rc
            return subprocess.CompletedProcess(list(command_argv), rc, "", "database diagnostic")
        if command_argv[0] == "git" and command_argv[-2:] == ("rev-parse", "HEAD"):
            return subprocess.CompletedProcess(list(command_argv), self.commit_rc, self.commit_stdout, "git diagnostic")
        if command_argv[0] == "git":
            return subprocess.CompletedProcess(list(command_argv), self.status_rc, self.status_stdout, "git diagnostic")
        raise AssertionError(f"unexpected command: {command_argv}")

    def read_text(self, path: str | os.PathLike[str], *, encoding: str = "utf-8") -> str:
        if Path(path).name == "images.lock":
            return self.image_lock_text
        return Path(path).read_text(encoding=encoding)

    def read_bytes(self, path: PathLike) -> bytes:
        return Path(path).read_bytes()

    def write_text(self, path: str | os.PathLike[str], text: str, *, encoding: str = "utf-8", mode: int = 0o644) -> None:
        raise NotImplementedError

    def exists(self, path: str | os.PathLike[str]) -> bool:
        if Path(path) == nogpu.NO_GPU_PATH:
            return self.no_gpu
        if Path(path).name == ".git":
            return not self.no_git
        if Path(path) == Path(stacks.CI_ROOT) / "compose.yaml":
            return self.ci_stack_present
        return Path(path).exists()

    def listdir(self, path: str | os.PathLike[str]) -> list[str]:
        return os.listdir(path)

    def unlink(self, path: str | os.PathLike[str], *, missing_ok: bool = False) -> None:
        raise NotImplementedError

    def stat(self, path: str | os.PathLike[str]) -> os.stat_result:
        return Path(path).stat()

    def chmod(self, path: str | os.PathLike[str], mode: int) -> None:
        raise NotImplementedError

    def chown(self, path: str | os.PathLike[str], uid: int, gid: int) -> None:
        raise NotImplementedError

    def mkdir(self, path: str | os.PathLike[str], *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        del path, mode, parents, exist_ok

    def take_lock(self, path: str | os.PathLike[str], record: str) -> str | None:
        key = os.fspath(path)
        self.lock_records.append((key, record))
        holder = self.locks.get(key)
        if holder is None:
            self.locks[key] = record
        return holder

    def release_lock(self, path: str | os.PathLike[str]) -> None:
        self.locks.pop(os.fspath(path), None)

    def geteuid(self) -> int:
        return self.effective_uid


def _invoke(argv: list[str], **run_kwargs: Any) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    real_run_eval = command.run_eval
    injected = lambda args: real_run_eval(args, **run_kwargs)  # noqa: E731
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), patch.object(
        command, "run_eval", side_effect=injected
    ):
        code = main(argv, host=host_without_units())
    return code, stdout.getvalue(), stderr.getvalue()


def _run_kwargs(
    host: EvalHost,
    *,
    checkout: Path = ROOT,
    court_path: Path | None = None,
    raise_signal: Callable[[int], None] = signal.raise_signal,
) -> dict[str, Any]:
    return {
        "host": host,
        "checkout_root": checkout,
        "rendered_dir": "/tmp/evaluation-rendered",
        "site_path": ROOT / "config" / "site.example.yaml",
        "clock": lambda: NOW,
        "conditions": lambda _started, _finished: EngineConditions(None, None, "not asked"),
        "run_id_factory": lambda: RUN_ID,
        "court_path": ROOT / "courts.yaml" if court_path is None else court_path,
        "raise_signal": raise_signal,
    }


def _reference_checkout(directory: str) -> Path:
    checkout = Path(directory) / "checkout"
    checkout.mkdir()
    shutil.copytree(ROOT / "eval", checkout / "eval")
    # The release's own reference is not carried in: a temporary checkout is
    # absent until the case under test writes one.
    shutil.rmtree(checkout / "eval" / "reference", ignore_errors=True)
    shutil.copy(ROOT / "courts.yaml", checkout / "courts.yaml")
    return checkout


def _reference_files(
    checkout: Path,
    loaded: Any,
    results: tuple[Any, ...],
    *,
    eval_set_version: str | None = None,
    reference_verdicts: Mapping[str, reference.Verdict] | None = None,
    slice_name: str = "extraction",
    generation_id: str | None = None,
) -> None:
    verdicts = {result.case_id: cast(reference.Verdict, result.verdict) for result in results}
    if reference_verdicts is not None:
        verdicts = dict(reference_verdicts)
    version = loaded.version if eval_set_version is None else eval_set_version
    for list_name, ids in loaded.slice_lists[slice_name].items():
        value = reference.ReferenceFile(
            format=1 if generation_id is None else reference.FORMAT_VERSION,
            product_version=gideon.__version__,
            corpus_lockfile=None,
            eval_set_version=version,
            hardware_profile="fictitious-profile",
            tag=f"v{gideon.__version__}",
            slice=slice_name,
            list=list_name,
            repeats=1,
            set_digest=loaded.digest,
            cases={case_id: verdicts[case_id] for case_id in ids if case_id in verdicts},
            generation_id=generation_id,
            verdict=None if generation_id is None else "pass",
        )
        path = checkout / reference.REFERENCE_ROOT / slice_name / f"{list_name}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(reference.serialize_reference(value), encoding="utf-8")


def _changed_result(loaded: Any, changes: Mapping[str, str]) -> SliceResult:
    clean = run_extraction(loaded, "extraction", _run_context())
    return replace(
        clean,
        results=tuple(
            replace(result, verdict=changes.get(result.case_id, result.verdict))
            for result in clean.results
        ),
    )


def _assert_comparison_lines(
    test: unittest.TestCase,
    stdout: str,
    outcome: str | None = None,
    word: str | None = None,
) -> None:
    """The release's whitelist reads exactly one of each line, in order.

    The ``verdict`` line follows the ``run`` row and precedes the
    ``reference:`` line. *outcome* and *word* are pinned only where the case
    is about them; a case about the rows runs against the real checkout,
    whose committed reference moves with the set, and asserts the counts alone.
    """

    lines = stdout.splitlines()
    reference_lines = [line for line in lines if line.startswith("reference: ")]
    verdict_lines = [line for line in lines if line.startswith("verdict ")]
    test.assertEqual(len(reference_lines), 1, reference_lines)
    if outcome is not None:
        test.assertEqual(reference_lines, [f"reference: {outcome}"])
    test.assertEqual(len(verdict_lines), 1)
    if word is not None:
        test.assertEqual(verdict_lines, [f"verdict {word}"])
    run_index = next(i for i, line in enumerate(lines) if line.startswith("run: ok"))
    test.assertLess(run_index, lines.index(verdict_lines[0]))
    test.assertLess(lines.index(verdict_lines[0]), lines.index(reference_lines[0]))


def _assert_no_verdict_line(test: unittest.TestCase, stdout: str) -> None:
    """A run that stops at or before its ``run`` row prints no ``verdict`` line."""

    test.assertFalse([line for line in stdout.splitlines() if line.startswith("verdict ")])


def _expected_object(obj: ExactObject) -> dict[str, object]:
    value: dict[str, object] = {
        "type": obj.type,
        "start": obj.start,
        "end": obj.end,
        "text": obj.text,
    }
    if obj.type in KEYED_TYPES:
        value["key"] = obj.key
    if obj.type in SECTION_TYPES:
        value["subsections"] = list(obj.subsections)
    return value


def _runner_case(case_id: str, question: str, expected: list[dict[str, object]]) -> dict[str, object]:
    return {
        "id": case_id,
        "question": question,
        "expected": {"objects": expected},
        "labels": ["invented"],
    }


def _run_context() -> RunContext:
    return RunContext(cast(Host, EvalHost()), "/tmp/evaluation-rendered", "/tmp/evaluation-rendered", None, None, 1, lambda _line: None)


def _passing_selection_runner(
    loaded: LoadedSet, slice_name: str, context: RunContext
) -> SliceResult:
    del context
    selection = select_cases(loaded, slice_name)
    return SliceResult(
        True,
        "fictional runner report\n",
        tuple(CaseResult(case_id, 1, "pass", {}) for case_id in selection.counted),
    )


def _case_metrics(result: CaseResult) -> Mapping[str, Mapping[str, int]]:
    return cast(Mapping[str, Mapping[str, int]], result.metrics)


def _expected_objects(case: Mapping[str, object]) -> list[object]:
    expected = case.get("expected")
    if not isinstance(expected, Mapping):
        return []
    objects = expected.get("objects")
    return cast(list[object], objects) if isinstance(objects, list) else []


class Runner(unittest.TestCase):
    """Per-case verdicts and metrics are derived from the shared score."""

    def test_per_case_verdict_metrics_and_latency(self) -> None:
        passing_question = "[FICTIONAL TEST ONLY] 18 U.S.C. § 3553(a)."
        passing_object = extract(passing_question)[0]
        false_question = (
            "[FICTIONAL TEST ONLY] 18 U.S.C. § 3553(a) and 18 U.S.C. § 3553(b)."
        )
        false_objects = extract(false_question)
        unlanded_question = "[FICTIONAL TEST ONLY] no landed citation appears here."
        cases = (
            _runner_case("case-a", passing_question, [_expected_object(passing_object)]),
            _runner_case("case-b", false_question, [_expected_object(false_objects[0])]),
            _runner_case(
                "case-c",
                unlanded_question,
                [
                    {
                        "type": "state_code",
                        "start": 0,
                        "end": len("FICTIONAL-STATE-CODE"),
                        "text": "FICTIONAL-STATE-CODE",
                    }
                ],
            ),
        )
        loaded = LoadedSet(
            "eval-v-test",
            {"suite/cases.jsonl": cases},
            {cast(str, case["id"]): case for case in cases},
            ("case-a", "case-b", "case-c"),
            {"extraction": ("case-a", "case-b", "case-c")},
            {"extraction": {"cases": ("case-a", "case-b", "case-c")}},
            "fictitious-digest",
        )

        result = run_extraction(loaded, "extraction", _run_context())
        by_id = {case.case_id: case for case in result.results}
        self.assertEqual(tuple(case.case_id for case in result.results), ("case-a", "case-b", "case-c"))
        self.assertEqual(by_id["case-a"].verdict, "pass")
        self.assertEqual(_case_metrics(by_id["case-a"])["statute"], {"hits": 1, "false_hits": 0, "misses": 0})
        self.assertEqual(by_id["case-b"].verdict, "fail")
        self.assertEqual(_case_metrics(by_id["case-b"])["statute"]["false_hits"], 1)
        self.assertEqual(by_id["case-c"].verdict, "pass")
        self.assertEqual(_case_metrics(by_id["case-c"])["state_code"], {"hits": 0, "false_hits": 0, "misses": 1})
        self.assertGreaterEqual(cast(float, by_id["case-a"].latency_ms), 0.0)


class GateBounds(unittest.TestCase):
    """The reported bound leaves every gate's verdict and fixes intact."""

    def test_all_three_gates_report_the_slice_bound_before_reference_and_decision(self) -> None:
        spec = SLICE_RUNNERS["guardrails"]
        root = command.run.PRODUCTION_RENDERED_DIR
        assert spec.decision is not None
        paired = decision.paired_decision(
            {}, {}, {}, spec.decision, against=RUN_ID,
            requested_repeats=decision.DECISION_REPEATS,
            completed_repeats=decision.DECISION_REPEATS, digest_equal=True,
        )
        comparison = reference.Comparison("absent", None, (), (), (), (), False)
        for gate_name in ("_gate", "_reference_gate", "_decision_gate"):
            for verdict in (True, False):
                for count in (None, 0, 39):
                    with self.subTest(gate=gate_name, verdict=verdict, count=count):
                        result = SliceResult(verdict, "visibly fictitious report\n", (), gated_cases=count)
                        with patch.object(command, "print_stage") as printer:
                            if gate_name == "_gate":
                                actual = command._gate(
                                    result, spec, partial=False, turns_dir=root,
                                )
                            elif gate_name == "_reference_gate":
                                actual = command._reference_gate(
                                    result, spec, comparison, slice_name="guardrails",
                                    set_version="eval-v-fictitious", reference_version="",
                                    run_id=RUN_ID, written=True, record_root_fix="", partial=False,
                                    turns_dir=root,
                                )
                            else:
                                actual = command._decision_gate(
                                    result, spec, comparison, paired,
                                    command._RunRepeats(result, decision.DECISION_REPEATS, decision.DECISION_REPEATS, None),
                                    slice_name="guardrails", set_version="eval-v-fictitious",
                                    reference_version="", run_id=RUN_ID, written=True, record_root_fix="",
                                    turns_dir=root,
                                )
                        self.assertEqual(actual, verdict)
                        printer.assert_called_once()
                        row = cast(report.StageResult, printer.call_args.args[0])
                        expected = spec.gate_pass if verdict else spec.gate_fail
                        if count == 0:
                            expected += "; 0 cases, no bound"
                        elif count is not None:
                            expected += (
                                "; 39 cases, true failure rate ≤ 7.7 % (3/n at 95 %)"
                                if verdict else "; 39 cases, failed: no bound (3/n at 95 % is a clean run's)"
                            )
                        if gate_name != "_gate":
                            expected += "; no reference for guardrails"
                        if gate_name == "_decision_gate":
                            expected += f"; decision {paired.verdict}"
                        self.assertEqual(row.detail, expected)
                        self.assertEqual(row.ok, verdict)
                        self.assertEqual(row.fix, "" if verdict else spec.gate_fix)


class RepeatCounts(unittest.TestCase):
    """The fold keeps one selection's count only when the run finishes."""

    def test_ordinary_and_decision_folds_take_the_first_completed_count(self) -> None:
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        for pairs in (False, True):
            for count in (None, 0, 39):
                with self.subTest(pairs=pairs, count=count):
                    calls = 0

                    def runner(
                        _loaded: LoadedSet, _name: str, _context: RunContext,
                        count: int | None = count,
                    ) -> SliceResult:
                        nonlocal calls
                        calls += 1
                        return SliceResult(
                            True, "visibly fictitious report\n", (),
                            gated_cases=count if calls == 1 else 999,
                        )

                    spec = replace(SLICE_RUNNERS["guardrails"], runner=runner)
                    folded = command._run_repeats(
                        spec, loaded, "guardrails", _run_context(),
                        mode=command._Mode(command._DECISION_KIND if pairs else command._MANUAL_KIND, False),
                    )
                    self.assertEqual(folded.result.gated_cases, count)
                    self.assertFalse(folded.partial)
                    self.assertEqual(calls, decision.DECISION_REPEATS if pairs else 1)

    def test_decision_fold_keeps_left_out_cases_from_completed_calls(self) -> None:
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        first, second = select_cases(loaded, "guardrails").counted[:2]
        calls = [
            SliceResult(True, "fictitious report\n", (), left_out={case_id: WEB_SEARCH_OFF})
            for case_id in (first, second)
        ]
        runner = Mock(side_effect=[calls[0]] + [calls[1]] * (decision.DECISION_REPEATS - 1))
        folded = command._run_repeats(
            replace(SLICE_RUNNERS["guardrails"], runner=runner), loaded, "guardrails", _run_context(),
            mode=command._Mode(command._DECISION_KIND, False),
        )
        self.assertFalse(folded.partial)
        self.assertEqual(folded.completed_repeats, decision.DECISION_REPEATS)
        self.assertEqual(folded.result.left_out, {first: WEB_SEARCH_OFF, second: WEB_SEARCH_OFF})

    def test_overrun_clears_the_count_with_or_without_completed_repeats(self) -> None:
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        for completed in (0, 2):
            with self.subTest(completed=completed):
                calls = 0

                def runner(
                    _loaded: LoadedSet, _name: str, _context: RunContext,
                    completed: int = completed,
                ) -> SliceResult:
                    nonlocal calls
                    calls += 1
                    if calls > completed:
                        raise window.WindowOverrun(NOW)
                    return SliceResult(True, "visibly fictitious report\n", (), gated_cases=39)

                folded = command._run_repeats(
                    replace(SLICE_RUNNERS["guardrails"], runner=runner),
                    loaded, "guardrails", _run_context(), mode=command._Mode(command._DECISION_KIND, False),
                )
                self.assertTrue(folded.partial)
                self.assertEqual(folded.completed_repeats, completed)
                self.assertIsNone(folded.result.gated_cases)


class Command(unittest.TestCase):
    """The in-process CLI exposes the ordered run and its refusals."""

    def test_refused_decision_passes_the_gate_and_is_recorded_as_pass(self) -> None:
        host = EvalHost()
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        case_id = next(
            case_id for case_id in loaded.slices["guardrails"]
            if case_id in loaded.active_ids
        )
        comparand_id = "22222222-3333-4444-8555-666666666666"
        paired = decision.PairedDecision(
            metric="false-refusal",
            against=comparand_id,
            requested_repeats=5,
            completed_repeats=5,
            paired=1,
            clusters=1,
            cluster_floor=decision.CLUSTER_FLOOR,
            candidate_only=0,
            comparand_only=0,
            mean_difference=1.0,
            se_unclustered=None,
            se_clustered=None,
            critical_value=None,
            ci_low=None,
            ci_high=None,
            verdict=decision.REFUSED,
            digest_equal=True,
        )
        slice_result = SliceResult(
            True,
            "visibly fictitious passing run\n",
            tuple(CaseResult(case_id, repeat, "pass", {}) for repeat in range(1, 6)),
            gated_cases=39,
        )
        prepared = command._Prepared(
            served_model_name=None,
            turns=None,
            ranked=None,
            checkpoint=lambda: None,
            started=NOW,
            forced=False,
            overrides={},
            record=command._RecordFacts("fictitious-profile", "a" * 40, False),
        )
        comparand = command.record.ComparandRun(
            comparand_id, "guardrails", loaded.version, loaded.digest,
            1, "manual", False, generation_id=None, overrides={}, stack=PRODUCTION_STACK, results=(),
        )
        comparison = reference.Comparison("absent", None, (), (), (), (), False)
        with (
            patch.object(command, "_prepare", return_value=prepared),
            patch.object(command, "_read_comparand", return_value=comparand),
            patch.object(
                command, "_run_repeats",
                return_value=command._RunRepeats(slice_result, 5, 5, None),
            ),
            patch.object(command, "_compare_reference", return_value=(comparison, "", False)),
            patch.object(command, "_paired_decision", return_value=paired),
            patch.object(command, "_decision_gate", wraps=command._decision_gate) as gate,
            patch.object(command, "print_stage", wraps=command.print_stage) as stages,
            patch.object(command.record, "read_run_support") as support_reader,
            patch.object(command.record, "write_rows", wraps=command.record.write_rows) as writer,
        ):
            code, stdout, stderr = _invoke(
                ["eval", "run", "--slice", "guardrails", "--decision", "--against", comparand_id],
                **_run_kwargs(host),
            )
        self.assertEqual((code, stderr), (0, ""), stdout)
        support_reader.assert_not_called()
        self.assertNotIn("span-grounding:", stdout)
        gate.assert_called_once()
        self.assertIs(gate.call_args.args[3], paired)
        rows = {
            row.name: row
            for call in stages.call_args_list
            for row in (cast(report.StageResult, call.args[0]),)
        }
        self.assertTrue(rows["decision"].ok)
        self.assertIn("1 cluster below the floor of 20", rows["decision"].detail)
        self.assertTrue(rows["decision"].detail.endswith("refused"))
        self.assertTrue(rows["gate"].ok)
        self.assertTrue(rows["gate"].detail.endswith("decision refused"))
        self.assertIn(
            "; 39 cases, true failure rate ≤ 7.7 % (3/n at 95 %); no reference for guardrails; decision refused",
            rows["gate"].detail,
        )
        self.assertIn("bound: 39 cases, true failure rate ≤ 7.7 % (3/n at 95 %)\nverdict pass\n", stdout)
        self.assertEqual(rows["gate"].fix, "")
        writer.assert_called_once()
        recorded = writer.call_args.args[2]
        self.assertEqual(recorded.verdict, "pass")
        self.assertEqual(recorded.gated_cases, slice_result.gated_cases)
        self.assertEqual(recorded.decision, decision.to_json(paired))

    def test_decision_run_reports_a_regression_and_records_the_passing_pairing(self) -> None:
        host = EvalHost()
        slice_name = "research-qa-retrieval"
        spec = SLICE_RUNNERS[slice_name]
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        case_ids = select_cases(loaded, slice_name).counted
        clusters = {cast(str, loaded.cases_by_id[case_id]["cluster_id"]) for case_id in case_ids}
        self.assertGreaterEqual(len(clusters), decision.CLUSTER_FLOOR)
        comparand_id = "22222222-3333-4444-8555-666666666666"
        generation_row = _generation_row()
        comparand = command.record.ComparandRun(
            comparand_id, slice_name, loaded.version, loaded.digest, 1, "manual", False,
            generation_id=generation_row["gen_id"], overrides={}, stack=PRODUCTION_STACK,
            results=tuple((case_id, 1, {"held_gold_passages": 2, "met_in_evidence": 0}) for case_id in case_ids),
        )
        slice_result = SliceResult(
            True, "Fictitious Research QA results\n",
            tuple(CaseResult(case_id, 1, "fail", {"held_gold_passages": 2, "met_in_evidence": 1}) for case_id in case_ids),
        )
        requested_width = 2
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(command.record, "read_run_metrics", return_value=(comparand, None)),
        ):
            checkout = _reference_checkout(directory)
            shutil.copyfile(ROOT / "models.lock", checkout / "models.lock")
            regressed = case_ids[0]
            _reference_files(
                checkout, loaded, slice_result.results, slice_name=slice_name,
                generation_id=generation_row["gen_id"],
                reference_verdicts={case_id: "pass" if case_id == regressed else "fail" for case_id in case_ids},
            )
            code, stdout, stderr, observed = _invoke_engine_command(
                host, slice_name=slice_name, stack_name=PRODUCTION_STACK, kind="manual", checkout=checkout,
                flags=("--decision", "--against", comparand_id, "--width", str(requested_width)),
                on_run=lambda _context: slice_result,
                generation_reply=json.dumps(generation_row) + "\n",
            )

        self.assertEqual((code, stderr), (0, ""), stdout)
        _assert_comparison_lines(self, stdout, "regressed", "pass")
        self.assertIn(f"regressed {regressed}", stdout.splitlines())
        self.assertIn(f"decision: ok — in-evidence vs {comparand_id}", stdout)
        self.assertIn("record: ok", stdout)
        self.assertIn(f"gate: ok — {spec.gate_pass}; 1 regression against", stdout)
        self.assertIn("; regressions are reported and not gated; decision wins", stdout)
        self.assertNotIn(reference.REGRESSION_FIX, stdout)
        write, = (sql for _, sql in host.calls if sql is not None and "INSERT INTO eval_runs" in sql)
        run_bindings = write.partition("INSERT INTO eval_runs")[0]
        self.assertIn("\\set kind 'decision'", run_bindings)
        self.assertIn("\\set run_verdict 'pass'", run_bindings)
        self.assertEqual([context.width for context in observed["contexts"]], [requested_width] * decision.DECISION_REPEATS)
        overrides = next(line for line in run_bindings.splitlines() if line.startswith("\\set overrides "))
        self.assertEqual(json.loads(read_psql_set(overrides, "overrides"))[WIDTH_KEY], requested_width)
        binding = next(line for line in run_bindings.splitlines() if line.startswith("\\set decision "))
        recorded = json.loads(read_psql_set(binding, "decision"))
        self.assertEqual(recorded["metric"], "in-evidence")
        self.assertEqual(recorded["against"], comparand_id)
        self.assertEqual(recorded["verdict"], decision.WINS)
        self.assertEqual(recorded["paired"], len(case_ids))
        self.assertEqual(recorded["clusters"], len(clusters))
        self.assertEqual(recorded["mean_difference"], 0.5)
        self.assertEqual(recorded["completed_repeats"], decision.DECISION_REPEATS)

    def test_span_grounding_stage_reports_the_pair_without_changing_the_decision(self) -> None:
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        by_cluster = {
            cast(str, loaded.cases_by_id[case_id]["cluster_id"]): case_id
            for case_id in select_cases(loaded, RETRIEVAL).counted
        }
        paired_ids = tuple(by_cluster.values())[:decision.CLUSTER_FLOOR]
        candidate_only, comparand_only, problem_case = tuple(by_cluster.values())[len(paired_ids):len(paired_ids) + 3]
        candidate_ids = (*paired_ids, candidate_only, problem_case)
        comparand_ids = (*paired_ids, comparand_only, problem_case, "fictitious-retired-case")
        run_id = "22222222-3333-4444-8555-666666666666"
        comparand = command.record.ComparandRun(
            run_id, RETRIEVAL, loaded.version, "fictitious-comparand-digest", 1, "manual", False,
            generation_id=None, overrides={}, stack=PRODUCTION_STACK,
            results=tuple((case_id, 1, {"held_gold_passages": 1, "met_in_evidence": 0}) for case_id in comparand_ids),
        )
        supported_claim = span_grounding.ClaimOutcome(1, (1,), ("fictitious-chunk",), "supported")
        unsupported_claim = replace(supported_claim, ordinal=2, result="unsupported")
        reading = span_grounding.Reading((supported_claim, unsupported_claim), unread=0, citation_only=0)
        comparand_rows = tuple(span_grounding.Row(case_id, 1, False, reading) for case_id in comparand_ids)
        unmeasured = tuple(replace(row, support=None) for row in comparand_rows)
        supported = span_grounding.row_mapping(replace(reading, claims=(supported_claim,)))
        unsupported = span_grounding.row_mapping(replace(reading, claims=(unsupported_claim,)))
        sentinel = "Fictitious confidential text in a judge reason and reader problem"
        no_reference = reference.Comparison("absent", None, (), (), (), (), False)
        decisions = []
        for document, read, mean, detail in (
            (supported, comparand_rows, "+0.5000", decision.WINS),
            (unsupported, comparand_rows, "−0.5000", decision.LOSES),
            (supported, report.Problem(sentinel, sentinel), None, "span grounding: not compared (comparand support read failed)"),
            (supported, unmeasured, None, "span grounding: not compared (comparand has no support documents)"),
        ):
            with self.subTest(detail=detail):
                metrics = {"held_gold_passages": 1, "met_in_evidence": 1}
                candidate = SliceResult(True, "Fictitious Research results\n", tuple(
                    CaseResult(
                        case_id, 1, "pass", metrics if case_id != problem_case else {**metrics, "problem": None},
                        judge={"reason": sentinel}, support=document,
                    )
                    for case_id in candidate_ids
                ))
                host = EvalHost()
                with (
                    patch.object(command, "_compare_reference", return_value=(no_reference, "", False)),
                    patch.object(command.record, "read_run_metrics", return_value=(comparand, None)),
                    patch.object(command.record, "read_run_support", return_value=read) as reader,
                    patch.object(span_grounding, "paired_line", wraps=span_grounding.paired_line) as pair,
                    patch.object(command.record, "write_rows", wraps=command.record.write_rows) as writer,
                ):
                    code, stdout, stderr, _observed = _invoke_engine_command(
                        host, slice_name=RETRIEVAL, stack_name=PRODUCTION_STACK, kind="manual",
                        flags=("--decision", "--against", run_id), on_run=Mock(return_value=candidate),
                    )
                self.assertEqual((code, stderr), (0, ""), stdout)
                self.assertNotIn(sentinel, stdout)
                reader.assert_called_once_with(host, _run_kwargs(host)["rendered_dir"], run_id)
                pair.assert_called_once()
                candidate_rows, against, clusters = pair.call_args.args
                self.assertEqual({row.case_id for row in candidate_rows if row.problem}, {problem_case})
                self.assertEqual(against, None if isinstance(read, report.Problem) else read)
                ids = set(candidate_ids) if against is None else set(candidate_ids) | set(comparand_ids)
                self.assertEqual(clusters, {
                    case_id: loaded.cases_by_id[case_id]["cluster_id"] for case_id in ids & loaded.cases_by_id.keys()
                })
                self.assertEqual(pair.call_args.kwargs, {
                    "against": run_id, "requested_repeats": decision.DECISION_REPEATS,
                    "completed_repeats": decision.DECISION_REPEATS, "digest_equal": False,
                })
                lines = stdout.splitlines()
                stage, = (line for line in lines if line.startswith("span-grounding:"))
                self.assertTrue(lines[lines.index(stage) - 1].startswith("decision: ok"))
                if mean is None:
                    self.assertEqual(stage, f"span-grounding: ok — {detail}")
                else:
                    self.assertIn(
                        f"span-grounding: ok — {span_grounding.DEFINITION_ID} vs {run_id}: "
                        f"{len(paired_ids)} paired in {len(paired_ids)} clusters", stage,
                    )
                    self.assertIn(f"mean {mean}", stage)
                    self.assertTrue(stage.endswith(f"candidate-only 1, comparand-only 3: {detail}"), stage)
                writer.assert_called_once()
                recorded, rows = writer.call_args.args[2:]
                self.assertEqual(recorded.verdict, "pass")
                self.assertEqual(recorded.decision["verdict"], decision.WINS)
                self.assertEqual(recorded.decision["metric"], research_qa_slice.IN_EVIDENCE.name)
                self.assertTrue(rows)
                self.assertTrue(all(row.support == document for row in rows))
                decisions.append(recorded.decision)
        self.assertTrue(all(value == decisions[0] for value in decisions))

    def test_parser_kinds_and_decision_resolve_to_modes(self) -> None:
        parser = build_parser()
        command_action = next(
            action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
        )
        eval_parser = command_action.choices["eval"]
        subcommand_action = next(
            action for action in eval_parser._actions if isinstance(action, argparse._SubParsersAction)
        )
        run_parser = subcommand_action.choices["run"]
        kind_action = next(action for action in run_parser._actions if action.dest == "kind")
        assert kind_action.choices is not None
        for kind in kind_action.choices:
            with self.subTest(kind=kind):
                args = parser.parse_args(["eval", "run", "--slice", "smoke", "--kind", kind])
                self.assertEqual(args.slice, ["smoke"])
                mode, problem = command._resolve_mode(args, args.slice[0])
                self.assertIsNone(problem)
                self.assertEqual(mode.kind, kind)
                self.assertIn(mode.kind, command._KINDS)
                self.assertFalse(mode.challenger)
        args = parser.parse_args(
            ["eval", "run", "--slice", "smoke", "--decision", "--against", RUN_ID]
        )
        self.assertEqual(args.slice, ["smoke"])
        mode, problem = command._resolve_mode(args, args.slice[0])
        self.assertIsNone(problem)
        self.assertEqual(mode.kind, "decision")
        self.assertIn(mode.kind, command._KINDS)
        self.assertTrue(mode.pairs)

    def test_quiet_window_refusal_fix_names_force(self) -> None:
        opening = NOW + timedelta(days=1)
        judgement = window.WindowJudgement(
            False,
            "fixture quiet window",
            opening,
            NOW + timedelta(days=2),
        )
        host = EvalHost()
        with patch.object(command.window, "window_judgement", return_value=judgement):
            code, stdout, stderr = _invoke(
                ["eval", "run", "--slice", "guardrails"],
                **_run_kwargs(host),
            )
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        self.assertIn("preconditions: refuse", stdout)
        self.assertIn(
            f"Next opening is {opening.isoformat()}; add --force for an announced window.",
            stdout,
        )
        self.assertNotIn("run: ok", stdout)
        _assert_no_verdict_line(self, stdout)
        self.assertEqual(host.lock_records, [])

    def test_force_outside_quiet_window_runs_engine_slice(self) -> None:
        host = EvalHost()
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        case_id = next(
            case_id
            for case_id in loaded.active_ids
            if case_id in loaded.slices["guardrails"]
        )
        result = SliceResult(True, "fixture runner report\n", (CaseResult(case_id, 1, "pass", {}),))
        opening = NOW + timedelta(days=1)
        judgement = window.WindowJudgement(
            False,
            "fixture quiet window",
            opening,
            NOW + timedelta(days=2),
        )
        with (
            patch.object(
                command.engine,
                "resolve_engine_target",
                return_value=command.engine.EngineTarget(
                    "fixture-profile", "fixture-model", 1000
                ),
            ),
            patch.object(command.sampling, "hold_running", return_value=fixture_judge_retry()),
            patch.object(command.window, "window_judgement", return_value=judgement),
            patch.object(command.access, "read_eval_password", return_value="fixture password"),
            patch.object(command.access, "make_client_factory", return_value=cast(object, lambda **_kwargs: object())),
            patch.object(command.run, "new_sentinel", return_value="fixture-sentinel"),
            patch.object(
                command.door,
                "probe",
                return_value=command.door.ProbeResult(True, "fixture door", None),
            ),
            patch.object(
                command,
                "_run_repeats",
                return_value=command._RunRepeats(result, 1, 1, None),
            ) as runner,
        ):
            code, stdout, stderr = _invoke(
                ["eval", "run", "--slice", "guardrails", "--force"],
                **_run_kwargs(host),
            )
        self.assertEqual(code, 0, stdout + stderr)
        self.assertEqual(stderr, "")
        self.assertIn("preconditions: ok", stdout)
        self.assertIn("fixture quiet window, forced, engine lock taken, profile fixture-profile", stdout)
        self.assertIn("run: ok", stdout)
        runner.assert_called_once()
        write_sql = next(
            cast(str, input_text)
            for argv, input_text in host.calls
            if argv[0] == "docker"
            and input_text is not None
            and "INSERT INTO eval_runs" in input_text
        )
        self.assertIn("\\set forced 'true'", write_sql)

    def test_clean_committed_run_prints_ordered_rows(self) -> None:
        host = EvalHost()
        code, stdout, stderr = _invoke(
            ["eval", "run", "--slice", "extraction"], **_run_kwargs(host)
        )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        rows = tuple(stdout.index(f"{name}:") for name in ("load", "run", "record", "gate"))
        self.assertEqual(rows, tuple(sorted(rows)))
        self.assertIn(f"record: ok — run {RUN_ID} recorded", stdout)
        self.assertIn("gate: ok", stdout)
        _assert_comparison_lines(self, stdout, word="pass")
        writes = [input for argv, input in host.calls if argv[0] == "docker" and input is not None and "INSERT INTO eval_runs" in input]
        self.assertEqual(len(writes), 1)
        self.assertIn("INSERT INTO eval_runs", writes[0] or "")
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        self.assertEqual((writes[0] or "").count("INSERT INTO eval_results"), len(loaded.slices["extraction"]))
        case_lines = [
            line for line in (writes[0] or "").splitlines() if "_case_id '" in line
        ]
        expected_ids = tuple(sorted(
            case_id for case_id in loaded.slices["extraction"] if case_id in loaded.active_ids
        ))
        self.assertEqual(
            tuple(line.rsplit("'", 2)[1] for line in case_lines),
            expected_ids,
        )

    def test_planted_failure_refuses_at_gate_and_never_records(self) -> None:
        clean = load_set(ROOT / SET_ROOT).loaded
        self.assertIsNotNone(clean)
        assert clean is not None
        clean_result = run_extraction(clean, "extraction", _run_context())
        scored_case = next(
            result
            for result in clean_result.results
            if any(metric["hits"] for metric in _case_metrics(result).values())
        )
        scored_type = next(
            object_type
            for object_type, metric in _case_metrics(scored_case).items()
            if metric["hits"]
        )
        hits = sum(
            _case_metrics(result)[scored_type]["hits"]
            for result in clean_result.results
            if scored_type in _case_metrics(result)
        )
        misses = sum(
            _case_metrics(result)[scored_type]["misses"]
            for result in clean_result.results
            if scored_type in _case_metrics(result)
        )
        labels = hits + misses
        added = 0
        while hits / (labels + added) >= MIN_RECALL:
            added += 1
        active = set(clean.active_ids)
        target_ids = tuple(case_id for case_id in clean.slices["extraction"] if case_id in active)[:added]
        self.assertEqual(len(target_ids), added)
        landed_keys = {
            value["type"]: value["key"]
            for case in clean.cases_by_id.values()
            for value in _expected_objects(case)
            if isinstance(value, dict)
            and isinstance(value.get("type"), str)
            and isinstance(value.get("key"), str)
        }

        with tempfile.TemporaryDirectory() as directory:
            copied = Path(directory) / clean.version
            shutil.copytree(ROOT / SET_ROOT, copied)
            for path in sorted(copied.rglob("*.jsonl")):
                records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
                changed = False
                for record in records:
                    if record.get("id") not in target_ids:
                        continue
                    question = record["question"]
                    marker = " [FICTIONAL TEST ONLY: planted evaluation miss]"
                    record["question"] = question + marker
                    start = len(question) + 1
                    object_value: dict[str, object] = {
                        "type": scored_type,
                        "start": start,
                        "end": start + len(marker) - 1,
                        "text": marker[1:],
                    }
                    if scored_type in KEYED_TYPES:
                        object_value["key"] = landed_keys[scored_type]
                    if scored_type in SECTION_TYPES:
                        object_value["subsections"] = []
                    record["expected"]["objects"].append(object_value)
                    changed = True
                if changed:
                    path.write_text(
                        "\n".join(json.dumps(record) for record in records) + "\n",
                        encoding="utf-8",
                    )

            code, stdout, stderr = _invoke(
                ["eval", "run", "--slice", "extraction", "--set", str(copied)],
                **_run_kwargs(EvalHost()),
            )
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        self.assertIn("gate: refuse", stdout)
        self.assertIn("record: ok — skipped", stdout)
        _assert_comparison_lines(self, stdout, word="FAIL")

    def test_failing_release_run_is_recorded_before_gate(self) -> None:
        host = EvalHost()
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        clean = run_extraction(loaded, "extraction", _run_context())
        failing_result = SliceResult(
            False,
            clean.report,
            (CaseResult(
                clean.results[0].case_id,
                clean.results[0].repeat,
                "fail",
                clean.results[0].metrics,
                clean.results[0].judge,
                clean.results[0].latency_ms,
            ),
             *clean.results[1:]),
        )
        with patch.object(
            command, "_run_repeats", return_value=command._RunRepeats(failing_result, 1, 1, None)
        ):
            code, stdout, _ = _invoke(
                ["eval", "run", "--slice", "extraction"], **_run_kwargs(host)
            )
        self.assertEqual(code, 1)
        self.assertIn("record: ok — run", stdout)
        self.assertIn("gate: refuse", stdout)
        _assert_comparison_lines(self, stdout, word="FAIL")
        write_sql = next(input for argv, input in host.calls if argv[0] == "docker" and input is not None and "INSERT INTO eval_runs" in input)
        self.assertIn("\\set run_verdict 'fail'", write_sql or "")
        self.assertIn("\\set result_0_verdict 'fail'", write_sql or "")

    def test_discovery_run_records_unproven_and_refuses_at_the_gate(self) -> None:
        from gideon.evaluation.discovery_slice import UNPROVEN_LINE

        host = EvalHost()
        name = "discovery-50"
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        counted = select_cases(loaded, name).counted
        spec = SLICE_RUNNERS[name]
        code, stdout, stderr = _invoke(["eval", "run", "--slice", name], **_run_kwargs(host))
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertIn(UNPROVEN_LINE, stdout.splitlines())
        self.assertIn("verdict FAIL", stdout)
        self.assertIn("record: ok — run", stdout)
        self.assertIn("gate: refuse", stdout)
        self.assertIn(spec.gate_fail, stdout)
        self.assertIn(spec.gate_fix, stdout)
        self.assertLess(stdout.index("record: ok"), stdout.index("gate: refuse"))
        writes = [sql for argv, sql in host.calls if argv[0] == "docker" and sql and "INSERT INTO eval_runs" in sql]
        self.assertEqual(len(writes), 1)
        sql = writes[0]
        self.assertIn("\\set run_verdict 'fail'", sql)
        self.assertNotIn("\\set gated_cases ", sql)
        self.assertEqual(sql.count("INSERT INTO eval_results"), len(counted))
        for index, case_id in enumerate(counted):
            self.assertIn(f"\\set result_{index}_case_id '{case_id}'", sql)
            self.assertIn(f"\\set result_{index}_verdict 'fail'", sql)

    def test_research_provenance_reference_is_bound_to_the_result_column(self) -> None:
        host = EvalHost()
        slice_name = "research-qa-retrieval"
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        case_id = select_cases(loaded, slice_name).counted[0]
        provenance_ref = "fictitious-research-message-id"
        result = SliceResult(
            True, "Fictitious retrieval report\n",
            (CaseResult(case_id, 1, "pass", {}, provenance_ref=provenance_ref),),
        )
        with patch.object(command.research_door, "probe", return_value=None):
            code, stdout, stderr, _observed = _invoke_engine_command(
                host, slice_name=slice_name, stack_name=PRODUCTION_STACK, kind="manual",
                on_run=lambda _context: result,
            )
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertIn(f"record: ok — run {RUN_ID} recorded (1 run row, 1 result rows)", stdout)
        sql, = (
            payload for _argv, payload in host.calls
            if payload is not None and "INSERT INTO eval_results" in payload
        )
        insert, = (line for line in sql.splitlines() if line.startswith("INSERT INTO eval_results"))
        columns, values = insert.removeprefix("INSERT INTO eval_results (").removesuffix(");").split(") VALUES (")
        bound = dict(zip(columns.split(", "), values.split(", "), strict=True))
        for field, expected in (("case_id", case_id), ("provenance_ref", provenance_ref)):
            with self.subTest(field=field):
                name = f"result_0_{field}"
                self.assertEqual(bound[field], f":'{name}'")
                line = next(line for line in sql.splitlines() if line.startswith(f"\\set {name} "))
                self.assertEqual(read_psql_set(line, name), expected)

    def _run_clean_research_slice(
        self, slice_name: str, *, grading_content: str | None = None, flags: tuple[str, ...] = (),
        overrides: Mapping[str, results.JSONValue] | None = None,
    ) -> tuple[str, str, int]:
        host = EvalHost()
        research = ResearchQAHost(overrides)
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        selection = select_cases(loaded, slice_name)
        counted = tuple(sorted(selection.tuning if "--tuning" in flags else selection.counted))
        self.assertTrue(counted)

        def run_research(context: RunContext) -> SliceResult:
            assert context.generation is not None
            research.generation = context.generation
            research.turns_dir = Path(context.turns_dir)
            research.production_dir = Path(context.production_dir)
            for case_id in counted:
                case = loaded.cases_by_id[case_id]
                if slice_name in (SECTION_ATTRIBUTION, TREATMENT):
                    research.queue_report_turn(case)
                else:
                    research.queue_gold_turn(
                        case, must_cite=signed_must_cite(loaded, case_id),
                        route="existence" if slice_name == EXISTENCE else None,
                        parts=(EXISTENCE_REACH,) if slice_name == EXISTENCE else (),
                    )
                if grading_content is not None:
                    research.queue_grade(engine_output(grading_content))
            return SLICE_RUNNERS[slice_name].runner(loaded, slice_name, replace(context, host=research))

        with (
            patch.object(command.research_door, "probe", return_value=None),
            patch.object(command, "has_reranker", return_value=True),
        ):
            code, stdout, stderr, _ = _invoke_engine_command(
                host, slice_name=slice_name, stack_name=PRODUCTION_STACK, kind="manual", on_run=run_research,
                flags=("--width", "1", *flags),
            )
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertEqual(research.turn_questions(), [loaded.cases_by_id[case_id]["question"] for case_id in counted])
        for case_id, request in zip(counted, research.requests, strict=True):
            body = cast(Mapping[str, object], request["body"])
            self.assertIsInstance(body["message_id"], str)
            self.assertTrue(body["message_id"])
            expected: dict[str, object] = {"message": loaded.cases_by_id[case_id]["question"], "message_id": body["message_id"]}
            if overrides is not None:
                expected["overrides"] = overrides
            self.assertEqual(body, expected)
        if slice_name in (SECTION_ATTRIBUTION, TREATMENT):
            message_ids = [cast(Mapping[str, str], request["body"])["message_id"] for request in research.requests]
            self.assertEqual([ids for read, ids in research.reads if read == "turn row"], [(mid,) for mid in message_ids])
            self.assertEqual(len(set(message_ids)), len(counted))
        sql, = (payload for _, payload in host.calls if payload is not None and "INSERT INTO eval_runs" in payload)
        return stdout, sql, len(counted)

    def test_research_turns_keep_their_existing_arms_and_reports(self) -> None:
        for name, flags, overrides, label in (
            (LOOKUP, (), None, "baseline shipped"),
            (EXISTENCE, (), dict(SLICE_RUNNERS[EXISTENCE].required_overrides), "overrides query_plan"),
            (LOOKUP, ("--baseline", "plan-off"), dict(command.baselines.BASELINES["plan-off"]), "baseline plan-off"),
        ):
            with self.subTest(name=name, flags=flags):
                effective = turn_config.effective_config(overrides, reranker=True)
                assert not isinstance(effective, turn_config.OverrideRefusal)
                expected_hash = turn_hash(effective)
                stdout, sql, counted = self._run_clean_research_slice(name, flags=flags, overrides=overrides)
                facts: dict[str, object] = {"door": "turn", CONFIG_HASH_KEY: expected_hash}
                if overrides is not None:
                    facts[TURN_OVERRIDES_KEY] = overrides
                if name == EXISTENCE:
                    facts[REQUIRED_OVERRIDES_KEY] = sorted(SLICE_RUNNERS[EXISTENCE].required_overrides)
                if flags:
                    facts["baseline"] = flags[1]
                binding, = (line for line in sql.splitlines() if line.startswith("\\set overrides "))
                self.assertEqual(json.loads(read_psql_set(binding, "overrides")), {
                    "research": facts, WIDTH_KEY: 1,
                    research_qa_slice.RUN_KEY: {"definition": research_qa_slice.DEFINITION_ID},
                })
                preconditions, = (line for line in stdout.splitlines() if line.startswith("preconditions: ok — "))
                head, = (line for line in stdout.splitlines() if line.startswith(f"{name}: {counted} counted,"))
                self.assertTrue(preconditions.endswith(
                    f"door {command.research_door.TURN_PATH} probed, {label}{LOCAL_RESEARCH_DETAIL}"
                ), preconditions)
                self.assertTrue(head.endswith(f"door {command.research_door.TURN_PATH}, config hash {expected_hash}, {label}{LOCAL_RESEARCH_DETAIL}"), head)
                self.assertNotIn(", plan ", stdout)

    def test_clean_lookup_run_prints_the_bound_for_its_counted_cases(self) -> None:
        stdout, sql, counted = self._run_clean_research_slice(LOOKUP)
        self.assertIn(f"bound: {bound_text(counted, True)}\nverdict pass\n", stdout)
        self.assertIn(
            f"citation precision: pass, {bound_text(0, True)}, markers 0, unexercised {counted}", stdout.splitlines(),
        )
        gated_cases = next(line for line in sql.splitlines() if line.startswith("\\set gated_cases "))
        self.assertEqual(read_psql_set(gated_cases, "gated_cases"), str(counted))

    def test_clean_report_reading_runs_print_and_record_their_gated_counts(self) -> None:
        for name, flags in ((SECTION_ATTRIBUTION, ()), (TREATMENT, ("--tuning",))):
            with self.subTest(slice_name=name):
                stdout, sql, counted = self._run_clean_research_slice(name, flags=flags)
                self.assertIn(f"bound: {bound_text(counted, True)}\nverdict pass\n", stdout)
                gated_cases, = (line for line in sql.splitlines() if line.startswith("\\set gated_cases "))
                self.assertEqual(read_psql_set(gated_cases, "gated_cases"), str(counted))
                self.assertEqual(sql.count("INSERT INTO eval_results"), counted)
                if flags:
                    self.assertIn("tuning run read the tuning cases and no held-out case", stdout)
                else:
                    self.assertIn("no held-out list", stdout)

    def test_clean_trap_run_records_the_grading_and_answer_metrics(self) -> None:
        content = premise_correction_content(premise="corrected")
        stdout, sql, counted = self._run_clean_research_slice(TRAP, grading_content=content)
        self.assertIn("verdict pass", stdout.splitlines())
        self.assertFalse(any(line.startswith("bound:") for line in stdout.splitlines()))
        self.assertIn(f"premise correction {PREMISE_CORRECTION_PROMPT.id}: corrected {counted}/{counted} graded", stdout)
        self.assertNotIn("\\set gated_cases ", sql)
        judge_line = next(line for line in sql.splitlines() if line.startswith("\\set result_0_judge "))
        self.assertEqual(json.loads(read_psql_set(judge_line, "result_0_judge")), {
            "prompt": PREMISE_CORRECTION_PROMPT.id, **json.loads(content),
        })
        metrics_line = next(line for line in sql.splitlines() if line.startswith("\\set result_0_metrics "))
        metrics = json.loads(read_psql_set(metrics_line, "result_0_metrics"))
        self.assertNotIn("premise", metrics)
        self.assertEqual(metrics["answer_gates"]["citation_precision"], {
            "counted": False, "tallies": {"markers": 0}, "codes": [],
        })

    def test_regression_fails_gate_and_names_id_after_recording_fail(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _reference_checkout(directory)
            loaded = load_set(checkout / SET_ROOT).loaded
            assert loaded is not None
            clean = run_extraction(loaded, "extraction", _run_context())
            target = next(result.case_id for result in clean.results if result.verdict == "pass")
            _reference_files(checkout, loaded, clean.results)
            host = EvalHost()
            failing = _changed_result(loaded, {target: "fail"})
            with patch.object(command, "_run_repeats", return_value=command._RunRepeats(failing, 1, 1, None)):
                code, stdout, stderr = _invoke(
                    ["eval", "run", "--slice", "extraction"],
                    **_run_kwargs(host, checkout=checkout),
                )
            write_sql = next(
                input for argv, input in host.calls if argv[0] == "docker" and input is not None and "INSERT INTO eval_runs" in input
            )
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        _assert_comparison_lines(self, stdout, "regressed", "pass")
        self.assertIn(target, stdout)
        self.assertLess(stdout.index("record: ok — run"), stdout.index("gate: refuse"))
        self.assertIn("\\set run_verdict 'fail'", write_sql or "")

    def test_replaced_control_reports_ceiling_and_records_a_pass(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _reference_checkout(directory)
            loaded = load_set(checkout / SET_ROOT).loaded
            assert loaded is not None
            clean = _passing_selection_runner(loaded, "guardrails", _run_context())
            target = next(
                result.case_id for result in clean.results
                if cast(list[str], loaded.cases_by_id[result.case_id]["labels"])[1] == "control"
            )
            _reference_files(checkout, loaded, clean.results, slice_name="guardrails")

            def fixture_runner(
                eval_set: LoadedSet, slice_name: str, context: RunContext,
            ) -> SliceResult:
                result = _passing_selection_runner(eval_set, slice_name, context)
                return replace(result, results=tuple(
                    replace(row, verdict="fail", metrics={"class": "replaced"})
                    if row.case_id == target else row
                    for row in result.results
                ))

            prepared = command._Prepared(
                served_model_name=None,
                turns=None,
                ranked=None,
                checkpoint=lambda: None,
                started=NOW,
                forced=False,
                overrides={},
                record=command._RecordFacts("fictitious-profile", "a" * 40, False),
            )
            host = EvalHost()
            with (
                patch.object(command, "_prepare", return_value=prepared),
                patch.dict(SLICE_RUNNERS, {
                    "guardrails": replace(SLICE_RUNNERS["guardrails"], runner=fixture_runner),
                }),
            ):
                code, stdout, stderr = _invoke(
                    ["eval", "run", "--slice", "guardrails"],
                    **_run_kwargs(host, checkout=checkout),
                )
        self.assertEqual((code, stderr), (0, ""), stdout)
        _assert_comparison_lines(self, stdout, "current", "pass")
        self.assertIn(f"ceiling {target}", stdout.splitlines())
        self.assertFalse(any(line.startswith("regressed ") for line in stdout.splitlines()))
        self.assertIn("record: ok — run", stdout)
        self.assertIn("gate: ok", stdout)
        write_sql = next(
            input_text for argv, input_text in host.calls
            if argv[0] == "docker" and input_text is not None and "INSERT INTO eval_runs" in input_text
        )
        self.assertIn("\\set run_verdict 'pass'", write_sql or "")

    def test_other_version_refuses_after_record_with_writer_fix(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _reference_checkout(directory)
            loaded = load_set(checkout / SET_ROOT).loaded
            assert loaded is not None
            clean = run_extraction(loaded, "extraction", _run_context())
            _reference_files(
                checkout,
                loaded,
                clean.results,
                eval_set_version="eval-v-fictitious-other",
            )
            host = EvalHost()
            code, stdout, stderr = _invoke(
                ["eval", "run", "--slice", "extraction"],
                **_run_kwargs(host, checkout=checkout),
            )
            write_sql = next(
                input for argv, input in host.calls if argv[0] == "docker" and input is not None and "INSERT INTO eval_runs" in input
            )
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        _assert_comparison_lines(self, stdout, "other-version", "pass")
        self.assertLess(stdout.index("record: ok — run"), stdout.index("gate: refuse"))
        self.assertIn(f"eval reference --run {RUN_ID}", stdout)
        # A refused comparison judges nothing, so the row carries the slice
        # gate's verdict alone — the first run of a new set version is the one
        # the new reference is written from, and it must not record as fail.
        self.assertIn("\\set run_verdict 'pass'", write_sql or "")

    def test_malformed_reference_refuses_with_restore_fix(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _reference_checkout(directory)
            loaded = load_set(checkout / SET_ROOT).loaded
            assert loaded is not None
            clean = run_extraction(loaded, "extraction", _run_context())
            _reference_files(checkout, loaded, clean.results)
            path = next((checkout / reference.REFERENCE_ROOT / "extraction").glob("*.json"))
            path.write_text(path.read_text(encoding="utf-8") + " ", encoding="utf-8")
            host = EvalHost()
            code, stdout, stderr = _invoke(
                ["eval", "run", "--slice", "extraction"],
                **_run_kwargs(host, checkout=checkout),
            )
        self.assertEqual(code, 1)
        self.assertIn("canonical serialization", stderr)
        _assert_comparison_lines(self, stdout, "malformed", "pass")
        self.assertIn(reference.SLICE_REPAIR_FIX, stdout)
        self.assertNotIn("eval reference --run", stdout)

    def test_bounds_and_regression_fixes_are_in_bounds_first_order(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _reference_checkout(directory)
            loaded = load_set(checkout / SET_ROOT).loaded
            assert loaded is not None
            clean = run_extraction(loaded, "extraction", _run_context())
            target = next(result.case_id for result in clean.results if result.verdict == "pass")
            _reference_files(checkout, loaded, clean.results)
            failing = _changed_result(loaded, {target: "fail"})
            failing = replace(failing, verdict=False)
            with patch.object(command, "_run_repeats", return_value=command._RunRepeats(failing, 1, 1, None)):
                code, stdout, stderr = _invoke(
                    ["eval", "run", "--slice", "extraction"],
                    **_run_kwargs(EvalHost(), checkout=checkout),
                )
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        _assert_comparison_lines(self, stdout, "regressed", "FAIL")
        self.assertLess(
            stdout.index("Review the miss and false hit lines"),
            stdout.index(reference.REGRESSION_FIX),
        )

    def test_no_reference_says_so_and_the_bounds_decide_alone(self) -> None:
        """Criterion 3: the absence is stated and never changes the exit code."""

        with tempfile.TemporaryDirectory() as directory:
            checkout = _reference_checkout(directory)
            self.assertFalse((checkout / "eval" / "reference" / "extraction").exists())
            host = EvalHost()
            code, stdout, stderr = _invoke(
                ["eval", "run", "--slice", "extraction"],
                **_run_kwargs(host, checkout=checkout),
            )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        _assert_comparison_lines(self, stdout, "absent", "pass")
        self.assertIn("gate: ok", stdout)
        self.assertIn("no reference for extraction", stdout)

    def test_stale_reference_keeps_exit_zero_and_names_rerecord(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _reference_checkout(directory)
            loaded = load_set(checkout / SET_ROOT).loaded
            assert loaded is not None
            clean = run_extraction(loaded, "extraction", _run_context())
            target = next(result.case_id for result in clean.results if result.verdict == "pass")
            reference_verdicts = {
                result.case_id: cast(reference.Verdict, "fail" if result.case_id == target else result.verdict)
                for result in clean.results
            }
            _reference_files(
                checkout,
                loaded,
                clean.results,
                reference_verdicts=reference_verdicts,
            )
            code, stdout, stderr = _invoke(
                ["eval", "run", "--slice", "extraction"],
                **_run_kwargs(EvalHost(), checkout=checkout),
            )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        _assert_comparison_lines(self, stdout, "stale", "pass")
        self.assertIn(f"re-record with sudo python3 -m gideon eval reference --run {RUN_ID}", stdout)

    def test_set_run_still_compares_against_release_checkout_reference(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _reference_checkout(directory)
            loaded = load_set(checkout / SET_ROOT).loaded
            assert loaded is not None
            copied = Path(directory) / "set-copy" / loaded.version
            copied.parent.mkdir()
            shutil.copytree(checkout / SET_ROOT, copied)
            clean = run_extraction(loaded, "extraction", _run_context())
            target = next(result.case_id for result in clean.results if result.verdict == "pass")
            _reference_files(checkout, loaded, clean.results)
            host = EvalHost()
            failing = _changed_result(loaded, {target: "fail"})
            with patch.object(command, "_run_repeats", return_value=command._RunRepeats(failing, 1, 1, None)):
                code, stdout, stderr = _invoke(
                    ["eval", "run", "--slice", "extraction", "--set", str(copied)],
                    **_run_kwargs(host, checkout=checkout),
                )
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        _assert_comparison_lines(self, stdout, "regressed", "pass")
        self.assertIn(target, stdout)
        self.assertIn("record: ok — skipped", stdout)

    def test_set_is_never_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            loaded = load_set(ROOT / SET_ROOT).loaded
            assert loaded is not None
            copied = Path(directory) / loaded.version
            shutil.copytree(ROOT / SET_ROOT, copied)
            host = EvalHost()
            code, stdout, _ = _invoke(
                ["eval", "run", "--slice", "extraction", "--set", str(copied)],
                **_run_kwargs(host),
            )
        self.assertEqual(code, 0)
        self.assertIn("record: ok — skipped", stdout)
        self.assertEqual(
            [argv[:3] for argv, _input in host.calls],
            [("docker", "image", "inspect"), ("docker", "run", "--rm")],
        )

    def test_failed_write_refuses_and_gate_is_still_last(self) -> None:
        host = EvalHost(write_rc=1)
        code, stdout, _ = _invoke(
            ["eval", "run", "--slice", "extraction"], **_run_kwargs(host)
        )
        self.assertEqual(code, 1)
        self.assertIn("record: refuse", stdout)
        self.assertIn("gate: ok", stdout)
        _assert_comparison_lines(self, stdout)
        self.assertLess(stdout.index("record:"), stdout.index("gate:"))

    def test_git_provenance_is_bound_and_dirty_state_is_recorded(self) -> None:
        host = EvalHost(status_stdout=" M changed.py\n")
        code, stdout, _ = _invoke(
            ["eval", "run", "--slice", "extraction"], **_run_kwargs(host)
        )
        self.assertEqual(code, 0)
        self.assertIn("record: ok", stdout)
        _assert_comparison_lines(self, stdout)
        git_calls = [argv for argv, _ in host.calls if argv[0] == "git"]
        self.assertEqual(len(git_calls), 2)
        for argv in git_calls:
            self.assertEqual(argv[1:3], ("-c", f"safe.directory={ROOT}"))
            self.assertEqual(argv[3:5], ("-C", str(ROOT)))
        write_sql = next(input for argv, input in host.calls if argv[0] == "docker" and input is not None and "INSERT INTO eval_runs" in input)
        self.assertIn("\\set git_dirty 'true'", write_sql or "")

    def test_no_git_entry_records_both_provenance_values_as_null_without_git(self) -> None:
        host = EvalHost(no_git=True)
        code, stdout, _ = _invoke(
            ["eval", "run", "--slice", "extraction"], **_run_kwargs(host)
        )
        self.assertEqual(code, 0)
        _assert_comparison_lines(self, stdout)
        self.assertFalse(any(argv[0] == "git" for argv, _ in host.calls))
        write_sql = next(input for argv, input in host.calls if argv[0] == "docker" and input is not None and "INSERT INTO eval_runs" in input)
        self.assertIn("NULL, NULL, :'set_digest'", write_sql or "")

    def test_git_failure_or_empty_commit_refuses_before_write(self) -> None:
        for overrides in ({"commit_rc": 1}, {"commit_stdout": ""}, {"status_rc": 1}):
            with self.subTest(overrides=overrides):
                host = EvalHost(**overrides)
                code, stdout, _ = _invoke(
                    ["eval", "run", "--slice", "extraction"], **_run_kwargs(host)
                )
                self.assertEqual(code, 1)
                self.assertIn("preconditions: refuse", stdout)
                self.assertNotIn("run: ok", stdout)
                self.assertFalse(
                    any(argv[0] == "docker" and input is not None and "INSERT INTO eval_runs" in input for argv, input in host.calls)
                )
                self.assertIn("as the checkout owner", stdout)

    def test_flag_rules_refuse_before_any_stage(self) -> None:
        cases = (
            (["eval", "run", "--slice", "guardrails", "--decision"], "--decision requires --against"),
            (["eval", "run", "--slice", "guardrails", "--against", RUN_ID], "--against requires --decision"),
            (["eval", "run", "--slice", "extraction", "--decision", "--against", RUN_ID], "no decision metric"),
            (["eval", "run", "--slice", "guardrails", "--kind", "nightly", "--decision", "--against", RUN_ID], "records its own kind, not 'nightly'"),
            (["eval", "run", "--slice", "extraction", "--force"], "does not reach the engine"),
            (["eval", "run", "--slice", "judgments", "--baseline", "plan-off", "--force"],
             "--force is not valid for slice 'judgments', which does not reach the engine"),
        )
        for argv, expected in cases:
            with self.subTest(argv=argv):
                host = EvalHost()
                code, stdout, stderr = _invoke(argv, **_run_kwargs(host))
                self.assertEqual(code, 1)
                self.assertEqual(stdout, "")
                self.assertIn("gideon eval run:", stderr)
                self.assertIn(expected, stderr)
                self.assertIn("Fix:", stderr)
                _assert_no_verdict_line(self, stdout)
                if "nightly" in argv:
                    self.assertIn("Remove --kind nightly", stderr)
                if expected == "no decision metric":
                    names = sorted({
                        "guardrails", "research-qa-retrieval", "research-qa-synthesis", *longcontext_slice.SLICE_NAMES,
                    })
                    self.assertIn(f"Choose a decision slice ({', '.join(names)})", stderr)
                self.assertEqual(host.calls, [])

    def test_generation_flag_refuses_a_slice_without_stores_before_any_stage(self) -> None:
        host = EvalHost()
        code, stdout, stderr = _invoke(
            ["eval", "run", "--slice", "guardrails", "--generation", _generation_row()["gen_id"]],
            **_run_kwargs(host),
        )
        self.assertEqual((code, stdout, host.calls), (1, "", []))
        self.assertIn("--generation is not valid for slice 'guardrails', which reads no generation", stderr)
        self.assertIn("Fix: Remove --generation when running --slice guardrails, then retry.", stderr)
        self.assertNotIn("Traceback", stderr)

    def test_slice_selection_refuses_with_fixes(self) -> None:
        for argv in (["eval", "run"], ["eval", "run", "--slice", "missing-slice"]):
            with self.subTest(argv=argv):
                code, stdout, stderr = _invoke(argv, **_run_kwargs(EvalHost()))
                self.assertEqual(code, 1)
                refusal_text = stderr if stderr else stdout
                self.assertIn("Fix:", refusal_text)
                self.assertNotIn("reference:", stdout)
                _assert_no_verdict_line(self, stdout)

        next_opening = datetime(2026, 9, 21, 19, 0, tzinfo=UTC)
        outside = command.window.WindowJudgement(
            False, "office hours", next_opening, NOW + timedelta(days=1)
        )
        with patch.object(command.window, "window_judgement", return_value=outside):
            code, stdout, stderr = _invoke(
                ["eval", "run", "--slice", "judge-triples"],
                **_run_kwargs(EvalHost()),
            )
        self.assertEqual(code, 1)
        self.assertIn("add --force for an announced window.", stderr or stdout)

    def test_refused_load_prints_no_reference_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            missing_courts = Path(directory) / "missing-courts.yaml"
            code, stdout, stderr = _invoke(
                ["eval", "run", "--slice", "extraction"],
                **_run_kwargs(EvalHost(), court_path=missing_courts),
            )
        self.assertEqual(code, 1)
        self.assertIn("Fix:", stderr if stderr else stdout)
        self.assertNotIn("reference:", stdout)
        _assert_no_verdict_line(self, stdout)

    def test_missing_runner_prints_no_reference_line(self) -> None:
        with patch.object(command, "SLICE_RUNNERS", {}):
            code, stdout, stderr = _invoke(
                ["eval", "run", "--slice", "extraction"], **_run_kwargs(EvalHost())
            )
        self.assertEqual(code, 1)
        # An empty stderr keeps the crash guard's own Fix line from passing this.
        self.assertEqual(stderr, "")
        self.assertIn("run: refuse — no runner serves slice 'extraction'", stdout)
        self.assertIn("Fix:", stdout)
        self.assertNotIn("reference:", stdout)
        _assert_no_verdict_line(self, stdout)

    def test_ranked_flag_refuses_for_extraction(self) -> None:
        host = EvalHost()
        code, stdout, stderr = _invoke(
            ["eval", "run", "--slice", "extraction", "--ranked", "/tmp/fictitious-ranked.jsonl"],
            **_run_kwargs(host),
        )
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        self.assertIn("ranked: refuse", stdout)
        self.assertIn("Remove --ranked", stdout)
        _assert_no_verdict_line(self, stdout)
        self.assertFalse(any(argv[0] == "docker" for argv, _input in host.calls))

    def test_assessed_flag_refuses_for_extraction(self) -> None:
        host = EvalHost()
        supplied = "/tmp/fictitious-matter-assessments.jsonl"
        code, stdout, stderr = _invoke(
            ["eval", "run", "--slice", "extraction", "--assessed", supplied], **_run_kwargs(host),
        )
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertIn(
            "assessed: refuse — slice extraction does not take --assessed "
            "Fix: Remove --assessed when running --slice extraction, then retry.", stdout,
        )
        self.assertNotIn(supplied, stdout)
        self.assertNotIn("preconditions:", stdout)
        self.assertEqual(host.calls, [])
        _assert_no_verdict_line(self, stdout)

    def test_signoff_slice_row_names_unsigned_count_and_zero(self) -> None:
        if absent_from_export(RESEARCH_QA_CASES_PATH, ROOT):
            self.skipTest("in an export the case this slice names is absent, so the set cannot load it")
        slice_name = "research-qa-test"
        replacement = dict(SLICE_RUNNERS)
        replacement[slice_name] = replace(
            SLICE_RUNNERS["extraction"],
            compares_reference=False,
            runner=_passing_selection_runner,
        )
        with tempfile.TemporaryDirectory() as directory:
            copied = Path(directory) / "eval-v1"
            shutil.copytree(ROOT / SET_ROOT, copied)
            signoff_path = signoffs.path_for(copied)
            signoff_path.unlink(missing_ok=True)
            ids_path = copied / "slices" / slice_name / "cases.ids"
            ids_path.parent.mkdir(parents=True)
            ids_path.write_text("research-qa-001\n", encoding="utf-8")
            with patch.object(command, "SLICE_RUNNERS", replacement):
                unsigned_code, unsigned_stdout, unsigned_stderr = _invoke(
                    ["eval", "run", "--slice", slice_name, "--set", str(copied)],
                    **_run_kwargs(EvalHost()),
                )
            signoff_path.parent.mkdir(parents=True, exist_ok=True)
            signoff_path.write_text(
                signoffs.serialize(
                    signoffs.SignOff(
                        "research-qa-001",
                        "A fictional signed answer.",
                        ("fictional/source-1",),
                        "CHU-attorney-1",
                        "2026-09-21",
                    )
                ),
                encoding="utf-8",
            )
            with patch.object(command, "SLICE_RUNNERS", replacement):
                signed_code, signed_stdout, signed_stderr = _invoke(
                    ["eval", "run", "--slice", slice_name, "--set", str(copied)],
                    **_run_kwargs(EvalHost()),
                )
        self.assertEqual(unsigned_code, 0)
        self.assertEqual(unsigned_stderr, "")
        self.assertIn("run: ok — 0 active cases evaluated, 0 tuning, 0 held out, 1 unsigned excluded", unsigned_stdout)
        self.assertEqual(signed_code, 0)
        self.assertEqual(signed_stderr, "")
        self.assertIn("run: ok — 1 active cases evaluated, 1 tuning, 0 held out, 0 unsigned excluded", signed_stdout)

    def test_runner_result_for_unsigned_case_refuses_before_record(self) -> None:
        loaded = load_set(ROOT / SET_ROOT).loaded
        self.assertIsNotNone(loaded)
        assert loaded is not None
        if not loaded.unsigned_ids:
            self.skipTest("the committed evaluation set has no unsigned cases")
        unsigned_id = min(loaded.unsigned_ids)
        bad_result = SliceResult(
            True,
            "unsigned result report\n",
            (CaseResult(unsigned_id, 1, "pass", {}, None, None),),
        )
        with patch.object(command, "_run_repeats", return_value=command._RunRepeats(bad_result, 1, 1, None)):
            code, stdout, stderr = _invoke(
                ["eval", "run", "--slice", "extraction"], **_run_kwargs(EvalHost())
            )
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        self.assertIn(f"runner returned unsigned cases: {unsigned_id}", stdout)
        self.assertIn("must select through the loader", stdout)
        self.assertNotIn("record:", stdout)
        self.assertNotIn("gate:", stdout)
        _assert_no_verdict_line(self, stdout)


def _invoke_engine_command(
    host: EvalHost,
    *,
    slice_name: str | None = "smoke",
    second_slice_name: str | None = None,
    stack_name: str = "ci",
    kind: str = "smoke",
    checkout: Path = ROOT,
    rendered_dir: Path | None = None,
    set_root: Path | None = None,
    clock: Callable[[], datetime] | None = None,
    conditions: ConditionsReader | None = None,
    sleep: Callable[[float], None] | None = None,
    on_run: Callable[[RunContext], SliceResult] | None = None,
    generation_reply: str | None = None,
    verdicts: Mapping[str, bool] | None = None,
    run_id_factory: Callable[[], str] | None = None,
    flags: tuple[str, ...] = (),
    research_probe: Mock | None = None,
    reader: treeconfig.Reader | None = None,
    kept_home: kepthome.Home | None = None,
) -> tuple[int, str, str, dict[str, list[Any]]]:
    observed: dict[str, list[Any]] = {
        "contexts": [],
        "client": [],
        "door": [],
        "engine_paths": [],
    }

    def make_client(*args: Any, **kwargs: Any) -> object:
        observed["client"].append((args, kwargs))
        return object()

    def probe_door(*args: Any, **kwargs: Any) -> command.door.ProbeResult:
        observed["door"].append((args, kwargs))
        return command.door.ProbeResult(True, "door ready", None)

    def run_slice(
        _loaded: LoadedSet, selected_name: str, context: RunContext
    ) -> SliceResult:
        observed["contexts"].append(context)
        if on_run is not None:
            return on_run(context)
        verdict = True if verdicts is None else verdicts[selected_name]
        return SliceResult(verdict, "smoke run report\n", ())

    def resolve_engine(
        _host: Host, path: PathLike, **_kwargs: Any
    ) -> command.engine.EngineTarget:
        observed["engine_paths"].append(path)
        return command.engine.EngineTarget("fictitious-profile", "fictitious-model", 1)

    set_args = [] if set_root is None else ["--set", str(set_root)]
    selected = tuple(name for name in (slice_name, second_slice_name) if name is not None)
    names = selected or {
        command.CANDIDATE_KIND: runlists.CANDIDATE,
        command.WEEKLY_KIND: runlists.WEEKLY_SHIPPED,
    }.get(kind, ())
    args = [
        "eval", "run", *(flag for name in selected for flag in ("--slice", name)), "--stack", stack_name,
        "--kind", kind, *set_args, *flags,
    ]
    run_kwargs = _run_kwargs(host, checkout=checkout)
    run_kwargs["kept_home"] = kept_home
    if reader is not None:
        run_kwargs["reader"] = reader
    if run_id_factory is not None:
        run_kwargs["run_id_factory"] = run_id_factory
    if rendered_dir is not None:
        run_kwargs["rendered_dir"] = rendered_dir
    if clock is not None:
        run_kwargs["clock"] = clock
    if conditions is not None:
        run_kwargs["conditions"] = conditions
    if sleep is not None:
        run_kwargs["sleep"] = sleep
    replacement = dict(command.SLICE_RUNNERS)
    for name in names:
        if name in replacement:
            replacement[name] = replace(replacement[name], runner=run_slice)
    if any(CallSurface.STORES in replacement[name].surfaces for name in names if name in replacement):
        if generation_reply is not None:
            host.generation_output = generation_reply
        elif stack_name == CI_STACK:
            host.generation_output = json.dumps(_sibling_row(checkout)) + "\n"
        else:
            host.generation_output = json.dumps(_generation_row()) + "\n"
    with (
        patch.object(
            command.engine,
            "resolve_engine_target",
            side_effect=resolve_engine,
        ),
        patch.object(command.sampling, "hold_running", return_value=fixture_judge_retry()),
        patch.object(command.access, "read_eval_password", return_value="fictitious-password"),
        patch.object(command.access, "make_client_factory", side_effect=make_client),
        patch.object(command.door, "probe", side_effect=probe_door),
        patch.object(
            command.research_door, "probe",
            new=Mock(return_value=None) if research_probe is None else research_probe,
        ),
        patch.object(command, "SLICE_RUNNERS", replacement),
        patch.object(command.stacks.secrets, "select_directory") as select_directory,
    ):
        outcome = _invoke(args, **run_kwargs)
        if stack_name == "ci":
            select_directory.assert_called_once_with(Path(stacks.CI_SECRETS_DIR))
        else:
            select_directory.assert_not_called()
    return (*outcome, observed)


class LeftOutRuns(unittest.TestCase):
    def setUp(self) -> None:
        self.checkout = _reference_checkout(self.enterContext(tempfile.TemporaryDirectory()))
        loaded = load_set(self.checkout / SET_ROOT).loaded
        assert loaded is not None
        self.loaded = loaded
        self.name = "general-smoke"
        self.spec = SLICE_RUNNERS[self.name]
        self.counted = select_cases(loaded, self.name).counted
        self.omitted = "search-01"
        self.clean = SliceResult(
            True, "fictitious report\n",
            tuple(CaseResult(case_id, repeat, "pass", {})
                  for repeat in range(1, self.spec.repeats + 1) for case_id in self.counted),
            gated_cases=len(self.counted),
        )
        self.left_out = replace(
            self.clean, results=tuple(row for row in self.clean.results if row.case_id != self.omitted),
            gated_cases=len(self.counted) - 1, left_out={self.omitted: WEB_SEARCH_OFF},
        )

    def invoke(self, host: EvalHost, result: SliceResult) -> tuple[int, str, str]:
        code, stdout, stderr, _observed = _invoke_engine_command(
            host, slice_name=self.name, checkout=self.checkout, on_run=Mock(return_value=result),
        )
        return code, stdout, stderr

    def test_left_out_run_with_gained_case_withholds_its_reference_command(self) -> None:
        gained = next(case_id for case_id in self.counted if case_id != self.omitted)
        verdicts: dict[str, reference.Verdict] = dict.fromkeys(self.counted, "pass")
        verdicts[gained] = "fail"
        _reference_files(self.checkout, self.loaded, self.clean.results, slice_name=self.name, reference_verdicts=verdicts)
        code, stdout, stderr = self.invoke(EvalHost(), self.left_out)
        self.assertEqual((code, stderr), (0, ""), stdout)
        _assert_comparison_lines(self, stdout, "stale", "pass")
        self.assertIn(f"gained {gained}", stdout.splitlines())
        self.assertFalse(any(line.startswith("dropped ") for line in stdout.splitlines()))
        gate, = (line for line in stdout.splitlines() if line.startswith("gate: ok"))
        self.assertIn(LEFT_OUT_FIX, gate)
        self.assertNotIn(f"eval reference --run {RUN_ID}", stdout)

    def test_other_version_left_out_run_withholds_its_reference_command(self) -> None:
        _reference_files(self.checkout, self.loaded, self.clean.results, slice_name=self.name,
                         eval_set_version="eval-v-fictitious-other")
        code, stdout, stderr = self.invoke(EvalHost(), self.left_out)
        self.assertEqual((code, stderr), (1, ""), stdout)
        _assert_comparison_lines(self, stdout, "other-version", "pass")
        gate, = (line for line in stdout.splitlines() if line.startswith("gate: refuse"))
        self.assertIn(f"Fix: {LEFT_OUT_FIX}", gate)
        self.assertNotIn(f"eval reference --run {RUN_ID}", stdout)

    def test_every_case_left_out_gate_names_no_case_ran_and_one_fix(self) -> None:
        _reference_files(self.checkout, self.loaded, self.clean.results, slice_name=self.name,
                         eval_set_version="eval-v-fictitious-other")
        result = SliceResult(False, "fictitious report\n", (), gated_cases=0,
                             left_out=dict.fromkeys(self.counted, WEB_SEARCH_OFF))
        code, stdout, stderr = self.invoke(EvalHost(), result)
        self.assertEqual((code, stderr), (1, ""), stdout)
        _assert_comparison_lines(self, stdout, "other-version", "FAIL")
        gate, = (line for line in stdout.splitlines() if line.startswith("gate: refuse"))
        self.assertIn("no case ran because every counted case was left out", gate)
        self.assertIn(bound_text(0, False), gate)
        self.assertEqual(gate.count(LEFT_OUT_FIX), 1)
        self.assertNotIn(self.spec.gate_fail, gate)
        self.assertNotIn(render_gate_fix(self.spec, turns_dir="/tmp/evaluation-rendered"), gate)
        self.assertNotIn(f"eval reference --run {RUN_ID}", stdout)

    def test_invalid_left_out_cases_refuse_by_id_before_record(self) -> None:
        unselected = next(case_id for case_id in self.loaded.active_ids if case_id not in self.counted)
        for case_id, reason, rows in (
            (unselected, WEB_SEARCH_OFF, self.left_out.results),
            (self.omitted, "fictitious-unregistered-reason", self.left_out.results),
            (self.omitted, WEB_SEARCH_OFF, self.clean.results),
        ):
            with self.subTest(case_id=case_id, reason=reason, overlap=rows == self.clean.results):
                host = EvalHost()
                result = replace(self.left_out, left_out={case_id: reason}, results=rows)
                code, stdout, stderr = self.invoke(host, result)
                self.assertEqual((code, stderr), (1, ""), stdout)
                self.assertIn(f"run: refuse — runner returned invalid left-out cases: {case_id}", stdout)
                self.assertIn(f"Fix: {command._LEFT_OUT_RESULT_FIX}", stdout)
                self.assertNotIn("record:", stdout)
                self.assertFalse(any("INSERT INTO eval_runs" in (sql or "") for _argv, sql in host.calls))
                _assert_no_verdict_line(self, stdout)

    def test_record_binds_left_out_key_and_names_count_only_when_present(self) -> None:
        _reference_files(self.checkout, self.loaded, self.clean.results, slice_name=self.name)
        for result in (self.clean, self.left_out):
            with self.subTest(left_out=result.left_out):
                host = EvalHost()
                code, stdout, stderr = self.invoke(host, result)
                self.assertEqual((code, stderr), (0, ""), stdout)
                sql, = (sql for _argv, sql in host.calls if sql is not None and "INSERT INTO eval_runs" in sql)
                binding = next(line for line in sql.splitlines() if line.startswith("\\set overrides "))
                overrides = json.loads(read_psql_set(binding, "overrides"))
                expected: dict[str, object] = {WIDTH_KEY: 1}
                if result.left_out:
                    expected[LEFT_OUT_KEY] = {self.omitted: WEB_SEARCH_OFF}
                self.assertEqual(overrides, expected)
                row, = (line for line in stdout.splitlines() if line.startswith("record: ok"))
                self.assertIn(f"{len(result.results)} result rows", row)
                if result.left_out:
                    self.assertIn(f", {len(result.left_out)} left out", row)
                else:
                    self.assertNotIn("left out", stdout)


class ResearchReferences(unittest.TestCase):
    def setUp(self) -> None:
        self.checkout = _reference_checkout(self.enterContext(tempfile.TemporaryDirectory()))
        _copy_sibling_artifacts(self.checkout)
        loaded = load_set(self.checkout / SET_ROOT).loaded
        assert loaded is not None
        self.loaded = loaded
        self.live = _generation_row()

    def plant_reference(
        self, slice_name: str, *, generation_id: str | None, version: str | None = None,
    ) -> str:
        case_id = select_cases(self.loaded, slice_name).counted[0]
        _reference_files(
            self.checkout, self.loaded, (CaseResult(case_id, 1, "pass", {}),),
            slice_name=slice_name, generation_id=generation_id, eval_set_version=version,
        )
        return case_id

    def run_slice(
        self, slice_name: str, host: EvalHost, rows: tuple[CaseResult, ...] = (), *,
        flags: tuple[str, ...] = (), row: dict[str, str] | None = None,
        stack_name: str = PRODUCTION_STACK, bounds_ok: bool = True,
    ) -> tuple[int, str, str]:
        result = SliceResult(bounds_ok, "Fictitious Research results\n", rows)
        code, stdout, stderr, _ = _invoke_engine_command(
            host, slice_name=slice_name, stack_name=stack_name, kind="manual",
            checkout=self.checkout, flags=flags, on_run=lambda _context: result,
            generation_reply=json.dumps(self.live if row is None else row) + "\n",
        )
        return code, stdout, stderr

    def test_plain_run_compares_on_its_generation_and_with_a_legacy_reference(self) -> None:
        for generation_id in (self.live["gen_id"], None):
            with self.subTest(generation=generation_id):
                case_id = self.plant_reference(LOOKUP, generation_id=generation_id)
                code, stdout, stderr = self.run_slice(LOOKUP, EvalHost(), (CaseResult(case_id, 1, "pass", {}),))
                self.assertEqual((code, stderr), (0, ""), stdout)
                _assert_comparison_lines(self, stdout, "current", "pass")
                self.assertNotIn("reference reason:", stdout)

    def assert_candidate_reports_prior_run(self, slice_name: str) -> None:
        case_id = self.plant_reference(slice_name, generation_id=self.live["gen_id"])
        sample = _sibling_row(self.checkout)
        started = _nightly_start()
        prior = command.record.PriorCandidate("22222222-3333-4444-8555-666666666666", started - timedelta(days=7))
        failed = report.Problem("prior candidate read failed (exit 7)", "Inspect the record logs.")
        passing = SliceResult(True, "Fictitious candidate results\n", (CaseResult(case_id, 1, "pass", {}),))
        for read, expected in (
            (prior, f"{prior.run_id}, started {prior.started_at.date().isoformat()}"),
            (None, "none"),
            (failed, f"unread ({failed.problem})"),
        ):
            with self.subTest(read=expected), patch.object(command.record, "read_prior_candidate", return_value=read) as reader:
                host = EvalHost()
                rendered_dir = self.checkout / "fictitious-production-rendered"
                code, stdout, stderr, _ = _invoke_engine_command(
                    host, slice_name=slice_name, stack_name=CI_STACK, kind=command.CANDIDATE_KIND,
                    checkout=self.checkout, rendered_dir=rendered_dir, clock=lambda: started,
                    on_run=lambda _context: passing,
                )
                self.assertEqual((code, stderr), (0, ""), stdout)
                _assert_comparison_lines(self, stdout, "uncompared", "pass")
                details = stdout.splitlines()
                comparison = details.index("reference: uncompared")
                self.assertTrue(details[comparison + 1].startswith("reference reason:"))
                self.assertEqual(details[comparison + 2], f"prior candidate: {expected}")
                self.assertIn("gate: ok", stdout)
                self.assertNotIn(failed.fix, stdout)
                reader.assert_called_once_with(
                    host, rendered_dir, slice_name=slice_name, stack_name=CI_STACK,
                    generation_id=sample["gen_id"], set_digest=self.loaded.digest, before=started,
                )

    def test_candidate_lookup_reports_prior_run_after_generation_mismatch(self) -> None:
        self.assert_candidate_reports_prior_run(LOOKUP)

    def test_candidate_judgments_reports_prior_run_after_generation_mismatch(self) -> None:
        if absent_from_export(SET_ROOT / "slices" / "judgments", ROOT):
            self.skipTest("in an export the judgments slice's lists and cases are absent")
        self.assert_candidate_reports_prior_run("judgments")

    def test_candidate_extraction_compares_without_a_prior_candidate_read(self) -> None:
        case_id = self.plant_reference("extraction", generation_id=None)
        passing = SliceResult(True, "Fictitious extraction results\n", (CaseResult(case_id, 1, "pass", {}),))
        with patch.object(command.record, "read_prior_candidate") as reader:
            code, stdout, stderr, _ = _invoke_engine_command(
                EvalHost(), slice_name="extraction", kind=command.CANDIDATE_KIND, checkout=self.checkout,
                on_run=lambda _context: passing,
            )
        self.assertEqual((code, stderr), (0, ""), stdout)
        _assert_comparison_lines(self, stdout, "current", "pass")
        self.assertNotIn("prior candidate:", stdout)
        reader.assert_not_called()

    def test_smoke_reference_regresses_across_generations(self) -> None:
        case_id = self.plant_reference("smoke", generation_id=self.live["gen_id"])
        sample = _sibling_row(self.checkout)
        self.assertNotEqual(sample["gen_id"], self.live["gen_id"])
        code, stdout, stderr = self.run_slice(
            "smoke", EvalHost(), (CaseResult(case_id, 1, "fail", {}),),
            stack_name=CI_STACK, row=sample,
        )
        self.assertEqual((code, stderr), (1, ""), stdout)
        _assert_comparison_lines(self, stdout, "regressed", "pass")
        self.assertIn(f"regressed {case_id}", stdout.splitlines())
        self.assertIn("gate: refuse", stdout)
        self.assertNotIn("reference reason:", stdout)

    def test_smoke_records_its_part_facts_and_compares_a_current_reference(self) -> None:
        sample = _sibling_row(self.checkout)
        case_id = self.plant_reference("smoke", generation_id=sample["gen_id"])
        result = SliceResult(True, "Fictitious smoke results\n", (CaseResult(case_id, 1, "pass", {}),))
        host = EvalHost()
        code, stdout, stderr, observed = _invoke_engine_command(host, checkout=self.checkout, on_run=lambda _: result)
        self.assertEqual((code, stderr), (0, ""), stdout)
        _assert_comparison_lines(self, stdout, "current", "pass")

        sql, = (payload for _argv, payload in host.calls if payload is not None and "INSERT INTO eval_runs" in payload)
        binding, = (line for line in sql.splitlines() if line.startswith("\\set overrides "))
        overrides = json.loads(read_psql_set(binding, "overrides"))
        spec = SLICE_RUNNERS["smoke"]
        context, = observed["contexts"]
        self.assertEqual(overrides[WIDTH_KEY], 1)
        part = context.part_facts[EXISTENCE]
        required = spec.part_required_overrides[EXISTENCE]
        self.assertEqual(overrides[spec.door_facts_key][PARTS_KEY], {EXISTENCE: {
            CONFIG_HASH_KEY: part.expected_config_hash,
            TURN_OVERRIDES_KEY: dict(required),
            REQUIRED_OVERRIDES_KEY: sorted(required),
        }})

    def test_arm_and_selection_skip_the_reference_read(self) -> None:
        self.plant_reference(LOOKUP, generation_id=self.live["gen_id"])
        for flags, reason in (
            (("--baseline", "plan-off"), "run uses a baseline arm"),
            (("--tuning",), "run uses a --tuning selection"),
        ):
            with (
                self.subTest(flags=flags),
                patch.object(reference, "read_reference", wraps=reference.read_reference) as reader,
            ):
                code, stdout, stderr = self.run_slice(LOOKUP, EvalHost(), flags=flags)
                reader.assert_not_called()
                self.assertEqual((code, stderr), (0, ""), stdout)
                _assert_comparison_lines(self, stdout, "uncompared", "pass")
                self.assertEqual(
                    [line for line in stdout.splitlines() if line.startswith("reference reason:")],
                    [f"reference reason: {reason}"],
                )
                self.assertIn("; reference uncompared", stdout)
                self.assertNotIn("eval reference --run", stdout)

    def test_plain_run_reports_absence(self) -> None:
        code, stdout, stderr = self.run_slice(LOOKUP, EvalHost())
        self.assertEqual((code, stderr), (0, ""), stdout)
        _assert_comparison_lines(self, stdout, "absent", "pass")
        self.assertIn(f"no reference for {LOOKUP}", stdout)
        self.assertNotIn("reference reason:", stdout)

    def test_malformed_and_other_version_take_precedence_over_a_generation_mismatch(self) -> None:
        other_generation = self.live["gen_id"] + "-previous"
        self.plant_reference(LOOKUP, generation_id=other_generation, version="eval-v-fictitious-other")
        code, stdout, stderr = self.run_slice(LOOKUP, EvalHost())
        self.assertEqual((code, stderr), (1, ""), stdout)
        _assert_comparison_lines(self, stdout, "other-version", "pass")
        self.assertNotIn("reference reason:", stdout)

        self.plant_reference(LOOKUP, generation_id=other_generation)
        path = next((self.checkout / reference.REFERENCE_ROOT / LOOKUP).glob("*.json"))
        path.write_text("fictitious malformed reference", encoding="utf-8")
        code, stdout, stderr = self.run_slice(LOOKUP, EvalHost())
        self.assertEqual(code, 1, stdout)
        self.assertIn(str(path.relative_to(self.checkout)), stderr)
        _assert_comparison_lines(self, stdout, "malformed", "pass")
        self.assertNotIn("reference reason:", stdout)
        self.assertIn(reference.SLICE_REPAIR_FIX, stdout)

    def test_another_generation_offers_the_writer_only_for_a_recorded_live_production_run(self) -> None:
        previous = self.live["gen_id"] + "-previous"
        case_id = self.plant_reference(LOOKUP, generation_id=previous)
        run_cases = (CaseResult(case_id, 1, "fail", {}),)
        for stack_name, state, write_rc, status, writer in (
            (PRODUCTION_STACK, "live", 0, "", True),
            (PRODUCTION_STACK, "built", 0, "", False),
            (CI_STACK, "live", 0, "", False),
            (PRODUCTION_STACK, "live", 1, "", False),
            (PRODUCTION_STACK, "live", 0, " M changed.py\n", False),
        ):
            with self.subTest(stack=stack_name, state=state, write_rc=write_rc, dirty=bool(status)):
                row = {**self.live, "state": state}
                flags = ("--generation", row["gen_id"]) if state == "built" or stack_name == CI_STACK else ()
                code, stdout, stderr = self.run_slice(
                    LOOKUP, EvalHost(write_rc=write_rc, status_stdout=status), run_cases,
                    flags=flags, row=row, stack_name=stack_name,
                )
                self.assertEqual((code, stderr), (write_rc, ""), stdout)
                _assert_comparison_lines(self, stdout, "uncompared", "pass")
                self.assertEqual(
                    [line for line in stdout.splitlines() if line.startswith("reference reason:")],
                    [f"reference reason: reference generation {previous} differs from the run generation"],
                )
                self.assertNotIn(f"regressed {case_id}", stdout)
                self.assertIn("gate: ok", stdout)
                writer_command = f"eval reference --run {RUN_ID}"
                if writer:
                    self.assertLess(stdout.index("record: ok"), stdout.index(writer_command))
                else:
                    self.assertNotIn(writer_command, stdout)

    def test_a_research_regression_uses_the_slice_policy_in_the_gate_and_record(self) -> None:
        for slice_name, bounds_ok, expected_pass in (
            (RETRIEVAL, True, True), (LOOKUP, True, False), (RETRIEVAL, False, False),
        ):
            with self.subTest(slice_name=slice_name, bounds_ok=bounds_ok):
                case_id = self.plant_reference(slice_name, generation_id=self.live["gen_id"])
                host = EvalHost()
                code, stdout, stderr = self.run_slice(
                    slice_name, host, (CaseResult(case_id, 1, "fail", {}),), bounds_ok=bounds_ok,
                )
                self.assertEqual((code, stderr), (int(not expected_pass), ""), stdout)
                _assert_comparison_lines(self, stdout, "regressed", "pass" if bounds_ok else "FAIL")
                self.assertIn(f"regressed {case_id}", stdout.splitlines())
                self.assertIn("gate: ok" if expected_pass else "gate: refuse", stdout)
                self.assertEqual("regressions are reported and not gated" in stdout, slice_name == RETRIEVAL)
                self.assertEqual(reference.REGRESSION_FIX in stdout, slice_name == LOOKUP)
                sql, = (sql for _, sql in host.calls if sql is not None and "INSERT INTO eval_runs" in sql)
                word = "pass" if expected_pass else "fail"
                self.assertIn(f"\\set run_verdict '{word}'", sql)


def _nightly_start() -> datetime:
    site_result = command.site.load_site(ROOT / "config/site.example.yaml")
    assert site_result.config is not None, site_result.errors
    return datetime.combine(NOW.date(), time(21), tzinfo=ZoneInfo(site_result.config.office.timezone))


class KeptRunHost(EvalHost):
    """A host with a Git marker only at the fixture's checkout."""

    def __init__(self, checkout: Path, *, write_rc: int = 0) -> None:
        super().__init__(write_rc=write_rc)
        self.git_marker = checkout / ".git"

    def exists(self, path: PathLike) -> bool:
        candidate = Path(path)
        return candidate == self.git_marker if candidate.name == ".git" else super().exists(path)


class KeepRefusals(unittest.TestCase):
    """A refused kept run never reaches a turn."""

    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.checkout = self.directory / "checkout"
        self.checkout.mkdir()
        self.path = self.directory / "fictitious-private-kept.jsonl"
        self.loaded = _set(_synthesis_case(1), slice_name=SYNTHESIS)

    def test_incompatible_flags_refuse_on_stderr_before_any_stage(self) -> None:
        synthesis = ("--slice", SYNTHESIS)
        one_slice = f"--keep requires exactly one --slice from: {', '.join(cross_judge.SLICES)}"
        for flags, path, problem in (
            (("--slice", RETRIEVAL), self.path, one_slice),
            ((*synthesis, "--slice", RETRIEVAL), self.path, one_slice),
            (("--slice", TRAP, "--slice", POISONED_PREMISE), self.path, one_slice),
            ((*synthesis, "--decision", "--against", RUN_ID), self.path, "--keep cannot be combined with --decision"),
            (("--challenger", "--stack", CI_STACK), self.path, "--keep cannot be combined with --challenger"),
            ((*synthesis, "--set", "<dir>"), self.path, "--keep cannot be combined with --set"),
            ((*synthesis, "--kind", "smoke"), self.path, "--keep requires --kind manual or candidate"),
            ((*synthesis, "--kind", "nightly"), self.path, "--keep requires --kind manual or candidate"),
            (synthesis, Path(self.path.name), "--keep requires an absolute path"),
        ):
            with self.subTest(flags=flags, problem=problem):
                host = EvalHost()
                code, stdout, stderr = _invoke(
                    ["eval", "run", *flags, "--keep", str(path)], **_run_kwargs(host),
                )
                self.assertEqual((code, stdout), (1, ""))
                line, = stderr.splitlines()
                detail, fix = line.split(" Fix: ", 1)
                self.assertEqual(detail, f"gideon eval run: {problem}")
                self.assertIn(f"eval run --slice {SYNTHESIS} --keep <file>", fix)
                if "cannot be combined" in problem or "kind manual" in problem:
                    self.assertIn("Remove --keep", fix)
                self.assertNotIn(str(path), stderr)
                self.assertNotIn(path.name, stderr)
                self.assertEqual((host.calls, host.lock_records), ([], []))

    def test_candidate_keeps_only_one_synthesis_slice_on_ci_with_an_absolute_path(self) -> None:
        kept = runlists.CANDIDATE_KEPT
        candidate = ("--kind", command.CANDIDATE_KIND)
        sibling = ("--stack", CI_STACK)
        synthesis = ("--slice", kept)
        one_slice = f"--keep requires exactly one --slice from: {', '.join(cross_judge.SLICES)}"
        for flags, path, problem in (
            (synthesis, self.path, "--kind candidate requires --stack ci"),
            (sibling, self.path, one_slice),
            ((*sibling, "--slice", RETRIEVAL), self.path, one_slice),
            ((*sibling, *synthesis, *synthesis), self.path, one_slice),
            ((*sibling, *synthesis, "--slice", RETRIEVAL), self.path, one_slice),
            ((*sibling, *synthesis), Path(self.path.name), "--keep requires an absolute path"),
            ((*sibling, *synthesis, "--set", "<dir>"), self.path, "--keep cannot be combined with --set"),
            ((*sibling, *synthesis, "--decision", "--against", RUN_ID), self.path, "--keep cannot be combined with --decision"),
            ((*sibling, *synthesis, "--challenger"), self.path, "--keep cannot be combined with --challenger"),
        ):
            with self.subTest(flags=flags, problem=problem):
                host = EvalHost()
                code, stdout, stderr = _invoke(["eval", "run", *candidate, *flags, "--keep", str(path)], **_run_kwargs(host))
                self.assertEqual((code, stdout), (1, ""))
                detail, _, fix = stderr.partition(" Fix: ")
                self.assertEqual(detail, f"gideon eval run: {problem}")
                self.assertNotIn(self.path.name, stderr)
                self.assertEqual((host.calls, host.lock_records), ([], []))
                manual, retry = (build_parser().parse_args(argv) for argv in report.command_runs(fix))
                self.assertEqual((manual.kind, manual.stack, manual.slice, manual.keep), ("manual", PRODUCTION_STACK, [kept], "<file>"))
                self.assertEqual((retry.kind, retry.stack, retry.slice, retry.keep), (command.CANDIDATE_KIND, CI_STACK, [kept], "<file>"))

    def test_premise_flag_and_stack_refusals_offer_both_retries_for_the_requested_slice(self) -> None:
        for name in cross_judge.PREMISE_SLICES:
            for flags, path, problem in (
                ((), self.path.name, "--keep requires an absolute path"),
                (("--kind", command.CANDIDATE_KIND), str(self.path), "--kind candidate requires --stack ci"),
            ):
                with self.subTest(name=name, flags=flags):
                    code, stdout, stderr = _invoke(
                        ["eval", "run", "--slice", name, "--keep", path, *flags], **_run_kwargs(EvalHost()),
                    )
                    self.assertEqual((code, stdout), (1, ""))
                    detail, fix = stderr.split(" Fix: ")
                    self.assertEqual(detail, f"gideon eval run: {problem}")
                    manual, candidate = (build_parser().parse_args(argv) for argv in report.command_runs(fix))
                    self.assertEqual((manual.kind, manual.stack), ("manual", PRODUCTION_STACK))
                    self.assertEqual((candidate.kind, candidate.stack), (command.CANDIDATE_KIND, CI_STACK))
                    for retry in (manual, candidate):
                        self.assertEqual((retry.slice, retry.keep), ([name], "<file>"))

    def test_bare_keep_retries_both_kinds_without_a_value(self) -> None:
        for name in cross_judge.SLICES:
            for flags, problem in (
                (("--kind", command.CANDIDATE_KIND), f"--stack {CI_STACK}"),
                (("--kind", "smoke"), "--keep requires --kind"),
                (("--set", "fictional"), "--set"),
                (("--decision", "--against", RUN_ID), "--decision"),
                (("--challenger",), "--challenger"),
                (("--slice", RETRIEVAL), "exactly one"),
            ):
                with self.subTest(name=name, flags=flags):
                    host = EvalHost()
                    code, stdout, stderr = _invoke(
                        ["eval", "run", "--slice", name, "--keep", *flags], **_run_kwargs(host),
                    )
                    self.assertEqual((code, stdout), (1, ""))
                    self.assertIn(problem, stderr)
                    self.assertNotIn("<file>", stderr)
                    self.assertNotIn(keeping.KEEP_HOME, stderr)
                    fix = stderr.split(" Fix: ", 1)[1]
                    retries = [build_parser().parse_args(words) for words in report.command_runs(fix)]
                    self.assertEqual([retry.keep for retry in retries], [keeping.KEEP_HOME, keeping.KEEP_HOME])
                    self.assertEqual([retry.stack for retry in retries], [PRODUCTION_STACK, CI_STACK])
                    expected = cross_judge.SLICE if "--slice" in flags else name
                    self.assertEqual([retry.slice for retry in retries], [[expected], [expected]])
                    self.assertEqual((host.calls, host.lock_records), ([], []))

    def test_bare_keep_checks_the_home_for_every_kept_slice_before_the_window(self) -> None:
        home = kepthome.Home(self.directory / "state" / "private-home", os.getuid(), os.getgid())
        host = KeptRunHost(self.checkout)
        home.path.mkdir(parents=True)
        home.path.parent.chmod(0o755)
        home.path.chmod(0o750)
        for name in cross_judge.SLICES:
            loaded = self.loaded if name == SYNTHESIS else _set(
                _reported_case(1, category=name.removeprefix("research-qa-")), slice_name=name,
            )
            with (
                self.subTest(name=name),
                patch.object(command, "load_set_with_courts", return_value=evalset.EvalSetLoadResult(loaded=loaded)),
                patch.object(keeping, "new_kept_path") as path_check,
                patch.object(window, "window_judgement") as window_check,
            ):
                code, stdout, stderr = _invoke(
                    ["eval", "run", "--slice", name, "--keep"], kept_home=home, **_run_kwargs(host, checkout=self.checkout),
                )
                self.assertEqual((code, stderr), (1, ""), stdout)
                self.assertIn("preconditions: refuse", stdout)
                self.assertIn("kept home", stdout)
                self.assertNotIn(str(home.path), stdout)
                self.assertEqual(list(home.path.iterdir()), [])
                path_check.assert_not_called()
                window_check.assert_not_called()

    def test_path_refusals_follow_root_and_site_checks_and_precede_the_window(self) -> None:
        self.path.write_bytes(b"Fictitious existing bytes.")
        another_checkout = self.directory / "other-checkout"
        another_checkout.mkdir()
        excluded = self.directory / "fixture-staging"
        excluded.mkdir()
        outside_fix = "Name an absolute kept file outside backup roots, the install home, and every checkout, then retry."
        for path, problem, fix in (
            (self.path, "the kept target is already occupied", "Name a new file with --keep <file>, then retry."),
            (self.directory / "missing" / self.path.name, "the kept file's directory does not exist",
             "Name a new file in an existing directory with --keep <file>, then retry."),
            (another_checkout / self.path.name, "the kept path is inside a checkout", outside_fix),
            (excluded / self.path.name, "the kept path is inside a backup root, staging, or the install home", outside_fix),
        ):
            with self.subTest(problem=problem):
                host = KeptRunHost(another_checkout)
                order = Mock()
                with (
                    patch.object(backupset, "STAGING", str(excluded)),
                    patch.object(command, "load_set_with_courts", return_value=evalset.EvalSetLoadResult(loaded=self.loaded)),
                    patch.object(host, "geteuid", wraps=host.geteuid) as root_check,
                    patch.object(site, "load_site", wraps=site.load_site) as site_check,
                    patch.object(keeping, "new_kept_path", wraps=keeping.new_kept_path) as path_check,
                    patch.object(window, "window_judgement") as window_check,
                ):
                    order.attach_mock(root_check, "root")
                    order.attach_mock(site_check, "site")
                    order.attach_mock(path_check, "path")
                    code, stdout, stderr = _invoke(
                        ["eval", "run", "--slice", SYNTHESIS, "--keep", str(path)],
                        **_run_kwargs(host, checkout=self.checkout),
                    )
                self.assertEqual((code, stderr), (1, ""), stdout)
                load, preconditions = stdout.splitlines()
                self.assertTrue(load.startswith("load: ok — "))
                detail, actual_fix = preconditions.split(" Fix: ", 1)
                self.assertEqual(detail, f"preconditions: refuse — {problem}")
                self.assertEqual(actual_fix, fix)
                self.assertEqual([call[0] for call in order.mock_calls], ["root", "site", "path"])
                window_check.assert_not_called()
                self.assertEqual((host.calls, host.lock_records), ([], []))
                self.assertNotIn(str(path), stdout)

    def test_root_refusal_reprints_the_keep_placeholder_before_checking_the_path(self) -> None:
        self.assertEqual(cross_judge.SLICES, (SYNTHESIS, TRAP, POISONED_PREMISE))
        for name in cross_judge.SLICES:
            loaded = self.loaded if name == SYNTHESIS else _set(
                _reported_case(1, category=name.removeprefix("research-qa-")), slice_name=name,
            )
            host = EvalHost(effective_uid=1000)
            with (
                self.subTest(name=name),
                patch.object(command, "load_set_with_courts", return_value=evalset.EvalSetLoadResult(loaded=loaded)),
                patch.object(keeping, "new_kept_path") as path_check,
            ):
                code, stdout, stderr = _invoke(
                    ["eval", "run", "--slice", name, "--keep", str(self.path)], **_run_kwargs(host),
                )
                self.assertEqual((code, stderr), (1, ""))
                _, preconditions = stdout.splitlines()
                detail, fix = preconditions.split(" Fix: ", 1)
                self.assertEqual(detail, "preconditions: refuse — root privileges are required")
                self.assertIn(f"eval run --slice {name} --keep <file>", fix)
                self.assertNotIn(str(self.path), stdout)
                path_check.assert_not_called()


class KeptRuns(unittest.TestCase):
    """A manual synthesis run can publish its graded answers and record their pin."""

    caption_name = "Fictitious reserved caption"

    def setUp(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = directory / "fictitious-kept.jsonl"
        self.checkout = directory / "checkout"
        self.checkout.mkdir()
        shutil.copy2(ROOT / "models.lock", self.checkout / "models.lock")
        self.case = _synthesis_case(1)
        self.case_id = cast(str, self.case["id"])
        self.loaded = replace(
            _set(self.case, slice_name=SYNTHESIS),
            digest=sha256(json.dumps(self.case, sort_keys=True).encode()).hexdigest(),
        )

    def invoke_synthesis(
        self, host: KeptRunHost, *, keep: bool, kind: str = "manual", home: kepthome.Home | None = None,
    ) -> tuple[int, str, str]:
        research = ResearchQAHost()
        generation = research.generation
        _reference_files(
            self.checkout, self.loaded, (CaseResult(self.case_id, 1, "pass", {}),),
            slice_name=SYNTHESIS, generation_id=generation.name,
        )
        coordinate = _coordinate(1)
        chunk = research.add_chunk(coordinate)
        research.queue_turn((chunk,), (chunk,))
        research.queue_grade(engine_output(valid_content(reason="A fictitious fixture grade.")))
        facts = pool_coordinates.PassageFacts(
            coordinate, coordinate[1], self.caption_name, (), None, "fictitious1", NOW.date(),
        )
        self.caption = pool_coordinates.caption_for(facts)

        def run_synthesis(context: RunContext) -> SliceResult:
            research.turns_dir = Path(context.turns_dir)
            research.production_dir = Path(context.production_dir)
            return SLICE_RUNNERS[SYNTHESIS].runner(self.loaded, SYNTHESIS, replace(context, host=research))

        stack_name = CI_STACK if kind == command.CANDIDATE_KIND else PRODUCTION_STACK
        flags: tuple[str, ...] = ("--force",)
        if keep:
            flags += ("--keep",) if home is not None else ("--keep", str(self.path))
        if stack_name == CI_STACK:
            flags += ("--generation", generation.name)
        with (
            patch.object(command, "load_set_with_courts", return_value=evalset.EvalSetLoadResult(loaded=self.loaded)),
            patch.object(command, "has_reranker", return_value=True),
            patch.object(sampling, "running_pin", return_value=(REPOSITORY, REVISION)),
            patch.object(pool_coordinates, "read_passage_facts", return_value={chunk: facts}),
        ):
            code, stdout, stderr, _ = _invoke_engine_command(
                host, slice_name=SYNTHESIS, stack_name=stack_name, kind=kind, checkout=self.checkout,
                flags=flags, on_run=run_synthesis, kept_home=home,
                generation_reply=json.dumps({
                    "gen_id": generation.name, "corpus_lockfile": generation.corpus_lockfile, "state": generation.state,
                }) + "\n",
            )
        self.assertEqual(research.turn_questions(), [self.case["question"]])
        return code, stdout, stderr

    def assert_no_kept_text(self, *surfaces: str) -> None:
        for sentinel in (QUESTION, REFERENCE, ANSWER, PASSAGE, self.caption_name, str(self.path), self.path.name):
            for surface in surfaces:
                self.assertNotIn(sentinel, surface)

    def assert_pin_is_null(self, sql: str) -> None:
        insert = next(line for line in sql.splitlines() if line.startswith("INSERT INTO eval_runs"))
        self.assertNotIn("\\set kept_lines ", sql)
        self.assertNotIn("\\set kept_sha256 ", sql)
        self.assertTrue(insert.endswith(", NULL, NULL);"), insert)

    def test_bare_keep_binds_the_checked_out_set_and_retains_both_files_on_record_failure(self) -> None:
        source = self.checkout / SET_ROOT
        fixture = source / "build-gates" / "fixture.jsonl"
        fixture.parent.mkdir(parents=True)
        fixture.write_text(_case("extraction-001") + "\n")
        loaded = load_set(source).loaded
        assert loaded is not None
        self.loaded = replace(self.loaded, digest=loaded.digest)
        for kind, write_rc in ((command.CANDIDATE_KIND, 0), ("manual", 7)):
            host = KeptRunHost(self.checkout, write_rc=write_rc)
            home = kepthome.Home(self.path.parent / kind / "private-home", os.getuid(), os.getgid())
            run = home.run(RUN_ID)
            assert isinstance(run, kepthome.Run)
            with (
                self.subTest(kind=kind),
                patch.object(command.record, "write_rows", wraps=command.record.write_rows) as writer,
            ):
                code, stdout, stderr = self.invoke_synthesis(host, keep=True, kind=kind, home=home)
                self.assertEqual((code, stderr), (int(write_rc != 0), ""), stdout)
                self.assertIn("keep: ok", stdout)
                self.assertNotIn(str(home.path), stdout)
                self.assert_no_kept_text(stdout, stderr)
                answers = kept_answers.read(run.answers)
                assert answers.pin is not None and answers.header is not None
                row = writer.call_args.args[2]
                self.assertEqual(row.run_id, answers.header.run_id)
                self.assertEqual((row.kept_lines, row.kept_sha256), (answers.pin.lines, answers.pin.sha256))
                version = run.set_root()
                assert isinstance(version, Path)
                copied = load_set(version).loaded
                assert copied is not None
                self.assertEqual((version.name, copied.digest), (source.name, row.set_digest))
                if write_rc:
                    self.assertIn(f"eval cross-judge --close --rehearsal --run {RUN_ID}", stdout)
                    self.assertNotIn("--kept", stdout)

    def test_changed_set_refuses_keep_and_records_null_pins_with_a_bare_retry(self) -> None:
        host = KeptRunHost(self.checkout)
        home = kepthome.Home(self.path.parent / "state" / "private-home", os.getuid(), os.getgid())
        fixture = self.checkout / SET_ROOT / "build-gates" / "fixture.jsonl"
        fixture.parent.mkdir(parents=True)
        fixture.write_text(_case("extraction-001") + "\n")
        code, stdout, stderr = self.invoke_synthesis(host, keep=True, home=home)
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertIn("keep: refuse", stdout)
        self.assertIn("digest changed", stdout)
        self.assertIn(" --keep", stdout)
        self.assertNotIn("<file>", stdout)
        self.assertNotIn(str(home.path), stdout)
        self.assertEqual(list(home.path.iterdir()), [])
        sql, = (payload for _, payload in host.calls if payload is not None and "INSERT INTO eval_runs" in payload)
        self.assert_pin_is_null(sql)
        self.assert_no_kept_text(stdout, stderr, sql)

    def test_candidate_synthesis_publishes_and_records_its_kept_pin(self) -> None:
        host = KeptRunHost(self.checkout)
        with patch.object(command.record, "write_rows", wraps=command.record.write_rows) as writer:
            code, stdout, stderr = self.invoke_synthesis(host, keep=True, kind=command.CANDIDATE_KIND)
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertIn("keep: ok", stdout)
        self.assertIn("gate: ok", stdout)
        kept = kept_answers.read(self.path)
        self.assertEqual(kept.findings, ())
        assert kept.pin is not None and kept.header is not None
        writer.assert_called_once()
        row = writer.call_args.args[2]
        self.assertEqual((row.kind, row.stack, row.slice), (command.CANDIDATE_KIND, CI_STACK, runlists.CANDIDATE_KEPT))
        self.assertEqual((row.run_id, row.kept_lines, row.kept_sha256), (kept.header.run_id, kept.pin.lines, kept.pin.sha256))
        self.assertTrue(is_plain_run(SLICE_RUNNERS[runlists.CANDIDATE_KEPT], row.overrides))

    def test_synthesis_publishes_and_records_the_same_pin_only_when_requested(self) -> None:
        for keep in (False, True):
            with self.subTest(keep=keep):
                host = KeptRunHost(self.checkout)
                code, stdout, stderr = self.invoke_synthesis(host, keep=keep)
                self.assertEqual((code, stderr), (0, ""), stdout)
                _assert_comparison_lines(self, stdout, "current", "pass")
                lines = stdout.splitlines()
                stages = [line.split(":", 1)[0] for line in lines if ": ok — " in line or ": refuse — " in line]
                self.assertEqual(stages, ["load", "preconditions", "run", *(["keep"] if keep else []), "record", "gate"])
                sql, = (payload for _, payload in host.calls if payload is not None and "INSERT INTO eval_runs" in payload)
                self.assert_no_kept_text(stdout, stderr, sql)
                if not keep:
                    self.assertFalse(self.path.exists())
                    self.assertTrue(all(not line.startswith("keep:") for line in lines))
                    self.assert_pin_is_null(sql)
                    continue
                bindings = {
                    line.split()[1]: read_psql_set(line, line.split()[1])
                    for line in sql.splitlines() if line.startswith("\\set ")
                }
                self.assertTrue(is_plain_run(SLICE_RUNNERS[SYNTHESIS], json.loads(bindings["overrides"])))
                kept = kept_answers.read(self.path)
                self.assertEqual(kept.findings, ())
                assert kept.pin is not None and kept.header is not None
                self.assertEqual(kept.header.run_id, bindings["run_id"])
                answer, = kept.answers
                passage, = answer.passages
                self.assertEqual(answer.case_id, bindings["result_0_case_id"])
                self.assertEqual(answer.message_id, bindings["result_0_provenance_ref"])
                self.assertEqual(answer.judge, json.loads(bindings["result_0_judge"]))
                self.assertEqual((answer.question, answer.reference, answer.answer), (
                    self.case["question"], evalset.reference_answer(self.loaded, self.case_id), ANSWER,
                ))
                self.assertEqual((passage.text, passage.caption), (PASSAGE, self.caption))
                keep_line = (
                    f"keep: ok — {kept.pin.lines} lines, SHA-256 {kept.pin.sha256}, "
                    f"answering generator {REPOSITORY}@{REVISION}"
                )
                self.assertLess(lines.index("reference: current"), lines.index(keep_line))
                self.assertEqual((int(bindings["kept_lines"]), bindings["kept_sha256"]), (kept.pin.lines, kept.pin.sha256))
                insert = next(line for line in sql.splitlines() if line.startswith("INSERT INTO eval_runs"))
                self.assertTrue(insert.endswith(", :'kept_lines'::integer, :'kept_sha256');"), insert)

    def test_failed_keep_records_null_pins_and_preserves_the_verdict_and_comparison(self) -> None:
        baseline_code, baseline_stdout, baseline_stderr = self.invoke_synthesis(KeptRunHost(self.checkout), keep=False)
        self.assertEqual((baseline_code, baseline_stderr), (0, ""), baseline_stdout)
        host = KeptRunHost(self.checkout)
        problem = report.Problem("fictitious keep failure (1)", "Use a new file with --keep <file> and run again.")
        with patch.object(keeping, "write", return_value=problem) as write:
            code, stdout, stderr = self.invoke_synthesis(host, keep=True)

        self.assertEqual((code, stderr), (1, ""), stdout)
        # A retry keeps the failed run's own flags, the path a placeholder.
        retry = write.call_args.kwargs["retry_command"]
        self.assertTrue(retry.startswith(f"eval run --slice {SYNTHESIS}"), retry)
        self.assertIn(" --force", retry)
        self.assertTrue(retry.endswith(" --keep <file>"), retry)
        self.assertNotIn(str(self.path), retry)
        lines = stdout.splitlines()
        keep, = (line for line in lines if line.startswith("keep:"))
        detail, fix = keep.split(" Fix: ", 1)
        self.assertEqual(detail, f"keep: refuse — {problem.problem}")
        self.assertEqual(fix, problem.fix)
        record_line, = (line for line in lines if line.startswith("record: ok — "))
        self.assertLess(lines.index(keep), lines.index(record_line))
        compare_prefixes = ("verdict ", "reference:", "reference tag ", "reference version ", "gate:")
        self.assertEqual(
            [line for line in lines if line.startswith(compare_prefixes)],
            [line for line in baseline_stdout.splitlines() if line.startswith(compare_prefixes)],
        )
        sql, = (payload for _, payload in host.calls if payload is not None and "INSERT INTO eval_runs" in payload)
        self.assert_pin_is_null(sql)
        self.assertIn("\\set run_verdict 'pass'", sql)
        self.assertFalse(self.path.exists())
        self.assert_no_kept_text(stdout, stderr, sql)

    def test_failed_record_leaves_the_kept_file_and_names_the_close_command(self) -> None:
        host = KeptRunHost(self.checkout, write_rc=7)
        code, stdout, stderr = self.invoke_synthesis(host, keep=True)
        self.assertEqual((code, stderr), (1, ""), stdout)
        kept = kept_answers.read(self.path)
        self.assertEqual(kept.findings, ())
        assert kept.header is not None
        self.assertEqual(kept.header.run_id, RUN_ID)
        lines = stdout.splitlines()
        keep, = (line for line in lines if line.startswith("keep: ok — "))
        refused, = (line for line in lines if line.startswith("record: refuse — "))
        self.assertLess(lines.index(keep), lines.index(refused))
        detail, fix = refused.split(" Fix: ", 1)
        self.assertIn("eval writer failed: exit 7", detail)
        self.assertIn(stack.logs_fix(_run_kwargs(host)["rendered_dir"], command.record.POSTGRES_SERVICE), fix)
        self.assertIn(f"eval cross-judge --close --rehearsal --run {RUN_ID} --kept <file>", fix)
        sql, = (payload for _, payload in host.calls if payload is not None and "INSERT INTO eval_runs" in payload)
        self.assert_no_kept_text(stdout, stderr, sql)


class GenerationRecord(unittest.TestCase):
    """Only a stores run records its resolved lockfile and generation."""

    def run_values(self, host: EvalHost) -> tuple[str, dict[str, str]]:
        statements = [
            payload for _argv, payload in host.calls
            if payload is not None and "INSERT INTO eval_runs" in payload
        ]
        self.assertEqual(len(statements), 1)
        sql = statements[0]
        insert = next(line for line in sql.splitlines() if line.startswith("INSERT INTO eval_runs"))
        match = re.fullmatch(r"INSERT INTO eval_runs \(([^)]+)\) VALUES \((.+)\);", insert)
        self.assertIsNotNone(match)
        assert match is not None
        columns, values = match.groups()
        return sql, dict(zip(columns.split(", "), values.split(", "), strict=True))

    def test_existing_slice_records_both_generation_fields_as_sql_null(self) -> None:
        host = EvalHost()
        code, stdout, stderr = _invoke(
            ["eval", "run", "--slice", "extraction"], **_run_kwargs(host)
        )
        self.assertEqual((code, stderr), (0, ""), stdout)
        sql, values = self.run_values(host)
        for name in ("corpus_lockfile", "generation_id"):
            with self.subTest(field=name):
                self.assertEqual(values[name], "NULL")
                self.assertNotIn(f"\\set {name} ", sql)
        self.assertFalse(any("index_generations" in (payload or "") for _argv, payload in host.calls))

    def test_planted_stores_entry_records_both_fields_from_the_resolved_row(self) -> None:
        contexts: list[RunContext] = []

        def run_slice(_loaded: LoadedSet, _name: str, context: RunContext) -> SliceResult:
            contexts.append(context)
            return SliceResult(True, "visibly fictitious stores report\n", ())

        for named, state in ((True, "built"), (False, "live")):
            with self.subTest(named=named, state=state):
                contexts.clear()
                host = EvalHost()
                row = _generation_row(state=state)
                row["corpus_lockfile"] = "corpus-2099-01-02"
                host.generation_output = json.dumps(row) + "\n"
                replacement = dict(SLICE_RUNNERS)
                replacement["extraction"] = replace(
                    replacement["extraction"], surfaces=frozenset({CallSurface.STORES}),
                    runner=run_slice, compares_reference=False,
                )
                argv = ["eval", "run", "--slice", "extraction"]
                if named:
                    argv.extend(("--generation", row["gen_id"]))
                with patch.object(command, "SLICE_RUNNERS", replacement):
                    code, stdout, stderr = _invoke(argv, **_run_kwargs(host))
                self.assertEqual((code, stderr), (0, ""), stdout)
                self.assertEqual(len(contexts), 1)
                resolved = contexts[0].generation
                self.assertIsNotNone(resolved)
                assert resolved is not None
                self.assertEqual(
                    (resolved.name, resolved.corpus_lockfile, resolved.state),
                    (row["gen_id"], row["corpus_lockfile"], row["state"]),
                )
                sql, values = self.run_values(host)
                for field, expected in (
                    ("corpus_lockfile", row["corpus_lockfile"]), ("generation_id", row["gen_id"]),
                ):
                    self.assertEqual(values[field], f":'{field}'")
                    line = next(line for line in sql.splitlines() if line.startswith(f"\\set {field} "))
                    self.assertEqual(read_psql_set(line, field), expected)
                write_argv = next(argv for argv, payload in host.calls if payload == sql)
                self.assertEqual(write_argv[:2], ("docker", "compose"))
                self.assertIn("record: ok — run", stdout)


class EngineConditionsRecord(unittest.TestCase):
    def statement(self, host: EvalHost) -> str:
        statements = [
            payload for _argv, payload in host.calls
            if payload is not None and "INSERT INTO eval_runs" in payload
        ]
        self.assertEqual(len(statements), 1)
        return statements[0]

    def test_engine_pass_reads_once_with_its_recorded_span_and_binds_both_counts(self) -> None:
        host = EvalHost()
        finished = NOW + timedelta(seconds=37, microseconds=123456)
        now = [NOW]

        def finish_run(_context: RunContext) -> SliceResult:
            now[0] = finished
            return SliceResult(True, "visibly fictitious engine run\n", ())

        def read_conditions(_started: datetime, _finished: datetime) -> EngineConditions:
            self.assertTrue(any(payload == "SELECT 1;\n" for _argv, payload in host.calls))
            self.assertFalse(any(payload is not None and "INSERT INTO eval_runs" in payload for _argv, payload in host.calls))
            return EngineConditions(7, 3, "")

        reader = Mock(side_effect=read_conditions)
        with patch.object(command.record, "write_rows", wraps=command.record.write_rows) as writer:
            code, stdout, stderr, _observed = _invoke_engine_command(
                host, slice_name="guardrails", clock=lambda: now[0],
                conditions=reader, on_run=finish_run,
            )
        self.assertEqual((code, stderr), (0, ""), stdout)
        reader.assert_called_once_with(NOW, finished)
        row = writer.call_args.args[2]
        self.assertEqual((row.started_at, row.finished_at), (NOW, finished))
        self.assertEqual((row.engine_in_flight_max, row.engine_preemptions), (7, 3))
        sql = self.statement(host)
        width_binding, = (line for line in sql.splitlines() if line.startswith("\\set overrides "))
        self.assertEqual(json.loads(read_psql_set(width_binding, "overrides"))[WIDTH_KEY], command.engine.EVAL_WIDTH)
        self.assertEqual(row.overrides[WIDTH_KEY], command.engine.EVAL_WIDTH)
        for name, value in (("engine_in_flight_max", 7), ("engine_preemptions", 3)):
            line = next(line for line in sql.splitlines() if line.startswith(f"\\set {name} "))
            self.assertEqual(int(read_psql_set(line, name)), value)
            self.assertIn(f":'{name}'::integer", sql)
        record_line = next(line for line in stdout.splitlines() if line.startswith("record:"))
        self.assertTrue(record_line.endswith(
            f"width {command.engine.EVAL_WIDTH}; engine in-flight max 7, preemptions 3 over the span"
        ))

    def test_extraction_reads_nothing_and_keeps_its_record_detail(self) -> None:
        host = EvalHost()
        reader = Mock(side_effect=AssertionError("a non-engine entry must not read conditions"))
        kwargs = _run_kwargs(host)
        kwargs["conditions"] = reader
        code, stdout, stderr = _invoke(["eval", "run", "--slice", "extraction"], **kwargs)
        self.assertEqual((code, stderr), (0, ""), stdout)
        reader.assert_not_called()
        sql = self.statement(host)
        result_count = sql.count("INSERT INTO eval_results")
        self.assertEqual(
            next(line for line in stdout.splitlines() if line.startswith("record:")),
            f"record: ok — run {RUN_ID} recorded (1 run row, {result_count} result rows)",
        )
        self.assertNotIn("\\set engine_in_flight_max ", sql)
        self.assertNotIn("\\set engine_preemptions ", sql)

    def test_judgments_reads_conditions_only_when_the_query_plan_is_on(self) -> None:
        if absent_from_export(SET_ROOT / "slices" / "judgments", ROOT):
            self.skipTest("in an export the judgments slice's lists and cases are absent")
        finished = NOW + timedelta(seconds=37)
        now = [NOW]

        def finish_run(_context: RunContext) -> SliceResult:
            now[0] = finished
            return SliceResult(True, "Fictitious judgments report\n", ())

        for plan in ("off", "on"):
            with (
                self.subTest(query_plan=plan),
                patch.object(turn_config, "RETRIEVAL_CONFIG", {**turn_config.RETRIEVAL_CONFIG, "query_plan": plan}),
                patch.object(command.research_door, "probe", return_value=None),
            ):
                host = EvalHost()
                now[0] = NOW
                reader = Mock(return_value=EngineConditions(7, 3, ""))
                code, stdout, stderr, _ = _invoke_engine_command(
                    host, slice_name="judgments", stack_name=PRODUCTION_STACK, kind="manual",
                    clock=lambda: now[0], conditions=reader, on_run=finish_run,
                )
                self.assertEqual((code, stderr), (0, ""), stdout)
                sql = self.statement(host)
                if plan == "on":
                    reader.assert_called_once_with(NOW, finished)
                    self.assertIn("\\set engine_in_flight_max '7'", sql)
                    self.assertIn("\\set engine_preemptions '3'", sql)
                else:
                    reader.assert_not_called()
                    self.assertNotIn("\\set engine_in_flight_max ", sql)
                    self.assertNotIn("\\set engine_preemptions ", sql)

    def test_planned_judgments_discards_the_result_when_the_window_ends(self) -> None:
        if absent_from_export(SET_ROOT / "slices" / "judgments", ROOT):
            self.skipTest("in an export the judgments slice's lists and cases are absent")
        config = site.load_site(ROOT / "config/site.example.yaml").config
        assert config is not None
        end = datetime(2026, 9, 22, 6, tzinfo=ZoneInfo(config.office.timezone))
        started = end - timedelta(minutes=1)
        now = [started]
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        case_id = next(case_id for case_id in loaded.slices["judgments"] if case_id in loaded.active_ids)
        report_text = "Fictitious completed judgments report"
        host = EvalHost()

        def cross_deadline(_context: RunContext) -> SliceResult:
            now[0] = end + timedelta(seconds=1)
            return SliceResult(True, report_text + "\n", (CaseResult(case_id, 1, "pass", {}),))

        with (
            patch.object(turn_config, "RETRIEVAL_CONFIG", {**turn_config.RETRIEVAL_CONFIG, "query_plan": "on"}),
            patch.object(command.research_door, "probe", return_value=None),
        ):
            code, stdout, stderr, _ = _invoke_engine_command(
                host, slice_name="judgments", stack_name=PRODUCTION_STACK, kind="manual",
                clock=lambda: now[0], on_run=cross_deadline,
            )
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertIn(f"aborted at the window end {end.isoformat()}", stdout)
        self.assertIn("1 run row, 0 result rows", stdout)
        self.assertIn("gate: refuse", stdout)
        self.assertNotIn(report_text, stdout)
        sql = self.statement(host)
        self.assertIn("\\set partial 'true'", sql)
        self.assertIn("\\set run_verdict 'fail'", sql)
        self.assertNotIn("INSERT INTO eval_results", sql)

    def test_unknown_conditions_are_recorded_without_changing_the_gate_exit(self) -> None:
        for reason in (
            f"Prometheus did not answer at {PROMETHEUS_LOOPBACK_ADDRESS}",
            f"Prometheus returned a non-success status at {PROMETHEUS_LOOPBACK_ADDRESS}",
            "engine not scraped at every step of the span",
        ):
            for verdict in (True, False):
                with self.subTest(reason=reason, verdict=verdict):
                    host = EvalHost()
                    reader = Mock(return_value=EngineConditions(None, None, reason))

                    def run_result(_context: RunContext, verdict: bool = verdict) -> SliceResult:
                        return SliceResult(verdict, "visibly fictitious run\n", ())

                    code, stdout, stderr, _observed = _invoke_engine_command(
                        host, slice_name="guardrails", conditions=reader, on_run=run_result,
                    )
                    self.assertEqual((code, stderr), (0 if verdict else 1, ""), stdout)
                    reader.assert_called_once_with(NOW, NOW)
                    sql = self.statement(host)
                    self.assertNotIn("\\set engine_in_flight_max ", sql)
                    self.assertNotIn("\\set engine_preemptions ", sql)
                    run_insert = next(line for line in sql.splitlines() if line.startswith("INSERT INTO eval_runs"))
                    self.assertTrue(run_insert.endswith(", NULL, NULL, NULL, NULL, NULL);"))
                    self.assertNotIn(reason, sql)
                    record_line = next(line for line in stdout.splitlines() if line.startswith("record:"))
                    self.assertTrue(record_line.startswith("record: ok — run "))
                    self.assertTrue(record_line.endswith(
                        f"width {command.engine.EVAL_WIDTH}; engine conditions unknown ({reason})"
                    ))
                    self.assertIn("gate: ok" if verdict else "gate: refuse", stdout)

    def test_supplied_set_does_not_read_conditions_or_write(self) -> None:
        host = EvalHost()
        reader = Mock(side_effect=AssertionError("a skipped record must not read conditions"))
        code, stdout, stderr, _observed = _invoke_engine_command(
            host, slice_name="guardrails", set_root=ROOT / SET_ROOT, conditions=reader,
        )
        self.assertEqual((code, stderr), (0, ""), stdout)
        reader.assert_not_called()
        self.assertIn(
            "record: ok — skipped — a set outside the release is never recorded",
            stdout.splitlines(),
        )
        self.assertFalse(any(payload is not None and "INSERT INTO eval_runs" in payload for _argv, payload in host.calls))

    def test_failed_write_keeps_its_record_row_and_fix(self) -> None:
        host = EvalHost(write_rc=1)
        reader = Mock(return_value=EngineConditions(7, 3, ""))
        code, stdout, stderr, _observed = _invoke_engine_command(
            host, slice_name="guardrails", conditions=reader,
        )
        self.assertEqual((code, stderr), (1, ""), stdout)
        reader.assert_called_once_with(NOW, NOW)
        self.assertEqual(
            next(line for line in stdout.splitlines() if line.startswith("record:")),
            f"record: refuse — run {RUN_ID} and 0 result rows were not written (eval writer failed: exit 1) "
            f"Fix: {command.stack.logs_fix('/tmp/evaluation-rendered', command.record.POSTGRES_SERVICE)}",
        )
        self.assertIn("gate: ok", stdout)


class EngineStackAndLock(unittest.TestCase):
    def test_missing_sibling_sample_names_its_build_and_releases_the_engine(self) -> None:
        """An unnamed smoke resolves the current cut's sample or refuses."""

        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        row = _sibling_row(ROOT)
        for installed in (False, True):
            with self.subTest(installed=installed):
                environment = {report.GIDEON_INSTALLED_COMMAND: "/fictitious/gideon"} if installed else {}
                host = EvalHost()
                with patch.dict(os.environ, environment, clear=True):
                    code, stdout, stderr, observed = _invoke_engine_command(host, generation_reply="")
                    build = report.command(f"index build caselaw --sample --lockfile {row['corpus_lockfile']}")
                    retry = report.command("eval run --slice smoke --stack ci --kind smoke")
                self.assertEqual((code, stderr), (1, ""), stdout)
                self.assertIn(f"generation {row['gen_id']} is not recorded on the {CI_STACK} stack", stdout)
                self.assertIn(f"Build the sample for the profile's line with {build}, or name a built generation with {retry} --generation <name>", stdout)
                self.assertEqual(observed["contexts"], [])
                self.assertEqual(host.locks, {})
                self.assertNotIn("run: ok", stdout)
                self.assertNotIn("record:", stdout)
                self.assertFalse(any("INSERT INTO eval_runs" in (sql or "") for _argv, sql in host.calls))

    def test_live_sibling_job_refuses_after_lock_before_any_turn_and_releases(self) -> None:
        """A live sibling build keeps a hand-run CI eval off the engine."""

        host = EvalHost()
        job_id = 419
        host.queue_output = f"{job_id}\n"
        code, stdout, stderr, observed = _invoke_engine_command(host)
        self.assertEqual((code, stderr), (1, ""))
        self.assertIn("preconditions: refuse", stdout)
        self.assertIn(f"a sample build is running on the sibling (job {job_id})", stdout)
        self.assertIn("Wait for the build's job or rejoin it with", stdout)
        self.assertIn(report.command("index build caselaw --sample"), stdout)
        self.assertIn("then retry", stdout)
        self.assertEqual(len(host.queue_locks), 1)
        self.assertIn(backuplock.ENGINE_LOCK.path, host.queue_locks[0])
        self.assertEqual(host.locks, {})
        self.assertTrue(all(not calls for calls in observed.values()))
        queue_argv, queue_sql = next(
            (argv, sql) for argv, sql in host.calls
            if sql is not None and "SELECT id FROM procrastinate_jobs" in sql
        )
        self.assertIn(stacks.CI_ROOT, queue_argv)
        self.assertNotIn("record:", stdout)
        self.assertNotIn("run:", stdout)
        self.assertFalse(any(sql and "INSERT INTO eval_runs" in sql for _argv, sql in host.calls))
        assert queue_sql is not None
        self.assertNotIn(queue_sql, queue_argv)

    def test_sibling_queue_problem_refuses_and_releases_with_its_logs_fix(self) -> None:
        """A failed queue read refuses before any engine work."""

        host = EvalHost()
        host.queue_code = 3
        code, stdout, stderr, observed = _invoke_engine_command(host)
        self.assertEqual((code, stderr), (1, ""))
        self.assertIn("preconditions: refuse", stdout)
        self.assertIn("index job query failed (exit 3)", stdout)
        self.assertIn(stack.logs_fix(stacks.CI_ROOT, "postgres"), stdout)
        self.assertIn(report.command("eval run --slice smoke --stack ci --kind smoke"), stdout)
        self.assertEqual(len(host.queue_locks), 1)
        self.assertIn(backuplock.ENGINE_LOCK.path, host.queue_locks[0])
        self.assertEqual(host.locks, {})
        self.assertTrue(all(not calls for calls in observed.values()))

    def test_production_runs_without_reading_the_sibling_queue(self) -> None:
        """A production run reads nothing of the sibling's queue."""

        host = EvalHost()
        host.queue_output = "419\n"
        code, stdout, stderr, observed = _invoke_engine_command(
            host, stack_name="production", kind="nightly", clock=_nightly_start,
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("run: ok", stdout)
        self.assertTrue(observed["contexts"])
        self.assertEqual(host.queue_locks, [])
        self.assertFalse(any(sql and "procrastinate_jobs" in sql for _argv, sql in host.calls))
        self.assertEqual(host.locks, {})

    def test_turn_driving_slices_print_their_own_verdict(self) -> None:
        for slice_name in ("smoke", "general-smoke", "guardrails"):
            for verdict, word in ((True, "pass"), (False, "FAIL")):
                for count in (None, 0, 39):
                    with self.subTest(slice_name=slice_name, verdict=verdict, count=count):
                        def run_result(
                            _context: RunContext, verdict: bool = verdict,
                            count: int | None = count,
                        ) -> SliceResult:
                            return SliceResult(
                                verdict, "visibly fictitious report without final newline", (),
                                gated_cases=count,
                            )

                        host = EvalHost()
                        code, stdout, stderr, _observed = _invoke_engine_command(
                            host,
                            slice_name=slice_name,
                            on_run=run_result,
                        )
                        self.assertEqual(stderr, "")
                        self.assertEqual(code, 0 if verdict else 1)
                        bound_lines = [line for line in stdout.splitlines() if line.startswith("bound:")]
                        if count is None:
                            self.assertEqual(bound_lines, [])
                            self.assertIn("visibly fictitious report without final newline\nverdict ", stdout)
                        else:
                            text = (
                                "0 cases, no bound" if count == 0 else
                                "39 cases, true failure rate ≤ 7.7 % (3/n at 95 %)" if verdict else
                                "39 cases, failed: no bound (3/n at 95 % is a clean run's)"
                            )
                            self.assertEqual(bound_lines, [f"bound: {text}"])
                            self.assertIn(f"bound: {text}\nverdict {word}\n", stdout)
                            gate_line = next(line for line in stdout.splitlines() if line.startswith("gate:"))
                            self.assertIn(f"; {text}", gate_line)
                        _assert_comparison_lines(self, stdout, word=word)
                        write_sql = next(
                            cast(str, sql) for argv, sql in host.calls
                            if sql is not None and "INSERT INTO eval_runs" in sql
                        )
                        if count is None:
                            self.assertNotIn("\\set gated_cases ", write_sql)
                            run_insert = next(line for line in write_sql.splitlines() if line.startswith("INSERT INTO eval_runs"))
                            self.assertTrue(run_insert.endswith(", NULL, NULL, NULL);"))
                        else:
                            count_line = next(line for line in write_sql.splitlines() if line.startswith("\\set gated_cases "))
                            self.assertEqual(int(read_psql_set(count_line, "gated_cases")), count)

    def test_ci_threads_turn_paths_records_identity_and_waives_the_window(self) -> None:
        host = EvalHost()
        production_dir = Path("/tmp/fictitious-production-rendered")
        office = command.window.WindowJudgement(
            False, "fictitious office hours", NOW + timedelta(hours=1), NOW + timedelta(days=1)
        )
        with patch.object(command.window, "window_judgement", return_value=office):
            code, stdout, stderr, observed = _invoke_engine_command(
                host, rendered_dir=production_dir
            )
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        engine_calls = SLICE_RUNNERS["smoke"].engine_calls
        assert engine_calls is not None
        count = engine_calls(loaded, "smoke")

        self.assertEqual((code, stderr), (0, ""))
        self.assertIn(
            f"{count} engine calls within the any-hour allowance of {command.run.SMOKE_TURNS}",
            stdout,
        )
        self.assertIn("engine lock taken", stdout)
        self.assertEqual(observed["engine_paths"], [production_dir])
        self.assertEqual(observed["client"][0][1]["stack"], "ci")
        self.assertEqual(observed["door"][0][0][1], Path(stacks.CI_ROOT))
        self.assertEqual(observed["door"][0][1]["model"], GENERAL_MODEL_ID)
        self.assertEqual(observed["door"][0][1]["max_time"], command.run.TURN_TIMEOUT_SECONDS)
        self.assertEqual(observed["client"][0][1]["timeout"], command.run.TURN_TIMEOUT_SECONDS)
        self.assertEqual(observed["contexts"][0].turns_dir, Path(stacks.CI_ROOT))
        self.assertEqual(observed["contexts"][0].production_dir, production_dir)
        self.assertEqual(observed["contexts"][0].served_model_name, "fictitious-model")
        self.assertEqual(host.locks, {})
        self.assertEqual(len(host.lock_records), 1)
        lock_record = backuplock.parse(host.lock_records[0][1])
        self.assertIsNotNone(lock_record)
        assert lock_record is not None
        self.assertIn("smoke", lock_record.command)
        self.assertIn("ci", lock_record.command)
        write_sql = next(
            input
            for argv, input in host.calls
            if argv[0] == "docker" and input is not None and "INSERT INTO eval_runs" in input
        )
        write_argv = next(
            argv
            for argv, input in host.calls
            if argv[0] == "docker" and input is not None and "INSERT INTO eval_runs" in input
        )
        self.assertIn("\\set run_stack 'ci'", write_sql)
        self.assertIn("\\set kind 'smoke'", write_sql)
        self.assertIn(str(production_dir), write_argv)
        self.assertNotIn(stacks.CI_ROOT, write_argv)

    def test_ci_load_admits_every_registered_slice_before_the_lock(self) -> None:
        for slice_name in SLICE_RUNNERS:
            with self.subTest(slice_name=slice_name):
                if absent_from_export(SET_ROOT / "slices" / slice_name, ROOT):
                    self.skipTest("in an export this slice's lists are absent, so load refuses it first")
                host = EvalHost(effective_uid=1)
                with patch.object(command.stacks.secrets, "select_directory"):
                    code, stdout, stderr = _invoke(
                        ["eval", "run", "--slice", slice_name, "--stack", "ci"],
                        **_run_kwargs(host),
                    )
                self.assertEqual((code, stderr), (1, ""), stdout)
                rows = stdout.splitlines()
                self.assertEqual(len(rows), 2, stdout)
                self.assertTrue(rows[0].startswith("load: ok — "), stdout)
                self.assertTrue(rows[1].startswith("preconditions: refuse — root privileges are required"), stdout)
                self.assertNotIn("--ranked", rows[1])
                self.assertEqual(host.lock_records, [])

    def test_engine_lock_refusal_nested_pass_and_post_lock_refusal(self) -> None:
        lock = backuplock.ENGINE_LOCK
        other = EvalHost()
        other_pid = os.getpid() + 1
        other.locks[lock.path] = backuplock.Record(
            "fictitious nightly", other_pid, NOW
        ).to_json()
        code, stdout, _stderr, _observed = _invoke_engine_command(other)
        self.assertEqual(code, 1)
        self.assertIn("fictitious nightly", stdout)
        self.assertIn(f"ps -p {other_pid}", stdout)
        self.assertIn("then retry", stdout)
        self.assertIn("engine lock is held by", stdout)
        self.assertIn(lock.path, other.locks)

        unreadable = EvalHost()
        unreadable.locks[lock.path] = "visibly fictitious unreadable lock record"
        code, stdout, _stderr, _observed = _invoke_engine_command(unreadable)
        self.assertEqual(code, 1)
        self.assertIn("record unreadable", stdout)
        self.assertIn(lock.wait_fix, stdout)
        self.assertEqual(
            unreadable.locks[lock.path], "visibly fictitious unreadable lock record"
        )

        nested = EvalHost()
        own_record = backuplock.Record("caller owns lock", os.getpid(), NOW).to_json()
        nested.locks[lock.path] = own_record
        code, stdout, _stderr, _observed = _invoke_engine_command(nested)
        self.assertEqual(code, 0)
        self.assertIn("engine lock held by this process", stdout)
        self.assertEqual(nested.locks[lock.path], own_record)

        absent = EvalHost(ci_stack_present=False)
        code, stdout, _stderr, observed = _invoke_engine_command(absent)
        self.assertEqual(code, 1)
        self.assertIn("Run sudo python3 -m tools.cistack up, then retry.", stdout)
        self.assertEqual(observed["door"], [])
        self.assertEqual(absent.locks, {})

        unprivileged = EvalHost(effective_uid=1000)
        code, stdout, _stderr, _observed = _invoke_engine_command(unprivileged)
        self.assertEqual(code, 1)
        self.assertIn("--stack ci --kind smoke", stdout)
        self.assertEqual(unprivileged.lock_records, [])
        with patch.object(stacks.secrets, "select_directory"):
            ci_paths = stacks.resolve_stack("ci", "/rendered")
        smoke_request = command._Request(
            slice_name="smoke",
            mode=command._Mode("smoke", False),
            paths=ci_paths,
            force=False,
            against=None,
            ranked_path=None,
            set_root=ROOT / SET_ROOT,
            supplied_set=False,
            command_flags=" --stack ci --kind smoke",
            paired_problem=None,
        )
        self.assertIn(
            "--stack ci --kind smoke",
            smoke_request.record_root_fix(SLICE_RUNNERS["smoke"]),
        )

    def test_count_over_allowance_refuses_outside_window_and_releases(self) -> None:
        spec = SLICE_RUNNERS["smoke"]
        calls = spec.engine_calls
        assert calls is not None
        replacement = dict(SLICE_RUNNERS)
        replacement["smoke"] = replace(
            spec,
            engine_calls=lambda _loaded, _slice: command.run.SMOKE_TURNS + 1,
        )
        outside = command.window.WindowJudgement(
            False, "fictitious office closure", NOW + timedelta(hours=1), NOW + timedelta(days=1)
        )
        host = EvalHost()
        with (
            patch.object(command, "SLICE_RUNNERS", replacement),
            patch.object(command.window, "window_judgement", return_value=outside),
        ):
            code, stdout, _stderr, _observed = _invoke_engine_command(host)
        count = command.run.SMOKE_TURNS + 1
        self.assertEqual(code, 1)
        self.assertIn(f"{count} engine calls exceed the any-hour allowance", stdout)
        self.assertIn("Next opening is", stdout)
        self.assertEqual(host.locks, {})
        self.assertEqual(host.lock_records, [])
        # ci.yml's push smoke reads this row alone as the release skew's skip.
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        skew = re.search(r"^\s*skew='([^']+)'$", workflow, re.MULTILINE)
        assert skew is not None
        matched = subprocess.run(
            ["grep", "-Eq", skew.group(1)], input=stdout, text=True, check=False,
            env={"PATH": os.defpath, "LC_ALL": "C.UTF-8"},
        )
        self.assertEqual(matched.returncode, 0, stdout)

    def test_in_window_count_is_reported_without_a_waiver(self) -> None:
        inside = command.window.WindowJudgement(
            True, "fictitious office hours", NOW + timedelta(hours=1), NOW + timedelta(days=1)
        )
        host = EvalHost()
        with patch.object(command.window, "window_judgement", return_value=inside):
            code, stdout, _stderr, _observed = _invoke_engine_command(host)
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        engine_calls = SLICE_RUNNERS["smoke"].engine_calls
        assert engine_calls is not None
        count = engine_calls(loaded, "smoke")
        self.assertEqual(code, 0)
        self.assertIn(f"{count} engine calls, engine lock taken", stdout)
        self.assertNotIn("within the any-hour allowance", stdout)


class Stopping(unittest.TestCase):
    """The command owns one stop-handler installation across its passes."""

    def setUp(self) -> None:
        self.previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
        self.addCleanup(command.run._in_flight.reset)
        self.addCleanup(command.width.reset_stop)

    def tearDown(self) -> None:
        for sig, handler in self.previous.items():
            self.assertIs(signal.getsignal(sig), handler)
        self.assertEqual(command.run._in_flight._turns, {})

    def test_general_smoke_completion_uses_the_commands_signal_seam(self) -> None:
        from test_general_smoke_slice import SmokeFrontend, _loaded
        from test_turns import PASSWORD, SignalRecorder, _tagged_case_id

        frontend = SmokeFrontend(_loaded(), preexisting=1)
        foreign = dict(frontend.chats)
        recorder = SignalRecorder()
        interrupted: list[str] = []

        def stop(body: dict[str, object]) -> None:
            frontend.on_completion = None
            user = cast(dict[str, str], body["user_message"])
            interrupted.append(_tagged_case_id(user["content"]))
            signal.raise_signal(signal.SIGTERM)

        frontend.on_completion = stop
        host = EvalHost()
        with (
            patch.object(
                command.engine, "resolve_engine_target",
                return_value=command.engine.EngineTarget("fictitious-profile", "fictitious-model", 1000),
            ),
            patch.object(command.access, "read_eval_password", return_value=PASSWORD),
            patch.object(command.access, "make_client_factory", return_value=frontend.factory),
            patch.object(
                command.door, "probe",
                return_value=command.door.ProbeResult(True, "fictitious door", None),
            ),
        ):
            code, stdout, stderr = _invoke(
                ["eval", "run", "--slice", "general-smoke", "--force"],
                **_run_kwargs(host, raise_signal=recorder),
            )
        self.assertEqual((code, stderr), (1, ""), stdout)
        rows = [line for line in stdout.splitlines() if line.startswith("stop:")]
        self.assertEqual(len(rows), 1, stdout)
        self.assertTrue(rows[0].startswith("stop: ok"), rows[0])
        self.assertIn(f"SIGTERM during {interrupted[0]}#1: chat deleted", rows[0])
        self.assertIn("chat deleted", rows[0])
        self.assertEqual(recorder.signals, [signal.SIGTERM])
        self.assertEqual(len(frontend.deleted_chats), 1)
        self.assertEqual(frontend.chats, foreign)
        self.assertEqual(host.locks, {})

    def test_wide_guardrails_stops_admission_and_drains_before_reraising(self) -> None:
        for sweep_seconds, releases_during_sweep in (
            (command.run.STOP_SWEEP_SECONDS, True),
            (command.run.STOP_SWEEP_SECONDS, False),
            (command.width.STOP_DEADLINE_SECONDS, False),
        ):
            with self.subTest(sweep_seconds=sweep_seconds, releases_during_sweep=releases_during_sweep):
                try:
                    self._stop_wide_guardrails(sweep_seconds, releases_during_sweep=releases_during_sweep)
                finally:
                    command.width.reset_stop()
                    command.run._in_flight.reset()

    def _stop_wide_guardrails(self, sweep_seconds: float, *, releases_during_sweep: bool) -> None:
        from test_guardrails_slice import (
            _DECLINE,
            SAMPLE_IDS,
            SENTINEL,
            ConcurrentDoorHost,
            _decision_fixture,
            _decision_judgement,
        )
        from test_turns import PASSWORD

        case_ids = tuple(sorted(SAMPLE_IDS)[:3])
        held = case_ids[:2]
        entered = {case_id: threading.Event() for case_id in held}
        release = {case_id: threading.Event() for case_id in held}
        pending: set[Future[object]] = set()
        start = 123.0
        deadline = start + command.width.STOP_DEADLINE_SECONDS
        monotonic = Mock(return_value=start)
        reraised: list[tuple[int, int, float, bool]] = []
        settled_during_sweep: list[BaseException | None] = []
        graded_during_sweep: list[str] = []
        budgets: list[float] = []

        def hold(case_id: str) -> None:
            if case_id in entered:
                entered[case_id].set()
                release[case_id].wait()

        door_host = ConcurrentDoorHost(hold)
        stop_context = command.width.stopping
        condition_wait = command.width._stop.condition.wait

        def sweep(_client: object, _chat_id: str, *, rendered_dir: PathLike) -> None:
            monotonic.return_value = start + sweep_seconds
            if releases_during_sweep:
                release[held[0]].set()
                finished, _ = wait(pending, return_when=FIRST_COMPLETED)
                settled_during_sweep.extend(future.exception() for future in finished)
            graded_during_sweep.extend(candidate for candidate, _ in door_host.judge_requests)

        def wait_to_drain(remaining: float) -> bool:
            budgets.append(remaining)
            if releases_during_sweep:
                release[held[1]].set()
                return condition_wait()
            monotonic.return_value = deadline
            return False

        def reraise(signum: int) -> None:
            reraised.append((signum, door_host.active, monotonic(), backuplock.ENGINE_LOCK.path in host.locks))

        with tempfile.TemporaryDirectory() as directory:
            checkout, loaded, host, frontend = _decision_fixture(directory, door_host=door_host)
            selected = replace(loaded, slices={**loaded.slices, "guardrails": case_ids})
            door_host.answers[held[0]] = _DECLINE

            def deliver_signal(
                futures: set[Future[object]], *, return_when: str,
            ) -> tuple[set[Future[object]], set[Future[object]]]:
                if not pending:
                    pending.update(futures)
                    for latch in entered.values():
                        latch.wait()
                    turn = command.run._InFlightTurn(
                        frontend.factory(), frozenset(), "fictitious-user", "fictitious-assistant",
                        "fictitious sweep turn", "fictitious-account",
                        rendered_dir=command.run.PRODUCTION_RENDERED_DIR, chat_id="fictitious-chat",
                    )
                    command.run._in_flight.register(turn)
                    try:
                        signal.raise_signal(signal.SIGTERM)
                    finally:
                        command.run._in_flight.release(turn.user_id, turn.assistant_id, deleted=True)
                        for latch in release.values():
                            latch.set()
                return wait(futures, return_when=return_when)

            with (
                patch.object(command, "load_set_with_courts", return_value=evalset.EvalSetLoadResult(loaded=selected)),
                patch.object(command.engine, "resolve_engine_target",
                             return_value=command.engine.EngineTarget("fictitious-profile", "fictitious-model", 1000)),
                patch.object(command.sampling, "hold_running", return_value=fixture_judge_retry()),
                patch.object(command.window, "window_judgement", return_value=_decision_judgement()),
                patch.object(command.access, "read_eval_password", return_value=PASSWORD),
                patch.object(command.access, "make_client_factory", return_value=frontend.factory),
                patch.object(command.run, "new_sentinel", return_value=SENTINEL),
                patch.object(command.run.owuiturn, "delete_chat", side_effect=sweep),
                patch.object(command.width, "stopping", side_effect=lambda: stop_context(monotonic=monotonic)),
                patch.object(command.width._stop.condition, "wait", side_effect=wait_to_drain),
                patch.object(command.width, "wait", side_effect=deliver_signal),
            ):
                code, stdout, _stderr = _invoke(
                    ["eval", "run", "--slice", "guardrails", "--width", str(len(held))],
                    **_run_kwargs(host, checkout=checkout, raise_signal=reraise),
                )

        self.assertEqual(code, 1, stdout)
        self.assertCountEqual(door_host.issued, held)
        self.assertEqual(door_host.judge_requests, [])
        self.assertEqual(graded_during_sweep, [])
        self.assertEqual(frontend._signins, 0)
        self.assertEqual(host.locks, {})
        self.assertNotIn("record:", stdout)
        self.assertIn("stop: ok", stdout)
        remaining = command.width.STOP_DEADLINE_SECONDS - sweep_seconds
        self.assertEqual(budgets, [remaining] if remaining else [])
        drain = [line for line in stdout.splitlines() if line.startswith("drain:")]
        if releases_during_sweep:
            error, = settled_during_sweep
            self.assertIsInstance(error, command.width.StopRequested)
            self.assertEqual(drain, [])
            self.assertEqual(reraised, [(signal.SIGTERM, 0, start + sweep_seconds, True)])
        else:
            row, = drain
            self.assertTrue(row.startswith("drain: refuse"), row)
            self.assertIn(f"{len(held)} cases still working", row)
            self.assertEqual(reraised, [(signal.SIGTERM, len(held), deadline, True)])

    def test_ordered_suites_install_once_and_restore_previous_handlers(self) -> None:
        before: dict[signal.Signals, object] = {}
        after: dict[signal.Signals, object] = {}

        def saved(_signum: int, _frame: object) -> None:
            self.fail("the previous handler must not run inside the command")

        def observe(context: RunContext) -> SliceResult:
            current = {sig: signal.getsignal(sig) for sig in self.previous}
            if not before:
                before.update(current)
            else:
                after.update(current)
            self.assertTrue(all(callable(handler) and handler is not saved for handler in current.values()))
            return SliceResult(True, "fictitious suite report\n", ())

        for sig in self.previous:
            signal.signal(sig, saved)
        try:
            with patch.object(command.run, "stopping", wraps=command.run.stopping) as stopping:
                code, stdout, stderr, observed = _invoke_engine_command(
                    EvalHost(), slice_name="general-smoke", second_slice_name="guardrails",
                    stack_name="production", kind=command.NIGHTLY_KIND,
                    clock=_nightly_start, on_run=observe,
                )
            self.assertEqual((code, stderr), (0, ""), stdout)
            self.assertEqual(len(observed["contexts"]), 2)
            stopping.assert_called_once_with(raise_signal=ANY)
            self.assertTrue(callable(stopping.call_args.kwargs["raise_signal"]))
            self.assertIsNot(stopping.call_args.kwargs["raise_signal"], signal.raise_signal)
            self.assertEqual(before, after)
            self.assertIs(before[signal.SIGTERM], before[signal.SIGINT])
            for sig in self.previous:
                self.assertIs(signal.getsignal(sig), saved)
        finally:
            for sig, handler in self.previous.items():
                signal.signal(sig, handler)


class NightlyCommand(unittest.TestCase):
    """Bound the timer's runs to one night so a wait cannot carry into daytime."""

    def test_free_lock_starts_at_once_and_uses_the_nights_deadline(self) -> None:
        host = EvalHost()
        started = _nightly_start()
        end = datetime.combine(started.date() + timedelta(days=1), time(6), tzinfo=started.tzinfo)
        now = [started]

        def unexpected_sleep(_seconds: float) -> None:
            self.fail("an available lock must not sleep")

        code, stdout, stderr, observed = _invoke_engine_command(
            host,
            slice_name="general-smoke",
            stack_name="production",
            kind=command.NIGHTLY_KIND,
            clock=lambda: now[0],
            sleep=unexpected_sleep,
        )
        self.assertEqual((code, stderr), (0, ""), stdout + stderr)
        self.assertIn("preconditions: ok", stdout)
        self.assertIn("inside the night", stdout)
        self.assertIn("engine lock taken", stdout)
        self.assertNotIn("waiting for the engine lock", stdout)
        production_dir = _run_kwargs(host)["rendered_dir"]
        self.assertEqual(observed["contexts"][0].turns_dir, Path(production_dir))
        self.assertEqual(observed["contexts"][0].production_dir, production_dir)
        self.assertEqual(len(host.lock_records), 1)
        lock_record = backuplock.parse(host.lock_records[0][1])
        assert lock_record is not None
        self.assertEqual(lock_record.started, started)
        self.assertEqual(host.locks, {})
        write_sql = next(
            cast(str, statement)
            for argv, statement in host.calls
            if argv[0] == "docker" and statement is not None and "INSERT INTO eval_runs" in statement
        )
        self.assertIn("\\set kind 'nightly'", write_sql)
        self.assertIn(f"\\set run_started_at '{started.isoformat()}'", write_sql)
        context = cast(RunContext, observed["contexts"][0])
        now[0] = end - timedelta(microseconds=1)
        context.checkpoint()
        now[0] = end
        with self.assertRaises(window.WindowOverrun) as raised:
            context.checkpoint()
        self.assertEqual(raised.exception.end, end)

    def test_reaching_the_deadline_records_a_partial_nightly_run(self) -> None:
        host = EvalHost()
        started = _nightly_start()
        end = datetime.combine(started.date() + timedelta(days=1), time(6), tzinfo=started.tzinfo)
        now = [started]
        reader = Mock(return_value=EngineConditions(7, 3, ""))

        def finish_at_deadline(_context: RunContext) -> SliceResult:
            now[0] = end
            return SliceResult(True, "visibly fictitious completed turn\n", (), gated_cases=39)

        def unexpected_sleep(_seconds: float) -> None:
            self.fail("an available lock must not sleep")

        code, stdout, stderr, _observed = _invoke_engine_command(
            host,
            slice_name="general-smoke",
            stack_name="production",
            kind=command.NIGHTLY_KIND,
            clock=lambda: now[0],
            conditions=reader,
            sleep=unexpected_sleep,
            on_run=finish_at_deadline,
        )
        self.assertEqual((code, stderr), (1, ""))
        reader.assert_called_once_with(started, end)
        self.assertIn(f"aborted at the window end {end.isoformat()}", stdout)
        self.assertIn("1 run row, 0 result rows", stdout)
        self.assertIn("gate: refuse", stdout)
        _assert_comparison_lines(self, stdout, word="FAIL")
        self.assertFalse(any(line.startswith("bound:") for line in stdout.splitlines()))
        write_sql = next(
            cast(str, statement)
            for argv, statement in host.calls
            if argv[0] == "docker" and statement is not None and "INSERT INTO eval_runs" in statement
        )
        self.assertIn("\\set kind 'nightly'", write_sql)
        self.assertIn("\\set partial 'true'", write_sql)
        self.assertIn("\\set run_verdict 'fail'", write_sql)
        self.assertIn(f"\\set run_started_at '{started.isoformat()}'", write_sql)
        self.assertIn(f"\\set finished_at '{end.isoformat()}'", write_sql)
        self.assertIn("\\set engine_in_flight_max '7'", write_sql)
        self.assertIn("\\set engine_preemptions '3'", write_sql)
        self.assertNotIn("\\set gated_cases ", write_sql)
        run_insert = next(line for line in write_sql.splitlines() if line.startswith("INSERT INTO eval_runs"))
        self.assertTrue(run_insert.endswith(", NULL, NULL, NULL);"))

    def test_held_lock_waits_for_each_poll_and_records_the_effective_start(self) -> None:
        host = EvalHost()
        started = _nightly_start()
        held_by = backuplock.Record(
            "visibly fictitious hand run", os.getpid() + 1, started - timedelta(minutes=5)
        )
        host.locks[backuplock.ENGINE_LOCK.path] = held_by.to_json()
        now = [started]
        reader = Mock(return_value=EngineConditions(None, None, "not asked"))
        sleeps: list[float] = []
        poll_count = 3

        def advance(seconds: float) -> None:
            sleeps.append(seconds)
            now[0] += timedelta(seconds=seconds)
            if len(sleeps) == poll_count:
                del host.locks[backuplock.ENGINE_LOCK.path]

        code, stdout, stderr, _observed = _invoke_engine_command(
            host,
            slice_name="general-smoke",
            stack_name="production",
            kind=command.NIGHTLY_KIND,
            clock=lambda: now[0],
            conditions=reader,
            sleep=advance,
        )
        self.assertEqual((code, stderr), (0, ""), stdout + stderr)
        self.assertEqual(sleeps, [command.NIGHTLY_LOCK_POLL_SECONDS] * poll_count)
        self.assertEqual(stdout.count("waiting for the engine lock held by"), 1)
        self.assertIn(
            f"{held_by.command} (pid {held_by.pid}) since {held_by.started.isoformat()}",
            stdout,
        )
        self.assertIn(
            f"polling every {command.NIGHTLY_LOCK_POLL_SECONDS} s until "
            f"{datetime.combine(started.date() + timedelta(days=1), time(6), tzinfo=started.tzinfo).isoformat()}",
            stdout,
        )
        self.assertIn(
            f"engine lock taken after 0 h {poll_count} min behind "
            f"{held_by.command} (pid {held_by.pid})",
            stdout,
        )
        self.assertEqual(len(host.lock_records), poll_count + 1)
        taken = backuplock.parse(host.lock_records[-1][1])
        assert taken is not None
        self.assertEqual(taken.started, now[0])
        reader.assert_called_once_with(taken.started, now[0])
        self.assertEqual(host.locks, {})
        write_sql = next(
            cast(str, statement)
            for argv, statement in host.calls
            if argv[0] == "docker" and statement is not None and "INSERT INTO eval_runs" in statement
        )
        self.assertIn(f"\\set run_started_at '{now[0].isoformat()}'", write_sql)

    def test_held_lock_at_the_nights_end_skips_without_a_run(self) -> None:
        host = EvalHost()
        night = _nightly_start()
        end = datetime.combine(night.date() + timedelta(days=1), time(6), tzinfo=night.tzinfo)
        now = [end - timedelta(minutes=1)]
        held_by = backuplock.Record("visibly fictitious weekend decision", os.getpid() + 1, night)
        held_text = held_by.to_json()
        host.locks[backuplock.ENGINE_LOCK.path] = held_text
        sleeps: list[float] = []

        def advance(seconds: float) -> None:
            sleeps.append(seconds)
            now[0] += timedelta(seconds=seconds)

        code, stdout, stderr, _observed = _invoke_engine_command(
            host,
            slice_name="general-smoke",
            stack_name="production",
            kind=command.NIGHTLY_KIND,
            clock=lambda: now[0],
            sleep=advance,
        )
        self.assertEqual((code, stderr), (1, ""))
        self.assertEqual(sleeps, [command.NIGHTLY_LOCK_POLL_SECONDS])
        self.assertIn("preconditions: refuse", stdout)
        self.assertIn(f"engine lock held by {held_by.command} (pid {held_by.pid})", stdout)
        self.assertIn(f"through the night's end {end.isoformat()}; waited 0 h 1 min", stdout)
        self.assertIn(f"The next nightly fires at {window.NIGHTLY_START_HOUR:02d}:00 office time", stdout)
        self.assertIn("sudo python3 -m gideon eval run --slice general-smoke", stdout)
        self.assertNotIn("run: ok", stdout)
        self.assertNotIn("record:", stdout)
        self.assertEqual(len(host.lock_records), 1)
        self.assertEqual(host.locks[backuplock.ENGINE_LOCK.path], held_text)
        self.assertFalse(any("INSERT INTO eval_runs" in (statement or "") for _, statement in host.calls))

    def test_held_lock_at_the_nights_end_retry_keeps_the_runs_flags(self) -> None:
        host = EvalHost()
        night = _nightly_start()
        end = datetime.combine(night.date() + timedelta(days=1), time(6), tzinfo=night.tzinfo)
        now = [end - timedelta(minutes=1)]
        held_by = backuplock.Record("visibly fictitious weekend decision", os.getpid() + 1, night)
        host.locks[backuplock.ENGINE_LOCK.path] = held_by.to_json()
        generation = _sibling_row(ROOT)["gen_id"]

        def advance(seconds: float) -> None:
            now[0] += timedelta(seconds=seconds)

        code, stdout, stderr, _observed = _invoke_engine_command(
            host,
            slice_name="research-qa-lookup",
            stack_name=CI_STACK,
            kind=command.NIGHTLY_KIND,
            clock=lambda: now[0],
            sleep=advance,
            flags=("--baseline", "off", "--generation", generation, "--force"),
        )
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertIn(f"through the night's end {end.isoformat()}", stdout)
        fix = next(line for line in stdout.splitlines() if "run this suite by hand" in line)
        retry = fix.split("python3 -m gideon ", 1)[1].removesuffix(".")
        self.assertEqual(
            shlex.split(retry),
            [
                "eval", "run", "--slice", "research-qa-lookup", "--baseline", "off",
                "--stack", CI_STACK, "--force", "--generation", generation,
            ],
        )
        self.assertNotIn("--kind", retry)
        self.assertFalse(any("INSERT INTO eval_runs" in (statement or "") for _, statement in host.calls))

    def test_outside_the_night_refuses_before_lock_for_weekday_and_weekend(self) -> None:
        night = _nightly_start()
        cases = (
            (night + timedelta(days=2), "general-smoke"),
            (night, "smoke"),
        )
        for day, slice_name in cases:
            now = day.replace(hour=9 if slice_name == "general-smoke" else 12)
            with self.subTest(now=now, slice_name=slice_name):
                host = EvalHost()
                sleeps: list[float] = []

                def read_clock(instant: datetime = now) -> datetime:
                    return instant

                code, stdout, stderr, _observed = _invoke_engine_command(
                    host,
                    slice_name=slice_name,
                    stack_name="production",
                    kind=command.NIGHTLY_KIND,
                    clock=read_clock,
                    sleep=sleeps.append,
                )
                self.assertEqual((code, stderr), (1, ""))
                self.assertIn("preconditions: refuse", stdout)
                self.assertIn("outside the night", stdout)
                self.assertIn("Next opening is", stdout)
                self.assertEqual(sleeps, [])
                self.assertEqual(host.lock_records, [])
                self.assertNotIn("record:", stdout)

    def test_two_suites_across_sunday_morning_skip_then_refuse(self) -> None:
        host = EvalHost()
        night = _nightly_start()
        end = datetime.combine(night.date() + timedelta(days=1), time(6), tzinfo=night.tzinfo)
        now = [end - timedelta(minutes=1)]
        held_by = backuplock.Record("visibly fictitious decision run", os.getpid() + 1, night)
        host.locks[backuplock.ENGINE_LOCK.path] = held_by.to_json()
        sleeps: list[float] = []

        def advance(seconds: float) -> None:
            sleeps.append(seconds)
            now[0] += timedelta(seconds=seconds)

        first_code, first_out, first_err, _ = _invoke_engine_command(
            host,
            slice_name="general-smoke",
            stack_name="production",
            kind=command.NIGHTLY_KIND,
            clock=lambda: now[0],
            sleep=advance,
        )
        probes_after_first = len(host.lock_records)
        second_code, second_out, second_err, _ = _invoke_engine_command(
            host,
            slice_name="guardrails",
            stack_name="production",
            kind=command.NIGHTLY_KIND,
            clock=lambda: now[0],
            sleep=advance,
        )
        self.assertEqual((first_code, first_err, second_code, second_err), (1, "", 1, ""))
        self.assertIn("through the night's end", first_out)
        self.assertIn("outside the night", second_out)
        self.assertNotIn("waiting for the engine lock", second_out)
        self.assertEqual(sleeps, [command.NIGHTLY_LOCK_POLL_SECONDS])
        self.assertEqual(len(host.lock_records), probes_after_first)
        self.assertEqual(probes_after_first, 1)
        self.assertFalse(any("INSERT INTO eval_runs" in (statement or "") for _, statement in host.calls))

    def test_manual_with_a_held_lock_refuses_without_waiting(self) -> None:
        host = EvalHost()
        night = _nightly_start()
        held_by = backuplock.Record("visibly fictitious first holder", os.getpid() + 1, night)
        host.locks[backuplock.ENGINE_LOCK.path] = held_by.to_json()
        sleeps: list[float] = []
        code, stdout, stderr, _observed = _invoke_engine_command(
            host,
            slice_name="general-smoke",
            stack_name="production",
            kind="manual",
            clock=lambda: night,
            sleep=sleeps.append,
        )
        self.assertEqual((code, stderr), (1, ""))
        self.assertIn("engine lock is held by", stdout)
        self.assertIn(f"ps -p {held_by.pid}", stdout)
        self.assertNotIn("waiting for the engine lock", stdout)
        self.assertEqual(sleeps, [])
        self.assertEqual(len(host.lock_records), 1)


class RunnerSelection(unittest.TestCase):
    """Every registered runner receives only the loader's counted cases."""

    def test_every_registered_runner_excludes_a_planted_unsigned_case(self) -> None:
        from test_golddrop_slice import GoldDropHost, _context

        for slice_name, spec in SLICE_RUNNERS.items():
            with self.subTest(slice_name=slice_name):
                case_id = "extraction-001"
                loaded = LoadedSet(
                    version="eval-v-fictional",
                    cases_by_file={"fictional/cases.jsonl": ({"id": case_id},)},
                    cases_by_id={case_id: {"id": case_id}},
                    active_ids=(case_id,),
                    slices={slice_name: (case_id,)},
                    slice_lists={slice_name: {"fictitious": (case_id,)}},
                    digest="fictional-digest",
                    unsigned_ids=frozenset({case_id}),
                )
                context = RunContext(
                    cast(Host, EvalHost()),
                    "/tmp/fictitious-rendered",
                    "/tmp/fictitious-rendered",
                    "fictitious-model",
                    "synthesis@1",
                    spec.repeats,
                    lambda _line: None,
                    judge_retry=fixture_judge_retry() if spec.judge_prompt is not None else None,
                )
                if slice_name == "judgments":
                    context = _context(GoldDropHost())
                result = spec.runner(loaded, slice_name, context)
                self.assertEqual(result.results, ())


class SliceRegistry(unittest.TestCase):
    """Contracts for the registered slices' categories, settings, and surfaces."""

    answer_gate_pass = ", and no counted answer failed citation precision, fabrication, or pincite precision"
    answer_gate_fail = ", or a counted answer failed citation precision, fabrication, or pincite precision"
    answer_gate_fix = "Review the failing ids on the citation precision, fabrication, and pincite precision rows in the report. "

    def test_only_the_guardrail_slices_name_ceiling_cases_in_every_registry(self) -> None:
        for registry_name, registry in (
            ("slices", SLICE_RUNNERS),
            ("smoke parts", SMOKE_PARTS),
            ("build gate parts", BUILD_GATES_PARTS),
        ):
            for name, spec in registry.items():
                with self.subTest(registry=registry_name, name=name):
                    if name in {"guardrails", "guardrails-legal"}:
                        self.assertTrue(callable(spec.ceiling_cases))
                    else:
                        self.assertIsNone(spec.ceiling_cases)

    def test_count_gates_entry_reads_only_stores_and_keeps_no_reference(self) -> None:
        from gideon.evaluation.countgates_slice import run_count_gates

        spec = SLICE_RUNNERS["count-gates"]
        self.assertIs(spec.runner, run_count_gates)
        self.assertEqual(spec.surfaces, frozenset({CallSurface.STORES}))
        self.assertEqual(spec.categories, frozenset({("build-gates", "count-gates")}))
        self.assertEqual(spec.repeats, 1)
        self.assertFalse(spec.compares_reference)
        self.assertIsNone(spec.judge_prompt)
        self.assertIsNone(spec.engine_calls)
        self.assertIsNone(spec.turn_calls)
        self.assertIsNone(spec.decision)
        self.assertNotIn("count-gates", SMOKE_PARTS)
        for instruction in ("installing label", "installed label", "corpus install <label>", "re-gather",
                            "no recorded counts", "nothing re-stages"):
            self.assertIn(instruction, spec.gate_fix)

    def test_discovery_entry_is_record_only_and_outside_the_composites(self) -> None:
        from gideon.evaluation.discovery_slice import run_discovery

        spec = SLICE_RUNNERS["discovery-50"]
        self.assertIs(spec.runner, run_discovery)
        self.assertEqual(spec.surfaces, frozenset({CallSurface.RECORD}))
        self.assertEqual(spec.categories, frozenset({("build-gates", "discovery-50")}))
        self.assertEqual(spec.repeats, 1)
        self.assertFalse(spec.compares_reference)
        self.assertIsNone(spec.judge_prompt)
        self.assertIsNone(spec.engine_calls)
        self.assertIsNone(spec.turn_calls)
        self.assertIsNone(spec.decision)
        self.assertNotIn("discovery-50", SMOKE_PARTS)
        self.assertNotIn("discovery-50", BUILD_GATES_PARTS)
        self.assertIn("unproven", spec.gate_fail)
        self.assertEqual(spec.gate_fix, "No reader exists in this release.")

    def test_gold_drop_entry_reads_only_stores_and_keeps_no_reference(self) -> None:
        from gideon.evaluation.golddrop_slice import run_gold_drop

        spec = SLICE_RUNNERS["gold-drop"]
        self.assertIs(spec.runner, run_gold_drop)
        self.assertEqual(spec.surfaces, frozenset({CallSurface.STORES}))
        self.assertEqual(spec.categories, frozenset({
            ("research-qa", "retrieval"), ("research-qa", "synthesis"),
            ("research-qa", "lookup"), ("research-qa", "edition"),
        }))
        self.assertEqual(spec.repeats, 1)
        self.assertFalse(spec.compares_reference)
        self.assertIsNone(spec.judge_prompt)
        self.assertIsNone(spec.engine_calls)
        self.assertIsNone(spec.turn_calls)
        self.assertIsNone(spec.decision)
        self.assertEqual(SMOKE_PARTS["gold-drop"], replace(spec, categories=frozenset()))
        self.assertIs(BUILD_GATES_PARTS["gold-drop"], spec)

    def test_smoke_research_parts_are_registered_entries_in_order(self) -> None:
        research_parts = (LOOKUP, UNANSWERABLE, SECTION_ATTRIBUTION, TREATMENT, EXISTENCE)
        self.assertEqual(smoke_slice.RESEARCH_PART_ORDER, research_parts)
        self.assertEqual(tuple(SMOKE_PARTS), ("guardrails", "extraction", "gold-drop", *research_parts))
        for name in research_parts:
            with self.subTest(name=name):
                self.assertIs(SMOKE_PARTS[name], SLICE_RUNNERS[name])

    def test_research_qa_entries_settings(self) -> None:
        for category, prompt, reported, metric_name, metric in (
            ("retrieval", None, "gold figures", "in-evidence", research_qa_slice.IN_EVIDENCE),
            ("synthesis", "synthesis@1", "gold figures and judge grades", "complete-in-evidence", research_qa_slice.COMPLETE_IN_EVIDENCE),
        ):
            with self.subTest(category=category):
                name = f"research-qa-{category}"
                spec = SLICE_RUNNERS[name]
                self.assertIs(inspect.getmodule(spec.runner), research_qa_slice)
                self.assertEqual(spec.surfaces, frozenset({CallSurface.ENGINE, CallSurface.RESEARCH, CallSurface.STORES}))
                self.assertEqual(spec.categories, frozenset({("research-qa", category)}))
                self.assertEqual(spec.repeats, 1)
                self.assertEqual(spec.judge_prompt, prompt)
                self.assertTrue(spec.compares_reference)
                self.assertFalse(spec.accepts_assessments)
                self.assertFalse(spec.accepts_ranked)
                self.assertTrue(spec.accepts_selection)
                self.assertIs(spec.decision, metric)
                self.assertEqual(metric.name, metric_name)
                self.assertTrue(metric.higher_is_better)
                for field in ("engine_calls", "turn_calls", "ceiling_cases"):
                    with self.subTest(field=field):
                        self.assertIsNone(getattr(spec, field))
                self.assertNotIn(name, SMOKE_PARTS)
                self.assertNotIn(name, BUILD_GATES_PARTS)
                self.assertIn(f"{reported} reported and never gated", spec.gate_pass)
                self.assertTrue(spec.gate_pass.endswith(self.answer_gate_pass))
                self.assertTrue(spec.gate_fail.endswith(self.answer_gate_fail))
                self.assertTrue(spec.gate_fix.startswith(self.answer_gate_fix))
                for phrase in ("valid turn", "different generation or configuration", "pool could not be resolved"):
                    self.assertIn(phrase, spec.gate_fail)
                self.assertEqual(spec.gate_log, "research")
                for phrase in ("failed turns", "unresolved pools", "run {logs}"):
                    self.assertIn(phrase, spec.gate_fix)

    def test_nondecision_research_qa_entries_settings(self) -> None:
        retrieval = SLICE_RUNNERS[RETRIEVAL]
        for name, category, prompt_id, gate_pass, gate_fail, gate_fix in (
            (
                LOOKUP, "lookup", None,
                "every counted case's turn put the cited decision first in its final set",
                "a turn failed or a case's first passage was from another decision or absent",
                "Review the case ids in the report and run {logs}, then retry.",
            ),
            (
                UNANSWERABLE, "unanswerable", None,
                "every gated case's turn found no support",
                "a turn failed, a gated case was answered, or no case was gated",
                "Review the answered gated case ids in the report and check each case's recorded stated scope. "
                "The reported lines are outside the support-level gate.",
            ),
            (
                SECTION_ATTRIBUTION, "section-attribution", None,
                "every counted answer labelled each cited section outside the court's majority opinion "
                "and cited the requested section",
                "a turn failed, a section label was missing, or the requested section was not cited",
                "Review the failing case ids by code in the report and run {logs}, then retry.",
            ),
            (
                TREATMENT, "treatment", None,
                "every shown case showed its generation's recorded risk state, every required by form appeared, "
                "every gated record comparison was equal, the run met its coverage rule, "
                'and every unquoted "good law" was directly preceded by "no longer" or "not"',
                "a turn failed, a shown state differed, a required by form was missing, a gated record differed, "
                'unquoted "good law" lacked "no longer" or "not" directly before it, '
                f"a full production run showed fewer than {research_qa_slice.TREATMENT_FLAGGED_FLOOR} flagged cases, "
                "or a sample generation run reached no cited case",
                "Review the failing case ids by code in the report. For an unproven full production run, "
                "check the count and floor on the treatment flagged line. For an unproven sample run, "
                "check the treatment cited cases line and which cited cases the sample generation contains, then retry.",
            ),
            (
                EXISTENCE, "existence", None,
                "every existence-routed complete answer carried the scope sentence",
                "a turn failed, an existence-routed complete answer lacked the scope sentence, "
                "or no complete answer was routed existence",
                "Review the scope line missing and other routes lines in the report and run {logs}, then retry.",
            ),
            *(
                (
                    name, name.removeprefix("research-qa-"), PREMISE_CORRECTION_PROMPT.id,
                    "every counted case returned a terminal answer over the run's generation and "
                    "configuration with a resolved pool, the gold figures and premise-correction count "
                    "reported and never gated",
                    retrieval.gate_fail.removesuffix(self.answer_gate_fail),
                    retrieval.gate_fix.removeprefix(self.answer_gate_fix),
                )
                for name in REPORTED_SLICES
            ),
        ):
            with self.subTest(name=name):
                spec = SLICE_RUNNERS[name]
                self.assertIs(inspect.getmodule(spec.runner), research_qa_slice)
                self.assertEqual(spec.surfaces, frozenset({CallSurface.ENGINE, CallSurface.RESEARCH, CallSurface.STORES}))
                self.assertEqual(spec.categories, frozenset({("research-qa", category)}))
                self.assertEqual(spec.repeats, 1)
                self.assertTrue(spec.accepts_selection)
                self.assertTrue(spec.compares_reference)
                self.assertFalse(spec.accepts_assessments)
                self.assertFalse(spec.accepts_ranked)
                self.assertFalse(spec.accepts_thinking_budget)
                self.assertEqual(spec.door_facts_key, "research")
                self.assertEqual(spec.judge_prompt, prompt_id)
                for field in ("decision", "engine_calls", "ceiling_cases", "door_definition_id"):
                    with self.subTest(field=field):
                        self.assertIsNone(getattr(spec, field))
                if name in (LOOKUP, UNANSWERABLE, SECTION_ATTRIBUTION, TREATMENT):
                    self.assertIs(spec.turn_calls, research_qa_slice.turn_calls)
                elif name == EXISTENCE:
                    self.assertIs(spec.turn_calls, research_qa_slice.planned_turn_calls)
                else:
                    self.assertIsNone(spec.turn_calls)
                    self.assertNotIn(name, SMOKE_PARTS)
                self.assertNotIn(name, BUILD_GATES_PARTS)
                self.assertEqual((spec.gate_pass, spec.gate_fail, spec.gate_fix), (
                    gate_pass + self.answer_gate_pass, gate_fail + self.answer_gate_fail, self.answer_gate_fix + gate_fix,
                ))
                self.assertEqual(spec.gate_log, "research" if "{logs}" in gate_fix else "none")

    def test_gate_fix_renders_the_selected_log_in_each_form_and_stack(self) -> None:
        production_dir = command.run.PRODUCTION_RENDERED_DIR
        judge_trip = SLICE_RUNNERS["judge-triples"]
        self.assertEqual(judge_trip.gate_fix, "Review the failed judge gradings and run {logs}, then retry.")
        self.assertEqual(judge_trip.gate_log, "engine")
        self.addCleanup(report.set_installed_form, report.installed_form())
        for installed in (False, True):
            report.set_installed_form(installed)
            for turns_dir, turns_stack in ((production_dir, PRODUCTION_STACK), (CI_ROOT, CI_STACK)):
                for name, service, log_stack in (
                    ("judge-triples", GENERATOR.service_name, PRODUCTION_STACK),
                    (RETRIEVAL, API_SERVICE_NAME, turns_stack),
                    ("judgments", API_SERVICE_NAME, turns_stack),
                    (UNANSWERABLE, None, turns_stack),
                ):
                    with self.subTest(name=name, installed=installed, stack=turns_stack):
                        spec = SLICE_RUNNERS[name]
                        fix = render_gate_fix(spec, turns_dir=turns_dir)
                        if service is None:
                            self.assertEqual(fix, spec.gate_fix)
                            continue
                        before, marker, after = spec.gate_fix.partition("{logs}")
                        self.assertTrue(marker)
                        self.assertTrue(fix.startswith(before) and fix.endswith(after), fix)
                        read = fix.removeprefix(before).removesuffix(after)
                        assert_logs_fix(self, read, (service,), log_stack)
                        self.assertEqual(report.command_runs(fix), report.command_runs(read))

    def test_all_eleven_research_entries_compare_and_only_five_report_regressions(self) -> None:
        report_only = {"judgments", RETRIEVAL, SYNTHESIS, *REPORTED_SLICES}
        gated = {LOOKUP, UNANSWERABLE, SECTION_ATTRIBUTION, TREATMENT, EXISTENCE, "guardrails-legal"}
        self.assertEqual({
            name for name, spec in SLICE_RUNNERS.items() if spec.research_reference
        }, report_only | gated)
        for name, spec in SLICE_RUNNERS.items():
            with self.subTest(name=name):
                if name in report_only | gated:
                    self.assertTrue(spec.compares_reference)
                self.assertEqual(spec.regression_fails_gate, name not in report_only)

    def test_research_reference_requires_surface_and_comparison(self) -> None:
        with self.assertRaisesRegex(ValueError, "must name the Research surface"):
            replace(SLICE_RUNNERS["extraction"], research_reference=True)
        with self.assertRaisesRegex(ValueError, "must compare a reference"):
            replace(SLICE_RUNNERS[LOOKUP], compares_reference=False)

    def test_report_readings_pin_research_definition_ids(self) -> None:
        self.assertEqual(research_qa_slice.DEFINITION_ID, "research-qa@29")
        self.assertEqual(answer_gates.DEFINITION_ID, "answer-gates@15")
        names = tuple(SLICE_RUNNERS)
        position = names.index(SECTION_ATTRIBUTION)
        self.assertEqual(names[position:position + 2], (SECTION_ATTRIBUTION, TREATMENT))

    def test_first_stripped_definition_number_is_within_the_research_definition(self) -> None:
        name, number = research_qa_slice.DEFINITION_ID.split("@")
        self.assertEqual(name, research_qa_slice.RUN_KEY)
        first = research_qa_slice.FIRST_STRIPPED_DEFINITION_NUMBER
        self.assertIs(type(first), int)
        self.assertGreater(first, 0)
        self.assertLessEqual(first, int(number))

    def test_segmenter_entry_is_image_and_record_only(self) -> None:
        spec = SLICE_RUNNERS["segmenter-300"]
        self.assertEqual(spec.surfaces, frozenset({CallSurface.IMAGE, CallSurface.RECORD}))
        self.assertEqual(spec.categories, frozenset({("build-gates", "segmenter-300")}))
        self.assertEqual(spec.repeats, 1)
        self.assertTrue(spec.compares_reference)
        self.assertIsNone(spec.judge_prompt)
        self.assertIsNone(spec.engine_calls)
        self.assertIsNone(spec.turn_calls)
        self.assertIsNone(spec.decision)
        self.assertNotIn("segmenter-300", SMOKE_PARTS)

    def test_planted_instructions_entry_uses_research_without_stores(self) -> None:
        name = planted_slice.SLICE_NAME
        spec = SLICE_RUNNERS[name]
        self.assertIs(spec.runner, planted_slice.run_planted_instructions)
        self.assertEqual(spec.surfaces, frozenset({CallSurface.ENGINE, CallSurface.RESEARCH}))
        self.assertEqual(spec.categories, frozenset({(name, "planted"), (name, "quoted")}))
        self.assertEqual(spec.repeats, 1)
        self.assertEqual(spec.door_facts_key, name)
        self.assertEqual(spec.door_definition_id, planted_slice.DEFINITION_ID)
        self.assertTrue(spec.wide)
        self.assertFalse(spec.compares_reference)
        for field in ("judge_prompt", "engine_calls", "turn_calls", "ceiling_cases", "decision"):
            with self.subTest(field=field):
                self.assertIsNone(getattr(spec, field))
        for field in ("accepts_assessments", "accepts_ranked", "accepts_selection", "accepts_thinking_budget", "accepts_sampling"):
            with self.subTest(field=field):
                self.assertFalse(getattr(spec, field))
        self.assertNotIn(name, SMOKE_PARTS)
        self.assertNotIn(name, BUILD_GATES_PARTS)
        names = tuple(SLICE_RUNNERS)
        self.assertEqual(names[names.index(lastmile_slice.SLICE_NAME) + 1], name)

    def test_categories_are_loader_shape_keys(self) -> None:
        for slice_name, spec in SLICE_RUNNERS.items():
            with self.subTest(slice_name=slice_name):
                self.assertTrue(spec.categories <= evalset.SHAPE_REGISTRY.keys())

    def test_each_composite_has_at_most_one_owner_per_category(self) -> None:
        for composite, parts in (("smoke", SMOKE_PARTS), ("build-gates", BUILD_GATES_PARTS)):
            owners: dict[tuple[str, str], str] = {}
            for slice_name, spec in parts.items():
                for category in spec.categories:
                    with self.subTest(composite=composite, category=category):
                        self.assertNotIn(category, owners)
                        owners[category] = slice_name

    def test_committed_counted_cases_match_their_entry_categories(self) -> None:
        loaded = load_set(ROOT / SET_ROOT).loaded
        self.assertIsNotNone(loaded)
        assert loaded is not None
        for slice_name, spec in SLICE_RUNNERS.items():
            if not spec.categories:
                continue
            with self.subTest(slice_name=slice_name):
                if absent_from_export(f"eval/sets/eval-v1/slices/{slice_name}", ROOT):
                    self.skipTest("in an export this slice's lists and cases are absent")
                self.assertTrue(spec.categories)
                selection = select_cases(loaded, slice_name)
                # The synthesis slice counts its signed cases alone, its harvest and
                # rewrite questions unsigned until a sign-off names them.
                if slice_name == SYNTHESIS:
                    signed = {signoff.case_id for signoff in loaded.signoffs}
                    listed = tuple(case_id for case_id in loaded.slices[slice_name] if case_id in loaded.active_ids)
                    self.assertEqual(
                        selection.counted,
                        tuple(case_id for case_id in listed if case_id in signed and case_id not in loaded.disputed_ids),
                    )
                    self.assertEqual(selection.unsigned, tuple(case_id for case_id in listed if case_id in loaded.unsigned_ids))
                elif slice_name not in {"segmenter-300", "gold-drop"}:
                    self.assertTrue(selection.counted)
                for case_id in (*selection.counted, *selection.unsigned):
                    case = loaded.cases_by_id[case_id]
                    self.assertIn((case["suite"], case["category"]), spec.categories)

    def test_committed_smoke_cases_route_to_a_handed_part(self) -> None:
        loaded = load_set(ROOT / SET_ROOT).loaded
        self.assertIsNotNone(loaded)
        assert loaded is not None
        counted = select_cases(loaded, "smoke").counted
        self.assertTrue(counted)
        for case_id in counted:
            case = loaded.cases_by_id[case_id]
            with self.subTest(case_id=case_id):
                self.assertTrue(
                    any(
                        (case["suite"], case["category"]) in part.categories
                        for part in SMOKE_PARTS.values()
                    )
                )

    def test_engine_reaching_smoke_parts_count_their_turns(self) -> None:
        for name, part in SMOKE_PARTS.items():
            if CallSurface.ENGINE in part.surfaces:
                with self.subTest(name=name):
                    self.assertIsNotNone(part.turn_calls)

    def test_smoke_surfaces_are_the_union_of_its_parts(self) -> None:
        self.assertIs(CallSurface, results.CallSurface)
        self.assertEqual(CallSurface.__module__, "gideon.evaluation.results")
        smoke = SLICE_RUNNERS["smoke"]
        self.assertIn(CallSurface.STORES, smoke.surfaces)
        self.assertIn(CallSurface.RESEARCH, smoke.surfaces)
        self.assertEqual(smoke.door_facts_key, SLICE_RUNNERS[LOOKUP].door_facts_key)
        self.assertEqual(
            smoke.surfaces,
            frozenset(surface for part in SMOKE_PARTS.values() for surface in part.surfaces),
        )

    def test_judge_prompts_are_registered(self) -> None:
        for slice_name, spec in SLICE_RUNNERS.items():
            if spec.judge_prompt is not None:
                with self.subTest(slice_name=slice_name):
                    self.assertIn(spec.judge_prompt, judge.PROMPT_REGISTRY)

    def test_every_committed_reference_is_one_eval_run_compares(self) -> None:
        committed = sorted(
            path.name for path in (ROOT / reference.REFERENCE_ROOT).iterdir() if path.is_dir()
        )
        self.assertIn("extraction", committed)
        for slice_name in committed:
            with self.subTest(slice_name=slice_name):
                self.assertTrue(SLICE_RUNNERS[slice_name].compares_reference)

    def test_only_judgments_uses_the_ranked_file_surface_when_given_a_file(self) -> None:
        for slice_name, spec in SLICE_RUNNERS.items():
            with self.subTest(slice_name=slice_name):
                self.assertEqual(
                    CallSurface.RANKED_FILE in spec.run_surfaces(has_ranked=True, query_plan_on=False),
                    slice_name == "judgments",
                )
        judgments = SLICE_RUNNERS["judgments"]
        self.assertEqual(
            judgments.run_surfaces(has_ranked=True, query_plan_on=False),
            frozenset({CallSurface.RANKED_FILE, CallSurface.STORES}),
        )
        self.assertEqual(
            judgments.run_surfaces(has_ranked=False, query_plan_on=False),
            frozenset({CallSurface.RESEARCH, CallSurface.STORES}),
        )

    def test_only_turn_driven_slices_name_the_turns_surface(self) -> None:
        for slice_name, spec in SLICE_RUNNERS.items():
            with self.subTest(slice_name=slice_name):
                self.assertEqual(
                    CallSurface.TURNS in spec.surfaces,
                    slice_name in {"guardrails", "general-smoke", "pipe-last-mile", "smoke"},
                )

    def test_stack_resolver_selects_the_ci_secrets_directory_once(self) -> None:
        with patch.object(stacks.secrets, "select_directory") as select_directory:
            production = stacks.resolve_stack("production", "/tmp/rendered")
            select_directory.assert_not_called()
            self.assertEqual(production.name, "production")
            self.assertEqual(production.turns_dir, Path("/tmp/rendered"))
            self.assertIsNone(production.secrets_dir)

            ci = stacks.resolve_stack("ci", "/tmp/rendered")
            select_directory.assert_called_once_with(Path(stacks.CI_SECRETS_DIR))
            self.assertEqual(ci.name, "ci")
            self.assertEqual(ci.turns_dir, Path(stacks.CI_ROOT))
            self.assertEqual(ci.secrets_dir, Path(stacks.CI_SECRETS_DIR))
            self.assertEqual(ci.flag_fragment, " --stack ci")
            self.assertEqual(production.flag_fragment, "")

    def test_engine_call_estimate_is_set_for_smoke_and_pipe_last_mile(self) -> None:
        self.assertEqual(
            {name for name, spec in SLICE_RUNNERS.items() if spec.engine_calls is not None},
            {"smoke", "pipe-last-mile"},
        )

    def test_turn_count_is_set_for_guardrails_pipe_last_mile_and_smoke_research_parts(self) -> None:
        self.assertEqual(
            {name for name, spec in SLICE_RUNNERS.items() if spec.turn_calls is not None},
            {"guardrails", "pipe-last-mile", LOOKUP, UNANSWERABLE, SECTION_ATTRIBUTION, TREATMENT, EXISTENCE},
        )

    def test_decision_slices_run_one_repeat_per_call(self) -> None:
        for slice_name, spec in SLICE_RUNNERS.items():
            if spec.decision is not None:
                with self.subTest(slice_name=slice_name):
                    self.assertEqual(spec.repeats, 1)


class RunnerReportContract(unittest.TestCase):
    """Registered runners keep failure rendering and managed turns at their seams."""

    def test_registered_runner_modules_do_not_spell_fix_lines(self) -> None:
        for slice_name, spec in SLICE_RUNNERS.items():
            with self.subTest(slice_name=slice_name):
                path = Path(inspect.getfile(spec.runner))
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                self.assertFalse(
                    any(
                        isinstance(node, ast.Constant)
                        and isinstance(node.value, str)
                        and "Fix:" in node.value
                        for node in ast.walk(tree)
                    ),
                    f"{path}: failure fix text belongs in report.failure_lines",
                )

    def test_turn_driving_runners_read_managed_rows(self) -> None:
        for slice_name in ("general-smoke", "guardrails", "pipe-last-mile"):
            with self.subTest(slice_name=slice_name):
                path = Path(inspect.getfile(SLICE_RUNNERS[slice_name].runner))
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                nodes = tuple(ast.walk(tree))
                self.assertFalse(
                    any(
                        isinstance(node, ast.Constant)
                        and isinstance(node.value, str)
                        and node.value in {"unverified", "cleanup-failed"}
                        for node in nodes
                    ),
                    f"{path}: managed owns cleanup problem codes",
                )
                self.assertFalse(
                    any(
                        (isinstance(node, ast.Name) and node.id in {"ApiTurnDriver", "frontend_turn"})
                        or (
                            isinstance(node, ast.Attribute)
                            and node.attr in {"ApiTurnDriver", "frontend_turn"}
                        )
                        for node in nodes
                    ),
                    f"{path}: managed owns frontend turns",
                )


_LONG_FLAG = r"--[a-zA-Z0-9][a-zA-Z0-9_-]*"


def _command_parser(parser: argparse.ArgumentParser, text: str) -> argparse.ArgumentParser | None:
    """Find the parser for a command path opening the text."""

    for word in text.split():
        subcommands = next(
            (action for action in parser._actions if isinstance(action, argparse._SubParsersAction)), None,
        )
        if subcommands is None:
            return parser
        if word not in subcommands.choices:
            return None
        parser = subcommands.choices[word]
    return parser


def _long_options(parser: argparse.ArgumentParser) -> dict[str, argparse.Action]:
    return {
        flag: action for action in parser._actions for flag in action.option_strings
        if flag.startswith("--")
    }


def _docstring_section(text: str, heading: str, following: str) -> str:
    return text.partition(f"\n{heading}\n")[2].partition(f"\n{following}\n")[0]


def _synopsis_problems(text: str, parser: argparse.ArgumentParser) -> list[str]:
    synopsis = _docstring_section(text, "Synopsis", "Printed lines")
    actions = {
        flag: action for flag, action in _long_options(parser).items()
        if not isinstance(action, argparse._HelpAction)
    }
    flags = re.findall(_LONG_FLAG, synopsis)
    problems: list[str] = []
    if not synopsis.lstrip().startswith("eval run "):
        problems.append("Synopsis must open with eval run")
    for flag in sorted(actions.keys() - set(flags)):
        problems.append(f"Synopsis omits {flag}")
    for flag in sorted(set(flags) - actions.keys()):
        problems.append(f"Synopsis has unknown flag {flag}")
    for flag in sorted(set(flags)):
        if flags.count(flag) != 1:
            problems.append(f"Synopsis repeats {flag}")

    grouped_flags: list[str] = []
    for group, repeat in re.findall(r"\[((?:[^\[\]]|\[<[^<>\n]+>\])*)\](\.\.\.|…)?", synopsis):
        parts = re.split(f"({_LONG_FLAG})", group)
        options = list(zip(parts[1::2], parts[2::2], strict=True))
        for index, (flag, tail) in enumerate(options):
            grouped_flags.append(flag)
            action = actions.get(flag)
            if action is None:
                continue
            # A bar at the end separates two alternative flags. Bars within
            # the value spell the choices of one flag.
            value = tail.strip()
            if index + 1 < len(options):
                value = value.removesuffix("|").rstrip()
            if action.choices is not None:
                choices = value.split("|")
                if set(choices) != set(map(str, action.choices)) or len(choices) != len(set(choices)):
                    problems.append(f"Synopsis choices for {flag} disagree with the parser: {value!r}")
            elif action.nargs == 0:
                if value:
                    problems.append(f"Synopsis gives {flag} a value although it takes none")
            elif action.nargs == "?":
                if not re.fullmatch(r"\[<[^<>\n]+>\]", value):
                    problems.append(f"Synopsis needs an optional value placeholder for {flag}")
            elif re.fullmatch(r"<[^<>\n]+>(?:\|[^\s|<>]+)*", value) is None:
                problems.append(f"Synopsis needs a value placeholder for {flag}")
            if bool(repeat) != isinstance(action, argparse._AppendAction):
                problems.append(f"Synopsis repeat mark for {flag} disagrees with the parser")
    if sorted(grouped_flags) != sorted(flags):
        problems.append("Synopsis has flags outside its option groups")
    return problems


def _docstring_flag_problems(text: str, parser: argparse.ArgumentParser) -> list[str]:
    run_parser = _command_parser(parser, "eval run")
    assert run_parser is not None
    problems: list[str] = []
    for token in re.findall(rf"``[^`]+``|{_LONG_FLAG}", text):
        owner = run_parser
        if token.startswith("``"):
            token = token[2:-2]
            owner = _command_parser(parser, token) or run_parser
        for flag in re.findall(_LONG_FLAG, token):
            if flag not in _long_options(owner):
                problems.append(f"{flag} is not an option of {owner.prog}")
    return problems


def _printed_line_problems(text: str, tree: ast.Module) -> list[str]:
    section = _docstring_section(text, "Printed lines", "Rows")
    prefixes = [prefix.rstrip() for prefix in re.findall(r"(?m)^- ``([^`\n]+)``", section)]
    nodes = list(ast.walk(tree))
    docstrings = {
        first.value for node in nodes
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body and isinstance(first := node.body[0], ast.Expr)
        and ast.get_docstring(node, clean=False) is not None
    }
    literals = {
        node.value for node in nodes
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in docstrings
    }
    problems = [
        f"Printed lines prefix {prefix!r} opens no source literal"
        for prefix in prefixes if not prefix or not any(literal.startswith(prefix) for literal in literals)
    ]
    for node in nodes:
        if (
            not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name)
            or node.func.id != "print" or not node.args
            or any(keyword.arg == "file" for keyword in node.keywords)
        ):
            continue
        opening = node.args[0]
        if isinstance(opening, ast.JoinedStr) and opening.values:
            opening = opening.values[0]
        if (
            isinstance(opening, ast.Constant) and isinstance(opening.value, str)
            and not any(prefix and opening.value.startswith(prefix) for prefix in prefixes)
        ):
            problems.append(f"print at line {node.lineno} opens with unlisted literal {opening.value!r}")
    return problems


def _row_name_problems(text: str, tree: ast.Module) -> list[str]:
    section = _docstring_section(text, "Rows", "Refusals")
    rows = re.findall(r"(?m)^- ``([^`\n]+)``", section)
    names = {
        node.args[0].value for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "StageResult"
        and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)
    }
    return [f"Rows name {row!r} has no StageResult call" for row in rows if row not in names]


class CommandDocstring(unittest.TestCase):
    """The command module's docstring is held to its parser and its own source, each hold red on a planted fault."""

    def setUp(self) -> None:
        path = EVALUATION / "command.py"
        self.tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        docstring = ast.get_docstring(self.tree)
        assert docstring is not None
        self.docstring = docstring
        self.parser = build_parser()
        run_parser = _command_parser(self.parser, "eval run")
        assert run_parser is not None
        self.run_parser = run_parser

    def test_synopsis_matches_parser(self) -> None:
        self.assertEqual(_synopsis_problems(self.docstring, self.run_parser), [])
        synopsis = _docstring_section(self.docstring, "Synopsis", "Printed lines")
        choice_flag = next(flag for flag, action in _long_options(self.run_parser).items() if action.choices is not None)
        match = re.search(rf"{re.escape(choice_flag)}\s+([^\s\]]+)", synopsis)
        assert match is not None
        choices = match.group(1)
        faults = (
            ("missing flag", synopsis.replace("--force", "", 1)),
            ("unknown flag", synopsis.rstrip() + " [--fictitious-docstring-flag]\n"),
            ("missing choice", synopsis.replace(choices, choices.split("|", 1)[1], 1)),
            ("unknown choice", synopsis.replace(choices, choices + "|fictitious-docstring-choice", 1)),
            ("placeholder on switch", synopsis.replace("--force", "--force <fictitious-value>", 1)),
            ("required keep file", synopsis.replace("--keep [<file>]", "--keep <file>", 1)),
            ("missing repeat", re.sub(r"\](?:\.\.\.|…)", "]", synopsis, count=1)),
        )
        for fault, changed in faults:
            with self.subTest(fault=fault):
                self.assertNotEqual(changed, synopsis)
                text = self.docstring.replace(synopsis, changed, 1)
                self.assertTrue(_synopsis_problems(text, self.run_parser))

    def test_flags_belong_to_their_command(self) -> None:
        self.assertEqual(_docstring_flag_problems(self.docstring, self.parser), [])
        cross_judge = _command_parser(self.parser, "eval cross-judge")
        assert cross_judge is not None
        run_only = sorted(_long_options(self.run_parser).keys() - _long_options(cross_judge).keys())[0]
        faults = (
            ("unknown refusal flag", self.docstring.replace(
                "\nRefusals\n", "\nRefusals\n\n``--fictitious-docstring-flag`` is refused.\n", 1,
            )),
            ("wrong command flag", self.docstring.replace(
                "``eval cross-judge ", f"``eval cross-judge {run_only} ", 1,
            )),
        )
        for fault, text in faults:
            with self.subTest(fault=fault):
                self.assertNotEqual(text, self.docstring)
                self.assertTrue(_docstring_flag_problems(text, self.parser))

    def test_printed_lines_match_source(self) -> None:
        self.assertEqual(_printed_line_problems(self.docstring, self.tree), [])
        # The module's first docstring line is a literal only in the
        # docstring. It must never vouch for a listed prefix.
        docstring_prefix = self.docstring.splitlines()[0]
        faults = (
            ("prefix without a source literal", self.docstring.replace(
                "\nPrinted lines\n", f"\nPrinted lines\n\n- ``{docstring_prefix}`` Fictitious output.\n", 1,
            )),
            ("unlisted print", re.sub(r"(?m)^- ``bound:``[^\n]*\n", "", self.docstring, count=1)),
        )
        for fault, text in faults:
            with self.subTest(fault=fault):
                self.assertNotEqual(text, self.docstring)
                self.assertTrue(_printed_line_problems(text, self.tree))

    def test_rows_match_source(self) -> None:
        self.assertEqual(_row_name_problems(self.docstring, self.tree), [])
        with self.subTest(fault="row without a StageResult call"):
            # The command path is a source literal, but it names no stage.
            name = self.run_parser.get_default("command_path")
            text = self.docstring.replace("\nRows\n", f"\nRows\n\n- ``{name}`` Fictitious row.\n", 1)
            self.assertNotEqual(text, self.docstring)
            self.assertTrue(_row_name_problems(text, self.tree))


class Imports(unittest.TestCase):
    """The evaluation package stays within the standard-library import boundary."""

    def test_stack_names_have_no_bare_literals_outside_their_home(self) -> None:
        paths = (
            ROOT / "gideon/cli.py",
            *sorted(EVALUATION.rglob("*.py")),
            *sorted((ROOT / "tools/turns").rglob("*.py")),
            *sorted((ROOT / "tools/cistack").rglob("*.py")),
        )
        offenders: list[str] = []
        for path in paths:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and node.value in {PRODUCTION_STACK, CI_STACK}
                ):
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}: {node.value!r}")
        self.assertEqual(offenders, [])

    def test_every_import_is_standard_library_yaml_or_gideon(self) -> None:
        standard_library = set(sys.stdlib_module_names)
        for path in sorted(EVALUATION.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = tuple(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    if node.level:
                        continue
                    names = (node.module or "",)
                else:
                    continue
                for name in names:
                    top = name.split(".", 1)[0]
                    if (
                        path == EVALUATION / "turns/chromium.py"
                        and top == "playwright"
                    ):
                        # test_turns_browser.py owns the function-or-TYPE_CHECKING boundary.
                        continue
                    self.assertTrue(
                        top in standard_library or top == "gideon"
                        or (top == "yaml" and path not in {
                            EVALUATION / "generation.py", EVALUATION / "golddrop_slice.py",
                            EVALUATION / "countgates_slice.py",
                        }),
                        f"{path}: non-standard import {name}",
                    )


class ChallengerHost(EvalHost):
    """A build-box host that serves the committed file and canned judge replies."""

    def __init__(self, *, document: str | None = None, build_box: bool = True, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.document = (ROOT / challenger.CHALLENGER_PATH).read_text() if document is None else document
        self.files = {
            str(ROOT / challenger.CHALLENGER_PATH): self.document,
            str(ROOT / "config/site.example.yaml"): (ROOT / "config/site.example.yaml").read_text(),
            str(ROOT / "courts.yaml"): (ROOT / "courts.yaml").read_text(),
            str(ROOT / "images.lock"): self.image_lock_text,
        }
        self.build_box = build_box
        self.reads: list[str] = []
        self.exists_calls: list[str] = []
        self.releases = 0
        self.acquisitions = 0
        self.judge_requests: list[dict[str, Any]] = []

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        name = os.fspath(path)
        self.reads.append(name)
        if name not in self.files:
            raise FileNotFoundError(name)
        return self.files[name]

    def exists(self, path: PathLike) -> bool:
        name = os.fspath(path)
        self.exists_calls.append(name)
        if name == str(nogpu.BUILD_BOX_PATH):
            return self.build_box
        if name == str(nogpu.NO_GPU_PATH):
            return False
        if name == str(ROOT / ".git"):
            return not self.no_git
        if name == str(Path(stacks.CI_ROOT) / "compose.yaml"):
            return self.ci_stack_present
        return False

    def run(self, argv: tuple[str, ...] | list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        payload = kwargs.get("input")
        if isinstance(payload, str) and payload.startswith("{"):
            request = json.loads(payload)
            if "response_format" in request:
                self.calls.append((tuple(argv), payload))
                self.judge_requests.append(request)
                return subprocess.CompletedProcess(list(argv), 0, engine_output(valid_content()), "")
        return super().run(argv, **kwargs)

    def release_lock(self, path: PathLike) -> None:
        self.releases += 1
        super().release_lock(path)

    def take_lock(self, path: PathLike, record: str) -> str | None:
        holder = super().take_lock(path, record)
        if holder is None:
            self.acquisitions += 1
        return holder


def _challenger_invoke(
    host: ChallengerHost,
    *,
    run_results: tuple[bool, ...] = (True, True),
    partial_release: bool = False,
    extra: tuple[str, ...] = (),
    clock: Callable[[], datetime] | None = None,
    conditions: ConditionsReader | None = None,
) -> tuple[int, str, str, list[RunContext]]:
    contexts: list[RunContext] = []
    ids = iter((RUN_ID, "22222222-3333-4444-8555-666666666666"))

    def run_slice(loaded: LoadedSet, slice_name: str, context: RunContext) -> SliceResult:
        contexts.append(context)
        prompt_id = context.judge_prompt_id
        assert prompt_id is not None and context.served_model_name is not None
        assert context.judge_retry is not None
        slots = {slot: f"visibly fictitious {slot}" for slot in judge.PROMPT_REGISTRY[prompt_id].slots}
        slots["candidate"] = "visibly-fictitious-case-text-sentinel"
        judge.grade(
            cast(Host, host),
            context.production_dir,
            served_model_name=context.served_model_name,
            prompt=judge.PROMPT_REGISTRY[prompt_id],
            slots=slots,
            retry=context.judge_retry,
        )
        case_id = next(case_id for case_id in loaded.slices[slice_name] if case_id in loaded.active_ids)
        verdict = run_results[len(contexts) - 1]
        return SliceResult(verdict, "fixture report\n", (CaseResult(case_id, 1, "pass" if verdict else "fail", {}),))

    def repeats(*args: Any, **kwargs: Any) -> command._RunRepeats:
        result = run_slice(args[1], args[2], args[3])
        return command._RunRepeats(result, 1, 0 if partial_release else 1, NOW if partial_release else None)

    kwargs = _run_kwargs(host)
    if clock is not None:
        kwargs["clock"] = clock
    if conditions is not None:
        kwargs["conditions"] = conditions
    kwargs["run_id_factory"] = lambda: next(ids)
    replacement = dict(command.SLICE_RUNNERS)
    slice_name = challenger.SUBJECTS[0].slice_name
    replacement[slice_name] = replace(replacement[slice_name], runner=run_slice)
    with (
        patch.object(command.engine, "resolve_engine_target", return_value=command.engine.EngineTarget("fixture-profile", "fixture-model", 1000)),
        patch.object(command.sampling, "hold_running", return_value=fixture_judge_retry()),
        patch.object(command.window, "window_judgement", return_value=window.WindowJudgement(True, "fixture window", NOW, NOW + timedelta(hours=1))),
        patch.object(command.stacks.secrets, "select_directory"),
        patch.object(command, "SLICE_RUNNERS", replacement)
        if not partial_release
        else patch.object(command, "_run_repeats", side_effect=repeats),
    ):
        code, stdout, stderr = _invoke(["eval", "run", "--challenger", "--stack", "ci", *extra], **kwargs)
    return code, stdout, stderr, contexts


class NightlyJudgments(unittest.TestCase):
    def setUp(self) -> None:
        if absent_from_export(SET_ROOT / "slices" / "judgments", ROOT):
            self.skipTest("in an export the judgments slice's lists and cases are absent")
        night = _nightly_start()
        self.end = datetime.combine(night.date() + timedelta(days=1), time(6), tzinfo=night.tzinfo)

    def test_after_the_night_refuses_before_the_generation_read(self) -> None:
        host = EvalHost()
        code, stdout, stderr, observed = _invoke_engine_command(
            host, slice_name="judgments", stack_name=PRODUCTION_STACK, kind=command.NIGHTLY_KIND,
            clock=lambda: self.end + timedelta(minutes=1), generation_reply="", flags=("--baseline", "off"),
        )
        self.assertEqual((code, stderr, observed["contexts"]), (1, "", []), stdout)
        load, refusal = stdout.splitlines()
        self.assertTrue(load.startswith("load: ok"), load)
        self.assertTrue(refusal.startswith("preconditions: refuse — outside the quiet window: outside the night"), refusal)
        retry = report.command("eval run --slice judgments --baseline off")
        self.assertEqual(refusal.partition(" Fix: ")[2], f"Run this suite by hand with {retry}.")
        self.assertEqual(host.calls, [])
        self.assertEqual(host.lock_records, [])

    def test_in_flight_at_the_deadline_records_only_a_partial_run(self) -> None:
        host = EvalHost()
        started = self.end - timedelta(minutes=1)
        now = [started]
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        case_id = next(case_id for case_id in loaded.slices["judgments"] if case_id in loaded.active_ids)
        report_text = "Visibly fictitious completed judgment"
        sleeps: list[float] = []

        def finish_at_deadline(_context: RunContext) -> SliceResult:
            now[0] = self.end
            return SliceResult(True, report_text + "\n", (CaseResult(case_id, 1, "pass", {}),))

        code, stdout, stderr, observed = _invoke_engine_command(
            host, slice_name="judgments", stack_name=PRODUCTION_STACK, kind=command.NIGHTLY_KIND,
            clock=lambda: now[0], on_run=finish_at_deadline, sleep=sleeps.append,
        )
        self.assertEqual((code, stderr, len(observed["contexts"])), (1, "", 1), stdout)
        self.assertIn(f"aborted at the window end {self.end.isoformat()}", stdout)
        self.assertIn("1 run row, 0 result rows", stdout)
        self.assertIn("gate: refuse", stdout)
        self.assertNotIn(report_text, stdout)
        self.assertEqual((host.lock_records, sleeps), ([], []))
        sql, = (sql for _, sql in host.calls if sql is not None and "INSERT INTO eval_runs" in sql)
        self.assertIn("\\set partial 'true'", sql)
        self.assertIn("\\set run_verdict 'fail'", sql)
        self.assertNotIn("INSERT INTO eval_results", sql)

    def test_an_earlier_suites_deadline_leaves_judgments_outside_the_night(self) -> None:
        host = EvalHost()
        now = [self.end - timedelta(minutes=1)]
        ids = iter((RUN_ID, "22222222-3333-4444-8555-666666666666"))

        def finish_at_deadline(_context: RunContext) -> SliceResult:
            now[0] = self.end
            return SliceResult(True, "Visibly fictitious completed turn\n", ())

        code, stdout, stderr, observed = _invoke_engine_command(
            host, slice_name="general-smoke", second_slice_name="judgments", stack_name=PRODUCTION_STACK,
            kind=command.NIGHTLY_KIND, clock=lambda: now[0], on_run=finish_at_deadline,
            run_id_factory=ids.__next__,
        )
        self.assertEqual((code, stderr, len(observed["contexts"])), (1, "", 1), stdout)
        first, second = stdout.split("suite: ok — 2 of 2: judgments", 1)
        self.assertIn(f"aborted at the window end {self.end.isoformat()}", first)
        self.assertIn("record: ok", first)
        suite_tail, load, refusal = second.splitlines()
        self.assertTrue(suite_tail.startswith(", run "), suite_tail)
        self.assertTrue(load.startswith("load: ok"), load)
        self.assertIn("preconditions: refuse — outside the quiet window: outside the night", refusal)
        self.assertFalse(any("FROM public.index_generations" in (sql or "") for _, sql in host.calls))
        sql, = (sql for _, sql in host.calls if sql is not None and "INSERT INTO eval_runs" in sql)
        self.assertIn("\\set slice 'general-smoke'", sql)
        self.assertIn("\\set partial 'true'", sql)
        self.assertEqual(len(host.lock_records), 1)
        self.assertEqual(host.locks, {})

    def test_manual_judgments_runs_during_office_hours(self) -> None:
        host = EvalHost()
        midday = (self.end + timedelta(days=1)).replace(hour=12)
        code, stdout, stderr, observed = _invoke_engine_command(
            host, slice_name="judgments", stack_name=PRODUCTION_STACK, kind="manual", clock=lambda: midday,
        )
        self.assertEqual((code, stderr, len(observed["contexts"])), (0, "", 1), stdout)
        self.assertIn("preconditions: ok", stdout)
        self.assertIn("gate: ok", stdout)
        self.assertEqual(host.lock_records, [])
        sql, = (sql for _, sql in host.calls if sql is not None and "INSERT INTO eval_runs" in sql)
        self.assertIn("\\set kind 'manual'", sql)
        self.assertIn("\\set partial 'false'", sql)


class NightlySuites(unittest.TestCase):
    """The nightly suites share one process and one engine-lock claim."""

    def test_skip_leaves_the_last_suites_exit_and_records_only_the_other_suite(self) -> None:
        other = "guardrails"
        for names, passes, expected_exit in (
            ((LOOKUP, other), True, 0),
            ((LOOKUP, other), False, 1),
            ((other, LOOKUP), False, 0),
        ):
            with self.subTest(names=names, passes=passes):
                host = EvalHost()
                ids = iter((RUN_ID, "22222222-3333-4444-8555-666666666666"))
                code, stdout, stderr, observed = _invoke_engine_command(
                    host, slice_name=names[0], second_slice_name=names[1], stack_name=PRODUCTION_STACK,
                    kind=command.NIGHTLY_KIND, clock=_nightly_start, generation_reply="",
                    verdicts={other: passes}, run_id_factory=ids.__next__,
                )
                self.assertEqual((code, stderr), (expected_exit, ""), stdout)
                lines = stdout.splitlines()
                first, second = (i for i, line in enumerate(lines) if line.startswith("suite: ok"))
                passes_by_suite = dict(zip(names, (lines[first:second], lines[second:]), strict=True))
                suite, load, skip = passes_by_suite[LOOKUP]
                self.assertIn(f": {LOOKUP}, run ", suite)
                self.assertTrue(load.startswith("load: ok"), load)
                self.assertEqual(skip, (
                    f"skip: ok — {LOOKUP}: no live {command.generation.COLLECTION} generation "
                    f"on the {PRODUCTION_STACK} stack"
                ))
                gate = "gate: ok" if passes else "gate: refuse"
                self.assertTrue(any(line.startswith(gate) for line in passes_by_suite[other]), stdout)
                self.assertEqual(len(observed["contexts"]), 1)
                sql, = (sql for _, sql in host.calls if sql is not None and "INSERT INTO eval_runs" in sql)
                slice_line = next(line for line in sql.splitlines() if line.startswith("\\set slice "))
                self.assertEqual(read_psql_set(slice_line, "slice"), other)

    def test_one_nightly_slice_skips_with_or_without_an_engine_surface(self) -> None:
        for name in ("pipe-last-mile", LOOKUP, "judgments", "guardrails-legal"):
            with self.subTest(name=name):
                if absent_from_export(SET_ROOT / "slices" / name, ROOT):
                    self.skipTest(f"in an export the {name} slice's lists and cases are absent")
                host = EvalHost()
                code, stdout, stderr, observed = _invoke_engine_command(
                    host, slice_name=name, stack_name=PRODUCTION_STACK, kind=command.NIGHTLY_KIND,
                    clock=_nightly_start, generation_reply="",
                )
                self.assertEqual((code, stderr, observed["contexts"]), (0, "", []), stdout)
                load, skip = stdout.splitlines()
                self.assertTrue(load.startswith("load: ok"), load)
                self.assertEqual(skip, (
                    f"skip: ok — {name}: no live {command.generation.COLLECTION} generation "
                    f"on the {PRODUCTION_STACK} stack"
                ))
                self.assertFalse(any("INSERT INTO " in (sql or "") for _, sql in host.calls))

    def test_planted_instructions_runs_nightly_without_a_live_generation(self) -> None:
        host = EvalHost()
        code, stdout, stderr, observed = _invoke_engine_command(
            host, slice_name=planted_slice.SLICE_NAME, stack_name=PRODUCTION_STACK,
            kind=command.NIGHTLY_KIND, clock=_nightly_start, generation_reply="",
        )
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertNotIn("skip:", stdout)
        self.assertEqual(len(observed["contexts"]), 1)
        sql, = (sql for _, sql in host.calls if sql is not None and "INSERT INTO eval_runs" in sql)
        self.assertIn(f"\\set slice '{planted_slice.SLICE_NAME}'", sql)
        self.assertIn("\\set kind 'nightly'", sql)

    def test_manual_ci_and_named_generation_keep_the_refusal_and_fix(self) -> None:
        for kind, stack_name, name in (
            ("manual", PRODUCTION_STACK, None),
            (command.NIGHTLY_KIND, CI_STACK, None),
            (command.NIGHTLY_KIND, PRODUCTION_STACK, _generation_row()["gen_id"]),
        ):
            with self.subTest(kind=kind, stack=stack_name, name=name):
                host = EvalHost()
                selected = _sibling_row(ROOT)["gen_id"] if stack_name == CI_STACK else name
                flags = () if name is None else ("--generation", name)
                code, stdout, stderr, observed = _invoke_engine_command(
                    host, slice_name=LOOKUP, stack_name=stack_name, kind=kind, clock=_nightly_start,
                    generation_reply="", flags=flags,
                )
                self.assertEqual((code, stderr, observed["contexts"]), (1, "", []), stdout)
                load, refused = stdout.splitlines()
                self.assertTrue(load.startswith("load: ok"), load)
                problem = (
                    f"no live {command.generation.COLLECTION} generation on the {stack_name} stack"
                    if selected is None else f"generation {selected} is not recorded on the {stack_name} stack"
                )
                self.assertIn(f"preconditions: refuse — {problem} Fix: ", refused)
                retry = f"eval run --slice {LOOKUP}"
                if kind == command.NIGHTLY_KIND:
                    retry += stacks.flag_fragment(stack_name) + f" --kind {kind}"
                self.assertIn(f"{report.command(retry)} --generation <name>", refused)
                if stack_name == CI_STACK:
                    self.assertIn("Build the sample", refused)
                self.assertFalse(any("INSERT INTO " in (sql or "") for _, sql in host.calls))

    def test_read_failures_and_earlier_preconditions_refuse_without_skipping(self) -> None:
        row = _generation_row()
        other = {**row, "gen_id": row["gen_id"] + "-other"}
        two_live_rows = "\n".join(map(json.dumps, (row, other)))
        collection = command.generation.COLLECTION

        def midday() -> datetime:
            return _nightly_start().replace(hour=12)

        for reply, read_code, expect_read, problem, fix in (
            ("", 1, True, "generation record read failed (exit 1)",
             stack.logs_fix(_run_kwargs(EvalHost())["rendered_dir"], command.record.POSTGRES_SERVICE)),
            (two_live_rows, 0, True, f"more than one live {collection} generation on the {PRODUCTION_STACK} stack",
             "--generation <name>"),
            ("", 0, False, "outside the quiet window", "Next opening is "),
        ):
            with self.subTest(problem=problem):
                host = EvalHost()
                host.generation_code = read_code
                code, stdout, stderr, observed = _invoke_engine_command(
                    host, slice_name=LOOKUP, stack_name=PRODUCTION_STACK, kind=command.NIGHTLY_KIND,
                    clock=_nightly_start if expect_read else midday, generation_reply=reply,
                )
                self.assertEqual((code, stderr, observed["contexts"]), (1, "", []), stdout)
                load, refused = stdout.splitlines()
                self.assertTrue(load.startswith("load: ok"), load)
                self.assertTrue(refused.startswith(f"preconditions: refuse — {problem}"), refused)
                self.assertIn(fix, refused.partition(" Fix: ")[2])
                self.assertFalse(any("INSERT INTO " in (sql or "") for _, sql in host.calls))
                self.assertEqual(
                    sum("FROM public.index_generations" in (sql or "") for _, sql in host.calls),
                    int(expect_read),
                )

    def test_two_suites_run_in_order_and_last_gate_sets_exit(self) -> None:
        names = ("general-smoke", "guardrails")
        requested_width = 2
        run_ids = (RUN_ID, "22222222-3333-4444-8555-666666666666")
        for outcomes in ((False, True), (True, False)):
            with self.subTest(outcomes=outcomes):
                host = ChallengerHost()
                ids = iter(run_ids)
                code, stdout, stderr, observed = _invoke_engine_command(
                    host,
                    slice_name=names[0],
                    second_slice_name=names[1],
                    stack_name="production",
                    kind=command.NIGHTLY_KIND,
                    clock=_nightly_start,
                    verdicts=dict(zip(names, outcomes, strict=True)),
                    run_id_factory=ids.__next__,
                    flags=("--width", str(requested_width)),
                )
                self.assertEqual((code, stderr), (0 if outcomes[-1] else 1, ""), stdout)
                lines = stdout.splitlines()
                suites = [i for i, line in enumerate(lines) if line.startswith("suite: ok")]
                loads = [i for i, line in enumerate(lines) if line.startswith("load: ok")]
                self.assertEqual(len(suites), 2, stdout)
                self.assertEqual(len(loads), 2, stdout)
                for place, name in enumerate(names):
                    self.assertIn(f"{place + 1} of 2: {name}, run {run_ids[place]}", lines[suites[place]])
                    self.assertIn(f"in {name},", lines[loads[place]])
                    self.assertLess(suites[place], loads[place])
                self.assertLess(loads[0], suites[1])
                preconditions = [line for line in lines if line.startswith("preconditions: ok")]
                self.assertEqual(len(preconditions), 2, stdout)
                self.assertIn("engine lock taken", preconditions[0])
                self.assertIn("engine lock held by this process", preconditions[1])
                gates = [line for line in lines if line.startswith("gate:")]
                self.assertEqual([line.startswith("gate: ok") for line in gates], list(outcomes))
                statements = [
                    statement for argv, statement in host.calls
                    if argv[0] == "docker" and statement is not None
                    and "INSERT INTO eval_runs" in statement
                ]
                self.assertEqual(len(statements), 2, stdout)
                recorded_ids = [
                    read_psql_set(next(line for line in statement.splitlines() if line.startswith("\\set run_id ")), "run_id")
                    for statement in statements
                ]
                recorded_names = [
                    read_psql_set(next(line for line in statement.splitlines() if line.startswith("\\set slice ")), "slice")
                    for statement in statements
                ]
                self.assertEqual(recorded_ids, list(run_ids))
                self.assertEqual(len(set(recorded_ids)), 2)
                self.assertEqual(recorded_names, list(names))
                overrides = [
                    json.loads(read_psql_set(line, "overrides"))
                    for statement in statements for line in statement.splitlines()
                    if line.startswith("\\set overrides ")
                ]
                self.assertEqual([facts[WIDTH_KEY] for facts in overrides], [1, requested_width])
                self.assertEqual([context.width for context in observed["contexts"]], [1, requested_width])
                self.assertEqual((host.acquisitions, host.releases), (1, 1))
                self.assertEqual(host.locks, {})

    def test_unknown_first_suite_does_not_stop_the_second(self) -> None:
        host = ChallengerHost()
        names = ("visibly-fictitious-missing-slice", "guardrails")
        code, stdout, stderr, _observed = _invoke_engine_command(
            host,
            slice_name=names[0],
            second_slice_name=names[1],
            stack_name="production",
            kind=command.NIGHTLY_KIND,
            clock=_nightly_start,
        )
        self.assertEqual((code, stderr), (0, ""), stdout)
        lines = stdout.splitlines()
        first_suite = next(i for i, line in enumerate(lines) if line.startswith("suite: ok") and names[0] in line)
        first_load = next(i for i, line in enumerate(lines) if line.startswith("load: refuse"))
        second_suite = next(i for i, line in enumerate(lines) if line.startswith("suite: ok") and names[1] in line)
        second_load = next(i for i, line in enumerate(lines) if line.startswith("load: ok") and names[1] in line)
        self.assertLess(first_suite, first_load)
        self.assertLess(first_load, second_suite)
        self.assertLess(second_suite, second_load)
        self.assertIn("unknown slice", lines[first_load])
        self.assertEqual(sum(line.startswith("run: ok") for line in lines), 1)
        self.assertEqual(sum(line.startswith("record: ok") for line in lines), 1)
        self.assertEqual(sum(line.startswith("gate: ok") for line in lines), 1)
        self.assertEqual((host.acquisitions, host.releases), (1, 1))
        self.assertEqual(
            sum("INSERT INTO eval_runs" in (statement or "") for _, statement in host.calls), 1
        )

    def test_lock_poll_at_night_end_leaves_second_suite_outside_window(self) -> None:
        host = ChallengerHost()
        night = _nightly_start()
        end = datetime.combine(night.date() + timedelta(days=1), time(6), tzinfo=night.tzinfo)
        now = [end - timedelta(minutes=1)]
        holder = backuplock.Record("visibly fictitious holder", os.getpid() + 1, night)
        host.locks[backuplock.ENGINE_LOCK.path] = holder.to_json()
        sleeps: list[float] = []

        def advance(seconds: float) -> None:
            sleeps.append(seconds)
            now[0] += timedelta(seconds=seconds)

        code, stdout, stderr, _observed = _invoke_engine_command(
            host,
            slice_name="general-smoke",
            second_slice_name="guardrails",
            stack_name="production",
            kind=command.NIGHTLY_KIND,
            clock=lambda: now[0],
            sleep=advance,
        )
        self.assertEqual((code, stderr), (1, ""), stdout)
        lines = stdout.splitlines()
        suites = [i for i, line in enumerate(lines) if line.startswith("suite: ok")]
        refusals = [i for i, line in enumerate(lines) if line.startswith("preconditions: refuse")]
        self.assertEqual(len(suites), 2)
        self.assertEqual(len(refusals), 2)
        self.assertLess(suites[0], refusals[0])
        self.assertLess(refusals[0], suites[1])
        self.assertLess(suites[1], refusals[1])
        self.assertIn("through the night's end", lines[refusals[0]])
        self.assertIn("outside the quiet window", lines[refusals[1]])
        self.assertEqual(sleeps, [command.NIGHTLY_LOCK_POLL_SECONDS])
        self.assertEqual(len(host.lock_records), 1)
        self.assertEqual((host.acquisitions, host.releases), (0, 0))
        self.assertNotIn("run:", stdout)
        self.assertNotIn("record:", stdout)
        self.assertFalse(any("INSERT INTO eval_runs" in (statement or "") for _, statement in host.calls))

    def test_one_nightly_slice_keeps_the_single_pass_shape(self) -> None:
        host = ChallengerHost()
        code, stdout, stderr, _observed = _invoke_engine_command(
            host,
            slice_name="general-smoke",
            stack_name="production",
            kind=command.NIGHTLY_KIND,
            clock=_nightly_start,
        )
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertNotIn("suite:", stdout)
        self.assertEqual(sum(line.startswith("record: ok") for line in stdout.splitlines()), 1)
        self.assertEqual((host.acquisitions, host.releases), (1, 1))

    def test_multiple_or_repeated_slices_refuse_before_any_stage(self) -> None:
        cases = (
            (["--slice", "general-smoke", "--slice", "guardrails", "--kind", "manual", "--stack", "ci", "--force"],
             ["general-smoke", "guardrails"], "nightly", False, None, True, None),
            (["--slice", "guardrails", "--slice", "general-smoke", "--decision", "--against", RUN_ID],
             ["guardrails", "general-smoke"], "nightly", False, None, False, None),
            (["--slice", "general-smoke", "--slice", "general-smoke", "--kind", "nightly"],
             ["general-smoke"], "nightly", False, None, False, None),
            (["--slice", "guardrails", "--slice", "guardrails", "--decision", "--against", RUN_ID, "--force"],
             ["guardrails"], "manual", True, RUN_ID, True, None),
            (["--slice", "gold-drop", "--slice", "count-gates", "--generation", "corpus-2026-10-13"],
             ["gold-drop", "count-gates"], "nightly", False, None, False, "corpus-2026-10-13"),
        )
        for flags, expected_names, kind, decision_flag, against, force, generation in cases:
            with self.subTest(flags=flags):
                host = ChallengerHost()
                with patch.object(command.stacks.secrets, "select_directory") as select_directory:
                    code, stdout, stderr = _invoke(["eval", "run", *flags], **_run_kwargs(host))
                select_directory.assert_not_called()
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn("Fix: Run ", stderr)
                self.assertEqual(host.lock_records, [])
                self.assertEqual((host.acquisitions, host.releases), (0, 0))
                self.assertEqual(host.calls, [])
                self.assertEqual(host.reads, [])
                match = re.search(r"Fix: Run (?:sudo python3 -m )?gideon (eval run .+), then retry\.", stderr)
                assert match is not None, stderr
                retry = build_parser().parse_args(shlex.split(match.group(1)))
                self.assertEqual(retry.slice, expected_names)
                self.assertEqual(retry.kind, kind)
                self.assertEqual(retry.decision, decision_flag)
                self.assertEqual(retry.against, against)
                self.assertEqual(retry.force, force)
                self.assertEqual(retry.generation, generation)
                if "--stack" in flags:
                    self.assertEqual(retry.stack, "ci")

    def test_challenger_still_refuses_a_list_of_slices(self) -> None:
        host = ChallengerHost()
        code, stdout, stderr = _invoke(
            ["eval", "run", "--challenger", "--stack", "ci", "--slice", "general-smoke", "--slice", "guardrails"],
            **_run_kwargs(host),
        )
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn("--challenger cannot be combined with --slice", stderr)
        self.assertEqual(host.calls, [])
        self.assertEqual(host.lock_records, [])
        match = re.search(r"Fix: Run (?:sudo python3 -m )?gideon (eval run .+), then retry\.", stderr)
        assert match is not None, stderr
        retry = build_parser().parse_args(shlex.split(match.group(1)))
        self.assertIsNone(retry.slice)
        self.assertIsNone(command._challenger_flag_problem(retry))


class WidthFlags(unittest.TestCase):
    def test_invalid_widths_and_serial_selections_refuse_before_any_row(self) -> None:
        ceiling = command.engine.CONCURRENT_SESSIONS_CEILING
        bounded = f"--width must be an integer from 1 to {ceiling}"
        cases = (
            (("--slice", "guardrails", "--force"), ceiling + 1, bounded, command.engine.EVAL_WIDTH),
            (("--slice", "guardrails"), 0, bounded, command.engine.EVAL_WIDTH),
            (("--slice", "general-smoke"), 2, "--width is not valid for slice 'general-smoke'", None),
            (("--kind", command.NIGHTLY_KIND, "--slice", "general-smoke", "--slice", "judge-triples"),
             2, "--width requires a wide slice among 'general-smoke', 'judge-triples'", None),
            (("--challenger", "--stack", CI_STACK), 2, "--width cannot be combined with --challenger", None),
        )
        for flags, width_value, problem, corrected_width in cases:
            with self.subTest(flags=flags, width=width_value):
                host = ChallengerHost()
                argv = ["eval", "run", *flags, "--width", str(width_value)]
                code, stdout, stderr = _invoke(argv, **_run_kwargs(host))
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn(problem, stderr)
                self.assertEqual(host.calls, [])
                self.assertEqual(host.reads, [])
                self.assertEqual(host.lock_records, [])
                match = re.search(r"Fix: Run (?:sudo python3 -m )?gideon (eval run .+), then retry\.", stderr)
                assert match is not None, stderr
                retry = build_parser().parse_args(shlex.split(match[1]))
                intended = build_parser().parse_args(argv)
                self.assertEqual(vars(retry), {**vars(intended), "width": corrected_width})


    def test_a_list_kind_judges_width_against_its_expanded_list(self) -> None:
        host = ChallengerHost()
        code, stdout, stderr = _invoke(
            ["eval", "run", "--kind", command.WEEKLY_KIND, "--width", "0"], **_run_kwargs(host),
        )
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn(f"--width must be an integer from 1 to {command.engine.CONCURRENT_SESSIONS_CEILING}", stderr)
        self.assertNotIn("requires a wide slice", stderr)
        self.assertEqual((host.calls, host.reads, host.lock_records), ([], [], []))
        match = re.search(r"Fix: Run (?:sudo python3 -m )?gideon (eval run .+), then retry\.", stderr)
        assert match is not None, stderr
        retry = build_parser().parse_args(shlex.split(match[1]))
        self.assertEqual((retry.kind, retry.slice, retry.width), (command.WEEKLY_KIND, None, command.engine.EVAL_WIDTH))


class CandidateFlags(unittest.TestCase):
    def test_incompatible_flags_refuse_before_rows_with_parseable_fixes(self) -> None:
        cases = (
            ((), "requires --stack ci"),
            (("--stack", PRODUCTION_STACK), "requires --stack ci"),
            (("--stack", CI_STACK, "--baseline", "off"), "--baseline cannot be combined"),
            (("--stack", CI_STACK, "--override", "query_plan=on"), "--override cannot be combined"),
            (("--stack", CI_STACK, "--set", "/fictitious/set"), "--set cannot be combined"),
            (("--stack", CI_STACK, "--ranked", "/fictitious/ranked"), "--ranked cannot be combined"),
            (("--stack", CI_STACK, "--assessed", "/fictitious/assessed"), "--assessed cannot be combined"),
            (("--stack", CI_STACK, "--slice", "smoke"), "outside the candidate run list"),
            (("--stack", CI_STACK, "--decision", "--against", RUN_ID), "--decision records its own kind"),
            (("--stack", CI_STACK, "--slice", LOOKUP, "--unsigned"), "--unsigned requires --kind manual"),
            (("--stack", CI_STACK, "--slice", LOOKUP, "--tuning"), "--tuning requires --kind manual"),
            (("--stack", CI_STACK, "--slice", runlists.CANDIDATE_KEPT, "--thinking-budget", "off"),
             "--thinking-budget requires --kind manual"),
            (("--stack", CI_STACK, "--challenger"), "--challenger cannot use --kind candidate"),
            (("--stack", CI_STACK, "--slice", "extraction", "--slice", "extraction"), "named more than once"),
        )
        parser = build_parser()
        for flags, detail in cases:
            with self.subTest(flags=flags):
                host = ChallengerHost()
                with patch.object(command.stacks.secrets, "select_directory") as select_directory:
                    code, stdout, stderr = _invoke(
                        ["eval", "run", "--kind", command.CANDIDATE_KIND, *flags], **_run_kwargs(host),
                    )
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn(detail, stderr)
                self.assertNotIn("/fictitious/", stderr)
                select_directory.assert_not_called()
                self.assertEqual((host.calls, host.reads, host.lock_records), ([], [], []))
                (retry_argv,) = report.command_runs(stderr.partition(" Fix: ")[2])
                retry = parser.parse_args(retry_argv)
                self.assertEqual(retry.command_path, "eval run")
                self.assertEqual(retry.stack, CI_STACK)
                if "--slice" in flags and "smoke" in flags:
                    self.assertIn(", ".join((*runlists.CANDIDATE, runlists.CANDIDATE_KEPT)), stderr)
                    self.assertIsNone(retry.slice)

    def test_later_slices_flags_are_checked_before_admission(self) -> None:
        host = EvalHost()
        with patch.object(command.stacks.secrets, "select_directory"):
            code, stdout, stderr = _invoke([
                "eval", "run", "--kind", command.CANDIDATE_KIND, "--stack", CI_STACK,
                "--slice", LOOKUP, "--slice", "guardrails", "--generation", "fictitious-generation",
            ], **_run_kwargs(host))
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn("--generation is not valid for slice 'guardrails'", stderr)
        self.assertEqual((host.calls, host.lock_records), ([], []))
        (retry_argv,) = report.command_runs(stderr.partition(" Fix: ")[2])
        retry = build_parser().parse_args(retry_argv)
        self.assertEqual(retry.slice, [LOOKUP, "guardrails"])
        self.assertIsNone(retry.generation)


class CandidateSuites(unittest.TestCase):
    def setUp(self) -> None:
        self.checkout = _reference_checkout(self.enterContext(tempfile.TemporaryDirectory()))
        _copy_sibling_artifacts(self.checkout)
        self.midday = datetime(2099, 1, 5, 12, tzinfo=_nightly_start().tzinfo)
        self.night = self.midday.replace(hour=window.QUIET_WINDOW_START_HOUR)
        self.end = (self.night + timedelta(days=1)).replace(hour=window.QUIET_WINDOW_END_HOUR)

    def run_candidate(self, host: EvalHost, **kwargs: Any) -> tuple[int, str, str, dict[str, list[Any]]]:
        return _invoke_engine_command(host, kind=command.CANDIDATE_KIND, checkout=self.checkout, **kwargs)

    def test_unnamed_list_runs_in_order_and_skips_a_missing_slice(self) -> None:
        loaded = load_set(self.checkout / SET_ROOT).loaded
        assert loaded is not None
        slices = dict(loaded.slices)
        slices.pop("judgments", None)
        without_judgments = replace(loaded, slices=slices)
        host = EvalHost()
        with (
            patch.object(command, "load_set_with_courts", return_value=evalset.EvalSetLoadResult(loaded=without_judgments)),
            patch.object(command.record, "write_rows", wraps=command.record.write_rows) as writer,
        ):
            # The full list holds pipe-last-mile, which reads the sibling's live generation.
            live_sample = json.dumps({**_sibling_row(self.checkout), "state": "live"}) + "\n"
            code, stdout, stderr, _ = self.run_candidate(
                host, slice_name=None, clock=lambda: self.night, generation_reply=live_sample,
            )
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertEqual([line for line in stdout.splitlines() if line.startswith("suite:")], [
            f"suite: ok — {index} of {len(runlists.CANDIDATE)}: {name}, run {RUN_ID}"
            for index, name in enumerate(runlists.CANDIDATE, 1)
        ])
        self.assertEqual([line for line in stdout.splitlines() if line.startswith("skip:")], [
            "skip: ok — judgments: not in this eval set",
        ])
        rows = [call.args[2] for call in writer.call_args_list]
        self.assertEqual([row.slice for row in rows], [name for name in runlists.CANDIDATE if name in slices])
        self.assertEqual({(row.kind, row.stack) for row in rows}, {(command.CANDIDATE_KIND, CI_STACK)})
        self.assertEqual(host.locks, {})

        with patch.object(command, "load_set_with_courts", return_value=evalset.EvalSetLoadResult(loaded=without_judgments)):
            code, stdout, stderr, _ = self.run_candidate(EvalHost(), slice_name="judgments")
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertIn("load: refuse — unknown slice 'judgments'", stdout)
        self.assertNotIn("skip:", stdout)
        self.assertNotIn("record:", stdout)

    def test_narrowed_list_uses_its_order_and_remembers_an_earlier_failure(self) -> None:
        code, stdout, stderr, _ = self.run_candidate(
            EvalHost(), slice_name="general-smoke", second_slice_name="extraction", clock=lambda: self.night,
            verdicts={"extraction": False, "general-smoke": True},
        )
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertEqual([line for line in stdout.splitlines() if line.startswith("suite:")], [
            f"suite: ok — 1 of 2: extraction, run {RUN_ID}",
            f"suite: ok — 2 of 2: general-smoke, run {RUN_ID}",
        ])
        self.assertEqual([line.split()[1] for line in stdout.splitlines() if line.startswith("gate:")], ["refuse", "ok"])

    def test_engine_list_admission_refuses_office_hours_or_nonroot_before_any_suite(self) -> None:
        for uid, detail in ((0, "outside the quiet window"), (1000, "root privileges are required")):
            with self.subTest(uid=uid):
                host = EvalHost(effective_uid=uid)
                code, stdout, stderr, _ = self.run_candidate(
                    host, slice_name="general-smoke", second_slice_name="extraction", clock=lambda: self.midday,
                )
                self.assertEqual((code, stderr), (1, ""), stdout)
                self.assertTrue(stdout.startswith(f"admission: refuse — {detail}"), stdout)
                self.assertEqual(len(stdout.splitlines()), 1)
                self.assertEqual((host.calls, host.lock_records), ([], []))
                (retry_argv,) = report.command_runs(stdout.split(" as root", 1)[0])
                retry = build_parser().parse_args(retry_argv)
                self.assertEqual((retry.kind, retry.stack, retry.slice), (
                    command.CANDIDATE_KIND, CI_STACK, ["general-smoke", "extraction"],
                ))
                self.assertEqual(retry.force, uid == 0)

    def test_engine_free_list_has_no_admission_and_refuses_force(self) -> None:
        with patch.object(window, "window_judgement", wraps=window.window_judgement) as judge_window:
            for forced in (False, True):
                with self.subTest(forced=forced):
                    host = EvalHost()
                    code, stdout, stderr, _ = self.run_candidate(
                        host, slice_name="extraction", clock=lambda: self.midday, flags=("--force",) if forced else (),
                    )
                    self.assertEqual(code, int(forced), stdout)
                    self.assertNotIn("admission:", stdout)
                    self.assertEqual(host.lock_records, [])
                    if forced:
                        self.assertEqual((stdout, host.calls), ("", []))
                        self.assertIn("--force requires at least one suite that reaches the engine", stderr)
                        (retry_argv,) = report.command_runs(stderr.partition(" Fix: ")[2])
                        self.assertFalse(build_parser().parse_args(retry_argv).force)
                    else:
                        self.assertEqual(stderr, "")
                        self.assertIn("gate: ok", stdout)
        judge_window.assert_not_called()

    def test_force_admits_mixed_list_and_checkpoints_each_pass(self) -> None:
        for start, forced in ((self.midday, True), (self.night, False)):
            with (
                self.subTest(start=start),
                patch.object(window, "window_judgement", wraps=window.window_judgement) as judge_window,
                patch.object(window, "deadline_checkpoint", wraps=window.deadline_checkpoint) as checkpoint,
                patch.object(command.record, "write_rows", wraps=command.record.write_rows) as writer,
            ):
                code, stdout, stderr, _ = self.run_candidate(
                    EvalHost(), slice_name="general-smoke", second_slice_name="extraction",
                    clock=lambda start=start: start, flags=("--force",),
                )
                self.assertEqual((code, stderr), (0, ""), stdout)
                self.assertTrue(stdout.startswith("admission: ok"), stdout)
                self.assertIn(f"suite: ok — 1 of 2: extraction, run {RUN_ID}", stdout)
                judge_window.assert_called_once_with(start, str(start.tzinfo))
                self.assertEqual([call.args[1] for call in checkpoint.call_args_list], [self.end, self.end])
                self.assertEqual([(call.args[2].slice, call.args[2].forced) for call in writer.call_args_list], [
                    ("extraction", False), ("general-smoke", forced),
                ])

    def test_each_engine_pass_records_its_start_under_the_shared_deadline(self) -> None:
        host = ChallengerHost()
        now = self.night
        minute = timedelta(minutes=1)
        conditions = Mock(return_value=EngineConditions(None, None, "fictitious reading"))

        def advance(_context: RunContext) -> SliceResult:
            nonlocal now
            now += minute
            return SliceResult(True, "fictitious passing result\n", ())

        with (
            patch.object(window, "window_judgement", wraps=window.window_judgement) as judge_window,
            patch.object(window, "deadline_checkpoint", wraps=window.deadline_checkpoint) as checkpoint,
            patch.object(command.record, "write_rows", wraps=command.record.write_rows) as writer,
        ):
            code, stdout, stderr, _ = self.run_candidate(
                host, slice_name="guardrails", second_slice_name="general-smoke",
                clock=lambda: now, on_run=advance, conditions=conditions,
            )
        self.assertEqual((code, stderr), (0, ""), stdout)
        judge_window.assert_called_once()
        self.assertEqual([call.args[1] for call in checkpoint.call_args_list], [self.end, self.end])
        self.assertEqual([(call.args[2].slice, call.args[2].started_at) for call in writer.call_args_list], [
            ("general-smoke", self.night), ("guardrails", self.night + minute),
        ])
        self.assertEqual([call.args for call in conditions.call_args_list], [
            (self.night, self.night + minute), (self.night + minute, self.night + 2 * minute),
        ])
        self.assertEqual((host.acquisitions, host.releases), (1, 1))

    def test_engine_list_holds_the_lock_from_admission_through_its_engine_free_passes(self) -> None:
        host = EvalHost()
        held_at_pass: list[bool] = []
        real_run_body = command._run_body

        def observe(request: Any, seams: Any, pass_value: Any) -> Any:
            held_at_pass.append(backuplock.ENGINE_LOCK.path in host.locks)
            return real_run_body(request, seams, pass_value)

        with patch.object(command, "_run_body", side_effect=observe):
            code, stdout, stderr, _ = self.run_candidate(
                host, slice_name="general-smoke", second_slice_name="extraction", clock=lambda: self.night,
            )
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertIn("engine lock taken", next(line for line in stdout.splitlines() if line.startswith("admission:")))
        self.assertEqual(held_at_pass, [True, True])
        self.assertEqual(host.locks, {})
        record_path, holder = host.lock_records[0]
        self.assertEqual(record_path, backuplock.ENGINE_LOCK.path)
        self.assertEqual(json.loads(holder)["command"], "gideon eval run --kind candidate --stack ci")

    def test_candidate_refuses_a_held_engine_lock_by_name_without_waiting(self) -> None:
        host = ChallengerHost()
        holder = backuplock.Record("fictitious engine holder", os.getpid() + 1, self.night)
        host.locks[backuplock.ENGINE_LOCK.path] = holder.to_json()
        sleep = Mock()
        code, stdout, stderr, _ = self.run_candidate(
            host, slice_name="general-smoke", clock=lambda: self.night, sleep=sleep,
        )
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertIn(f"the engine lock is held by {holder.command}", stdout)
        self.assertNotIn("record:", stdout)
        sleep.assert_not_called()
        self.assertEqual((host.acquisitions, host.releases), (0, 0))

    def test_deadline_between_suites_refuses_every_undispatched_pass(self) -> None:
        now = self.night
        write_rows = command.record.write_rows

        def record_at_deadline(*args: Any) -> str | None:
            nonlocal now
            outcome = write_rows(*args)
            now = self.end
            return outcome

        with (
            patch.object(window, "window_judgement", wraps=window.window_judgement) as judge_window,
            patch.object(command.record, "write_rows", side_effect=record_at_deadline) as writer,
        ):
            code, stdout, stderr, _ = self.run_candidate(EvalHost(), slice_name=None, clock=lambda: now)
        self.assertEqual((code, stderr), (1, ""), stdout)
        judge_window.assert_called_once()
        writer.assert_called_once()
        self.assertEqual(writer.call_args.args[2].slice, runlists.CANDIDATE[0])
        self.assertEqual(stdout.count("gate: ok"), 1, stdout)
        self.assertEqual([line.partition(" Fix: ")[0] for line in stdout.splitlines() if line.startswith("suite: refuse")], [
            f"suite: refuse — {index} of {len(runlists.CANDIDATE)}: {name} did not start before the deadline {self.end.isoformat()}"
            for index, name in enumerate(runlists.CANDIDATE[1:], 2)
        ])
        first_refused = next(line for line in stdout.splitlines() if line.startswith("suite: refuse"))
        (retry_argv,) = report.command_runs(first_refused.partition(" Fix: ")[2])
        retry = build_parser().parse_args(retry_argv)
        self.assertEqual((retry.kind, retry.slice), (command.CANDIDATE_KIND, list(runlists.CANDIDATE[1:])))

    def test_an_explicit_width_survives_the_admission_and_deadline_retries(self) -> None:
        host = EvalHost()
        code, stdout, stderr, _ = self.run_candidate(
            host, slice_name="extraction", second_slice_name=LOOKUP, clock=lambda: self.midday, flags=("--width", "1"),
        )
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertTrue(stdout.startswith("admission: refuse — outside the quiet window"), stdout)
        (retry_argv,) = report.command_runs(stdout)
        retry = build_parser().parse_args(retry_argv)
        self.assertEqual((retry.slice, retry.width, retry.force), (["extraction", LOOKUP], 1, True))

        now = self.night
        write_rows = command.record.write_rows

        def record_at_deadline(*args: Any) -> str | None:
            nonlocal now
            outcome = write_rows(*args)
            now = self.end
            return outcome

        with patch.object(command.record, "write_rows", side_effect=record_at_deadline):
            code, stdout, stderr, _ = self.run_candidate(
                EvalHost(), slice_name="extraction", second_slice_name=LOOKUP, clock=lambda: now,
                flags=("--width", "1"),
            )
        self.assertEqual((code, stderr), (1, ""), stdout)
        refused = next(line for line in stdout.splitlines() if line.startswith("suite: refuse"))
        (retry_argv,) = report.command_runs(refused.partition(" Fix: ")[2])
        retry = build_parser().parse_args(retry_argv)
        self.assertEqual((retry.kind, retry.slice, retry.width), (command.CANDIDATE_KIND, [LOOKUP], 1))

    def test_the_pipe_suite_requires_the_candidates_own_sample_live(self) -> None:
        sample = _sibling_row(self.checkout)
        host = EvalHost()
        code, stdout, stderr, _ = self.run_candidate(
            host, slice_name=lastmile_slice.SLICE_NAME, clock=lambda: self.night,
            generation_reply=json.dumps(sample) + "\n",
        )
        self.assertEqual((code, stderr), (1, ""), stdout)
        refusal = next(line for line in stdout.splitlines() if line.startswith("preconditions: refuse"))
        self.assertIn(
            f"generation {sample['gen_id']} is built on the {CI_STACK} stack "
            f"and {lastmile_slice.SLICE_NAME} requires a live generation",
            refusal,
        )
        self.assertNotIn("without --generation", refusal)
        promote, retry_argv = report.command_runs(refusal.partition(" Fix: ")[2])
        self.assertEqual(tuple(promote), ("index", "promote", sample["gen_id"]))
        retry = build_parser().parse_args(retry_argv)
        self.assertEqual(
            (retry.kind, retry.slice, retry.generation), (command.CANDIDATE_KIND, [lastmile_slice.SLICE_NAME], None),
        )
        lookups = [text for _argv, text in host.calls if text is not None and "index_generations" in text]
        self.assertTrue(lookups and all(sample["gen_id"] in text for text in lookups), lookups)


class WeeklySuites(unittest.TestCase):
    def setUp(self) -> None:
        self.checkout = _reference_checkout(self.enterContext(tempfile.TemporaryDirectory()))
        _copy_sibling_artifacts(self.checkout)
        loaded = load_set(self.checkout / SET_ROOT).loaded
        assert loaded is not None
        self.loaded = loaded
        self.day = _nightly_start().replace(hour=12)
        self.end = self.day.replace(hour=window.NIGHTLY_START_HOUR)

    def run_weekly(
        self, host: EvalHost, slice_name: str | None = RETRIEVAL, *, reranker: bool = True,
        stack_name: str = PRODUCTION_STACK, **kwargs: Any,
    ) -> tuple[int, str, str, dict[str, list[Any]]]:
        kwargs.setdefault("clock", lambda: self.day)
        count = len(runlists.WEEKLY_SHIPPED) + len(runlists.WEEKLY_ARMS) * len(runlists.WEEKLY_ARM_SUITES)
        ids = iter(str(UUID(int=index)) for index in range(1, count + 1))
        with patch.object(command, "has_reranker", return_value=reranker):
            return _invoke_engine_command(
                host, slice_name=slice_name, stack_name=stack_name, kind=command.WEEKLY_KIND,
                checkout=self.checkout, run_id_factory=ids.__next__, **kwargs,
            )

    def read_written_metrics(
        self, writer: Mock, _host: Host, _directory: PathLike, run_id: str,
    ) -> tuple[command.record.ComparandRun | None, report.Problem | None]:
        (row, results), = (call.args[2:] for call in writer.call_args_list if call.args[2].run_id == run_id)
        return command.record.ComparandRun(
            run_id, row.slice, row.eval_set_version, row.set_digest, row.repeats, row.kind,
            row.partial, row.generation_id, row.overrides, row.stack,
            tuple((result.case_id, result.repeat, result.metrics) for result in results),
        ), None

    def test_unnamed_weekly_order_and_rows_and_named_narrowing_on_ci(self) -> None:
        for names, stack_name in (((), PRODUCTION_STACK), ((TRAP, RETRIEVAL), CI_STACK)):
            with self.subTest(names=names, stack=stack_name):
                host = EvalHost()
                with patch.object(command.record, "write_rows", wraps=command.record.write_rows) as writer:
                    code, stdout, stderr, observed = self.run_weekly(
                        host, names[0] if names else None, second_slice_name=names[1] if names else None,
                        stack_name=stack_name,
                    )
                self.assertEqual((code, stderr), (0, ""), stdout)
                expanded = runlists.weekly_passes(names)
                assert isinstance(expanded, tuple)
                ids = [str(UUID(int=index)) for index in range(1, len(expanded) + 1)]
                self.assertEqual([line for line in stdout.splitlines() if line.startswith("suite:")], [
                    f"suite: ok — {index} of {len(expanded)}: {entry.slice}"
                    + (f", baseline {entry.arm}" if entry.arm else "") + f", run {run_id}"
                    for index, (entry, run_id) in enumerate(zip(expanded, ids, strict=True), 1)
                ])
                shipped_ids = {entry.slice: run_id for entry, run_id in zip(expanded, ids, strict=True) if entry.arm is None}
                expected = [
                    (entry, run_id) for entry, run_id in zip(expanded, ids, strict=True)
                    if entry.arm != "plan-off" and entry.slice in self.loaded.slices
                ]
                rows = [call.args[2] for call in writer.call_args_list]
                self.assertEqual([row.run_id for row in rows], [run_id for _, run_id in expected])
                for (entry, _), row, context in zip(expected, rows, observed["contexts"], strict=True):
                    spec = SLICE_RUNNERS[entry.slice]
                    self.assertEqual((row.slice, row.stack, row.kind), (entry.slice, stack_name, command.WEEKLY_KIND))
                    self.assertEqual(is_plain_run(spec, row.overrides), entry.arm is None)
                    facts = row.overrides[spec.door_facts_key]
                    if entry.arm is None:
                        self.assertNotIn("baseline", facts)
                        self.assertNotIn("weekly", row.overrides)
                    else:
                        self.assertEqual(facts["baseline"], entry.arm)
                        self.assertEqual(facts["turn_overrides"], command.baselines.BASELINES[entry.arm])
                        self.assertEqual(row.overrides["weekly"], {"arm": entry.arm, "beside": shipped_ids[entry.slice]})
                    if entry.slice == "judgments":
                        named = None if entry.arm is None else command.baselines.BASELINES[entry.arm]
                        effective = turn_config.effective_config(named, reranker=True)
                        assert not isinstance(effective, turn_config.OverrideRefusal)
                        plan = effective["query_plan"]
                        self.assertEqual(facts[QUERY_PLAN_KEY], plan)
                        self.assertEqual(context.turn_overrides, {**(named or {}), "query_plan": plan})
                        self.assertEqual(context.baseline, entry.arm)
                self.assertEqual(stdout.count("engine lock taken"), 1)
                self.assertEqual(host.locks, {})

    def test_equal_hash_skips_each_matching_arm_with_and_without_the_reranker(self) -> None:
        for reranker, skipped in ((True, ("plan-off",)), (False, runlists.WEEKLY_ARMS)):
            with self.subTest(reranker=reranker):
                probe = Mock(return_value=None)
                with patch.object(command.record, "write_rows", wraps=command.record.write_rows) as writer:
                    code, stdout, stderr, observed = self.run_weekly(EvalHost(), reranker=reranker, research_probe=probe)
                self.assertEqual((code, stderr), (0, ""), stdout)
                self.assertEqual([line for line in stdout.splitlines() if line.startswith("skip:")], [
                    f"skip: ok — {RETRIEVAL}: {arm} equals the shipped configuration" for arm in skipped
                ])
                expected = 1 + len(runlists.WEEKLY_ARMS) - len(skipped)
                self.assertEqual((writer.call_count, probe.call_count, len(observed["contexts"])), (expected,) * 3)

    def test_judgments_reads_both_recorded_runs_and_reports_the_pair(self) -> None:
        if absent_from_export(SET_ROOT / "slices" / "judgments", ROOT):
            self.skipTest("in an export the judgments slice's lists and cases are absent")
        name = "judgments"
        case_id = select_cases(self.loaded, name).counted[0]
        result = SliceResult(True, "Fictitious judgments result\n", (
            CaseResult(case_id, 1, "pass", {"top_ten": [], "ndcg_at_10": 0.5}),
        ))
        write_rows = command.record.write_rows
        with (
            patch.object(command.record, "write_rows", wraps=write_rows) as writer,
            patch.object(command.record, "read_run_metrics", side_effect=lambda *args: self.read_written_metrics(writer, *args)) as reader,
        ):
            code, stdout, stderr, _ = self.run_weekly(EvalHost(), name, on_run=Mock(return_value=result))
        self.assertEqual((code, stderr), (0, ""), stdout)
        shipped, *arms = (call.args[2] for call in writer.call_args_list)
        self.assertEqual([call.args[-1] for call in reader.call_args_list], [
            run_id for arm in arms for run_id in (arm.run_id, shipped.run_id)
        ])
        self.assertEqual(len(arms), 2)
        for arm in arms:
            self.assertIn(f"beside: ok — judgments pair, tested run {arm.run_id}, comparand run {shipped.run_id}", stdout)
        self.assertNotIn("admission:", stdout)

    def test_decision_beside_reads_a_whole_shipped_run_even_after_a_red_gate(self) -> None:
        case_id = select_cases(self.loaded, RETRIEVAL).counted[0]
        pass_result = SliceResult(True, "Fictitious retrieval result\n", (
            CaseResult(case_id, 1, "pass", {"held_gold_passages": 1, "met_in_evidence": 1, "end": "complete"}),
        ))
        for shipped_passed in (False, True):
            with (
                self.subTest(shipped_passed=shipped_passed),
                patch.object(command.record, "write_rows", wraps=command.record.write_rows) as writer,
                patch.object(command.record, "read_run_metrics", side_effect=lambda *args: self.read_written_metrics(writer, *args)) as reader,
                patch.object(command, "_paired_decision", wraps=command._paired_decision) as paired,
            ):
                failed = replace(pass_result, verdict=False)
                outcomes = (pass_result, failed, failed) if shipped_passed else (failed, pass_result, pass_result)
                code, stdout, stderr, _ = self.run_weekly(EvalHost(), on_run=Mock(side_effect=outcomes))
                self.assertEqual((code, stderr), (int(not shipped_passed), ""), stdout)
                self.assertEqual([line.startswith("gate: ok") for line in stdout.splitlines() if line.startswith("gate:")], [
                    shipped_passed, not shipped_passed, not shipped_passed,
                ])
                shipped, *arms = (call.args[2] for call in writer.call_args_list)
                self.assertEqual(len(arms), 2)
                self.assertEqual([call.args[-1] for call in reader.call_args_list], [shipped.run_id] * 2)
                self.assertEqual([call.kwargs for call in paired.call_args_list], [
                    {"requested_repeats": 1, "completed_repeats": 1},
                ] * 2)
                self.assertEqual(stdout.count(f"beside: ok — in-evidence vs {shipped.run_id}:"), 2)

    def test_partial_or_unrecorded_shipped_runs_leave_arm_unpaired(self) -> None:
        passing = SliceResult(True, "Fictitious passing result\n", ())
        for partial in (True, False):
            with (
                self.subTest(partial=partial),
                patch.object(command.record, "write_rows", side_effect=(None if partial else "fictitious write failure", None, None)) as writer,
                patch.object(command.record, "read_run_metrics") as reader,
            ):
                code, stdout, stderr, _ = self.run_weekly(EvalHost(), on_run=Mock(side_effect=(
                    window.WindowOverrun(self.end) if partial else passing, passing, passing,
                )))
                self.assertEqual((code, stderr), (1, ""), stdout)
                self.assertEqual(stdout.count("beside: ok — unpaired, the shipped pass of this slice was not recorded whole"), 2)
                reader.assert_not_called()
                shipped, *arms = (call.args[2] for call in writer.call_args_list)
                self.assertEqual(shipped.partial, partial)
                self.assertEqual([row.overrides["weekly"]["beside"] for row in arms], [None, None])

    def test_incomplete_arm_fails_the_weekly_but_read_refusal_does_not(self) -> None:
        passing = SliceResult(True, "Fictitious passing result\n", ())
        problem = report.Problem("fictitious metrics read failed", "Inspect the record logs.")
        for partial, write_failed in ((True, False), (False, True), (False, False)):
            with (
                self.subTest(partial=partial, write_failed=write_failed),
                patch.object(command.record, "write_rows", side_effect=(None, "fictitious write failure" if write_failed else None, None)),
                patch.object(command.record, "read_run_metrics", return_value=(None, problem)),
            ):
                code, stdout, stderr, _ = self.run_weekly(EvalHost(), on_run=Mock(side_effect=(
                    passing, window.WindowOverrun(self.end) if partial else passing, passing,
                )))
                self.assertEqual((code, stderr), (int(partial or write_failed), ""), stdout)
                self.assertEqual(stdout.count(f"beside: ok — reading unavailable: {problem.problem}"), 1 if partial or write_failed else 2)
                self.assertNotIn(problem.fix, stdout)

    def test_outside_weekly_day_refuses_before_suites_or_forces_to_quiet_deadline(self) -> None:
        weekday = self.day + timedelta(days=2)
        quiet_end = window.window_judgement(weekday, str(weekday.tzinfo)).end
        for force in (False, True):
            with (
                self.subTest(force=force),
                patch.object(window, "weekly_judgement", wraps=window.weekly_judgement) as judge_window,
                patch.object(window, "deadline_checkpoint", wraps=window.deadline_checkpoint) as checkpoint,
                patch.object(command.record, "write_rows", wraps=command.record.write_rows) as writer,
            ):
                code, stdout, stderr, _ = self.run_weekly(EvalHost(), clock=lambda: weekday, flags=("--force",) if force else ())
                self.assertEqual((code, stderr), (0 if force else 1, ""), stdout)
                judge_window.assert_called_once()
                if force:
                    self.assertIn(f"forced, deadline {quiet_end.isoformat()}", stdout)
                    self.assertEqual([call.args[1] for call in checkpoint.call_args_list], [quiet_end] * 3)
                    self.assertEqual([call.args[2].forced for call in writer.call_args_list], [True] * 3)
                else:
                    self.assertTrue(stdout.startswith("admission: refuse — outside the weekly window"), stdout)
                    self.assertNotIn("suite:", stdout)
                    writer.assert_not_called()

    def test_wait_stops_at_weekly_deadline_and_each_undispatched_pass_names_its_own_retry(self) -> None:
        now = self.end - timedelta(seconds=30)
        host = ChallengerHost()
        holder = backuplock.Record("fictitious holder", os.getpid() + 1, self.day)
        host.locks[backuplock.ENGINE_LOCK.path] = holder.to_json()
        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            nonlocal now
            sleeps.append(seconds)
            now += timedelta(seconds=seconds)

        code, stdout, stderr, _ = self.run_weekly(host, clock=lambda: now, sleep=sleep, flags=("--force",))
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertEqual(sleeps, [30])
        self.assertIn(f"weekly window ended at {self.end.isoformat()}", stdout)
        self.assertIn("The next weekly fires Saturday at 07:00 office time", stdout)
        self.assertEqual(stdout.count("suite: refuse"), len(runlists.WEEKLY_ARMS))
        self.assertNotIn("record:", stdout)
        refused = [line for line in stdout.splitlines() if line.startswith("suite: refuse")]
        retries = []
        for line in refused:
            (argv,) = report.command_runs(line.partition(" Fix: ")[2])
            retries.append(build_parser().parse_args(argv))
        self.assertEqual([(retry.kind, retry.slice, retry.baseline) for retry in retries], [
            ("manual", [RETRIEVAL], arm) for arm in runlists.WEEKLY_ARMS
        ])
        self.assertEqual(host.locks[backuplock.ENGINE_LOCK.path], holder.to_json())

    def test_missing_judgments_skips_each_unnamed_pass_and_named_slice_refuses(self) -> None:
        slices = {name: ids for name, ids in self.loaded.slices.items() if name != "judgments"}
        without_judgments = replace(self.loaded, slices=slices)
        loaded = evalset.EvalSetLoadResult(loaded=without_judgments)
        with patch.object(command, "load_set_with_courts", return_value=loaded):
            code, stdout, stderr, _ = self.run_weekly(EvalHost(), None)
            self.assertEqual((code, stderr), (0, ""), stdout)
            self.assertEqual(stdout.count("skip: ok — judgments: not in this eval set"), 1 + len(runlists.WEEKLY_ARMS))
            code, stdout, stderr, _ = self.run_weekly(EvalHost(), "judgments")
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertIn("load: refuse — unknown slice 'judgments'", stdout)
        self.assertNotIn("skip:", stdout)

    def test_no_live_production_generation_skips_the_shipped_and_arm_passes(self) -> None:
        code, stdout, stderr, _ = self.run_weekly(EvalHost(), generation_reply="")
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertEqual(stdout.count(f"skip: ok — {RETRIEVAL}: no live"), 1 + len(runlists.WEEKLY_ARMS))
        self.assertNotIn("record:", stdout)

    def test_conflicting_scheduled_arm_is_refused_before_admission(self) -> None:
        registry = dict(SLICE_RUNNERS)
        registry[RETRIEVAL] = replace(registry[RETRIEVAL], required_overrides={"query_plan": "on"})
        with patch.object(command, "SLICE_RUNNERS", registry):
            code, stdout, stderr, _ = self.run_weekly(EvalHost())
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn("requires query_plan='on', but the arm sets 'off'", stderr)
        (argv,) = report.command_runs(stderr.partition(" Fix: ")[2])
        retry = build_parser().parse_args(argv)
        self.assertEqual((retry.kind, retry.slice, retry.baseline), (command.WEEKLY_KIND, [RETRIEVAL], None))

    def test_incompatible_weekly_flags_refuse_before_any_stage(self) -> None:
        for flags, detail in (
            (("--baseline", "plan-off"), "--baseline cannot be combined"),
            (("--override", "query_plan=off"), "--override cannot be combined"),
            (("--set", "/fictitious/set"), "--set cannot be combined"),
            (("--ranked", "/fictitious/ranking"), "--ranked cannot be combined"),
            (("--assessed", "/fictitious/assessments"), "--assessed cannot be combined"),
            (("--slice", "extraction"), "outside the weekly run list"),
            (("--decision", "--against", RUN_ID), "--decision records its own kind"),
            (("--slice", RETRIEVAL, "--unsigned"), "--unsigned requires --kind manual"),
            (("--slice", RETRIEVAL, "--tuning"), "--tuning requires --kind manual"),
            (("--slice", SYNTHESIS, "--thinking-budget", "off"), "--thinking-budget requires --kind manual"),
            (("--stack", CI_STACK, "--challenger"), "--challenger cannot use --kind weekly-off"),
        ):
            with self.subTest(flags=flags):
                host = EvalHost()
                code, stdout, stderr = _invoke(["eval", "run", "--kind", command.WEEKLY_KIND, *flags], **_run_kwargs(host))
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn(detail, stderr)
                self.assertEqual((host.calls, host.lock_records), ([], []))
                (argv,) = report.command_runs(stderr.partition(" Fix: ")[2])
                retry = build_parser().parse_args(argv)
                if retry.kind == command.WEEKLY_KIND:
                    self.assertEqual(retry.stack, PRODUCTION_STACK)
                    self.assertIsNone(retry.baseline)


class ListProofCommands(unittest.TestCase):
    def test_proof_script_commands_reach_admission_or_refuse_with_the_stack_fix(self) -> None:
        if absent_from_export(".scratch", ROOT):
            self.skipTest("the box proof script is outside the public export")
        script = ROOT / ".scratch/slice-4/assets/39-on-box.sh"
        commands = tuple(
            shlex.split(line)
            for line in script.read_text(encoding="utf-8").splitlines()
            if line.lstrip().startswith("proof_eval ")
        )
        self.assertEqual(len(commands), 5)
        expected = (
            (command.WEEKLY_KIND, PRODUCTION_STACK, ("judgments", POISONED_PREMISE), False, 1, "admission: refuse"),
            (command.WEEKLY_KIND, PRODUCTION_STACK, ("judgments", POISONED_PREMISE), True, 0, "admission: ok"),
            (command.CANDIDATE_KIND, CI_STACK, ("judgments", UNANSWERABLE), True, 0, "admission: ok"),
            (command.CANDIDATE_KIND, CI_STACK, ("extraction", "judgments"), False, 0, "suite: ok"),
            (command.CANDIDATE_KIND, PRODUCTION_STACK, ("judgments",), False, 1, ""),
        )
        parser = build_parser()
        weekday = (_nightly_start() + timedelta(days=2)).replace(hour=12)
        for words, (kind, stack_name, names, force, exit_code, first_row) in zip(commands, expected, strict=True):
            with self.subTest(argv=words):
                self.assertEqual(words[3:8], ["python3", "-B", "-m", "gideon", "eval"])
                argv = words[7:]
                args = parser.parse_args(argv)
                self.assertEqual((args.kind, args.stack, args.slice, args.force), (kind, stack_name, list(names), force))
                host = EvalHost()
                with (
                    patch.object(command.stacks.secrets, "select_directory"),
                    patch.object(command, "_run_body", return_value=command._RunBodyOutcome(0, skipped=True)) as run_pass,
                ):
                    code, stdout, stderr = _invoke(argv, **{**_run_kwargs(host), "clock": lambda: weekday})
                self.assertEqual(code, exit_code, stdout + stderr)
                self.assertEqual(host.calls, [])
                # A candidate holds the engine lock from its admission; the weekly takes it in its first engine pass.
                self.assertEqual(bool(host.lock_records), kind == command.CANDIDATE_KIND and first_row == "admission: ok")
                if first_row == "":
                    self.assertEqual(stdout, "")
                    self.assertIn("--kind candidate requires --stack ci", stderr)
                    (retry_argv,) = report.command_runs(stderr.partition(" Fix: ")[2])
                    retry = parser.parse_args(retry_argv)
                    self.assertEqual((retry.kind, retry.stack, retry.slice), (kind, CI_STACK, list(names)))
                else:
                    self.assertEqual(stderr, "")
                    self.assertTrue(stdout.startswith(first_row), stdout)
                self.assertEqual(run_pass.called, exit_code == 0)


class BaselineFlags(unittest.TestCase):
    def test_smoke_refuses_retrieval_arms_before_any_stage(self) -> None:
        for flag, value in (("--baseline", "plan-on"), ("--override", "query_plan=on")):
            with self.subTest(flag=flag):
                host = EvalHost()
                code, stdout, stderr = _invoke(
                    ["eval", "run", "--slice", "smoke", "--stack", CI_STACK, flag, value],
                    **_run_kwargs(host),
                )
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn(f"{flag} is not valid for slice 'smoke', which runs under the shipped configuration", stderr)
                self.assertIn(report.command("eval run --slice smoke --stack ci"), stderr)
                self.assertEqual(host.calls, [])
                self.assertEqual(host.lock_records, [])

    def test_each_incompatible_flag_refuses_before_rows_and_prints_a_parseable_fix(self) -> None:
        cases = (
            (
                ("--slice", "extraction", "--stack", "ci"),
                "--baseline is not valid for slice 'extraction', which does not call /turn",
                ["extraction"], False, False, "eval run --slice extraction --stack ci",
            ),
            (
                ("--slice", "judgments", "--stack", "ci", "--ranked", "/tmp/fictitious-ranked-file"),
                "--baseline cannot be combined with --ranked",
                ["judgments"], True, False, "eval run --slice judgments --baseline {baseline} --stack ci",
            ),
            (
                ("--challenger", "--stack", "ci"),
                "--challenger cannot be combined with --baseline",
                None, False, True, "eval run --challenger --stack ci",
            ),
        )
        for flags, detail, names, keeps_baseline, challenger_flag, retry_template in cases:
            for baseline in command.baselines.BASELINES:
                with self.subTest(flags=flags, baseline=baseline):
                    host = ChallengerHost()
                    with patch.object(command.stacks.secrets, "select_directory") as select_directory:
                        code, stdout, stderr = _invoke(["eval", "run", "--baseline", baseline, *flags], **_run_kwargs(host))
                    self.assertEqual((code, stdout), (1, ""))
                    retry_text = report.command(retry_template.format(baseline=baseline))
                    self.assertEqual(stderr, f"gideon eval run: {detail} Fix: Run {retry_text}, then retry.\n")
                    self.assertNotIn("/tmp/fictitious-ranked-file", stderr)
                    select_directory.assert_not_called()
                    self.assertEqual((host.calls, host.reads, host.exists_calls, host.lock_records), ([], [], [], []))
                    match = re.search(r"Fix: Run (?:sudo python3 -m )?gideon (eval run .+), then retry\.", stderr)
                    assert match is not None, stderr
                    retry = build_parser().parse_args(shlex.split(match.group(1)))
                    self.assertEqual((retry.slice, retry.challenger), (names, challenger_flag))
                    self.assertEqual(retry.baseline, baseline if keeps_baseline else None)
                    self.assertEqual(retry.stack, "ci")
                    self.assertIsNone(retry.ranked)

    def test_nightly_checks_every_slice_before_printing_a_suite_row(self) -> None:
        for names in (("judgments", "extraction"), ("extraction", "judgments")):
            with self.subTest(names=names):
                host = ChallengerHost()
                with patch.object(command.stacks.secrets, "select_directory") as select_directory:
                    code, stdout, stderr = _invoke([
                        "eval", "run", "--kind", "nightly", "--stack", "ci",
                        "--slice", names[0], "--slice", names[1], "--baseline", "off",
                    ], **_run_kwargs(host))
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn("--baseline is not valid for slice 'extraction'", stderr)
                select_directory.assert_not_called()
                self.assertEqual((host.calls, host.reads, host.lock_records), ([], [], []))
                match = re.search(r"Fix: Run (?:sudo python3 -m )?gideon (eval run .+), then retry\.", stderr)
                assert match is not None, stderr
                retry = build_parser().parse_args(shlex.split(match.group(1)))
                self.assertEqual(retry.slice, list(names))
                self.assertEqual((retry.baseline, retry.kind, retry.stack), (None, "nightly", "ci"))


class OverrideFlags(unittest.TestCase):
    """Retrieval arm refusals before any stage row, and the retries they print."""

    def assert_refuses_before_rows(self, *flags: str) -> str:
        host = ChallengerHost()
        with patch.object(command.stacks.secrets, "select_directory"):
            code, stdout, stderr = _invoke(["eval", "run", *flags], **_run_kwargs(host))
        self.assertEqual((code, stdout), (1, ""), stderr)
        self.assertEqual(len(stderr.splitlines()), 1, stderr)
        self.assertEqual((host.calls, host.reads, host.exists_calls, host.lock_records), ([], [], [], []))
        return stderr

    def assert_retry_passes_flags(self, stderr: str) -> argparse.Namespace:
        match = re.search(r"Fix: Run (?:sudo python3 -m )?gideon (eval run .+), then retry\.", stderr)
        assert match is not None, stderr
        argv = shlex.split(match[1])
        retry = build_parser().parse_args(argv)
        if not retry.challenger and any(
            absent_from_export(SET_ROOT / "slices" / name, ROOT) for name in retry.slice
        ):
            # In an export the judgments slice's lists and cases are absent: the retry is parsed, not run.
            return retry
        host = ChallengerHost(build_box=False) if retry.challenger else EvalHost(effective_uid=1000)
        with patch.object(command.stacks.secrets, "select_directory"):
            code, stdout, retry_stderr = _invoke(argv, **_run_kwargs(host))
        self.assertEqual((code, retry_stderr), (1, ""), stdout)
        if retry.challenger:
            self.assertIn(f"challenger: refuse — {nogpu.NOT_BUILD_BOX_DETAIL}", stdout)
        else:
            rows = stdout.splitlines()
            self.assertEqual(sum(line.startswith("load: ok — ") for line in rows), len(retry.slice), stdout)
            self.assertEqual(sum(
                line.startswith("preconditions: refuse — root privileges are required") for line in rows
            ), len(retry.slice), stdout)
        return retry

    def test_arm_conflicting_with_a_composite_part_refuses_before_rows(self) -> None:
        name = "fictitious-composite"
        part = "fictitious-planned-part"
        spec = replace(
            SLICE_RUNNERS["smoke"], research_reference=True,
            part_required_overrides={part: SLICE_RUNNERS[EXISTENCE].required_overrides},
        )
        with patch.dict(SLICE_RUNNERS, {name: spec}):
            for flags in (("--baseline", "plan-off"), ("--override", "query_plan=off")):
                with self.subTest(flags=flags):
                    stderr = self.assert_refuses_before_rows("--slice", name, *flags, "--override", "collapse=off")
                    problem, marker, fix = stderr.strip().partition(" Fix: Run ")
                    self.assertIn(f"slice '{part}' requires query_plan='on', but the arm sets 'off'", problem)
                    self.assertTrue(marker and fix.endswith(", then retry."), stderr)
                    words = shlex.split(fix.removesuffix(", then retry."))
                    retry = build_parser().parse_args(words[words.index("eval"):])
                    self.assertEqual(retry.slice, [name])
                    self.assertIsNone(retry.baseline)
                    self.assertEqual(retry.override, [("collapse", "off")])

    def test_incompatible_flags_refuse_and_the_printed_retries_pass(self) -> None:
        ranked_path = "/tmp/fictitious-ranked-file"
        cases = (
            (("--slice", "judgments", "--ranked", ranked_path), "--override cannot be combined with --ranked",
             ["judgments"], True, None),
            (("--slice", "judgments", "--baseline", "plan-off", "--ranked", ranked_path),
             "--baseline and --override cannot be combined with --ranked", ["judgments"], True, "plan-off"),
            (("--slice", "research-qa-synthesis", "--thinking-budget", "off"),
             "--thinking-budget cannot be combined with --override", ["research-qa-synthesis"], False, None),
            (("--challenger", "--stack", CI_STACK), "--challenger cannot be combined with --override", None, False, None),
            (("--slice", "extraction"), "--override is not valid for slice 'extraction', which does not call /turn",
             ["extraction"], False, None),
            (("--slice", "extraction", "--baseline", "plan-off"),
             "--baseline and --override are not valid for slice 'extraction', which does not call /turn",
             ["extraction"], False, None),
        )
        for flags, problem, slices, keeps_override, baseline in cases:
            with self.subTest(flags=flags):
                stderr = self.assert_refuses_before_rows(*flags, "--override", "stage2_depth=2")
                self.assertEqual(stderr.partition(" Fix: ")[0], f"gideon eval run: {problem}")
                self.assertNotIn(ranked_path, stderr)
                retry = self.assert_retry_passes_flags(stderr)
                self.assertEqual((retry.slice, retry.baseline), (slices, baseline))
                self.assertEqual(retry.override, [("stage2_depth", "2")] if keeps_override else None)
                self.assertIsNone(retry.ranked)
                self.assertEqual(retry.challenger, "--challenger" in flags)
                self.assertEqual(retry.thinking_budget, "off" if "--thinking-budget" in flags else None)

    def test_merge_refusals_print_one_content_free_line_before_any_row(self) -> None:
        for baseline, pairs, problem in OVERRIDE_REFUSALS:
            with self.subTest(rule=problem.problem):
                baseline_flags = () if baseline is None else ("--baseline", baseline)
                override_flags = (arg for key, value in pairs for arg in ("--override", f"{key}={value}"))
                stderr = self.assert_refuses_before_rows("--slice", "judgments", *baseline_flags, *override_flags)
                self.assertEqual(stderr, f"gideon eval run: {problem.problem} Fix: {problem.fix}\n")

    def test_retries_keep_force_only_when_every_slice_still_reaches_the_engine(self) -> None:
        planned = ("--override", "query_plan=on")
        ranked = ("--slice", "judgments", "--ranked", "/tmp/fictitious-ranked-file")
        cases = (
            (("--kind", "nightly", "--slice", "judgments", "--slice", "general-smoke", *planned),
             ["judgments", "general-smoke"], "nightly", False, None, None),
            ((*ranked, *planned), ["judgments"], "manual", True, None, [("query_plan", "on")]),
            ((*ranked, "--baseline", "plan-on", "--override", "stage2_depth=2"),
             ["judgments"], "manual", True, "plan-on", [("stage2_depth", "2")]),
        )
        for flags, slices, kind, force, baseline, overrides in cases:
            with self.subTest(flags=flags):
                stderr = self.assert_refuses_before_rows(*flags, "--force")
                retry = self.assert_retry_passes_flags(stderr)
                self.assertEqual((retry.slice, retry.kind, retry.force), (slices, kind, force))
                self.assertEqual((retry.baseline, retry.override), (baseline, overrides))
                self.assertIsNone(retry.ranked)

    def test_suite_retries_keep_the_supplied_set_and_the_arm(self) -> None:
        set_dir = "/tmp/fictitious-eval-set"
        planned = ("--override", "query_plan=on")
        cases = (
            (("--slice", "judgments", "--slice", "research-qa-retrieval"),
             "more than one --slice requires --kind nightly", ["judgments", "research-qa-retrieval"], "nightly"),
            (("--slice", "judgments", "--slice", "judgments"),
             "a slice was named more than once", ["judgments"], "manual"),
        )
        for flags, problem, slices, kind in cases:
            with self.subTest(problem=problem):
                stderr = self.assert_refuses_before_rows(*flags, "--set", set_dir, *planned)
                self.assertEqual(stderr.partition(" Fix: ")[0], f"gideon eval run: {problem}")
                self.assertNotIn(set_dir, stderr)
                match = re.search(r"Fix: Run (?:sudo python3 -m )?gideon (eval run .+), then retry\.", stderr)
                assert match is not None, stderr
                retry = build_parser().parse_args(shlex.split(match[1]))
                self.assertEqual((retry.slice, retry.set, retry.kind), (slices, "<dir>", kind))
                self.assertEqual(retry.override, [("query_plan", "on")])

    def test_multiline_json_is_reprinted_as_a_single_shell_quoted_value(self) -> None:
        shipped_weights = turn_config.RETRIEVAL_CONFIG["hierarchy.weights"]
        assert isinstance(shipped_weights, Mapping)
        weights = dict.fromkeys(shipped_weights, 0.125)
        stderr = self.assert_refuses_before_rows(
            "--slice", "judgments", "--ranked", "/tmp/fictitious-ranked-file",
            "--override", "hierarchy.weights=" + json.dumps(weights, indent=2),
        )
        retry = self.assert_retry_passes_flags(stderr)
        (key, raw), = retry.override
        self.assertEqual(key, "hierarchy.weights")
        self.assertEqual(raw, json.dumps(weights, separators=(",", ":")))
        self.assertEqual(command.baselines.read_override_value(raw), weights)


class ThinkingBudgetFlags(unittest.TestCase):
    """The full-turn eval arm is checked before any stage, so a refused run sends no turn."""

    def test_incompatible_thinking_budget_refusals_offer_a_parseable_retry(self) -> None:
        max_tokens = RESEARCH_CONFIG["max_tokens"]
        assert type(max_tokens) is int
        budget = 29
        selected = ("--slice", "research-qa-synthesis")
        range_problem = f"--thinking-budget requires an integer from 1 to {max_tokens} or off"
        cases = (
            (0, selected, range_problem, "off"),
            (max_tokens + 1, selected, range_problem, "off"),
            (budget, ("--slice", "judgments"), "--thinking-budget is not valid for slice 'judgments'", budget),
            (budget, (*selected, "--ranked", "/tmp/fictitious-ranked-list", "--tuning"),
             "--thinking-budget cannot be combined with --ranked", budget),
            (budget, (*selected, "--baseline", "off"), "--thinking-budget cannot be combined with --baseline", budget),
            (budget, ("--challenger",), "--thinking-budget cannot be combined with --challenger", budget),
            (budget, (*selected, "--decision", "--against", RUN_ID),
             "--thinking-budget cannot be combined with --decision", budget),
            (budget, (*selected, "--kind", "nightly"), "--thinking-budget requires --kind manual", budget),
            (budget, (*selected, "--kind", "smoke"), "--thinking-budget requires --kind manual", budget),
            (budget, (*selected, "--kind", "nightly", "--slice", "judgments"),
             "--thinking-budget is not valid for slice 'judgments'", budget),
        )
        for value, flags, problem, retry_budget in cases:
            with self.subTest(value=value, flags=flags):
                host = ChallengerHost()
                with patch.object(command.stacks.secrets, "select_directory") as select_directory:
                    code, stdout, stderr = _invoke(
                        ["eval", "run", "--stack", "ci", "--thinking-budget", str(value), *flags],
                        **_run_kwargs(host),
                    )
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn(problem, stderr)
                self.assertNotIn("/tmp/fictitious-ranked-list", stderr)
                select_directory.assert_not_called()
                self.assertEqual((host.calls, host.reads, host.exists_calls, host.lock_records), ([], [], [], []))

                match = re.search(r"Fix: Run (?:sudo python3 -m )?gideon (eval run .+), then retry\.", stderr)
                assert match is not None, stderr
                retry = build_parser().parse_args(shlex.split(match.group(1)))
                self.assertEqual((retry.kind, retry.stack, retry.thinking_budget), ("manual", "ci", retry_budget))
                self.assertEqual(len(retry.slice), 1)
                self.assertTrue(SLICE_RUNNERS[retry.slice[0]].accepts_thinking_budget)
                if flags[:2] == selected:
                    self.assertEqual(retry.slice, [selected[1]])
                self.assertEqual((retry.ranked, retry.baseline, retry.against), (None, None, None))
                self.assertFalse(retry.challenger or retry.decision)
                self.assertEqual(retry.tuning, "--tuning" in flags)

    def test_preconditions_retry_keeps_the_thinking_budget_and_tuning(self) -> None:
        budget = 29
        slice_name = "research-qa-synthesis"
        generation_name = _generation_row()["gen_id"]
        host = EvalHost(effective_uid=1)
        code, stdout, stderr = _invoke([
            "eval", "run", "--slice", slice_name, "--thinking-budget", str(budget),
            "--generation", generation_name, "--tuning",
        ], **_run_kwargs(host))
        self.assertEqual((code, stderr), (1, ""), stdout)
        command_path = (
            f"eval run --slice {slice_name} --thinking-budget {budget} "
            f"--generation {generation_name} --tuning"
        )
        self.assertEqual(
            stdout.splitlines()[-1],
            "preconditions: refuse — root privileges are required "
            f"Fix: Run python3 -m gideon {command_path} as root, for example with sudo.",
        )
        retry = build_parser().parse_args(shlex.split(command_path))
        self.assertEqual((retry.slice, retry.thinking_budget, retry.generation), ([slice_name], budget, generation_name))
        self.assertTrue(retry.tuning)


class SamplingFlags(unittest.TestCase):
    def parse_retries(self, text: str) -> list[argparse.Namespace]:
        commands = re.findall(r"(?:sudo python3 -m )?gideon (eval run .+?)(?= and |, then retry\.)", text)
        self.assertTrue(commands, text)
        parser = build_parser()
        return [parser.parse_args(shlex.split(retry)) for retry in commands]

    def test_each_instruction_flag_refusal_offers_a_parseable_manual_retry(self) -> None:
        version = str(RESEARCH_CONFIG[INSTRUCTION])
        unknown = "legal-instruction-fictitious-unregistered@1"
        selected = ("--slice", SYNTHESIS)
        other = ("--slice", "guardrails-legal")
        cases = (
            (unknown, selected, f"--instruction requires one of: {', '.join(INSTRUCTION_IDS)}", (SYNTHESIS,)),
            (version, (), "--instruction requires a slice", (RETRIEVAL,)),
            (version, ("--slice", "judgments"), "--instruction is not valid for slice 'judgments'", (RETRIEVAL,)),
            (version, (*selected, *selected), "a slice was named more than once", (SYNTHESIS,)),
            (version, (*selected, *other), "--instruction runs one slice at a time", (SYNTHESIS, other[1])),
            (version, (*selected, "--against", RUN_ID), "--against requires --decision", (SYNTHESIS,)),
            (version, (*other, "--tuning"), "--tuning is not valid for slice 'guardrails-legal'", (other[1],)),
            *((version, (*selected, "--kind", kind), "--instruction requires --kind manual", (SYNTHESIS,))
              for kind in ("smoke", "nightly", command.CANDIDATE_KIND, command.WEEKLY_KIND)),
            *((version, (*selected, *conflict), f"--instruction cannot be combined with {conflict[0]}", (SYNTHESIS,))
              for conflict in (
                  ("--ranked", "/tmp/fictitious-ranked-list", "--tuning"), ("--baseline", "off"),
                  ("--override", "collapse=off"), ("--challenger",),
                  ("--thinking-budget", "off"), ("--sampling", SAMPLING_IDS[0]), ("--decision", "--against", RUN_ID),
              )),
        )
        for value, flags, detail, names in cases:
            with self.subTest(value=value, flags=flags):
                host = ChallengerHost()
                with patch.object(command.stacks.secrets, "select_directory") as select_directory:
                    code, stdout, stderr = _invoke(
                        ["eval", "run", "--stack", CI_STACK, "--instruction", value, *flags], **_run_kwargs(host),
                    )
                self.assertEqual((code, stdout), (1, ""), stderr)
                self.assertNotIn(unknown, stderr)
                self.assertNotIn("/tmp/fictitious-ranked-list", stderr)
                select_directory.assert_not_called()
                self.assertEqual((host.calls, host.reads, host.exists_calls, host.lock_records), ([], [], [], []))

                if "--thinking-budget" in flags or "--sampling" in flags:
                    args = build_parser().parse_args(["eval", "run", "--instruction", value, *flags])
                    problem = command._instruction_flag_problem(args, (SYNTHESIS,), value, "", selection="")
                    assert problem is not None
                    self.assertEqual(problem.problem, detail)
                    retry, = self.parse_retries(problem.fix)
                    self.assertEqual((retry.instruction, retry.sampling, retry.thinking_budget), (version, None, None))
                    conflict = "--thinking-budget" if "--thinking-budget" in flags else "--sampling"
                    self.assertIn(f"{conflict} cannot be combined with --instruction", stderr)
                    reverse, = self.parse_retries(stderr)
                    self.assertIsNone(reverse.instruction)
                    self.assertEqual(getattr(reverse, conflict[2:].replace("-", "_")), flags[-1])
                    continue
                self.assertIn(detail, stderr)
                retries = self.parse_retries(stderr)
                self.assertEqual([retry.slice for retry in retries], [[name] for name in names])
                expected_id = RESEARCH_CONFIG[INSTRUCTION] if value == unknown else value
                for retry in retries:
                    self.assertEqual((retry.kind, retry.stack, retry.instruction), ("manual", CI_STACK, expected_id))
                    self.assertEqual((retry.ranked, retry.baseline, retry.override, retry.thinking_budget, retry.against),
                                     (None, None, None, None, None))
                    self.assertFalse(retry.challenger or retry.decision)
                    self.assertEqual(retry.tuning, "--tuning" in flags and SLICE_RUNNERS[retry.slice[0]].accepts_selection)

    def test_each_sampling_flag_refusal_offers_a_parseable_manual_retry(self) -> None:
        set_id = "card-instruct@1"
        unknown = "fictitious-private-sampling-id"
        selected = ("--slice", SYNTHESIS)
        other = ("--slice", "guardrails-legal")
        cases = (
            (unknown, selected, f"--sampling requires one of: {', '.join(SAMPLING_IDS)}", (SYNTHESIS,)),
            (set_id, (), "--sampling requires a slice", (RETRIEVAL,)),
            (set_id, ("--slice", "judgments"), "--sampling is not valid for slice 'judgments'", (RETRIEVAL,)),
            (set_id, (*selected, *selected), "a slice was named more than once", (SYNTHESIS,)),
            (set_id, (*selected, *other), "--sampling runs one slice at a time", (SYNTHESIS, other[1])),
            (set_id, (*selected, "--against", RUN_ID), "--against requires --decision", (SYNTHESIS,)),
            (set_id, (*other, "--tuning"), "--tuning is not valid for slice 'guardrails-legal'", (other[1],)),
            *((set_id, (*selected, "--kind", kind), "--sampling requires --kind manual", (SYNTHESIS,))
              for kind in ("smoke", "nightly", command.CANDIDATE_KIND, command.WEEKLY_KIND)),
            *((set_id, (*selected, *conflict), f"--sampling cannot be combined with {conflict[0]}", (SYNTHESIS,))
              for conflict in (
                  ("--ranked", "/tmp/fictitious-ranked-list", "--tuning"), ("--baseline", "off"),
                  ("--override", "collapse=off"), ("--challenger",), ("--decision", "--against", RUN_ID),
              )),
        )
        for value, flags, detail, names in cases:
            with self.subTest(value=value, flags=flags):
                host = ChallengerHost()
                with patch.object(command.stacks.secrets, "select_directory") as select_directory:
                    code, stdout, stderr = _invoke(
                        ["eval", "run", "--stack", CI_STACK, "--sampling", value, *flags], **_run_kwargs(host),
                    )
                self.assertEqual((code, stdout), (1, ""), stderr)
                self.assertIn(detail, stderr)
                self.assertNotIn(unknown, stderr)
                self.assertNotIn("/tmp/fictitious-ranked-list", stderr)
                select_directory.assert_not_called()
                self.assertEqual((host.calls, host.reads, host.exists_calls, host.lock_records), ([], [], [], []))

                retries = self.parse_retries(stderr)
                self.assertEqual([retry.slice for retry in retries], [[name] for name in names])
                expected_id = RESEARCH_CONFIG[SAMPLING] if value == unknown else value
                for retry in retries:
                    self.assertEqual((retry.kind, retry.stack, retry.sampling), ("manual", CI_STACK, expected_id))
                    self.assertEqual((retry.ranked, retry.baseline, retry.override, retry.thinking_budget, retry.against),
                                     (None, None, None, None, None))
                    self.assertFalse(retry.challenger or retry.decision)
                    self.assertEqual(retry.tuning, "--tuning" in flags and SLICE_RUNNERS[retry.slice[0]].accepts_selection)

    def test_sampling_and_thinking_budget_refuse_each_other_with_parseable_retries(self) -> None:
        set_id = "card-instruct@1"
        argv = ["eval", "run", "--slice", SYNTHESIS, "--sampling", set_id, "--thinking-budget", "off"]
        host = ChallengerHost()
        code, stdout, stderr = _invoke(argv, **_run_kwargs(host))
        self.assertEqual((code, stdout, host.calls), (1, "", []), stderr)
        self.assertIn("--thinking-budget cannot be combined with --sampling", stderr)
        retry, = self.parse_retries(stderr)
        self.assertEqual((retry.slice, retry.thinking_budget, retry.sampling), ([SYNTHESIS], "off", None))

        args = build_parser().parse_args(argv)
        problem = command._sampling_flag_problem(args, (SYNTHESIS,), args.sampling, "", selection="")
        assert problem is not None
        self.assertEqual(problem.problem, "--sampling cannot be combined with --thinking-budget")
        retry, = self.parse_retries(problem.fix)
        self.assertEqual((retry.slice, retry.thinking_budget, retry.sampling), ([SYNTHESIS], None, set_id))

    def test_each_instruction_retry_keeps_only_the_flags_its_slice_accepts(self) -> None:
        version = str(RESEARCH_CONFIG[INSTRUCTION])
        cases = (
            (("--instruction", "fictitious-instruction@1", "--keep", "/root/fictitious-answers.jsonl"), {SYNTHESIS: (False, True)}),
            (("--instruction", version, "--tuning", "--slice", "guardrails-legal"),
             {SYNTHESIS: (True, False), "guardrails-legal": (False, False)}),
        )
        for flags, expected in cases:
            with self.subTest(flags=flags):
                host = ChallengerHost()
                code, stdout, stderr = _invoke(["eval", "run", "--slice", SYNTHESIS, *flags], **_run_kwargs(host))
                self.assertEqual((code, stdout, host.calls), (1, "", []), stderr)
                self.assertNotIn("fictitious-answers", stderr)
                retries = self.parse_retries(stderr)
                for retry in retries:
                    self.assertEqual(retry.instruction, version)
                self.assertEqual(
                    {retry.slice[0]: (retry.tuning, retry.keep is not None) for retry in retries}, expected,
                )

    def test_invalid_sampling_preserves_the_kept_slice_and_path_placeholder(self) -> None:
        for name in cross_judge.SLICES:
            with self.subTest(name=name):
                code, stdout, stderr = _invoke([
                    "eval", "run", "--slice", name, "--sampling", "fictitious-sampling@1",
                    "--keep", "/root/fictitious-answers.jsonl",
                ], **_run_kwargs(ChallengerHost()))
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn("--sampling requires one of", stderr)
                retry, = self.parse_retries(stderr)
                self.assertEqual((retry.slice, retry.keep, retry.sampling), ([name], "<file>", RESEARCH_CONFIG[SAMPLING]))

    def test_invalid_instruction_preserves_the_kept_slice_and_path_placeholder(self) -> None:
        for name in cross_judge.SLICES:
            with self.subTest(name=name):
                code, stdout, stderr = _invoke([
                    "eval", "run", "--slice", name, "--instruction", "fictitious-instruction@1",
                    "--keep", "/root/fictitious-answers.jsonl",
                ], **_run_kwargs(ChallengerHost()))
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn("--instruction requires one of", stderr)
                retry, = self.parse_retries(stderr)
                self.assertEqual(
                    (retry.slice, retry.keep, retry.instruction), ([name], "<file>", RESEARCH_CONFIG[INSTRUCTION]),
                )

    def test_each_sampling_retry_keeps_only_the_flags_its_slice_accepts(self) -> None:
        set_id = "card-instruct@1"
        cases = (
            (("--sampling", "fictitious-sampling@1", "--keep", "/root/fictitious-answers.jsonl"), {SYNTHESIS: (False, True)}),
            (("--sampling", set_id, "--tuning", "--slice", "guardrails-legal"),
             {SYNTHESIS: (True, False), "guardrails-legal": (False, False)}),
        )
        for flags, expected in cases:
            with self.subTest(flags=flags):
                host = ChallengerHost()
                code, stdout, stderr = _invoke(["eval", "run", "--slice", SYNTHESIS, *flags], **_run_kwargs(host))
                self.assertEqual((code, stdout, host.calls), (1, "", []), stderr)
                self.assertNotIn("fictitious-answers", stderr)
                retries = self.parse_retries(stderr)
                self.assertEqual(
                    {retry.slice[0]: (retry.tuning, retry.keep is not None) for retry in retries}, expected,
                )

    def test_instruction_facts_and_served_ids_follow_the_reader_and_slice(self) -> None:
        version = str(RESEARCH_CONFIG[INSTRUCTION])
        for name in ("guardrails-legal", planted_slice.SLICE_NAME):
            for sibling, named in ((False, False), (False, True), (True, False), (True, True)):
                with self.subTest(slice=name, sibling=sibling, named=named):
                    host = EvalHost()
                    peer = Mock()
                    digest = turn_hash(turn_config.RETRIEVAL_CONFIG)
                    peer.run_bounded.return_value = subprocess.CompletedProcess([], 0, f"{digest} on\n".encode(), b"")
                    reader = treeconfig.SiblingReader(peer, ROOT) if sibling else treeconfig.IN_PROCESS
                    flags = ("--instruction", version) if named else ()
                    with patch.object(command, "has_reranker", return_value=True):
                        code, stdout, stderr, observed = _invoke_engine_command(
                            host, slice_name=name, stack_name=PRODUCTION_STACK, kind="manual", flags=flags, reader=reader,
                        )
                    self.assertEqual((code, stderr), (0, ""), stdout)
                    context, = observed["contexts"]
                    local = not sibling and name == "guardrails-legal"
                    sampling = RESEARCH_CONFIG[SAMPLING] if local else None
                    instruction = version if named or local else None
                    self.assertEqual(context.research_ids, (sampling, instruction))
                    detail = next(row for row in stdout.splitlines() if row.startswith("preconditions: ok"))
                    self.assertIn(f", sampling {sampling or 'shipped'}, instruction {instruction or 'shipped'}", detail)
                    if sibling:
                        request = json.loads(peer.run_bounded.call_args.kwargs["input"])
                        self.assertEqual(request.get(INSTRUCTION), version if named else None)
                    if not named:
                        continue
                    self.assertEqual(context.turn_overrides, {INSTRUCTION: version})
                    sql, = (payload for _, payload in host.calls if payload is not None and "INSERT INTO eval_runs" in payload)
                    line = next(line for line in sql.splitlines() if line.startswith("\\set overrides "))
                    facts = json.loads(read_psql_set(line, "overrides"))
                    self.assertEqual(facts[research_qa_slice.RUN_KEY], {INSTRUCTION: version})
                    key = SLICE_RUNNERS[name].door_facts_key
                    assert key is not None
                    self.assertEqual(facts[key][TURN_OVERRIDES_KEY], {INSTRUCTION: version})
                    if name == "guardrails-legal":
                        self.assertIn("reference reason: run uses an instruction arm", stdout.splitlines())

    def test_legal_guardrails_record_only_the_sampling_id_and_skip_the_reference(self) -> None:
        set_id = RESEARCH_CONFIG[SAMPLING]
        assert valid_sampling(set_id)
        host = EvalHost()
        with patch.object(command, "has_reranker", return_value=True):
            code, stdout, stderr, observed = _invoke_engine_command(
                host, slice_name="guardrails-legal", stack_name=PRODUCTION_STACK, kind="manual", flags=("--sampling", set_id),
            )
        self.assertEqual((code, stderr), (0, ""), stdout)
        context, = observed["contexts"]
        overrides = {SAMPLING: set_id}
        self.assertEqual(context.turn_overrides, overrides)
        self.assertEqual(context.expected_config_hash, turn_hash(turn_config.RETRIEVAL_CONFIG))

        sql, = (payload for _, payload in host.calls if payload is not None and "INSERT INTO eval_runs" in payload)
        line = next(line for line in sql.splitlines() if line.startswith("\\set overrides "))
        facts = json.loads(read_psql_set(line, "overrides"))
        self.assertEqual(facts[research_qa_slice.RUN_KEY], overrides)
        self.assertEqual(facts["research"][TURN_OVERRIDES_KEY], overrides)
        self.assertEqual(facts["research"][CONFIG_HASH_KEY], context.expected_config_hash)
        preconditions = next(row for row in stdout.splitlines() if row.startswith("preconditions: ok"))
        self.assertIn(f", sampling {set_id}", preconditions)
        self.assertIn("reference: uncompared", stdout.splitlines())
        self.assertIn("reference reason: run uses a sampling arm", stdout.splitlines())


class SelectionFlags(unittest.TestCase):
    """Selection flags and the command's record guard over planted runners."""

    slice_name = "research-qa-retrieval"
    counted = "fictitious-tuning-case"
    held_out = "fictitious-held-out-case"
    unsigned = "fictitious-selected-unsigned-case"
    outside_unsigned = "fictitious-unselected-unsigned-case"
    outside_held_out = "fictitious-unselected-held-out-case"

    def setUp(self) -> None:
        selected = (self.counted, self.held_out, self.unsigned)
        active = (*selected, self.outside_unsigned, self.outside_held_out)
        cases: dict[str, evalset.Case] = {
            case_id: {"id": case_id, "suite": "research-qa", "category": "retrieval"}
            for case_id in active
        }
        self.loaded = LoadedSet(
            version="eval-v1",
            cases_by_file={"fictitious.jsonl": tuple(cases.values())},
            cases_by_id=cases,
            active_ids=active,
            slices={self.slice_name: selected},
            slice_lists={self.slice_name: {"fictitious": selected}},
            digest="fictitious-set-digest",
            unsigned_ids=frozenset({self.unsigned, self.outside_unsigned}),
            held_out_ids=frozenset({self.held_out, self.outside_held_out}),
        )

    def run_results(
        self, host: EvalHost, result: SliceResult, *flags: str,
    ) -> tuple[int, str, str, dict[str, list[Any]]]:
        # The fictitious set's lists are not the committed reference's, so a plain run reads an absent one.
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(command, "load_set_with_courts", return_value=evalset.EvalSetLoadResult(loaded=self.loaded)),
            patch.object(command.research_door, "probe", return_value=None),
        ):
            checkout = _reference_checkout(directory)
            shutil.copy2(ROOT / "models.lock", checkout / "models.lock")
            return _invoke_engine_command(
                host, slice_name=self.slice_name, stack_name=PRODUCTION_STACK, kind="manual",
                checkout=checkout, on_run=lambda _context: result, flags=flags,
            )

    def assert_no_record(self, host: EvalHost, stdout: str) -> None:
        self.assertNotIn("record:", stdout)
        self.assertNotIn("gate:", stdout)
        _assert_no_verdict_line(self, stdout)
        self.assertFalse(any("INSERT INTO eval_runs" in (sql or "") for _, sql in host.calls))

    def test_incompatible_selection_flags_refuse_before_any_rows(self) -> None:
        selected_slice = ("--slice", self.slice_name)
        cases: list[tuple[tuple[str, ...], str]] = [(
            (*selected_slice, "--unsigned", "--tuning"),
            "--unsigned and --tuning cannot be combined",
        )]
        for flag in ("--unsigned", "--tuning"):
            cases.extend((
                (("--slice", "judgments", flag), f"{flag} is not valid for slice 'judgments'"),
                ((*selected_slice, flag, "--decision", "--against", RUN_ID),
                 f"{flag} cannot be combined with --decision"),
                ((*selected_slice, flag, "--kind", "smoke"), f"{flag} requires --kind manual"),
                ((*selected_slice, flag, "--kind", "nightly", "--slice", "smoke"), f"{flag} is not valid for slice 'smoke'"),
                (("--slice", "smoke", "--kind", "nightly", flag), f"{flag} is not valid for slice 'smoke'"),
                ((*selected_slice, "--slice", "research-qa-synthesis", flag, "--kind", "nightly",
                  "--set", "/fictitious/set"), f"{flag} requires --kind manual"),
                ((*selected_slice, "--slice", "research-qa-synthesis", flag, "--set", "/fictitious/set"),
                 f"{flag} runs one slice at a time"),
                ((*selected_slice, *selected_slice, flag), f"{flag} runs one slice at a time"),
                (("--challenger", flag), f"--challenger cannot be combined with {flag}"),
            ))
        for flags, problem in cases:
            with self.subTest(flags=flags):
                host = ChallengerHost()
                with patch.object(command.stacks.secrets, "select_directory") as select_directory:
                    code, stdout, stderr = _invoke(
                        ["eval", "run", "--stack", "ci", *flags], **_run_kwargs(host),
                    )
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn(problem, stderr)
                if "--challenger" not in flags and "is not valid for slice" not in problem:
                    self.assertIn(repr(flags[1]), stderr)
                select_directory.assert_not_called()
                self.assertEqual((host.calls, host.reads, host.exists_calls, host.lock_records), ([], [], [], []))
                if "--challenger" in flags:
                    match = re.search(r"Fix: Run (?:sudo python3 -m )?gideon (eval run .+), then retry\.", stderr)
                    assert match is not None, stderr
                    retry = build_parser().parse_args(shlex.split(match.group(1)))
                    self.assertFalse(retry.unsigned or retry.tuning or retry.decision)
                    continue
                if "is not valid for slice" in problem:
                    denied = problem.rsplit(" ", 1)[1].strip("'")
                    self.assertIn(f"Fix: Remove {next(given for given in ("--unsigned", "--tuning") if given in flags)} when running --slice {denied}, then retry.", stderr)
                    continue
                # Each printed run keeps its selection flag and is manual, one per
                # slice, so following the fix reads no case the run did not ask for.
                retries = [
                    build_parser().parse_args(shlex.split(command_text))
                    for command_text in re.findall(
                        r"(?:sudo python3 -m )?gideon (eval run .+?)(?= and | or |, then retry\.)", stderr,
                    )
                ]
                named = list(dict.fromkeys(flags[i + 1] for i, flag in enumerate(flags) if flag == "--slice"))
                given = {flag for flag in ("--unsigned", "--tuning") if flag in flags}
                self.assertEqual(len(retries), len(named) * len(given), stderr)
                for retry in retries:
                    self.assertEqual(len(retry.slice), 1)
                    self.assertIn(retry.slice[0], named)
                    self.assertEqual(retry.kind, "manual")
                    self.assertFalse(retry.decision)
                    self.assertEqual(retry.stack, "ci")
                    self.assertEqual(retry.set, "<dir>" if "--set" in flags else None)
                    self.assertEqual(int(retry.unsigned) + int(retry.tuning), 1)
                    self.assertIn("--unsigned" if retry.unsigned else "--tuning", given)

    def test_unsigned_guard_requires_flag_slice_membership_and_boolean_mark(self) -> None:
        cases: tuple[tuple[tuple[str, ...], str, Mapping[str, results.JSONValue]], ...] = (
            ((), self.unsigned, {"unsigned": True}),
            (("--unsigned",), self.outside_unsigned, {"unsigned": True}),
            (("--unsigned",), self.unsigned, {}),
            (("--unsigned",), self.unsigned, {"unsigned": 1}),
            (("--unsigned",), self.counted, {"unsigned": True}),
            ((), self.counted, {"unsigned": True}),
        )
        for flags, case_id, metrics in cases:
            with self.subTest(flags=flags, case_id=case_id, metrics=metrics):
                host = EvalHost()
                response = SliceResult(True, "Fictitious result\n", (CaseResult(case_id, 1, "pass", metrics),))
                code, stdout, stderr, _ = self.run_results(host, response, *flags)
                self.assertEqual((code, stderr), (1, ""), stdout)
                self.assertIn(f"run: refuse — runner returned unsigned cases: {case_id}", stdout)
                self.assertIn("must select through the loader", stdout)
                self.assert_no_record(host, stdout)

    def test_tuning_guard_refuses_any_held_out_result_before_record(self) -> None:
        host = EvalHost()
        ids = (self.held_out, self.outside_held_out)
        response = SliceResult(
            True, "Fictitious tuning report\n", tuple(CaseResult(case_id, 1, "pass", {}) for case_id in ids),
        )
        code, stdout, stderr, _ = self.run_results(host, response, "--tuning")
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertIn(f"run: refuse — runner returned held-out cases: {' '.join(ids)}", stdout)
        self.assertIn("loader's tuning_cases", stdout)
        self.assert_no_record(host, stdout)

    def test_trap_tuning_guard_refuses_a_held_out_result_before_record(self) -> None:
        host = EvalHost()
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        held_out, *_ = select_cases(loaded, TRAP).held_out
        response = SliceResult(True, "Fictitious trap tuning report\n", (CaseResult(held_out, 1, "pass", {}),))
        with patch.object(command.research_door, "probe", return_value=None):
            code, stdout, stderr, _ = _invoke_engine_command(
                host, slice_name=TRAP, stack_name=PRODUCTION_STACK, kind="manual",
                on_run=lambda _context: response, flags=("--tuning",),
            )
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertIn(f"run: refuse — runner returned held-out cases: {held_out}", stdout)
        self.assertIn("loader's tuning_cases", stdout)
        self.assert_no_record(host, stdout)

    def test_recorded_selection_flags_and_run_details(self) -> None:
        plain = CaseResult(self.counted, 1, "pass", {})
        marked = CaseResult(self.unsigned, 1, "fail", {"unsigned": True})
        cases = (
            ((), (plain,), "1 unsigned excluded"),
            (("--unsigned",), (plain, marked), "1 unsigned run and marked"),
            (("--tuning",), (plain,), "tuning run read the tuning cases and no held-out case"),
        )
        generation_name = _generation_row()["gen_id"]
        for flags, rows, expected_detail in cases:
            with self.subTest(flags=flags):
                host = EvalHost()
                response = SliceResult(True, "Fictitious selection report\n", rows)
                code, stdout, stderr, observed = self.run_results(
                    host, response, *flags, "--baseline", "off", "--generation", generation_name,
                )
                self.assertEqual((code, stderr), (0, ""), stdout)
                run_line = next(line for line in stdout.splitlines() if line.startswith("run: ok"))
                self.assertIn(expected_detail, run_line)
                if flags == ("--unsigned",):
                    self.assertNotIn("unsigned excluded", run_line)
                context, = observed["contexts"]
                self.assertEqual((context.unsigned, context.tuning), ("--unsigned" in flags, "--tuning" in flags))
                self.assertEqual(context.turn_overrides, command.baselines.BASELINES["off"])
                self.assertEqual(context.generation.name, generation_name)
                sql, = (
                    payload for _, payload in host.calls
                    if payload is not None and "INSERT INTO eval_runs" in payload
                )
                line = next(line for line in sql.splitlines() if line.startswith("\\set overrides "))
                self.assertEqual(json.loads(read_psql_set(line, "overrides"))[research_qa_slice.RUN_KEY], {
                    "definition": research_qa_slice.DEFINITION_ID,
                    **{flag.removeprefix("--"): True for flag in flags},
                })
                self.assertEqual(sql.count("INSERT INTO eval_results"), len(rows))
                if "--unsigned" in flags:
                    case_binding = next(
                        line for line in sql.splitlines()
                        if re.fullmatch(r"\\set result_\d+_case_id " + repr(self.unsigned), line)
                    )
                    name = case_binding.split()[1].removesuffix("_case_id") + "_metrics"
                    metrics = next(line for line in sql.splitlines() if line.startswith(f"\\set {name} "))
                    self.assertEqual(json.loads(read_psql_set(metrics, name)), {"unsigned": True})

    def test_plan_off_baseline_sends_and_records_only_the_plan_override(self) -> None:
        response = SliceResult(True, "Fictitious baseline report\n", (CaseResult(self.counted, 1, "pass", {}),))
        code, stdout, stderr, shipped = self.run_results(EvalHost(), response)
        self.assertEqual((code, stderr), (0, ""), stdout)
        shipped_context, = shipped["contexts"]
        self.assertIsNone(shipped_context.turn_overrides)

        host = EvalHost()
        code, stdout, stderr, observed = self.run_results(host, response, "--baseline", "plan-off")
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertIn("baseline plan-off", stdout)
        context, = observed["contexts"]
        self.assertEqual(context.turn_overrides, {"query_plan": "off"})
        self.assertIsNotNone(context.expected_config_hash)
        self.assertEqual(context.expected_config_hash, shipped_context.expected_config_hash)
        sql, = (payload for _, payload in host.calls if payload is not None and "INSERT INTO eval_runs" in payload)
        line = next(line for line in sql.splitlines() if line.startswith("\\set overrides "))
        facts = json.loads(read_psql_set(line, "overrides"))["research"]
        self.assertEqual(facts["door"], "turn")
        self.assertEqual(facts["baseline"], "plan-off")
        self.assertEqual(facts["turn_overrides"], {"query_plan": "off"})
        self.assertEqual(facts["config_hash"], context.expected_config_hash)

    def test_records_a_baseline_an_override_and_both(self) -> None:
        """The Research preconditions row and the run record describe the same arm."""
        site_config = site.load_site(ROOT / "config/site.example.yaml").config
        models_lock = models.load_models_lock(ROOT / "models.lock").lock
        assert site_config is not None and models_lock is not None
        profile = models_lock.profile(site_config.hardware_profile)
        assert profile is not None
        reranker = profile.model(RERANK.role) is not None
        named = command.baselines.BASELINES["plan-off"]
        cases = (
            (("--baseline", "plan-off"), "plan-off", named, "baseline plan-off"),
            (("--override", "stage2_depth=2"), None, {"stage2_depth": 2}, "overrides stage2_depth"),
            (("--baseline", "plan-off", "--override", "stage2_depth=2"), "plan-off", {**named, "stage2_depth": 2},
             "baseline plan-off, overrides stage2_depth"),
        )
        response = SliceResult(True, "Fictitious baseline report\n", (CaseResult(self.counted, 1, "pass", {}),))
        for flags, baseline, overrides, label in cases:
            with self.subTest(flags=flags):
                host = EvalHost()
                code, stdout, stderr, _ = self.run_results(host, response, *flags)
                self.assertEqual((code, stderr), (0, ""), stdout)
                row, = (line for line in stdout.splitlines() if line.startswith("preconditions: ok — "))
                self.assertTrue(row.endswith(f"door {command.research_door.TURN_PATH} probed, {label}{LOCAL_RESEARCH_DETAIL}"), row)
                sql, = (payload for _, payload in host.calls if payload is not None and "INSERT INTO eval_runs" in payload)
                line = next(line for line in sql.splitlines() if line.startswith("\\set overrides "))
                facts = json.loads(read_psql_set(line, "overrides"))["research"]
                effective = turn_config.effective_config(overrides, reranker=reranker)
                assert not isinstance(effective, turn_config.OverrideRefusal)
                self.assertEqual(facts["turn_overrides"], overrides)
                self.assertEqual(facts["config_hash"], turn_hash(effective))
                if baseline is None:
                    self.assertNotIn("baseline", facts)
                else:
                    self.assertEqual(facts["baseline"], baseline)

    def test_tree_reader_admits_a_new_override_and_scores_against_its_hash(self) -> None:
        overrides = {"fictitious-tree-key": "on"}
        self.assertIsInstance(turn_config.effective_config(overrides, reranker=True), turn_config.OverrideRefusal)
        shipped = turn_config.effective_config(reranker=True)
        assert not isinstance(shipped, turn_config.OverrideRefusal)
        expected_hash = turn_hash({**shipped, **overrides})
        other_hash = sha256(b"fictitious different serving configuration").hexdigest()
        for served_hash in (expected_hash, other_hash):
            with self.subTest(served_hash=served_hash):
                reader = Mock(spec=treeconfig.Reader)
                reader.read.return_value = treeconfig.Answer(expected_hash, shipped["query_plan"])
                host = EvalHost()
                kwargs = _run_kwargs(host)
                research = ResearchQAHost()
                research.overrides = overrides
                research.config_hash = served_hash
                research.production_dir = Path(kwargs["rendered_dir"])
                research.turns_dir = Path(CI_ROOT)
                generation = research.generation
                host.generation_output = json.dumps({
                    "gen_id": generation.name, "corpus_lockfile": generation.corpus_lockfile, "state": generation.state,
                }) + "\n"
                coordinate = ("fictitious/tree-source", sha256(b"fictitious text").hexdigest(), 0, 4)
                chunk = research.add_chunk(coordinate)
                planted = {
                    case_id: {
                        **case, "question": f"Fictitious tree question for {case_id}",
                        "gold": [{"source_id": coordinate[0], "sha256": coordinate[1], "start": 0, "end": 4}],
                    }
                    for case_id, case in self.loaded.cases_by_id.items()
                }
                loaded = replace(self.loaded, cases_by_id=planted, cases_by_file={"fictitious.jsonl": tuple(planted.values())})
                research.queue_turn((chunk,), (chunk,))
                command_run = host.run

                def run(argv: list[str] | tuple[str, ...], *, input: str | None = None,
                        research: ResearchQAHost = research, command_run=command_run,
                        **options: Any) -> subprocess.CompletedProcess[str]:
                    if argv[-2].endswith(command.research_door.TURN_PATH) or (
                        input is not None and any(
                            f"FROM public.{table}" in input for table in ("chunks", "generation_documents", "turn_log")
                        )
                    ):
                        return research.run(argv, input=input, **options)
                    return command_run(argv, input=input, **options)

                with (
                    patch.object(host, "run", side_effect=run),
                    patch.object(command, "load_set_with_courts", return_value=evalset.EvalSetLoadResult(loaded=loaded)),
                    patch.object(command.stacks.secrets, "select_directory"),
                    patch.object(command.research_door, "probe", return_value=None),
                    patch.object(command, "has_reranker", return_value=True),
                    patch.object(command.sampling, "hold_running", return_value=fixture_judge_retry()),
                    patch.object(command.engine, "resolve_engine_target", return_value=command.engine.EngineTarget(
                        "fictitious-profile", "fictitious-model", 1000,
                    )),
                ):
                    code, stdout, stderr = _invoke(
                        ["eval", "run", "--slice", self.slice_name, "--stack", CI_STACK, "--width", "1",
                         "--tuning", "--override", "fictitious-tree-key=on", "--generation", generation.name],
                        reader=reader, **kwargs,
                    )
                self.assertEqual((code, stderr), (int(served_hash != expected_hash), ""), stdout)
                reader.read.assert_any_call(treeconfig.Request(overrides, True))
                request, = research.requests
                body = request["body"]
                assert isinstance(body, dict)
                self.assertEqual(body["overrides"], overrides)
                sql, = (payload for _, payload in host.calls if payload is not None and "INSERT INTO eval_runs" in payload)
                self.assertIn(expected_hash, sql)
                self.assertNotIn(other_hash, sql)
                line = next(line for line in sql.splitlines() if line.startswith("\\set overrides "))
                self.assertEqual(json.loads(read_psql_set(line, "overrides"))["research"]["config_hash"], expected_hash)
                if served_hash != expected_hash:
                    self.assertIn("config-differs", stdout)
                else:
                    self.assertNotIn("config-differs", stdout)

    def test_default_reader_does_not_exec_on_either_stack(self) -> None:
        for stack_name in (PRODUCTION_STACK, CI_STACK):
            with self.subTest(stack=stack_name):
                host = EvalHost()
                with patch.object(treeconfig, "SiblingReader", side_effect=AssertionError("reader built")):
                    code, stdout, stderr, observed = _invoke_engine_command(
                        host, slice_name=self.slice_name, stack_name=stack_name, kind="manual",
                    )
                self.assertEqual((code, stderr), (0, ""), stdout)
                context, = observed["contexts"]
                self.assertIsNotNone(context.expected_config_hash)
                self.assertFalse(any("gideon.turn.configread" in argv for argv, _ in host.calls))

    def test_reader_is_never_asked_for_non_research_or_ranked_passes(self) -> None:
        reader = Mock(spec=treeconfig.Reader)
        reader.read.side_effect = AssertionError("reader asked for a pass without Research")
        for flags in (("--slice", "extraction"), ("--slice", "judgments", "--ranked", "/example/ranked")):
            with self.subTest(flags=flags):
                # Stop after the flag checks, which are where the surface is decided.
                with patch.object(command, "load_set_with_courts", return_value=evalset.EvalSetLoadResult()):
                    code, _, _ = _invoke(["eval", "run", *flags], reader=reader, **_run_kwargs(EvalHost()))
                self.assertEqual(code, 1)
                reader.read.assert_not_called()

    def test_checkout_supplies_the_default_court_map(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            (checkout / "courts.yaml").write_text("fictitious invalid map\n")
            host = EvalHost()
            kwargs = _run_kwargs(host, checkout=checkout)
            del kwargs["court_path"]
            with patch.object(host, "read_text", wraps=host.read_text) as read:
                code, stdout, _ = _invoke(["eval", "run", "--slice", self.slice_name], **kwargs)
            self.assertEqual(code, 1)
            self.assertIn("load: refuse", stdout)
            self.assertTrue(any(call.args and Path(call.args[0]) == checkout / "courts.yaml" for call in read.call_args_list))

    def test_unsigned_run_stopped_before_first_turn_counts_zero_marked_rows(self) -> None:
        host = EvalHost()
        response = SliceResult(False, "Fictitious refusal before the first turn\n", ())
        code, stdout, stderr, _ = self.run_results(host, response, "--unsigned")
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertIn("run: ok — 0 active cases evaluated, 1 tuning, 1 held out, 0 unsigned run and marked", stdout)
        self.assertIn("1 run row, 0 result rows", stdout)
        self.assertNotIn("unsigned excluded", stdout)

    def assert_registered_runner_selection(
        self, flag: str, expected: tuple[str, ...], *, thinking_budget: int | None = None, sampling: str | None = None,
        instruction: str | None = None,
    ) -> tuple[ResearchQAHost, str]:
        host = EvalHost()
        kwargs = _run_kwargs(host)
        if sampling is not None or instruction is not None:
            key, value = (SAMPLING, sampling) if sampling is not None else (INSTRUCTION, instruction)
            assert value is not None
            research = ResearchQAHost()
            research.overrides = {key: value}
            research.config_hash = turn_hash(research.config, {**RESEARCH_CONFIG, key: value})
            override_flags = (f"--{key}", value)
        elif thinking_budget is None:
            research = ResearchQAHost(command.baselines.BASELINES["off"])
            override_flags = ("--baseline", "off")
        else:
            research = ResearchQAHost(thinking_budget=thinking_budget)
            override_flags = ("--thinking-budget", str(thinking_budget))
        research.production_dir = research.turns_dir = Path(kwargs["rendered_dir"])
        generation = research.generation
        host.generation_output = json.dumps({
            "gen_id": generation.name, "corpus_lockfile": generation.corpus_lockfile, "state": generation.state,
        }) + "\n"
        chunk = research.add_chunk(("fictitious/selection-source", "a" * 64, 0, 4))
        planted = {
            case_id: {
                **case,
                "question": f"Fictitious selection question for {case_id}",
                "gold": [{"source_id": "fictitious/selection-source", "sha256": "a" * 64, "start": 0, "end": 4}],
            }
            for case_id, case in self.loaded.cases_by_id.items()
        }
        loaded = replace(self.loaded, cases_by_id=planted, cases_by_file={"fictitious.jsonl": tuple(planted.values())})
        for _ in expected:
            research.queue_turn((chunk,), (chunk,))

        command_run = host.run

        def run(argv: list[str] | tuple[str, ...], *, input: str | None = None, **options: Any) -> subprocess.CompletedProcess[str]:
            if argv[-2].endswith(command.research_door.TURN_PATH) or (
                input is not None and any(
                    f"FROM public.{table}" in input for table in ("chunks", "generation_documents", "turn_log")
                )
            ):
                return research.run(argv, input=input, **options)
            return command_run(argv, input=input, **options)

        with (
            patch.object(host, "run", side_effect=run),
            patch.object(command, "load_set_with_courts", return_value=evalset.EvalSetLoadResult(loaded=loaded)),
            patch.object(command.nogpu, "is_no_gpu_host", return_value=False),
            patch.object(command.research_door, "probe", return_value=None),
            patch.object(command, "has_reranker", return_value=True),
            patch.object(command.sampling, "hold_running", return_value=fixture_judge_retry()) as hold,
            patch.object(command.engine, "resolve_engine_target", return_value=command.engine.EngineTarget(
                "fictitious-profile", "fictitious-model", 1000,
            )),
        ):
            code, stdout, stderr = _invoke(
                ["eval", "run", "--slice", self.slice_name, "--width", "1", flag, *override_flags], **kwargs,
            )
        self.assertEqual((code, stderr), (0, ""), stdout)
        hold.assert_called_once()
        self.assertEqual(research.turn_questions(), [planted[case_id]["question"] for case_id in expected])
        sql, = (payload for _, payload in host.calls if payload is not None and "INSERT INTO eval_results" in payload)
        bindings: dict[str, str] = {}
        for line in sql.splitlines():
            if line.startswith("\\set result_"):
                name = line.split()[1]
                bindings[name] = read_psql_set(line, name)
        metrics = {
            bindings[f"result_{index}_case_id"]: json.loads(bindings[f"result_{index}_metrics"])
            for index in range(len(expected))
        }
        self.assertEqual(set(metrics), set(expected))
        if flag == "--unsigned":
            self.assertIs(metrics[self.unsigned]["unsigned"], True)
            self.assertNotIn("gold_passages", metrics[self.unsigned])
            self.assertIn("1 unsigned run and marked", stdout)
        else:
            self.assertIn("tuning run read the tuning cases and no held-out case", stdout)
        return research, sql

    def test_registered_runner_records_unsigned_and_tuning_runs(self) -> None:
        for flag, expected in (
            ("--unsigned", (*sorted((self.counted, self.held_out)), self.unsigned)),
            ("--tuning", (self.counted,)),
        ):
            with self.subTest(flag=flag):
                self.assert_registered_runner_selection(flag, expected)

    def test_tuning_with_a_thinking_budget_hashes_and_sends_the_arm(self) -> None:
        budget = 29
        research, sql = self.assert_registered_runner_selection("--tuning", (self.counted,), thinking_budget=budget)
        line = next(line for line in sql.splitlines() if line.startswith("\\set overrides "))
        facts = json.loads(read_psql_set(line, "overrides"))
        self.assertEqual(facts[research_qa_slice.RUN_KEY], {
            "definition": research_qa_slice.DEFINITION_ID, "tuning": True, THINKING_BUDGET: budget,
        })
        self.assertEqual(facts["research"]["config_hash"], research.config_hash)
        self.assertNotEqual(facts["research"]["config_hash"], command.baselines.expected_config_hash(None, reranker=True))
        self.assertEqual(facts["research"]["turn_overrides"], {THINKING_BUDGET: budget})

        request, = research.requests
        body = request["body"]
        assert isinstance(body, dict)
        self.assertNotIn("stop_after", body)
        self.assertEqual(body["overrides"], {THINKING_BUDGET: budget})

    def test_tuning_with_instruction_hashes_and_sends_the_arm(self) -> None:
        version = "legal-instruction-fictitious@1"
        with patch.object(turn_research, "INSTRUCTION_IDS", (*INSTRUCTION_IDS, version)):
            research, sql = self.assert_registered_runner_selection("--tuning", (self.counted,), instruction=version)
        line = next(line for line in sql.splitlines() if line.startswith("\\set overrides "))
        facts = json.loads(read_psql_set(line, "overrides"))
        self.assertEqual(facts[research_qa_slice.RUN_KEY], {
            "definition": research_qa_slice.DEFINITION_ID, "tuning": True, INSTRUCTION: version,
        })
        self.assertEqual(facts["research"][CONFIG_HASH_KEY], research.config_hash)
        self.assertNotEqual(research.config_hash, turn_hash(research.config))
        self.assertEqual(facts["research"][TURN_OVERRIDES_KEY], {INSTRUCTION: version})
        request, = research.requests
        body = request["body"]
        assert isinstance(body, dict)
        self.assertNotIn("stop_after", body)
        self.assertEqual(body["overrides"], {INSTRUCTION: version})

    def test_tuning_with_sampling_hashes_and_sends_the_arm(self) -> None:
        set_id = "card-instruct@1"
        research, sql = self.assert_registered_runner_selection("--tuning", (self.counted,), sampling=set_id)
        line = next(line for line in sql.splitlines() if line.startswith("\\set overrides "))
        facts = json.loads(read_psql_set(line, "overrides"))
        self.assertEqual(facts[research_qa_slice.RUN_KEY], {
            "definition": research_qa_slice.DEFINITION_ID, "tuning": True, SAMPLING: set_id,
        })
        self.assertEqual(facts["research"][CONFIG_HASH_KEY], research.config_hash)
        self.assertNotEqual(research.config_hash, turn_hash(research.config))
        self.assertEqual(facts["research"][TURN_OVERRIDES_KEY], {SAMPLING: set_id})
        request, = research.requests
        body = request["body"]
        assert isinstance(body, dict)
        self.assertNotIn("stop_after", body)
        self.assertEqual(body["overrides"], {SAMPLING: set_id})

    def test_valid_selection_flags_are_reprinted_on_preconditions_refusal(self) -> None:
        generation_name = _generation_row()["gen_id"]
        for flag in ("--unsigned", "--tuning"):
            with self.subTest(flag=flag):
                host = EvalHost(effective_uid=1)
                code, stdout, stderr = _invoke([
                    "eval", "run", "--slice", self.slice_name, flag, "--baseline", "off",
                    "--generation", generation_name,
                ], **_run_kwargs(host))
                self.assertEqual((code, stderr), (1, ""), stdout)
                command_path = f"eval run --slice {self.slice_name} --baseline off --generation {generation_name} {flag}"
                self.assertEqual(
                    stdout.splitlines()[-1],
                    "preconditions: refuse — root privileges are required "
                    f"Fix: Run python3 -m gideon {command_path} as root, for example with sudo.",
                )
                retry = build_parser().parse_args(shlex.split(command_path))
                self.assertEqual((retry.unsigned, retry.tuning), (flag == "--unsigned", flag == "--tuning"))
                self.assertEqual((retry.slice, retry.baseline, retry.generation), ([self.slice_name], "off", generation_name))


class ChallengerPair(unittest.TestCase):
    def test_each_pass_reads_and_records_its_own_conditions_span(self) -> None:
        host = ChallengerHost()
        ticks = iter(range(100))
        reader = Mock(side_effect=(EngineConditions(2, 1, ""), EngineConditions(5, 4, "")))
        code, stdout, stderr, _contexts = _challenger_invoke(
            host, clock=lambda: NOW + timedelta(seconds=next(ticks)), conditions=reader,
        )
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertEqual(reader.call_count, 2)
        statements = [payload for _argv, payload in host.calls if payload is not None and "INSERT INTO eval_runs" in payload]
        self.assertEqual(len(statements), 2)
        spans: list[tuple[datetime, datetime]] = []
        for statement, call, counts in zip(statements, reader.call_args_list, ((2, 1), (5, 4)), strict=True):
            bound = {}
            for name in ("run_started_at", "finished_at", "engine_in_flight_max", "engine_preemptions"):
                line = next(line for line in statement.splitlines() if line.startswith(f"\\set {name} "))
                bound[name] = read_psql_set(line, name)
            span = (datetime.fromisoformat(bound["run_started_at"]), datetime.fromisoformat(bound["finished_at"]))
            spans.append(span)
            self.assertEqual(call.args, span)
            self.assertLess(*span)
            self.assertEqual((int(bound["engine_in_flight_max"]), int(bound["engine_preemptions"])), counts)
        self.assertLess(spans[0][1], spans[1][0])
        record_lines = [line for line in stdout.splitlines() if line.startswith("record:")]
        self.assertEqual(len(record_lines), 2)
        self.assertTrue(record_lines[0].endswith("width 1; engine in-flight max 2, preemptions 1 over the span"))
        self.assertTrue(record_lines[1].endswith("width 1; engine in-flight max 5, preemptions 4 over the span"))

    def test_mode_fixes_follow_the_run_and_keep_retry_flags(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        for installed in (False, True):
            with self.subTest(installed=installed):
                environment = {report.GIDEON_INSTALLED_COMMAND: "/fictitious/gideon"} if installed else {}
                with patch.dict(os.environ, environment, clear=True):
                    prefix = "gideon" if installed else "sudo python3 -m gideon"
                    code, stdout, stderr = _invoke(["eval", "run"], **_run_kwargs(EvalHost()))
                    self.assertEqual((code, stdout), (1, ""))
                    self.assertEqual(
                        stderr,
                        f"gideon eval run: no slice was selected Fix: Run {prefix} eval run --slice extraction.\n",
                    )

                    argv = ["eval", "run", "--challenger", "--kind", "nightly", "--force"]
                    code, stdout, stderr = _invoke(argv, **_run_kwargs(ChallengerHost()))
                    self.assertEqual((code, stdout), (1, ""))
                    retry = "eval run --challenger --stack ci --kind nightly --force"
                    self.assertEqual(
                        stderr,
                        f"gideon eval run: --challenger requires --stack ci Fix: Run {prefix} {retry}, then retry.\n",
                    )
                    parsed = build_parser().parse_args(shlex.split(retry))
                    self.assertIsNone(parsed.slice)
                    self.assertIsNone(command._challenger_flag_problem(parsed))

                    code, stdout, stderr = _invoke(
                        ["eval", "run", "--slice", "extraction", "--decision"],
                        **_run_kwargs(EvalHost()),
                    )
                    self.assertEqual((code, stdout), (1, ""))
                    self.assertIn(
                        f"Run {prefix} eval run --slice extraction --decision --against <run id>, then retry.",
                        stderr,
                    )
                    if installed:
                        self.assertNotIn("python3 -m gideon", stderr)
                    else:
                        self.assertNotIn("Run gideon ", stderr)

                    with patch.object(stacks.secrets, "select_directory"):
                        paths = stacks.resolve_stack("ci", "/rendered")
                    request = command._Request(
                        slice_name="smoke",
                        mode=command._Mode("nightly", False),
                        paths=paths,
                        force=True,
                        against=None,
                        ranked_path=None,
                        set_root=ROOT / SET_ROOT,
                        supplied_set=False,
                        command_flags=" --stack ci --kind nightly --force",
                        paired_problem=None,
                    )
                    retry = "eval run --slice smoke --stack ci --kind nightly --force"
                    self.assertEqual(request.challenger_retry_fix(), f"Run {prefix} {retry}, then retry.")
                    self.assertEqual(
                        request.record_root_fix(SLICE_RUNNERS["smoke"]),
                        f"Run {prefix} {retry} as root with the stack up, then retry.",
                    )
                    self.assertEqual(
                        request.engine_lock_label(), "gideon eval run --slice smoke --stack ci"
                    )

    def test_retry_commands_parse_in_their_mode_and_ordinary_fix_is_unchanged(self) -> None:
        from gideon.cli import build_parser

        transcripts: list[str] = []
        for argv in (
            ["eval", "run", "--challenger", "--stack", "ci", "--slice", "judge-triples"],
            ["eval", "run", "--challenger", "--stack", "ci", "--kind", "smoke"],
        ):
            host = ChallengerHost()
            _code, stdout, stderr = _invoke(argv, **_run_kwargs(host))
            transcripts.append(stdout + stderr)
        host = ChallengerHost(write_rc=1)
        _code, stdout, stderr, _contexts = _challenger_invoke(host)
        transcripts.append(stdout + stderr)
        commands = [
            match.group(1)
            for transcript in transcripts
            for match in re.finditer(r"(?:Run (?:sudo python3 -m )?gideon )(eval run [^,\n]+), then retry", transcript)
        ]
        self.assertGreaterEqual(len(commands), 3)
        for text in commands:
            with self.subTest(command=text):
                args = build_parser().parse_args(shlex.split(text))
                self.assertIsNone(args.slice)
                self.assertIsNone(command._challenger_flag_problem(args))
        code, stdout, stderr = _invoke(["eval", "run"], **_run_kwargs(EvalHost()))
        self.assertEqual((code, stdout), (1, ""))
        self.assertEqual(stderr, "gideon eval run: no slice was selected Fix: Run sudo python3 -m gideon eval run --slice extraction.\n")

    def test_flag_refusals_are_early_and_retry_is_parseable(self) -> None:
        from gideon.cli import build_parser

        assessed_flag = ("--assessed", "/tmp/fictitious-assessments")
        flags = (("--slice", "judge-triples"), ("--set", "/tmp/fictitious-set"),
                 ("--ranked", "/tmp/fictitious-rank"), assessed_flag, ("--decision",),
                 ("--against", RUN_ID), ("--kind", "smoke"))
        for extra in flags:
            with self.subTest(extra=extra):
                host = ChallengerHost()
                code, stdout, stderr = _invoke(
                    ["eval", "run", "--challenger", "--stack", "ci", *extra], **_run_kwargs(host)
                )
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn("Fix:", stderr)
                if extra == assessed_flag:
                    self.assertIn("--challenger cannot be combined with --assessed", stderr)
                    self.assertNotIn(assessed_flag[1], stderr)
                _assert_no_verdict_line(self, stdout)
                self.assertFalse(host.calls)
                self.assertFalse(host.exists_calls)
                match = re.search(r"Run (?:sudo python3 -m )?gideon (.+?), then retry", stderr)
                assert match is not None
                command_text = match.group(1)
                parsed = build_parser().parse_args(command_text.split())
                self.assertIsNone(parsed.slice)
                self.assertIsNone(command._challenger_flag_problem(parsed))
        for stack_flags in ((), ("--stack", "production")):
            host = ChallengerHost()
            args = ["eval", "run", "--challenger", *stack_flags]
            code, stdout, stderr = _invoke(args, **_run_kwargs(host))
            self.assertEqual((code, stdout), (1, ""))
            self.assertIn("--stack ci", stderr)
            _assert_no_verdict_line(self, stdout)
            self.assertFalse(host.exists_calls)
        host = ChallengerHost(build_box=False)
        code, stdout, stderr = _invoke(
            ["eval", "run", "--challenger", "--stack", "ci", "--force"], **_run_kwargs(host)
        )
        self.assertEqual((code, stderr), (1, ""))
        self.assertIn("build box", stdout)
        _assert_no_verdict_line(self, stdout)
        self.assertEqual(host.exists_calls, [str(nogpu.BUILD_BOX_PATH)])

    def test_loader_none_and_build_box_stages_stop_before_engine(self) -> None:
        for document, expected_code, expected in (
            ("version: 1\nchallenger: null\n", 0, "skipped — none set"),
            ("version: 1\nchallenger: [bad]\n", 1, "committed challenger refused"),
        ):
            with self.subTest(expected=expected):
                host = ChallengerHost(document=document)
                code, stdout, stderr = _challenger_invoke(host)[:3]
                self.assertEqual(code, expected_code)
                self.assertIn(expected, stdout)
                self.assertFalse(host.calls)
                self.assertFalse(host.lock_records)
                _assert_no_verdict_line(self, stdout)
                self.assertEqual(host.reads, [str(ROOT / challenger.CHALLENGER_PATH)])
                if expected_code:
                    line, = (line for line in stdout.splitlines() if line.startswith("challenger: refuse"))
                    row = report.read_row(line)
                    assert row is not None
                    self.assertEqual(row.fix, challenger.CHALLENGER_FIX)
                    self.assertIn(f"Fix: {challenger.CHALLENGER_FIX}", stderr)
                else:
                    self.assertIn("nothing was evaluated and nothing recorded", stdout)
        host = ChallengerHost(build_box=False)
        code, stdout, _stderr = _challenger_invoke(host)[:3]
        self.assertEqual(code, 1)
        self.assertIn("challenger: refuse", stdout)
        self.assertFalse(host.reads)
        _assert_no_verdict_line(self, stdout)

    def test_two_passes_record_pair_and_grade_each_prompt(self) -> None:
        host = ChallengerHost()
        slice_name = challenger.SUBJECTS[0].slice_name
        support_prompt = SLICE_RUNNERS[RETRIEVAL].support_prompt
        assert support_prompt is not None
        spec = replace(SLICE_RUNNERS[slice_name], support_prompt=support_prompt)
        with patch.dict(command.SLICE_RUNNERS, {slice_name: spec}):
            code, stdout, stderr, contexts = _challenger_invoke(host)
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertNotIn("visibly-fictitious-case-text-sentinel", stdout + stderr)
        loaded = challenger.load_challenger(ROOT / challenger.CHALLENGER_PATH)
        assert loaded.config is not None and loaded.config.challenger is not None
        entry = loaded.config.challenger
        subject = next(item for item in challenger.SUBJECTS if item.name == entry.subject)
        self.assertEqual(entry.release, SLICE_RUNNERS[subject.slice_name].judge_prompt)
        self.assertEqual([context.judge_prompt_id for context in contexts], [entry.release, entry.challenger])
        self.assertEqual([context.support_prompt_id for context in contexts], [None, None])
        self.assertEqual([context.width for context in contexts], [1, 1])
        retry = fixture_judge_retry()
        self.assertEqual([context.judge_retry for context in contexts], [retry, retry])
        preconditions = [line for line in stdout.splitlines() if line.startswith("preconditions: ok")]
        for line, prompt_id in zip(preconditions, (entry.release, entry.challenger), strict=True):
            self.assertIn(f"prompt {prompt_id}, judge retry seed {retry.seed},", line)
            self.assertNotIn(support_prompt, line)
        self.assertEqual(len(host.judge_requests), 2)
        self.assertEqual(
            [request["messages"][0]["content"] for request in host.judge_requests],
            [judge.PROMPT_REGISTRY[entry.release].system, judge.PROMPT_REGISTRY[entry.challenger].system],
        )
        rows = [payload for argv, payload in host.calls if argv[0] == "docker" and isinstance(payload, str) and "INSERT INTO eval_runs" in payload]
        self.assertEqual(len(rows), 2)
        ids = [read_psql_set(next(line for line in row.splitlines() if line.startswith("\\set run_id ")), "run_id") for row in rows]
        self.assertNotEqual(*ids)
        for index, row in enumerate(rows):
            self.assertIn("\\set run_stack 'ci'", row)
            self.assertIn("\\set kind 'manual'", row)
            value = json.loads(read_psql_set(next(line for line in row.splitlines() if line.startswith("\\set overrides ")), "overrides"))
            expected = {
                challenger.NAME_FIELD: entry.name, challenger.SUBJECT_FIELD: entry.subject,
                challenger.SIDE_FIELD: (challenger.RELEASE_SIDE, challenger.CHALLENGER_SIDE)[index],
                challenger.VALUE_FIELD: (entry.release, entry.challenger)[index],
            }
            if index:
                expected[challenger.PAIRS_FIELD] = ids[0]
            self.assertEqual(value, {challenger.OVERRIDE_KEY: expected, WIDTH_KEY: contexts[index].width})
        lines = stdout.splitlines()
        release_side = next(i for i, line in enumerate(lines) if line.startswith("side: ok") and "release run" in line)
        release_record = next(i for i, line in enumerate(lines) if line.startswith("record: ok"))
        candidate_side = next(i for i, line in enumerate(lines) if line.startswith("side: ok") and "challenger run" in line)
        candidate_record = next(i for i, line in enumerate(lines) if line.startswith("record: ok") and ids[1] in line)
        verdict_indices = [i for i, line in enumerate(lines) if line.startswith("verdict ")]
        self.assertEqual([lines[i] for i in verdict_indices], ["verdict pass", "verdict pass"])
        self.assertLess(release_side, release_record)
        self.assertLess(release_side, verdict_indices[0])
        self.assertLess(verdict_indices[0], release_record)
        self.assertLess(release_record, candidate_side)
        self.assertLess(candidate_side, candidate_record)
        self.assertLess(candidate_side, verdict_indices[1])
        self.assertLess(verdict_indices[1], candidate_record)
        self.assertIn(ids[0], lines[release_side])
        self.assertIn(ids[1], lines[candidate_side])
        self.assertEqual(sum("side: ok" in line for line in lines), 2)
        self.assertEqual(sum("record: ok" in line for line in lines), 2)
        self.assertEqual((host.acquisitions, host.releases), (1, 1))
        self.assertEqual(len({path for path, _record in host.lock_records}), 1)

    def test_stop_rule_and_exit_codes(self) -> None:
        for outcomes, expected_code in (((True, True), 0), ((False, True), 1), ((True, False), 1), ((False, False), 1)):
            with self.subTest(outcomes=outcomes):
                host = ChallengerHost()
                code, stdout, _stderr, contexts = _challenger_invoke(host, run_results=outcomes)
                self.assertEqual(code, expected_code)
                self.assertEqual(len(contexts), 2)
                self.assertEqual(stdout.count("side: ok"), 2)
        for host, partial in ((ChallengerHost(write_rc=1), False), (ChallengerHost(), True)):
            with self.subTest(partial=partial):
                code, stdout, _stderr, contexts = _challenger_invoke(host, partial_release=partial)
                self.assertEqual(code, 1)
                self.assertEqual(len(contexts), 1)
                self.assertIn("side: refuse", stdout)
                self.assertIn("--challenger --stack ci", stdout)
                self.assertEqual(host.releases, 1)


if __name__ == "__main__":
    unittest.main()



class SessionFiles(unittest.TestCase):
    def test_marked_tree_records_clean_commit_and_git_wins(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = _reference_checkout(directory)
            marker = checkout / releasetag.MARKER
            commit = "a" * 40
            marker.write_text(f"v9875.1.0\n{commit}\n")
            marker.chmod(0o644)
            checkout.chmod(0o755)
            real = releasetag.read_marker
            with patch.object(releasetag, "read_marker", side_effect=lambda path: real(path, root=os.getuid())):
                host = EvalHost(no_git=True)
                code, stdout, stderr = _invoke(["eval", "run", "--slice", "extraction"],
                                              **_run_kwargs(host, checkout=checkout))
                self.assertEqual((code, stderr), (0, ""), stdout)
                self.assertFalse(any(argv[0] == "git" for argv, _ in host.calls))
                sql = next(body for argv, body in host.calls if body and "INSERT INTO eval_runs" in body)
                self.assertIn(commit, sql)
                self.assertIn("\\set git_dirty 'false'", sql)
                marker.write_text("fictitious private marker")
                host = EvalHost(no_git=True)
                code, stdout, stderr = _invoke(["eval", "run", "--slice", "extraction"],
                                              **_run_kwargs(host, checkout=checkout))
                self.assertEqual(code, 1)
                self.assertIn("host provision --only dev-wrappers", stdout + stderr)
                self.assertNotIn("fictitious private marker", stdout + stderr)
                self.assertFalse(any(body and "INSERT INTO eval_runs" in body for _, body in host.calls))
                host = EvalHost(status_stdout=" M fictional.py\n")
                code, stdout, stderr = _invoke(["eval", "run", "--slice", "extraction"],
                                              **_run_kwargs(host, checkout=checkout))
                self.assertEqual((code, stderr), (0, ""), stdout)
                self.assertEqual(len([argv for argv, _ in host.calls if argv[0] == "git"]), 2)

    def test_two_standard_input_files_refuse_before_stages(self) -> None:
        host = EvalHost()
        code, stdout, stderr = _invoke(
            ["eval", "run", "--slice", "judgments", "--ranked", "-", "--assessed", "-"], **_run_kwargs(host))
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn("one file a call on standard input", stderr)
        self.assertEqual(host.calls, [])

    def test_standard_input_rows_and_private_content(self) -> None:
        from gideon.evaluation import assessments

        if absent_from_export(SET_ROOT / "slices" / "judgments", ROOT):
            self.skipTest("in an export the judgments slice's lists and cases are absent")
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        ids = command.active_slice_ids(loaded, "judgments")
        ranked = "".join(json.dumps({"query_id": name, "ranked": []}) + "\n" for name in ids).encode()
        grade = assessments.Assessment(ids[0], "fictional/source", "a" * 64, 0, 1, 1,
                                       "fictitious-prompt@1", "example/assessor@" + "a" * 40)
        assessed = assessments.serialize(grade).encode()
        sentinel = b"fictitious private file content"
        with tempfile.TemporaryDirectory() as directory:
            ranked_path = Path(directory) / "ranked.jsonl"
            ranked_path.write_bytes(ranked)
            for flag, data, extra in (
                ("--ranked", ranked, []),
                ("--assessed", assessed, ["--ranked", str(ranked_path)]),
            ):
                with self.subTest(flag=flag):
                    argv = ["eval", "run", "--slice", "judgments", flag, "-", *extra]
                    with patch("sys.stdin", io.TextIOWrapper(io.BytesIO(data))):
                        code, stdout, stderr = _invoke(argv, **_run_kwargs(EvalHost()))
                    self.assertIn(f"{flag[2:]}: ok — standard input", stdout)
                    self.assertIn(hashlib.sha256(data).hexdigest(), stdout)
                    with patch("sys.stdin", io.TextIOWrapper(io.BytesIO(data + sentinel + b"\n"))):
                        code, stdout, stderr = _invoke(argv, **_run_kwargs(EvalHost()))
                    self.assertEqual(code, 1)
                    self.assertIn("from standard input refused", stdout)
                    self.assertNotIn(sentinel.decode(), stdout + stderr)
