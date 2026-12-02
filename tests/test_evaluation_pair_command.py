"""The paired judgments command through the CLI and a fictitious record reader."""

import argparse
import ast
import contextlib
import inspect
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from test_evaluation_pairing import (
    COMPARAND_ID,
    CONFIG_HASH,
    GENERATION,
    RANKED_SHA256,
    TESTED_ID,
    imports,
    recorded_run,
    refusal_cases,
    row,
)
from test_evaluation_record import READER_PSQL, RENDERED, FakeHost, read_psql_set
from test_judgments_slice import SENTINEL, _fixture

from gideon.cli import main
from gideon.evaluation import decision, pair_command, record
from gideon.evaluation.evalset import SET_ROOT, EvalSetLoadResult, load_set
from gideon.evaluation.judgments import coordinates
from gideon.evaluation.rankmetrics import RELEVANT_GRADE
from gideon.evaluation.rankmetrics2 import DEFINITION_ID
from gideon.host import report, stack
from gideon.host.sysio import Command, PathLike

DIAGNOSTIC = "fictitious database diagnostic containing private row data"

type Reply = tuple[int, str] | OSError


def _document(run: record.ComparandRun) -> dict[str, object]:
    identity = asdict(run)
    del identity["results"]
    return {
        "run": identity,
        "results": [
            {"case_id": case_id, "repeat": repeat, "metrics": metrics}
            for case_id, repeat, metrics in run.results
        ],
    }


def _reply(run: record.ComparandRun) -> tuple[int, str]:
    return 0, json.dumps(_document(run))


class ReaderHost(FakeHost):
    """Serve the court map by path and one wire document per bound run id."""

    def __init__(self, files: Mapping[Path, str], replies: Mapping[str, Reply]) -> None:
        super().__init__()
        self.files = files
        self.replies = replies

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        try:
            return self.files[Path(path)]
        except KeyError:
            raise FileNotFoundError(path) from None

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
        self.calls.append((tuple(argv), input))
        if tuple(argv) != READER_PSQL or input is None:
            raise AssertionError(f"unexpected record command {argv!r}")
        binding, *_ = input.splitlines()
        run_id = read_psql_set(binding, "run_id")
        reply = self.replies.get(run_id, (0, json.dumps({"run": None, "results": []})))
        if isinstance(reply, OSError):
            raise reply
        returncode, stdout = reply
        return subprocess.CompletedProcess(list(argv), returncode, stdout, DIAGNOSTIC)


def _invoke(
    host: ReaderHost, checkout: Path, *, tested_id: str = TESTED_ID, comparand_id: str = COMPARAND_ID,
) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    run_pair = pair_command.run_pair

    def injected(args: argparse.Namespace) -> int:
        return run_pair(
            args, host=host, checkout_root=checkout, rendered_dir=RENDERED, court_path=checkout / "courts.yaml",
        )

    with (
        contextlib.redirect_stdout(stdout),
        contextlib.redirect_stderr(stderr),
        patch.object(pair_command, "run_pair", side_effect=injected),
    ):
        code = main(["eval", "pair", "--run", tested_id, "--against", comparand_id])
    return code, stdout.getvalue(), stderr.getvalue()


class PairCommand(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.checkout, self.case_ids = _fixture(directory, dict.fromkeys(
            range(1, decision.CLUSTER_FLOOR + 1), RELEVANT_GRADE,
        ))
        court_path = self.checkout / "courts.yaml"
        self.files = {court_path: court_path.read_text(encoding="utf-8")}
        loaded = load_set(self.checkout / SET_ROOT).loaded
        assert loaded is not None
        self.loaded = loaded
        self.tested = recorded_run(loaded, TESTED_ID, tuple(
            row(judgment.query_id, top_ten=[list(coordinates(judgment))],
                recall_at_50=1.0, ndcg_at_10=1.0, hole_at_10=0.0)
            for judgment in loaded.judgments
        ), ranked_sha256=RANKED_SHA256)
        self.comparand = recorded_run(loaded, COMPARAND_ID, tuple(
            row(case_id, top_ten=[["fictitious/ungraded", "d" * 64, 0, 12]],
                recall_at_50=0.0, ndcg_at_10=0.0, hole_at_10=1.0)
            for case_id in self.case_ids
        ), generation=f"{GENERATION}-rechunked", config_hash=CONFIG_HASH, baseline="off")

    def _host(self, tested: record.ComparandRun, comparand: record.ComparandRun) -> ReaderHost:
        return ReaderHost(self.files, {tested.run_id: _reply(tested), comparand.run_id: _reply(comparand)})

    def assert_reads(self, host: ReaderHost, *ids: str) -> None:
        self.assertEqual(len(host.calls), len(ids))
        for (argv, statement), run_id in zip(host.calls, ids, strict=True):
            self.assertEqual(argv, READER_PSQL)
            self.assertEqual(argv[argv.index("-U") + 1], record.METRICS_ROLE)
            assert statement is not None
            self.assertEqual(read_psql_set(statement.splitlines()[0], "run_id"), run_id)
            self.assertIn("FROM eval_runs", statement)
            self.assertIn("FROM eval_results", statement)
            self.assertNotIn("INSERT", statement)
            self.assertNotIn("judge", statement)
            self.assertNotIn("engine_", statement)

    def assert_refusal(
        self, result: tuple[int, str, str], stage: str, problem: str, fix: str, *, stderr: str = "",
    ) -> None:
        code, stdout, actual_stderr = result
        self.assertEqual(code, 1, stdout + actual_stderr)
        self.assertEqual(actual_stderr, stderr)
        stages = ("load", "read", "check")
        preceding = [f"{name}: ok" for name in stages[:stages.index(stage)]]
        lines = stdout.splitlines()
        self.assertEqual([line.partition(" — ")[0] for line in lines], [*preceding, f"{stage}: refuse"])
        detail, separator, remedy = lines[-1].partition(" Fix: ")
        self.assertTrue(separator, lines[-1])
        self.assertIn(problem, detail)
        self.assertIn(fix, remedy)
        self.assertNotIn(DIAGNOSTIC, stdout + actual_stderr)

    def test_complete_readings_exit_zero_for_each_verdict(self) -> None:
        thin_tested = replace(self.tested, results=self.tested.results[:-1])
        thin_comparand = replace(self.comparand, results=self.comparand.results[:-1])
        failed_comparand = replace(self.comparand, results=tuple(row(case_id) for case_id in self.case_ids))
        for tested, comparand, verdict, means in (
            (self.tested, self.comparand, decision.WINS, (1.0, 0.0)),
            (self.comparand, self.tested, decision.LOSES, (0.0, 1.0)),
            (thin_tested, thin_comparand, decision.REFUSED, (1.0, 0.0)),
            (self.tested, failed_comparand, decision.REFUSED, (1.0, None)),
        ):
            with self.subTest(verdict=verdict, rows=len(tested.results), means=means):
                host = self._host(tested, comparand)
                code, stdout, stderr = _invoke(
                    host, self.checkout, tested_id=tested.run_id, comparand_id=comparand.run_id,
                )
                self.assertEqual((code, stderr), (0, ""), stdout + stderr)
                self.assert_reads(host, tested.run_id, comparand.run_id)
                lines = stdout.splitlines()
                self.assertEqual(lines[:3], [
                    f"load: ok — {self.loaded.version}: {len(self.loaded.cases_by_id)} cases, digest {self.loaded.digest}",
                    f"read: ok — tested run {tested.run_id} ({len(tested.results)} result rows), "
                    f"comparand run {comparand.run_id} ({len(comparand.results)} result rows)",
                    f"check: ok — definition {DEFINITION_ID}, eval set {self.loaded.version}",
                ])
                self.assertEqual(lines[3], (
                    f"judgments pair, tested run {tested.run_id}, comparand run {comparand.run_id}, "
                    f"eval-set version {self.loaded.version}, digest {self.loaded.digest}, definition {DEFINITION_ID}"
                ))
                self.assertIn(f"tested generation {tested.generation_id}", lines[4])
                self.assertIn(f"comparand generation {comparand.generation_id}", lines[5])
                self.assertIn(f"door ranked-file, SHA-256 {RANKED_SHA256}", "\n".join(lines[4:6]))
                self.assertIn(f"door /turn, baseline off, config hash {CONFIG_HASH}", "\n".join(lines[4:6]))
                self.assertEqual(lines[6], "The generations differ.")
                for offset, metric in ((7, "recall_at_50"), (10, "ndcg_at_10")):
                    for line, label, arm, mean in zip(
                        lines[offset:offset + 2], ("tested", "comparand"), (tested, comparand), means, strict=True,
                    ):
                        expected = "null count 0" if mean is None else f"{mean:.6f} count {len(arm.results)}"
                        self.assertEqual(line, f"{label} {metric} mean {expected}")
                    self.assertTrue(lines[offset + 2].startswith(f"{metric} vs {comparand.run_id}:"), stdout)
                    self.assertTrue(lines[offset + 2].endswith(f": {verdict}"), stdout)
                    if means[1] is None:
                        self.assertIn("nothing paired", lines[offset + 2])
                for offset, label in ((13, "tested"), (16, "comparand")):
                    self.assertTrue(lines[offset].startswith(f"{label} hole_at_10 mean "))
                    self.assertTrue(lines[offset + 1].startswith(f"{label} holes absent from the other arm's top ten "))
                    self.assertTrue(lines[offset + 2].startswith(f"{label} gold lost"))
                self.assertEqual(lines[-1], (
                    "These are the figures for check (2). No bar is set, so the reading states no pass or fail."
                ))
                for secret in (SENTINEL, DIAGNOSTIC, "fictitious/ungraded"):
                    self.assertNotIn(secret, stdout)

    def test_checked_refusals_stop_before_the_reading(self) -> None:
        for case in refusal_cases(self.tested, self.comparand):
            with self.subTest(problem=case.problem):
                host = self._host(case.tested, case.comparand)
                self.assert_refusal(_invoke(host, self.checkout), "check", case.problem, case.fix)
                self.assert_reads(host, TESTED_ID, COMPARAND_ID)

    def test_equal_ids_refuse_without_a_statement(self) -> None:
        for comparand_id in (TESTED_ID, TESTED_ID.upper()):
            with self.subTest(comparand_id=comparand_id):
                host = self._host(self.tested, self.comparand)
                self.assert_refusal(
                    _invoke(host, self.checkout, comparand_id=comparand_id), "read",
                    "run ids are equal", "Pass --against the id of a different recorded judgments run.",
                )
                self.assert_reads(host)

    def test_load_refusals_stop_before_a_statement(self) -> None:
        host = ReaderHost({}, {})
        result = _invoke(host, self.checkout)
        stderr = result[2]
        self.assertIn("courts.yaml", stderr)
        self.assertIn("Restore courts.yaml from the release checkout", stderr)
        self.assert_refusal(
            result, "load", "eval set refused", "Correct every listed eval-set finding, then retry.", stderr=stderr,
        )
        self.assert_reads(host)

        host = ReaderHost(self.files, {})
        with patch.object(pair_command, "load_set_with_courts", return_value=EvalSetLoadResult()):
            result = _invoke(host, self.checkout)
        self.assert_refusal(result, "load", "eval set was not loaded", "Correct the eval set, then retry.")
        self.assert_reads(host)

    def test_reader_refusals_print_their_fixes_and_stop(self) -> None:
        host = self._host(self.tested, self.comparand)
        self.assert_refusal(
            _invoke(host, self.checkout, tested_id="fictitious invalid UUID"), "read",
            "run id is not a UUID", "Supply the id of a recorded evaluation run, then retry.",
        )
        self.assert_reads(host)
        for reply, problem, fix in (
            ((0, json.dumps({"run": None, "results": []})), "no evaluation run exists",
             "Use the id of a recorded evaluation run, then retry."),
            (_reply(replace(self.tested, results=())), "has no results",
             "Use a completed evaluation run with result rows, then retry."),
            ((9, _reply(self.tested)[1]), "eval reader failed: exit 9", None),
            (OSError(DIAGNOSTIC), "eval reader failed: command could not run", None),
            ((0, "fictitious invalid JSON"), "eval reader returned invalid JSON", None),
            ((0, "[]"), "eval reader returned an invalid document", None),
            ((0, '{"run": "fictitious scalar"}'), "eval reader returned an invalid run", None),
            ((0, '{"run": {}, "results": {}}'), "eval reader returned invalid results", None),
            ((0, '{"run": {}, "results": [null]}'), "eval reader returned an invalid result", None),
        ):
            with self.subTest(problem=problem):
                host = ReaderHost(self.files, {TESTED_ID: reply})
                result = _invoke(host, self.checkout)
                self.assert_refusal(result, "read", problem, fix or stack.logs_fix(RENDERED, record.POSTGRES_SERVICE))
                self.assert_reads(host, TESTED_ID)

        host = ReaderHost(self.files, {TESTED_ID: _reply(self.tested)})
        self.assert_refusal(
            _invoke(host, self.checkout), "read", f"no evaluation run exists for {COMPARAND_ID}",
            "Use the id of a recorded evaluation run, then retry.",
        )
        self.assert_reads(host, TESTED_ID, COMPARAND_ID)


class Imports(unittest.TestCase):
    def test_command_imports_only_its_loader_reader_and_report_dependencies(self) -> None:
        tree = ast.parse(inspect.getsource(pair_command))
        allowed = {
            "gideon.evaluation.pairing",
            "gideon.evaluation.record",
            "gideon.evaluation.command.load_set_with_courts",
            "gideon.evaluation.evalset.SET_ROOT",
            "gideon.evaluation.evalset.print_findings",
            "gideon.host.courts",
            "gideon.host.report.Problem",
            "gideon.host.report.StageResult",
            "gideon.host.report.print_stage",
            "gideon.host.sysio.Host",
            "gideon.host.sysio.PathLike",
            "gideon.host.sysio.RealHost",
        }
        nonstandard = {name for name in imports(tree) if name.partition(".")[0] not in sys.stdlib_module_names}
        self.assertEqual(nonstandard - allowed, set())
        self.assertFalse({node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)} & {
            "write_rows", "probe",
        })
