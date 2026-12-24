"""Both paired readings through the CLI and a fictitious record reader."""

import argparse
import ast
import contextlib
import hashlib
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
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import test_evaluation_graded
from forms_harness import host_without_units
from test_evaluation_assessments import FIXTURE_MODEL, FIXTURE_PROMPT
from test_evaluation_pairing import (
    COMPARAND_ID,
    CONFIG_HASH,
    GENERATION,
    OLDER_DIGEST,
    RANKED_SHA256,
    TESTED_ID,
    imports,
    recorded_run,
    refusal_cases,
    row,
)
from test_evaluation_record import READER_PSQL, RENDERED, FakeHost, read_psql_set
from test_judgments_slice import SENTINEL, _assessed_file, _fixture

from gideon.cli import main
from gideon.evaluation import (
    assessments,
    decision,
    graded,
    pair_command,
    pairing,
    record,
    research_qa_slice,
    studentt,
)
from gideon.evaluation.evalset import SET_ROOT, EvalSetLoadResult, LoadedSet, load_set
from gideon.evaluation.judgments import coordinates
from gideon.evaluation.rankmetrics import RELEVANT_GRADE, Coordinates
from gideon.evaluation.rankmetrics2 import DEFINITION_ID
from gideon.host import report, secrets, stack
from gideon.host.render.ci import CI_ROOT, CI_STACK
from gideon.host.sysio import Command, PathLike

DIAGNOSTIC = "fictitious database diagnostic containing private row data"
HOLE: Coordinates = ("fictitious/ungraded", "d" * 64, 0, 12)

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


def _grades_reply(run: record.GradedRun) -> tuple[int, str]:
    identity = asdict(run)
    del identity["results"]
    identity["started_at"] = run.started_at.isoformat()
    return 0, json.dumps({"run": identity, "results": [row._asdict() for row in run.results]})


class ReaderHost(FakeHost):
    """Serve the court map by path and the wire document for each bound read."""

    def __init__(
        self, files: Mapping[Path, str], replies: Mapping[str, Reply], *,
        grade_replies: Mapping[str, Reply] | None = None,
        timing_replies: Mapping[str, Reply] | None = None,
    ) -> None:
        super().__init__()
        self.files = files
        self.replies = replies
        self.grade_replies = {} if grade_replies is None else grade_replies
        self.timing_replies = {} if timing_replies is None else timing_replies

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
        if input is None:
            raise AssertionError(f"unexpected record command {argv!r}")
        binding, *_ = input.splitlines()
        if "FROM public.turn_log" in input:
            if tuple(argv) not in (READER_PSQL, tuple(record.reader_argv(CI_ROOT))):
                raise AssertionError(f"unexpected turn reader {argv!r}")
            reply = self.timing_replies.get(read_psql_set(binding, "v_started"), (0, ""))
        else:
            if tuple(argv) != READER_PSQL:
                raise AssertionError(f"unexpected record command {argv!r}")
            run_id = read_psql_set(binding, "run_id")
            replies = self.grade_replies if "result.judge IS NOT NULL" in input else self.replies
            reply = replies.get(run_id, (0, json.dumps({"run": None, "results": []})))
        if isinstance(reply, OSError):
            raise reply
        returncode, stdout = reply
        return subprocess.CompletedProcess(list(argv), returncode, stdout, DIAGNOSTIC)


def _invoke(
    host: ReaderHost, checkout: Path, *, tested_id: str | tuple[str, ...] = TESTED_ID,
    comparand_id: str | tuple[str, ...] = COMPARAND_ID,
    assessed: str | Path | None = None,
) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    run_pair = pair_command.run_pair

    def injected(args: argparse.Namespace) -> int:
        return run_pair(
            args, host=host, checkout_root=checkout, rendered_dir=RENDERED, court_path=checkout / "courts.yaml",
        )

    argv = ["eval", "pair"]
    for flag, ids in (("--run", tested_id), ("--against", comparand_id)):
        for run_id in (ids,) if isinstance(ids, str) else ids:
            argv.extend((flag, run_id))
    if assessed is not None:
        argv.extend(("--assessed", str(assessed)))
    with (
        contextlib.redirect_stdout(stdout),
        contextlib.redirect_stderr(stderr),
        patch.object(pair_command, "run_pair", side_effect=injected),
    ):
        code = main(argv, host=host_without_units())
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
                recall_at_50=1.0, ndcg_at_10=1.0, hole_at_10=0.0, dropped=[], dropped_passages=0)
            for judgment in loaded.judgments
        ), ranked_sha256=RANKED_SHA256)
        self.comparand = recorded_run(loaded, COMPARAND_ID, tuple(
            row(case_id, top_ten=[list(HOLE)], recall_at_50=0.0, ndcg_at_10=0.0, hole_at_10=1.0,
                dropped=[], dropped_passages=0)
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
        self, result: tuple[int, str, str], stage: str, problem: str, fix: str, *,
        stderr: str = "", assessed: bool = False,
    ) -> None:
        code, stdout, actual_stderr = result
        self.assertEqual(code, 1, stdout + actual_stderr)
        self.assertEqual(actual_stderr, stderr)
        stages = ("load", "assessed", "read", "check", "pooled") if assessed else ("load", "read", "check")
        preceding = [f"{name}: ok" for name in stages[:stages.index(stage)]]
        lines = stdout.splitlines()
        self.assertEqual([line.partition(" — ")[0] for line in lines], [*preceding, f"{stage}: refuse"])
        detail, separator, remedy = lines[-1].partition(" Fix: ")
        self.assertTrue(separator, lines[-1])
        self.assertIn(problem, detail)
        self.assertIn(fix, remedy)
        self.assertNotIn(DIAGNOSTIC, stdout + actual_stderr)

    def test_output_without_assessed_matches_the_existing_reading_bytes(self) -> None:
        loaded, tested, comparand = self.loaded, self.tested, self.comparand
        count = len(self.case_ids)
        critical = studentt.two_sided_quantile(decision.CONFIDENCE, count - 1)
        verdict = (
            f"vs {comparand.run_id}: {count} paired in {count} clusters (floor {decision.CLUSTER_FLOOR}), "
            f"mean +1.0000, SE +0.0000 (unclustered +0.0000), {decision.CONFIDENCE * 100:g} % "
            f"[+1.0000, +1.0000] (t {critical:.3f}, df {count - 1}); candidate-only 0, comparand-only 0: wins"
        )
        expected = (
            f"load: ok — {loaded.version}: {len(loaded.cases_by_id)} cases, digest {loaded.digest}\n"
            f"read: ok — tested run {tested.run_id} ({count} result rows), "
            f"comparand run {comparand.run_id} ({count} result rows)\n"
            f"check: ok — definition {DEFINITION_ID}, eval set {loaded.version}\n"
            f"judgments pair, tested run {tested.run_id}, comparand run {comparand.run_id}, "
            f"eval-set version {loaded.version}, digest {loaded.digest}, definition {DEFINITION_ID}\n"
            f"tested generation {tested.generation_id}, door ranked-file, SHA-256 {RANKED_SHA256}\n"
            f"comparand generation {comparand.generation_id}, door /turn, baseline off, config hash {CONFIG_HASH}\n"
            "The generations differ.\n"
            f"tested recall_at_50 mean 1.000000 count {count}\n"
            f"comparand recall_at_50 mean 0.000000 count {count}\n"
            f"recall_at_50 {verdict}\n"
            f"tested ndcg_at_10 mean 1.000000 count {count}\n"
            f"comparand ndcg_at_10 mean 0.000000 count {count}\n"
            f"ndcg_at_10 {verdict}\n"
            f"tested hole_at_10 mean 0.000000 count {count}, top-ten holes 0 across 0 queries\n"
            f"tested holes absent from the other arm's top ten 0 across {count} queries scored in both arms\n"
            "tested gold lost — not measured\n"
            f"comparand hole_at_10 mean 1.000000 count {count}, top-ten holes {count} across {count} queries\n"
            f"comparand holes absent from the other arm's top ten {count} across {count} queries scored in both arms\n"
            "comparand gold lost — counted gold 0, absent from pool 0, beyond depth 0, answered turns 0\n"
            "These are the figures for check (2). No bar is set, so the reading states no pass or fail.\n"
        )
        host = self._host(tested, comparand)
        code, stdout, stderr = _invoke(host, self.checkout)
        self.assertEqual((code, stdout.encode(), stderr), (0, expected.encode(), ""))
        self.assert_reads(host, tested.run_id, comparand.run_id)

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

    def test_assessed_and_pooled_stages_precede_both_readings_for_each_verdict(self) -> None:
        tested = self.tested
        comparand = replace(self.comparand, generation_id=tested.generation_id)
        for left, right, grade_delta, verdict in (
            (tested, comparand, -1, decision.WINS),
            (comparand, tested, -1, decision.LOSES),
            (tested, comparand, 0, decision.UNDECIDED),
            (replace(tested, results=tested.results[:-1]), replace(comparand, results=comparand.results[:-1]),
             -1, decision.REFUSED),
        ):
            with self.subTest(verdict=verdict):
                gold = self.loaded.judgments[0]
                assessed, data = _assessed_file(str(self.checkout.parent), (
                    (gold.query_id, coordinates(gold), gold.grade),
                    *((judgment.query_id, HOLE, judgment.grade + grade_delta) for judgment in self.loaded.judgments),
                ))
                plain_host = self._host(left, right)
                code, plain, stderr = _invoke(plain_host, self.checkout, tested_id=left.run_id, comparand_id=right.run_id)
                self.assertEqual((code, stderr), (0, ""), plain + stderr)
                plain_lines = plain.splitlines(keepends=True)

                host = self._host(left, right)
                code, stdout, stderr = _invoke(
                    host, self.checkout, tested_id=left.run_id, comparand_id=right.run_id, assessed=assessed,
                )
                self.assertEqual((code, stderr), (0, ""), stdout + stderr)
                self.assert_reads(host, left.run_id, right.run_id)
                digest = hashlib.sha256(data).hexdigest()
                lines = stdout.splitlines(keepends=True)
                self.assertEqual(lines[:4], [
                    plain_lines[0],
                    f"assessed: ok — {len(data.splitlines())} lines, prompt {FIXTURE_PROMPT}, "
                    f"model {FIXTURE_MODEL}, SHA-256 {digest}\n",
                    *plain_lines[1:3],
                ])
                self.assertRegex(
                    lines[4], r"^pooled: ok — tested holes \d+, \d+ assessed; comparand holes \d+, \d+ assessed\n$",
                )
                pooled_start = len(plain_lines) + 2
                self.assertEqual(lines[5:pooled_start], plain_lines[3:])
                self.assertEqual(lines[pooled_start], f"assessments SHA-256 {digest}, prompt {FIXTURE_PROMPT}, model {FIXTURE_MODEL}\n")
                self.assertTrue(lines[pooled_start + 3].startswith(f"pooled_ndcg_at_10 vs {right.run_id}:"), stdout)
                self.assertTrue(lines[pooled_start + 3].endswith(f": {verdict}\n"), stdout)
                self.assertNotIn(assessed.name, stdout + stderr)

    def test_assessed_standard_input_and_content_free_refusal(self) -> None:
        tested = self.tested
        comparand = replace(self.comparand, generation_id=tested.generation_id)
        gold = self.loaded.judgments[0]
        _, data = _assessed_file(str(self.checkout.parent), (
            (gold.query_id, coordinates(gold), gold.grade),
            *((judgment.query_id, HOLE, judgment.grade) for judgment in self.loaded.judgments),
        ))
        host = self._host(tested, comparand)
        with patch("sys.stdin", io.TextIOWrapper(io.BytesIO(data))):
            code, stdout, stderr = _invoke(host, self.checkout, assessed="-")
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertIn(hashlib.sha256(data).hexdigest(), stdout)
        sentinel = "fictitious private passage"
        host = self._host(tested, comparand)
        with patch("sys.stdin", io.TextIOWrapper(io.BytesIO(data + (sentinel + "\n").encode()))):
            code, stdout, stderr = _invoke(host, self.checkout, assessed="-")
        self.assertEqual(code, 1)
        self.assertNotIn(sentinel, stdout + stderr)
        self.assertEqual(host.calls, [])

    def test_assessed_file_refusal_reports_all_findings_before_reading_runs(self) -> None:
        inactive = f"judgments-{len(self.case_ids) + 1:03d}"
        assessed, data = _assessed_file(str(self.checkout.parent), ((inactive, HOLE, RELEVANT_GRADE),))
        assessed.write_bytes(data + b"fictitious invalid assessment")
        host = self._host(self.tested, self.comparand)
        result = _invoke(host, self.checkout, assessed=assessed)
        fix = assessments.ASSESSMENTS_FIX
        self.assert_refusal(result, "assessed", "assessments file refused", fix, assessed=True, stderr=(
            f"assessments:line 0: file has no final newline Fix: {fix}\n"
            f"assessments:line 1: query_id is not allowed Fix: {fix}\n"
            f"assessments:line 2: line is not one JSON object with unique keys Fix: {fix}\n"
        ))
        self.assert_reads(host)
        for hidden in (assessed.name, inactive, "fictitious invalid assessment"):
            self.assertNotIn(hidden, result[1] + result[2])

    def test_checkout_mismatch_retry_keeps_only_the_assessed_placeholder(self) -> None:
        assessed, _ = _assessed_file(str(self.checkout.parent), ((self.case_ids[0], HOLE, RELEVANT_GRADE),))
        tested = replace(self.tested, set_digest=OLDER_DIGEST)
        comparand = replace(self.comparand, set_digest=OLDER_DIGEST)
        host = self._host(tested, comparand)
        result = _invoke(host, self.checkout, assessed=assessed)
        retry = report.command(f"eval pair --run {tested.run_id} --against {comparand.run_id} --assessed <file>")
        self.assert_refusal(
            result, "check", "checkout's eval-set version or digest differs",
            f"Run {retry} from a checkout at the runs' eval-set version with the same digest.", assessed=True,
        )
        self.assert_reads(host, tested.run_id, comparand.run_id)
        self.assertNotIn(assessed.name, result[1] + result[2])

    def test_pooled_generation_or_stack_refusal_retries_without_assessed(self) -> None:
        assessed, _ = _assessed_file(str(self.checkout.parent), ((self.case_ids[0], HOLE, RELEVANT_GRADE),))
        tested = self.tested
        for comparand in (self.comparand, replace(self.comparand, generation_id=tested.generation_id, stack=CI_STACK)):
            with self.subTest(generation=comparand.generation_id, stack=comparand.stack):
                host = self._host(tested, comparand)
                result = _invoke(host, self.checkout, assessed=assessed)
                retry = report.command(f"eval pair --run {tested.run_id} --against {comparand.run_id}")
                self.assert_refusal(
                    result, "pooled", "requires both runs on the same recorded generation and stack",
                    f"Run {retry} for the attorney-only reading.", assessed=True,
                )
                self.assertNotIn("--assessed", result[1])
                self.assertNotIn(assessed.name, result[1] + result[2])
                self.assert_reads(host, tested.run_id, comparand.run_id)

    def test_pooled_reconstruction_refusal_stops_before_both_readings(self) -> None:
        assessed, _ = _assessed_file(str(self.checkout.parent), ((self.case_ids[0], HOLE, RELEVANT_GRADE),))
        case_id, repeat, metrics = self.tested.results[0]
        tested = replace(self.tested, results=((case_id, repeat, {**metrics, "ndcg_at_10": 0.5}),))
        comparand = replace(self.comparand, generation_id=tested.generation_id)
        host = self._host(tested, comparand)
        self.assert_refusal(
            _invoke(host, self.checkout, assessed=assessed), "pooled",
            "recomputed nDCG@10 mismatch with recorded ndcg_at_10 (row count 1)",
            pairing.JUDGMENTS_FILE_FIX, assessed=True,
        )
        self.assert_reads(host, tested.run_id, comparand.run_id)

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

    def test_judgments_refuses_a_second_id_in_either_arm_at_check(self) -> None:
        extra = replace(self.tested, run_id="c3333333-4444-4555-8666-777777777777")
        for tested, comparand in (
            ((TESTED_ID, extra.run_id), (COMPARAND_ID,)),
            ((TESTED_ID,), (COMPARAND_ID, extra.run_id)),
        ):
            with self.subTest(tested=tested, comparand=comparand):
                host = ReaderHost(self.files, {
                    TESTED_ID: _reply(self.tested), COMPARAND_ID: _reply(self.comparand), extra.run_id: _reply(extra),
                })
                result = _invoke(host, self.checkout, tested_id=tested, comparand_id=comparand)
                self.assert_refusal(result, "check", "judgments reading takes one run per arm", "one --run and one --against")
                self.assert_reads(host, *tested, *comparand)

    def test_unsupported_tested_slice_is_refused_at_check(self) -> None:
        host = self._host(replace(self.tested, slice="extraction"), self.comparand)
        self.assert_refusal(
            _invoke(host, self.checkout), "check", f"run {TESTED_ID} is outside the judgments slice and the {graded.SLICE} slice",
            f"Pass the id of a recorded judgments run. To compare judge grades, pass recorded {graded.SLICE} runs for both arms.",
        )
        self.assert_reads(host, TESTED_ID, COMPARAND_ID)


class GradedPairCommand(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        self.addCleanup(secrets.select_directory, secrets.current_directory())
        self.checkout = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.loaded = test_evaluation_graded._loaded(*(
            f"fictitious-cluster-{index}" for index in range(decision.CLUSTER_FLOOR)
        ))
        self.tested = self._run(0xA1, 2)
        self.comparand = self._run(0xB1, 1)

    def _run(self, number: int, score: int, *, thin: bool = False) -> graded.Run:
        scores: list[int | None] = [score] * len(self.loaded.active_ids)
        if thin:
            scores[-1] = None
        run = test_evaluation_graded._run(self.loaded, number, *scores)
        grades = tuple(grade._replace(provenance_ref=f"fictitious-message-{number}-{index}") if index < 2 else grade
                       for index, grade in enumerate(run.grades.results))
        return replace(run, grades=replace(run.grades, started_at=run.grades.started_at + timedelta(seconds=number),
                                           results=grades))

    def _call(
        self, host: ReaderHost, tested: tuple[str, ...], comparand: tuple[str, ...], *, assessed: Path | None = None,
        loaded: LoadedSet | None = None,
    ) -> tuple[int, str, str]:
        result = EvalSetLoadResult(loaded=self.loaded if loaded is None else loaded)
        with patch.object(pair_command, "load_set_with_courts", return_value=result):
            return _invoke(host, self.checkout, tested_id=tested, comparand_id=comparand, assessed=assessed)

    def _host(self, *runs: graded.Run, timing_replies: Mapping[str, Reply] | None = None) -> ReaderHost:
        return ReaderHost(
            {}, {run.metrics.run_id: _reply(run.metrics) for run in runs},
            grade_replies={run.grades.run_id: _grades_reply(run.grades) for run in runs},
            timing_replies=timing_replies,
        )

    def _read_calls(
        self, host: ReaderHost, *, metrics: tuple[str, ...], grades: tuple[str, ...] = (),
        first_text: tuple[graded.Run, ...] = (),
    ) -> None:
        expected = [(run_id, False) for run_id in metrics] + [(run_id, True) for run_id in grades]
        self.assertEqual(len(host.calls), len(expected) + len(first_text))
        for (argv, sql), (run_id, is_grade) in zip(host.calls[:len(expected)], expected, strict=True):
            self.assertEqual(argv, READER_PSQL)
            assert sql is not None
            self.assertEqual(read_psql_set(sql.splitlines()[0], "run_id"), run_id)
            self.assertEqual("result.judge IS NOT NULL" in sql, is_grade)
            self.assertEqual("result.metrics" in sql, not is_grade)
            self.assertNotIn("INSERT", sql)
        for (argv, sql), run in zip(host.calls[len(expected):], first_text, strict=True):
            directory = CI_ROOT if run.metrics.stack == CI_STACK else RENDERED
            self.assertEqual(argv, tuple(record.reader_argv(directory)))
            assert sql is not None
            started, ids, *_ = sql.splitlines()
            self.assertEqual(read_psql_set(started, "v_started"), run.grades.started_at.isoformat())
            self.assertEqual(json.loads(read_psql_set(ids, "v_ids")), sorted(
                row.provenance_ref for row in run.grades.results if row.provenance_ref is not None
            ))
            self.assertIn("FROM public.turn_log", sql)

    def _refusal(
        self, result: tuple[int, str, str], preceding: tuple[str, ...], stage: str, problem: str, fix: str,
    ) -> None:
        code, stdout, stderr = result
        self.assertEqual(code, 1, stdout + stderr)
        lines = stdout.splitlines()
        self.assertEqual([line.partition(" — ")[0] for line in lines], [
            *(f"{name}: ok" for name in preceding), f"{stage}: refuse",
        ])
        detail, separator, remedy = lines[-1].partition(" Fix: ")
        self.assertTrue(separator, lines[-1])
        self.assertIn(problem, detail)
        self.assertIn(fix, remedy)
        self.assertNotIn(DIAGNOSTIC, stdout + stderr)

    def test_multiple_runs_use_the_graded_stages_and_all_verdicts_exit_zero(self) -> None:
        for tested_score, against_score, thin, verdict in (
            (3, 1, False, decision.WINS), (1, 3, False, decision.LOSES),
            (2, 2, False, decision.UNDECIDED), (3, 1, True, decision.REFUSED),
        ):
            with self.subTest(verdict=verdict):
                tested = tuple(self._run(number, tested_score, thin=thin) for number in (0xA1, 0xA2))
                comparand = tuple(self._run(number, against_score, thin=thin) for number in (0xB1, 0xB2))
                left = tuple(run.metrics.run_id for run in tested)
                right = tuple(run.metrics.run_id for run in comparand)
                host = self._host(*tested, *comparand)
                code, stdout, stderr = self._call(host, left, right)
                self.assertEqual((code, stderr), (0, ""), stdout + stderr)
                self._read_calls(host, metrics=left + right, grades=left + right, first_text=tested + comparand)
                lines = stdout.splitlines()
                count = len(self.loaded.active_ids)
                definition = research_qa_slice.DEFINITION_ID
                self.assertEqual(lines[:5], [
                    f"load: ok — {self.loaded.version}: {count} cases, digest {self.loaded.digest}",
                    f"read: ok — tested 2 runs ({2 * count} result rows), comparand 2 runs ({2 * count} result rows)",
                    f"grades: ok — grade facts for 4 runs ({4 * count} result rows)",
                    f"check: ok — definition {definition}, eval set {self.loaded.version}",
                    "first-text: ok — 0 of 8 turns with first text",
                ])
                self.assertIn(f"tested runs {', '.join(left)}", stdout)
                self.assertIn(f"comparand runs {', '.join(right)}", stdout)
                self.assertTrue(lines[-2].startswith("synthesis-grade vs "), stdout)
                self.assertTrue(lines[-2].endswith(f": {verdict}"), stdout)
                self.assertEqual(lines[-1], "The verdict rests on a judge model's grades and gates no run.")

    def test_invalid_assessments_refuse_before_id_check_or_database_reads(self) -> None:
        assessed = self.checkout / "fictitious-assessments.jsonl"
        assessed.write_text("fictitious invalid assessment\n", encoding="utf-8")
        host = ReaderHost({}, {})
        tested_id = self.tested.metrics.run_id
        result = self._call(host, (tested_id, tested_id), (self.comparand.metrics.run_id,), assessed=assessed)
        self._refusal(result, ("load",), "assessed", "assessments file refused", assessments.ASSESSMENTS_FIX)
        self.assertIn("line is not one JSON object with unique keys", result[2])
        self.assertNotIn(assessed.name, result[1] + result[2])
        self._read_calls(host, metrics=())

    def test_valid_assessments_refuse_at_check_before_grades_and_retry_with_all_ids(self) -> None:
        query_id = "judgments-001"
        loaded = replace(
            self.loaded, active_ids=(*self.loaded.active_ids, query_id),
            cases_by_id={**self.loaded.cases_by_id, query_id: {"id": query_id}},
            slices={**self.loaded.slices, "judgments": (query_id,)},
        )
        assessed, _ = _assessed_file(str(self.checkout), ((query_id, HOLE, RELEVANT_GRADE),))
        extra = self._run(0xA2, 2)
        tested = (self.tested.metrics.run_id, extra.metrics.run_id)
        comparand = (self.comparand.metrics.run_id,)
        host = self._host(self.tested, extra, self.comparand)
        result = self._call(host, tested, comparand, assessed=assessed, loaded=loaded)
        retry = report.command(f"eval pair --run {tested[0]} --run {tested[1]} --against {comparand[0]}")
        self._refusal(result, ("load", "assessed", "read"), "check", "does not use an assessments file", f"Run {retry}.")
        self.assertEqual(result[2], "")
        self.assertNotIn(assessed.name, result[1])
        self.assertNotIn("--assessed", result[1])
        self._read_calls(host, metrics=tested + comparand)

    def test_repeated_ids_refuse_before_any_record_reads(self) -> None:
        tested = self.tested.metrics.run_id
        comparand = self.comparand.metrics.run_id
        for left, right in (((tested, tested.upper()), (comparand,)), ((tested,), (comparand, tested.upper()))):
            with self.subTest(tested=left, comparand=right):
                host = ReaderHost({}, {})
                result = self._call(host, left, right)
                self._refusal(result, ("load",), "read", "run id is repeated", "Pass each recorded run once, in one arm.")
                self._read_calls(host, metrics=())

    def test_read_and_grades_refusals_stop_at_the_first_failed_statement(self) -> None:
        tested, comparand = self.tested.metrics.run_id, self.comparand.metrics.run_id
        logs_fix = stack.logs_fix(RENDERED, record.POSTGRES_SERVICE)
        host = ReaderHost({}, {tested: _reply(self.tested.metrics), comparand: (5, _reply(self.comparand.metrics)[1])})
        self._refusal(self._call(host, (tested,), (comparand,)), ("load",), "read", "exit 5", logs_fix)
        self._read_calls(host, metrics=(tested, comparand))

        for reply, problem in (
            ((7, _grades_reply(self.tested.grades)[1]), "exit 7"),
            (OSError(DIAGNOSTIC), "command could not run"),
            ((0, "fictitious invalid JSON"), "returned invalid JSON"),
        ):
            with self.subTest(problem=problem):
                host = ReaderHost({}, {tested: _reply(self.tested.metrics), comparand: _reply(self.comparand.metrics)},
                                  grade_replies={tested: reply})
                result = self._call(host, (tested,), (comparand,))
                self._refusal(result, ("load", "read"), "grades", problem, logs_fix)
                self._read_calls(host, metrics=(tested, comparand), grades=(tested,))

    def test_graded_checks_refuse_after_both_reader_passes(self) -> None:
        tested, comparand = self.tested.metrics.run_id, self.comparand.metrics.run_id
        extra = self._run(0xA2, 2)
        for left, right, problem, fix in (
            ((self.tested,), replace(self.comparand, metrics=replace(self.comparand.metrics, slice="judgments")),
             f"run {comparand} is outside the", f"Pass a recorded {graded.SLICE} run."),
            ((replace(self.tested, metrics=replace(self.tested.metrics, partial=True)),), self.comparand,
             f"run {tested} is partial", f"eval run --slice {graded.SLICE}"),
            ((self.tested, test_evaluation_graded._facts(extra, test_evaluation_graded.DOOR_KEY, config_hash="d" * 64)),
             self.comparand, "tested arm has different config hashes", "Pass one arm's runs together"),
            ((self.tested,), replace(self.comparand, grades=replace(self.comparand.grades, git_sha="e" * 40)),
             "runs have different git trees", "Run the older arm again on the other's ground."),
        ):
            with self.subTest(problem=problem):
                ids = tuple(run.metrics.run_id for run in left)
                host = self._host(*left, right)
                result = self._call(host, ids, (comparand,))
                self._refusal(result, ("load", "read", "grades"), "check", problem, fix)
                self.assertEqual(result[2], "")
                self._read_calls(host, metrics=(*ids, comparand), grades=(*ids, comparand))

    def test_first_text_uses_the_recorded_sibling_stack_and_reports_missing_turns(self) -> None:
        tested = replace(self.tested, metrics=replace(self.tested.metrics, stack=CI_STACK))
        against = replace(self.comparand, metrics=replace(self.comparand.metrics, stack=CI_STACK))
        tested_id, against_id = tested.metrics.run_id, against.metrics.run_id
        host = self._host(tested, against, timing_replies={
            tested.grades.started_at.isoformat(): (0, json.dumps({
                "message_id": tested.grades.results[0].provenance_ref, "first_text": 1250,
            })),
            against.grades.started_at.isoformat(): (0, "\n".join(json.dumps(row) for row in (
                {"message_id": against.grades.results[0].provenance_ref, "first_text": 0},
                {"message_id": against.grades.results[1].provenance_ref, "first_text": None},
            ))),
        })
        code, stdout, stderr = self._call(host, (tested_id,), (against_id,))
        self.assertEqual((code, stderr), (0, ""), stdout + stderr)
        self._read_calls(host, metrics=(tested_id, against_id), grades=(tested_id, against_id), first_text=(tested, against))
        self.assertIn("first-text: ok — 2 of 4 turns with first text", stdout)
        self.assertIn("tested first text p50 1.2 s, p95 1.2 s, turns 2, without first text 1", stdout)
        self.assertIn("comparand first text p50 0.0 s, p95 0.0 s, turns 2, without first text 1", stdout)
        self.assertNotIn("fictitious-message", stdout)

    def test_first_text_refusal_stops_later_reads_and_prints_the_stack_logs_fix(self) -> None:
        tested, extra, against = (
            replace(run, metrics=replace(run.metrics, stack=CI_STACK))
            for run in (self.tested, self._run(0xA2, 2), self.comparand)
        )
        host = self._host(tested, extra, against, timing_replies={extra.grades.started_at.isoformat(): (9, DIAGNOSTIC)})
        left = (tested.metrics.run_id, extra.metrics.run_id)
        right = (against.metrics.run_id,)
        result = self._call(host, left, right)
        self._refusal(result, ("load", "read", "grades", "check"), "first-text", "first-text read failed (exit 9)",
                      record.reader_logs_fix(CI_ROOT))
        self.assertEqual(result[2], "")
        self._read_calls(host, metrics=left + right, grades=left + right, first_text=(tested, extra))


class Imports(unittest.TestCase):
    def test_command_imports_only_its_loader_reader_and_report_dependencies(self) -> None:
        tree = ast.parse(inspect.getsource(pair_command))
        allowed = {
            "gideon.evaluation.answer_record",
            "gideon.evaluation.assessments",
            "gideon.evaluation.graded",
            "gideon.evaluation.pairing",
            "gideon.evaluation.pooled",
            "gideon.evaluation.record",
            "gideon.evaluation.stacks",
            "gideon.evaluation.command.active_slice_ids",
            "gideon.evaluation.command.load_set_with_courts",
            "gideon.evaluation.evalset.SET_ROOT",
            "gideon.evaluation.evalset.LoadedSet",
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
