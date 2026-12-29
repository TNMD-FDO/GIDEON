"""Read-only proposals report over the committed trigger registry."""

import argparse
import ast
import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import unittest
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import NoReturn, cast, get_args
from unittest.mock import Mock, patch

import test_improvement_review_section
from forms_harness import assert_logs_fix, command_form, host_without_units
from test_improvement_feedback import (
    SITE_PATH,
    SITE_TEXT,
    FakeClient,
    _rated_item,
    _response,
)
from test_improvement_ratingwindows import _turn
from test_improvement_shape import KEPT_SITE_TEXT, shape_reply_line
from test_improvement_upstream import watch_state_row

from gideon import cli
from gideon.evaluation import challenger, evalset, judgments, panel_record, record
from gideon.evaluation.command import git_argv
from gideon.host import owui, report, retention, secrets, site, stack
from gideon.host.nogpu import BUILD_BOX_PATH, NO_GPU_PATH
from gideon.host.owuifeedbackshapes import FEEDBACK_LIST_ROUTE, page_path
from gideon.host.render.owui import GENERAL_MODEL_ID, LEGAL_PIPE_ID
from gideon.host.render.stackroots import PRODUCTION_STACK
from gideon.host.report import Problem
from gideon.host.sysio import Command, PathLike
from gideon.improvement import (
    candidatesfile,
    demandmap,
    keptfeedback,
    omissionruns,
    owuifeedback,
    proposals,
    tally,
    triggers,
)
from gideon.improvement.measures import Figures
from gideon.improvement.sections import (
    FEEDBACK_WINDOW_DAYS,
    ROW_STATES,
    Context,
    Row,
    RowState,
    Scope,
    Section,
    SectionReport,
    demand,
    guardrail,
    review,
    shape,
    upstream,
    window_cutoff,
)
from gideon.improvement.sections import triggers as triggers_section

ROOT = Path(__file__).resolve().parent.parent
IMPROVEMENT = ROOT / "gideon" / "improvement"
# The CLI cases hold the triggers section alone; the feedback cases below bring its read.
TRIGGERS_ONLY = (triggers_section.TRIGGERS_SECTION,)
REGISTRY_PATH = ROOT / "config" / "triggers.yaml"
OMISSION_RUNS_PATH = ROOT / "tests/fixtures/improvement/omission-runs.txt"
SUPPORT_RUNS_PATH = ROOT / "tests/fixtures/improvement/support-runs.txt"
DEMAND_MAP_ROWS_PATH = ROOT / "tests/fixtures/improvement/demand-map-rows.jsonl"
RENDERED = Path("/etc/gideon/rendered")
DIAGNOSTIC = "FICTIONAL_DATABASE_DIAGNOSTIC"
QUERY = "SELECT 'fictional query';\n"


def _key(path: PathLike) -> str:
    return os.fspath(path)


def _reader_argv(rendered_dir: PathLike = RENDERED) -> tuple[str, ...]:
    return tuple(
        stack.exec_argv(
            rendered_dir,
            record.POSTGRES_SERVICE,
            "psql",
            "-U",
            record.METRICS_ROLE,
            "-d",
            record.EVAL_DATABASE,
            "-v",
            "ON_ERROR_STOP=1",
            "-tA",
            "-f",
            "-",
        )
    )


def _tag_argv() -> tuple[str, ...]:
    return tuple(git_argv(ROOT, *omissionruns.TAG_ARGS))


class ReadOnlyHost:
    """Dict-backed Host that records reads and rejects every write method."""

    def __init__(
        self,
        *,
        files: Mapping[str, str] | None = None,
        directories: Sequence[str] = (),
        run_rc: int = 0,
        run_stdout: str = "",
        run_stdout_by_sql: Mapping[str, str] | None = None,
        run_stderr: str = "",
        run_error: BaseException | None = None,
    ) -> None:
        self.files = dict(files or {})
        self.directories = set(directories)
        for path in (*self.files, *self.directories):
            self.directories.update(parent.as_posix() for parent in Path(path).parents)
        self.run_rc = run_rc
        self.run_stdout = run_stdout
        self.run_stdout_by_sql = dict(run_stdout_by_sql or {})
        self.run_stderr = run_stderr
        self.run_error = run_error
        self.tag_stdout: str | None = None
        self.tag_rc = 0
        self.calls: list[tuple[tuple[str, ...], str | None]] = []
        self.write_attempted = False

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
        if command == _tag_argv() and input is None and self.tag_stdout is not None:
            return subprocess.CompletedProcess(list(command), self.tag_rc, self.tag_stdout, "")
        if not command or command[0] != "docker":
            raise AssertionError(f"unexpected command: {command}")
        if self.run_error is not None:
            raise self.run_error
        stdout = next(
            (value for marker, value in self.run_stdout_by_sql.items() if marker in (input or "")),
            self.run_stdout,
        )
        return subprocess.CompletedProcess(list(command), self.run_rc, stdout, self.run_stderr)

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        key = _key(path)
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def read_bytes(self, path: PathLike) -> bytes:
        return self.read_text(path).encode("utf-8")

    def write_text(
        self,
        path: PathLike,
        text: str,
        *,
        encoding: str = "utf-8",
        mode: int = 0o644,
    ) -> None:
        del path, text, encoding, mode
        self._refuse_write()

    def exists(self, path: PathLike) -> bool:
        key = _key(path)
        return key in self.files or key in self.directories

    def listdir(self, path: PathLike) -> list[str]:
        key = _key(path).rstrip("/")
        if key not in self.directories:
            raise FileNotFoundError(key)
        prefix = f"{key}/"
        children = {
            child[len(prefix) :].split("/", 1)[0]
            for child in (*self.files, *self.directories)
            if child.startswith(prefix) and child != key
        }
        return sorted(children)

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        del path, missing_ok
        self._refuse_write()

    def stat(self, path: PathLike) -> os.stat_result:
        key = _key(path)
        if key in self.files:
            mode = stat.S_IFREG | 0o600
        elif key in self.directories:
            mode = stat.S_IFDIR | 0o755
        else:
            raise FileNotFoundError(key)
        return os.stat_result((mode, 0, 0, 0, 0, 0, 0, 0, 0, 0))

    def lstat(self, path: PathLike) -> os.stat_result:
        return self.stat(path)

    def chmod(self, path: PathLike, mode: int) -> None:
        del path, mode
        self._refuse_write()

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        del path, uid, gid
        self._refuse_write()

    def mkdir(
        self,
        path: PathLike,
        *,
        mode: int = 0o755,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        del path, mode, parents, exist_ok
        self._refuse_write()

    def geteuid(self) -> int:
        return 1000

    def take_lock(self, path: PathLike, record_value: str) -> str | None:
        del path, record_value
        return self._refuse_write()

    def release_lock(self, path: PathLike) -> None:
        del path
        self._refuse_write()

    def _refuse_write(self) -> NoReturn:
        self.write_attempted = True
        raise AssertionError("the proposals report attempted a write")


class RecordingHost(ReadOnlyHost):
    """Root host with separate probe and audit-write results."""

    def __init__(
        self,
        *,
        root: bool = True,
        build_box: bool = True,
        registry_text: str | None = None,
        returncodes: tuple[int, ...] = (0, 0),
        run_stdout_by_sql: Mapping[str, str] | None = None,
        run_error: OSError | None = None,
    ) -> None:
        files = {
            _key(REGISTRY_PATH): (
                REGISTRY_PATH.read_text(encoding="utf-8")
                if registry_text is None else registry_text
            ),
        }
        if build_box:
            files[_key(BUILD_BOX_PATH)] = "fictional marker\n"
        super().__init__(files=files, run_stdout_by_sql=run_stdout_by_sql)
        self.root = root
        self.returncodes = returncodes
        self.run_error = run_error

    def geteuid(self) -> int:
        return 0 if self.root else 1000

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
        if not command or command[0] != "docker":
            raise AssertionError(f"unexpected command: {command}")
        self.calls.append((command, input))
        if self.run_error is not None:
            raise self.run_error
        return subprocess.CompletedProcess(
            list(command), self.returncodes[len(self.calls) - 1],
            self.run_stdout_by_sql.get(input or "", ""), "fictional diagnostic",
        )


def _base_host(
    *,
    build_box: bool = False,
    no_gpu: bool = False,
    registry_text: str | None = None,
    directories: Sequence[str] = (),
    run_rc: int = 0,
    run_stdout: str = "",
    run_stdout_by_sql: Mapping[str, str] | None = None,
    run_stderr: str = "",
    run_error: BaseException | None = None,
) -> ReadOnlyHost:
    files = {_key(REGISTRY_PATH): REGISTRY_PATH.read_text(encoding="utf-8")}
    if registry_text is not None:
        files[_key(REGISTRY_PATH)] = registry_text
    if build_box:
        files[_key(BUILD_BOX_PATH)] = "fixture marker\n"
        files[_key(ROOT / challenger.CHALLENGER_PATH)] = "version: 1\nchallenger: null\n"
    if no_gpu:
        files[_key(NO_GPU_PATH)] = "fixture marker\n"
    return ReadOnlyHost(
        files=files,
        directories=directories,
        run_rc=run_rc,
        run_stdout=run_stdout,
        run_stdout_by_sql=run_stdout_by_sql,
        run_stderr=run_stderr,
        run_error=run_error,
    )


class ReportCase(unittest.TestCase):
    """Every command case proves the fake Host remained read-only."""

    def setUp(self) -> None:
        self.hosts: list[ReadOnlyHost] = []

    def tearDown(self) -> None:
        expected = _reader_argv()
        for host in self.hosts:
            self.assertFalse(host.write_attempted)
            for argv, stdin in host.calls:
                if argv == _tag_argv():
                    self.assertIsNone(stdin)
                else:
                    self.assertEqual(argv, expected)

    def _host(
        self,
        *,
        build_box: bool = False,
        no_gpu: bool = False,
        registry_text: str | None = None,
        directories: Sequence[str] = (),
        run_rc: int = 0,
        run_stdout: str = "",
        run_stdout_by_sql: Mapping[str, str] | None = None,
        run_stderr: str = "",
        run_error: BaseException | None = None,
    ) -> ReadOnlyHost:
        host = _base_host(
            build_box=build_box,
            no_gpu=no_gpu,
            registry_text=registry_text,
            directories=directories,
            run_rc=run_rc,
            run_stdout=run_stdout,
            run_stdout_by_sql=run_stdout_by_sql,
            run_stderr=run_stderr,
            run_error=run_error,
        )
        self.hosts.append(host)
        return host

    def _cli(self, host: ReadOnlyHost, argv: Sequence[str]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(proposals, "RealHost", return_value=host),
            patch.object(proposals, "SECTIONS", TRIGGERS_ONLY),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(argv, host=host_without_units())
        return code, stdout.getvalue(), stderr.getvalue()

    def _registry(self, host: ReadOnlyHost) -> triggers.TriggerRegistry:
        loaded = triggers.load_trigger_registry(REGISTRY_PATH, host=host)
        self.assertFalse(loaded.errors)
        assert loaded.registry is not None
        return loaded.registry

    def test_committed_registry_runs_through_cli_on_the_build_box(self) -> None:
        run_line = OMISSION_RUNS_PATH.read_text(encoding="utf-8").splitlines()[0]
        columns = run_line.split("|")
        slice_name, version, sha, recorded_verdict = columns[2:6]
        self.assertEqual(slice_name, "judgments")
        support_lines = SUPPORT_RUNS_PATH.read_text(encoding="utf-8").split("\n\n")[0]
        support_columns = [line.split("|") for line in support_lines.splitlines()]
        support_version, support_sha = support_columns[0][3:5]
        # [FICTIONAL TEST ONLY] Complete readings for the two newest windows.
        demand_lines = DEMAND_MAP_ROWS_PATH.read_text(encoding="utf-8").splitlines()[:2]
        host = self._host(build_box=True, run_stdout_by_sql={
            "count(omission)": run_line,
            "count(support_claims)": support_lines,
            "ORDER BY window_index": "\n".join(demand_lines),
        })
        host.tag_stdout = (
            f"v{version}\tcommit\t{sha}\t\t\n"
            f"v{support_version}\tcommit\t{support_sha}\t\t\n"
        )
        registry = self._registry(host)
        question = "Which fictitious lighthouse guides the moonship?"
        fixed_now = datetime(2040, 6, 12, 12, tzinfo=UTC).timestamp()
        config = site.load_site_text(KEPT_SITE_TEXT).config
        assert config is not None
        reviewed = candidatesfile.office_date(config.office.timezone, fixed_now)
        host.files[_key(candidatesfile.CANDIDATES_PATH)] = candidatesfile.format_block(
            "CSA-8", reviewed, question, "fictional-moonship",
        )
        host.files["/etc/gideon/site.yaml"] = KEPT_SITE_TEXT
        kept_sql = keptfeedback.statement(fixed_now, retention.RETENTION_DAYS["1y"])
        with patch.object(proposals.time, "time", return_value=fixed_now):
            code, stdout, stderr = self._cli(host, ["proposals"])

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        graded = sum(int(row[-3]) for row in support_columns)
        unsupported = sum(int(row[-2]) for row in support_columns)
        support_share = round(unsupported / graded, 4)
        slip = registry.by_id["slip-path"]
        assert slip.condition is not None
        slip_clause, = slip.condition.clauses
        demand_counts = tuple(json.loads(line)["after"] for line in demand_lines)
        figures: dict[str, Figures] = {
            "panel": {},
            "eval-set": {"judged_queries": (0,), "held_out_ids": (0,)},
            "omission": {
                "judgments_gate_failed": (int(recorded_verdict == "fail"),),
                "judgments_gold_beyond_depth": (int(columns[-2]),),
            },
            "span-grounding": {"unsupported_claim_share": (support_share,)},
            "candidates": {"accepted_waiting": (1,), "oldest_waiting_days": (0,)},
            "demand-map": {slip_clause.figure: demand_counts},
            "ratings": {},
        }
        verdicts = tuple(
            triggers_section.evaluate_trigger(
                trigger,
                {} if trigger.measure == "unavailable" else figures[trigger.measure],
            )
            for trigger in registry.watching
        )
        fired = sum(verdict.state == "fired" for verdict in verdicts)
        counts = {
            state: sum(trigger.state == state for trigger in registry.triggers)
            for state in triggers.STATES
        }
        self.assertIn(
            f"section triggers (product): {counts['watching']} watching, "
            f"{counts['acted']} acted, {counts['retired']} retired",
            stdout,
        )
        for verdict in verdicts:
            self.assertIn(f"  {verdict.trigger.id}: {verdict.state}", stdout)
            for clause_verdict in verdict.clauses:
                self.assertIn(clause_verdict.clause.figure, stdout)
            self.assertNotIn(verdict.trigger.says, stdout)
        cut_verdict = next(verdict for verdict in verdicts if verdict.trigger.id == "eval-set-cut")
        cut_row = triggers_section.render_row(cut_verdict)
        self.assertIn(f"  {cut_row.name}: {cut_row.state} — {cut_row.detail}\n", stdout)
        self.assertNotIn(question, stdout)
        self.assertNotIn(question, stderr)
        self.assertEqual(
            stdout.count("\n  "),
            len(registry.watching),
        )
        support = registry.by_id["support-check"]
        assert support.condition is not None
        clause = support.condition.clauses[0]
        self.assertIn(
            f"{clause.figure} {support_share} {clause.op} {clause.value} "
            f"on {clause.runs} runs (1 of {clause.runs} measured)",
            stdout,
        )
        self.assertIn(
            f"  {slip.id}: not fired — {slip_clause.figure} {demand_counts[0]} {slip_clause.op} {slip_clause.value} "
            f"on {slip_clause.runs} runs ({len(demand_counts)} of {slip_clause.runs} measured)",
            stdout,
        )
        self.assertEqual(len(host.calls), 6)
        self.assertEqual(host.calls[0], (_reader_argv(), panel_record.SITTINGS_SQL))
        self.assertEqual(host.calls[1], (_reader_argv(), demandmap.statement(fixed_now, slip_clause.runs)))
        self.assertIn("count(omission)", host.calls[2][1] or "")
        self.assertEqual(host.calls[3], (_tag_argv(), None))
        self.assertIn("count(support_claims)", host.calls[4][1] or "")
        self.assertEqual(host.calls[5], (_reader_argv(), kept_sql))
        self.assertTrue(
            stdout.rstrip().endswith(
                f"proposals: {fired} fired, {len(TRIGGERS_ONLY)} sections, 0 skipped"
            )
        )

    def test_build_box_reports_slip_path_unmeasurable_with_an_unverdicted_older_window(self) -> None:
        # [FICTIONAL TEST ONLY] The second window has a case cite without a verdict.
        newest, _, _, unverdicted, *_ = DEMAND_MAP_ROWS_PATH.read_text(encoding="utf-8").splitlines()
        host = self._host(build_box=True, run_stdout_by_sql={"ORDER BY window_index": f"{newest}\n{unverdicted}"})
        host.files["/etc/gideon/site.yaml"] = KEPT_SITE_TEXT
        slip = self._registry(host).by_id["slip-path"]
        assert slip.condition is not None
        clause, = slip.condition.clauses
        code, stdout, stderr = self._cli(host, ["proposals"])

        self.assertEqual((code, stderr), (0, ""))
        self.assertIn(
            f"  {slip.id}: not yet measurable — {clause.figure} {json.loads(newest)['after']} {clause.op} {clause.value} "
            f"on {clause.runs} runs (1 of {clause.runs} measured)",
            stdout,
        )

    def test_product_section_is_skipped_without_the_build_box_marker(self) -> None:
        for both_markers in (False, True):
            with self.subTest(both_markers=both_markers):
                host = self._host(no_gpu=both_markers)
                if both_markers:
                    host.files[_key(BUILD_BOX_PATH)] = "fixture marker\n"
                    host.directories.add(_key(BUILD_BOX_PATH.parent))
                code, stdout, stderr = self._cli(host, ["proposals"])
                self.assertEqual(code, 0)
                self.assertEqual(stderr, "")
                self.assertIn(
                    "section triggers (product): skipped — "
                    "not the build box: host provision --build-box declares one",
                    stdout,
                )
                registry = self._registry(host)
                for trigger in registry.watching:
                    self.assertNotIn(f"  {trigger.id}:", stdout)
                self.assertTrue(
                    stdout.rstrip().endswith(
                        f"proposals: 0 fired, {len(TRIGGERS_ONLY)} sections, 1 skipped"
                    )
                )

    def test_malformed_registry_prints_all_findings_then_one_refusal(self) -> None:
        host = self._host(registry_text="version: 1\ntriggers: []\n")
        loaded = triggers.load_trigger_registry(REGISTRY_PATH, host=host)
        self.assertTrue(loaded.errors)
        code, stdout, stderr = self._cli(host, ["proposals"])

        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        lines = stderr.splitlines()
        self.assertEqual(
            lines[:-1], triggers.render_errors(loaded.errors).splitlines()
        )
        self.assertEqual(
            lines[-1],
            report.refusal(
                "proposals",
                "trigger registry could not be loaded",
                triggers.REGISTRY_FIX,
            ),
        )
        self.assertEqual(len(lines), len(loaded.errors) + 1)

    def test_missing_registry_refuses_with_the_loaders_restore_fix(self) -> None:
        host = self._host()
        del host.files[_key(REGISTRY_PATH)]
        code, stdout, stderr = self._cli(host, ["proposals"])

        self.assertEqual((code, stdout), (1, ""))
        lines = stderr.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("trigger registry is missing", lines[0])
        self.assertTrue(lines[0].endswith(f"Fix: {triggers.REGISTRY_FIX}"))
        self.assertEqual(
            lines[1],
            report.refusal(
                "proposals", "trigger registry could not be loaded", triggers.REGISTRY_FIX
            ),
        )

    def test_the_module_holds_no_registry_fix_of_its_own(self) -> None:
        source = Path(proposals.__file__).read_text(encoding="utf-8")
        self.assertNotIn("config/triggers.yaml from", source)
        self.assertNotIn("_REGISTRY_FIX", source)

    def test_order_gate_refusal_row_and_walk_continuation(self) -> None:
        host = self._host(build_box=True, run_rc=7)
        order: list[str] = []
        sections = (
            FakeSection(
                "office-first",
                "office",
                order,
                SectionReport("first detail", (Row("first-row", "fired", "1"),)),
            ),
            FakeSection(
                "product-refuse",
                "product",
                order,
                Problem("fictional read failed", "Fix the fictional reader."),
            ),
            upstream.UPSTREAM_SECTION,
            FakeSection(
                "office-last",
                "office",
                order,
                SectionReport("last detail", (Row("last-row", "not fired", "0"),)),
            ),
        )
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = proposals.run_proposals(
                argparse.Namespace(), host=host, checkout_root=ROOT, sections=sections
            )
        rendered = output.getvalue()
        self.assertEqual(code, 1)
        self.assertEqual(order, ["office-first", "product-refuse", "office-last"])
        self.assertLess(
            rendered.index("section office-first"),
            rendered.index("section product-refuse"),
        )
        self.assertLess(
            rendered.index("section product-refuse"),
            rendered.index("section upstream"),
        )
        self.assertLess(
            rendered.index("section upstream"),
            rendered.index("section office-last"),
        )
        self.assertIn(
            "  product-refuse: refuse — fictional read failed Fix: Fix the fictional reader.",
            rendered,
        )
        self.assertIn("  last-row: not fired — 0", rendered)
        self.assertIn("upstream: refuse — metrics reader failed with exit code 7", rendered)
        self.assertTrue(rendered.rstrip().endswith("proposals: 1 fired, 4 sections, 0 skipped"))

    def test_off_the_build_box_a_product_section_is_never_rendered(self) -> None:
        host = self._host()
        order: list[str] = []
        sections = (
            FakeSection(
                "product-first",
                "product",
                order,
                SectionReport("never printed", (Row("hidden-row", "fired", "1"),)),
            ),
            FakeSection(
                "office-last",
                "office",
                order,
                SectionReport("last detail", (Row("last-row", "not fired", "0"),)),
            ),
        )
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = proposals.run_proposals(
                argparse.Namespace(), host=host, checkout_root=ROOT, sections=sections
            )
        rendered = output.getvalue()
        self.assertEqual(code, 0)
        self.assertEqual(order, ["office-last"])
        self.assertIn("section product-first (product): skipped — ", rendered)
        self.assertNotIn("hidden-row", rendered)
        self.assertIn("section office-last (office): last detail", rendered)
        self.assertTrue(rendered.rstrip().endswith("proposals: 0 fired, 2 sections, 1 skipped"))

    def test_query_seam_binds_sql_and_hides_command_diagnostics(self) -> None:
        for failure in ("exit", "could-not-run"):
            with self.subTest(failure=failure):
                host = self._host(
                    build_box=True,
                    run_rc=7 if failure == "exit" else 0,
                    run_stderr=DIAGNOSTIC,
                    run_error=(FileNotFoundError(DIAGNOSTIC) if failure == "could-not-run" else None),
                )
                section = QuerySection()
                stdout = io.StringIO()
                stderr = io.StringIO()
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    code = proposals.run_proposals(
                        argparse.Namespace(),
                        host=host,
                        checkout_root=ROOT,
                        sections=(section,),
                    )

                self.assertEqual(code, 1)
                self.assertIsInstance(section.result, Problem)
                assert isinstance(section.result, Problem)
                self.assertNotIn(DIAGNOSTIC, section.result.problem)
                self.assertNotIn(DIAGNOSTIC, section.result.fix)
                self.assertNotIn(DIAGNOSTIC, stdout.getvalue())
                self.assertNotIn(DIAGNOSTIC, stderr.getvalue())
                self.assertEqual(len(host.calls), 1)
                argv, sql = host.calls[0]
                self.assertEqual(argv, _reader_argv())
                self.assertEqual(sql, QUERY)
                self.assertNotIn(QUERY, argv)

    def test_seeded_eval_set_fires_from_fifty_primary_judgments(self) -> None:
        trigger_text = """version: 1
triggers:
  - id: fictional-ready
    reopens: §99.9
    register: E99
    measure: eval-set
    state: watching
    condition:
      all:
        - figure: judged_queries
          op: at-least
          value: 50
        - figure: held_out_ids
          op: at-least
          value: 1
    says: This trigger and its thresholds are fictitious test data.
"""
        set_root = ROOT / evalset.SET_ROOT
        judgment_path = set_root / judgments.JUDGMENTS_PATH
        records = (
            judgments.Judgment(
                query_id=f"judgments-{index:03d}",
                source_id=f"fictional/source-{index}",
                sha256=f"{index:064x}",
                start=0,
                end=1,
                grade=2,
                grader="CHU-attorney-1",
                assessment="primary",
            )
            for index in range(50)
        )
        held_out = evalset.held_out_path(set_root / "judgments" / "queries.jsonl")
        host = self._host(
            build_box=True,
            registry_text=trigger_text,
        )
        host.files[_key(judgment_path)] = "".join(
            judgments.serialize(record_value) for record_value in records
        )
        host.files[_key(held_out)] = "fictional-held-out\n"

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = proposals.run_proposals(
                argparse.Namespace(), host=host, checkout_root=ROOT,
                sections=TRIGGERS_ONLY,
            )
        rendered = stdout.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("section triggers (product): 1 watching, 0 acted, 0 retired", rendered)
        self.assertIn("  fictional-ready: fired", rendered)
        self.assertIn("judged_queries 50 at-least 50", rendered)
        self.assertIn("held_out_ids 1 at-least 1", rendered)
        self.assertTrue(rendered.rstrip().endswith("proposals: 1 fired, 1 sections, 0 skipped"))

    def test_improvement_package_imports_only_allowed_top_level_modules(self) -> None:
        allowed = set(sys.stdlib_module_names) | {"yaml", "gideon"}
        new_modules = {
            IMPROVEMENT / "feedback.py",
            IMPROVEMENT / "keptfeedback.py",
            IMPROVEMENT / "owuifeedback.py",
            IMPROVEMENT / "ratings.py",
            IMPROVEMENT / "ratingwindows.py",
            IMPROVEMENT / "sections/feedback.py",
            IMPROVEMENT / "sections/review.py",
            IMPROVEMENT / "sections/guardrail.py",
            IMPROVEMENT / "sections/shape.py",
            IMPROVEMENT / "sections/demand.py",
            IMPROVEMENT / "sections/challenger.py",
            IMPROVEMENT / "omissionruns.py",
            IMPROVEMENT / "panelsittings.py",
            IMPROVEMENT / "supportruns.py",
        }
        self.assertTrue(new_modules.issubset(set(IMPROVEMENT.rglob("*.py"))))
        for path in sorted(IMPROVEMENT.rglob("*.py")):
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

    def test_report_section_order_and_only_fired_rows_count(self) -> None:
        names = ("triggers", "feedback", "review", "guardrail", "shape", "upstream", "demand", "challenger")
        self.assertEqual(
            tuple(section.name for section in proposals.SECTIONS),
            names,
        )
        self.assertEqual(ROW_STATES, get_args(RowState.__value__))
        self.assertIn("rated", ROW_STATES)
        self.assertIn("counted", ROW_STATES)
        self.assertFalse(hasattr(proposals, "ROW_STATES"))
        fixed_now = float(test_improvement_review_section.NOW)
        shape_sql = shape.statement({"fictional-message"})
        shape_line = shape_reply_line("fictional-message", "fictional-chat")
        demand_sql = demand.statement(fixed_now)
        demand_line = json.dumps({
            "route": "existence",
            "support_level": "ok",
            "out_of_corpus_objects": [{"type": "court", "resolved": "fictional-missing-court"}],
            "turns": 2,
        })
        host = self._host(
            build_box=True, run_stdout_by_sql={
                shape_sql: shape_line, demand_sql: demand_line,
                review.REVIEW_STATEMENT: "\n".join(test_improvement_review_section.ACCEPTANCE_LINES),
            },
        )
        host.files[str(ROOT / "config/site.example.yaml")] = (ROOT / "config/site.example.yaml").read_text()
        host.files[str(secrets.secret_path("gideon_admin_api_key"))] = "fictional-admin-key"
        page = {"items": [{
            "id": "fictional-rating-id", "type": "rating",
            "data": {"rating": 1, "model_id": LEGAL_PIPE_ID},
            "meta": {"chat_id": "fictional-chat", "message_id": "fictional-message"},
            "created_at": int(fixed_now) - 10,
        }], "total": 1}

        class Client:
            def request(self, method: str, path: str, **kwargs: object) -> owui.Response:
                del kwargs
                calls.append((method, path))
                return owui.Response(200, page)

        calls: list[tuple[str, str]] = []
        output = io.StringIO()
        with (
            patch.object(proposals.time, "time", return_value=fixed_now),
            contextlib.redirect_stdout(output),
        ):
            code = proposals.run_proposals(
                argparse.Namespace(), host=host, checkout_root=ROOT,
                site_path=ROOT / "config/site.example.yaml",
                client_factory=lambda **kwargs: cast(owui.Client, Client()),
            )
        rendered = output.getvalue()
        self.assertEqual(code, 0)
        self.assertEqual(
            tuple(line.split()[1] for line in rendered.splitlines() if line.startswith("section ")),
            names,
        )
        self.assertIn("route/lookup: counted — up 1, down 0, down share 0%", rendered)
        self.assertIn(
            f"section review (office): 5 kept turns read, 3 waiting, 2 reviewed in the last {FEEDBACK_WINDOW_DAYS} days, keeping is off",
            rendered,
        )
        self.assertIn("  waiting: counted — 3 turns, oldest 9 days", rendered)
        self.assertIn(
            f"  reviewed: counted — accepted 2, edited 0, rejected 0 in the last {FEEDBACK_WINDOW_DAYS} days",
            rendered,
        )
        self.assertIn("section upstream (office): 0 sources observed", rendered)
        self.assertIn("section demand (office): 2 turns", rendered)
        self.assertIn("court/fictional-missing-court/existence: counted — 2 turns", rendered)
        self.assertIn("section challenger (product): none set", rendered)
        self.assertIn("  newest: skipped — none set", rendered)
        self.assertIn(f"{LEGAL_PIPE_ID}: rated", rendered)
        trigger_lines = rendered.split("section feedback", 1)[0].splitlines()
        self.assertTrue(any(
            line.startswith("  eval-set-cut: not fired — any: accepted_waiting 0 ")
            and "oldest_waiting_days 0 " in line
            for line in trigger_lines
        ))
        self.assertTrue(any(line.startswith("  abstention-floor: not yet measurable — ") for line in trigger_lines))
        fired = sum(": fired —" in line for line in trigger_lines)
        self.assertTrue(rendered.rstrip().endswith(
            f"proposals: {fired} fired, 8 sections, 0 skipped"
        ))
        self.assertEqual(calls, [("GET", f"{FEEDBACK_LIST_ROUTE}?page=1")])
        report_reads = (review.REVIEW_STATEMENT, shape_sql, upstream.STATEMENT, demand_sql)
        self.assertEqual(tuple(sql for _argv, sql in host.calls if sql in report_reads), (shape_sql, *report_reads))
        self.assertFalse(host.write_attempted)

    def test_feedback_guardrail_and_shape_share_one_read_from_either_source(self) -> None:
        fixed_now = 4_000_000_000.0
        stamp = int(fixed_now) - 10
        trip_sql = guardrail.statement(fixed_now)
        kept_sql = keptfeedback.statement(fixed_now, retention.RETENTION_DAYS["1y"])
        shape_sql = shape.statement({"fictional-message"})
        shape_line = shape_reply_line("fictional-message", "fictional-chat")
        trip_lines = "fictional-family|fictional-pattern|fictional-chat|2\n"
        kept_lines = (
            f"down|fictional-chat|fictional-message|{LEGAL_PIPE_ID}|{stamp}|\n"
            f"down|fictional-chat|fictional-general-message|{GENERAL_MODEL_ID}|{stamp}|\n"
        )
        items = [
            _rated_item(LEGAL_PIPE_ID, "fictional-legal-rating", -1, stamp),
            _rated_item(GENERAL_MODEL_ID, "fictional-general-rating", -1, stamp),
        ]
        for kept, words in ((False, "frontend rows"), (True, "kept turns")):
            with self.subTest(source=words):
                host = self._host(run_stdout_by_sql={
                    trip_sql: trip_lines, kept_sql: kept_lines, shape_sql: shape_line, "FROM public.turn_log": "",
                    review.REVIEW_STATEMENT: f"{stamp}|||f",
                })
                if kept:
                    host.files[str(SITE_PATH)] = KEPT_SITE_TEXT
                else:
                    host.files[str(SITE_PATH)] = SITE_TEXT
                    host.files[str(secrets.secret_path(owuifeedback.ADMIN_KEY_SECRET))] = "fictional-admin-key"
                client = FakeClient([_response({"items": items, "total": len(items)})])
                factory = Mock(return_value=cast(owui.Client, client))
                output = io.StringIO()
                with (
                    patch.object(proposals.ratings, "source", wraps=proposals.ratings.source) as bind,
                    patch.object(proposals.ratings, "keeping", wraps=proposals.ratings.keeping) as bind_keeping,
                    patch.object(owuifeedback, "load_config", wraps=owuifeedback.load_config) as load_config,
                    patch.object(proposals, "walk_sections", wraps=proposals.walk_sections) as walk,
                    patch.object(proposals.time, "time", return_value=fixed_now),
                    contextlib.redirect_stdout(output),
                ):
                    code = proposals.run_proposals(
                        argparse.Namespace(), host=host, checkout_root=ROOT, site_path=SITE_PATH, client_factory=factory,
                    )
                    context = walk.call_args.args[0]
                    bind.assert_called_once_with(host, SITE_PATH, context.query, context.now, factory)
                    bind_keeping.assert_called_once_with(host, SITE_PATH)
                    self.assertEqual(load_config.call_count, 2)
                    config = site.load_site_text(host.files[str(SITE_PATH)]).config
                    assert config is not None
                    self.assertEqual(context.kept_turns(), config.retention.kept_turns)
                    self.assertEqual(context.kept_turns(), config.retention.kept_turns)
                    self.assertEqual(load_config.call_count, 2)
                rendered = output.getvalue()
                self.assertEqual(code, 0)
                self.assertLess(rendered.index("section feedback"), rendered.index("section review"))
                self.assertLess(rendered.index("section review"), rendered.index("section guardrail"))
                self.assertLess(rendered.index("section guardrail"), rendered.index("section shape"))
                review_header = (
                    f"section review (office): 1 kept turns read, 1 waiting, 0 reviewed in the last {FEEDBACK_WINDOW_DAYS} days"
                )
                if not kept:
                    review_header += ", keeping is off"
                self.assertIn(review_header, rendered.splitlines())
                self.assertIn(f"1 ratings in the last {FEEDBACK_WINDOW_DAYS} days from {words}, 1 read", rendered)
                self.assertIn(f"{LEGAL_PIPE_ID}: rated — up 0, down 1 [none 1; refused 0, unjoined 1]", rendered)
                self.assertIn("fictional-pattern: rated — 2 trips, 1 rated down", rendered)
                self.assertIn("fictional-chat: rated — message fictional-message", rendered)
                self.assertIn(f"down ratings from {words} over the last {FEEDBACK_WINDOW_DAYS} days", rendered)
                self.assertIn(
                    f"section shape (office): 1 ratings in the last {FEEDBACK_WINDOW_DAYS} days from {words}, "
                    "1 joined to one turn (up 0, down 1)", rendered,
                )
                self.assertNotIn(GENERAL_MODEL_ID, rendered)
                self.assertNotIn("fictional-general-message", rendered)
                self.assertIn("section challenger (product): skipped — ", rendered)
                self.assertTrue(rendered.rstrip().endswith("proposals: 0 fired, 8 sections, 2 skipped"))
                expected_sql = [review.REVIEW_STATEMENT, trip_sql, shape_sql, upstream.STATEMENT, demand.statement(fixed_now)]
                if kept:
                    expected_sql.insert(0, kept_sql)
                    factory.assert_not_called()
                    self.assertEqual(client.calls, [])
                else:
                    factory.assert_called_once_with(api_key="fictional-admin-key")
                    self.assertEqual(client.calls, [("GET", page_path(1))])
                join_index = int(kept)
                sql_calls = [sql for _, sql in host.calls]
                join_sql = sql_calls.pop(join_index)
                assert join_sql is not None
                self.assertIn("FROM public.turn_log", join_sql)
                self.assertEqual(sql_calls, expected_sql)

    def test_guardrail_omits_the_report_for_a_listed_rating_with_a_malformed_message_id(self) -> None:
        now = 4_000_000_000.0
        item = _rated_item(LEGAL_PIPE_ID, "fictional-rating", -1, int(now) - 10)
        message = "fictional.private-message"
        cast(dict[str, object], item["meta"])["message_id"] = message
        client = FakeClient([_response({"items": [item], "total": 1})])
        host = self._host(run_stdout_by_sql={
            guardrail.statement(now): "fictional-family|fictional-pattern|fictional-chat|2\n",
        })
        host.files[str(SITE_PATH)] = SITE_TEXT
        host.files[str(secrets.secret_path(owuifeedback.ADMIN_KEY_SECRET))] = "fictional-admin-key"
        output = io.StringIO()
        with patch.object(proposals.time, "time", return_value=now), contextlib.redirect_stdout(output):
            code = proposals.run_proposals(
                argparse.Namespace(), host=host, checkout_root=ROOT, site_path=SITE_PATH,
                client_factory=Mock(return_value=cast(owui.Client, client)),
            )
        rendered = output.getvalue()
        self.assertEqual(code, 0, rendered)
        self.assertIn(f"down ratings from frontend rows over the last {FEEDBACK_WINDOW_DAYS} days, 1 unreadable", rendered)
        self.assertIn("fictional-pattern: not fired — 2 trips, 0 rated down", rendered)
        self.assertNotIn("fictional-chat: rated", rendered)
        self.assertNotIn(message, rendered)

    def test_refused_feedback_read_is_one_refuse_and_exits_one_without_writes(self) -> None:
        host = self._host(build_box=True)
        host.files[str(ROOT / "config/site.example.yaml")] = (ROOT / "config/site.example.yaml").read_text()
        host.files[str(secrets.secret_path("gideon_admin_api_key"))] = "fictional-admin-key"

        client = FakeClient([_response("FICTIONAL_BODY_SENTINEL", status=503)])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = proposals.run_proposals(
                argparse.Namespace(), host=host, checkout_root=ROOT,
                site_path=ROOT / "config/site.example.yaml",
                client_factory=lambda **kwargs: cast(owui.Client, client),
            )
        rendered = output.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("section triggers (product): refused", rendered)
        self.assertIn("triggers: refuse — Open WebUI answered", rendered)
        self.assertEqual(rendered.count("triggers: refuse —"), 1)
        self.assertIn("section feedback (office): refused", rendered)
        self.assertIn("feedback: refuse — Open WebUI answered", rendered)
        self.assertEqual(rendered.count("feedback: refuse —"), 1)
        self.assertIn("section review (office): 0 kept turns read, 0 waiting", rendered)
        self.assertEqual(sum(sql == review.REVIEW_STATEMENT for _, sql in host.calls), 1)
        self.assertIn("section shape (office): refused", rendered)
        self.assertIn("section guardrail (office): refused", rendered)
        self.assertNotIn(shape.SHAPE_STATEMENT, "\n".join(sql for _, sql in host.calls if sql))
        self.assertIn("Fix: Check Open WebUI availability", rendered)
        self.assertNotIn("FICTIONAL_BODY_SENTINEL", rendered)
        trigger_lines = rendered.split("section feedback", 1)[0].splitlines()
        self.assertEqual(sum(line.startswith("  ") for line in trigger_lines), 1)
        fired = sum(": fired —" in line for line in trigger_lines)
        self.assertTrue(rendered.rstrip().endswith(
            f"proposals: {fired} fired, {len(proposals.SECTIONS)} sections, 0 skipped"
        ))
        self.assertEqual(client.calls, [("GET", page_path(1))])
        self.assertFalse(host.write_attempted)

    def test_proposals_help_names_the_surface_section(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as ctx:
            cli.main(["--help"])
        self.assertEqual(ctx.exception.code, 0)
        help_text = output.getvalue()
        self.assertIn("proposals", help_text)
        self.assertIn("read the improvement proposals", help_text)
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as ctx:
            cli.main(["proposals", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("read-only report", " ".join(output.getvalue().split()))


class RecordCase(unittest.TestCase):
    """The record flag writes one audit row after its preflight and report."""

    def test_root_fix_follows_the_command_form(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        for installed in (False, True):
            with self.subTest(installed=installed):
                environment = (
                    {report.GIDEON_INSTALLED_COMMAND: "/fictitious/gideon"}
                    if installed else {}
                )
                host = RecordingHost(root=False)
                with patch.dict(os.environ, environment, clear=True):
                    code, stdout, stderr = self._cli(host, (self._section(),))
                prefix = "gideon" if installed else "python3 -m gideon"
                self.assertEqual((code, stdout), (1, ""))
                self.assertEqual(
                    stderr,
                    "gideon proposals: root is required to record the tally. "
                    f"Fix: Run {prefix} proposals --record as root, for example with sudo.\n",
                )
                self.assertEqual(host.calls, [])

    def _cli(
        self, host: RecordingHost, sections: Sequence[Section]
    ) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(proposals, "RealHost", return_value=host),
            patch.object(proposals, "SECTIONS", tuple(sections)),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(["proposals", "--record"], host=host_without_units())
        return code, stdout.getvalue(), stderr.getvalue()

    def _section(self, state: RowState = "not fired") -> Section:
        return FakeSection(
            "fictional-office",
            "office",
            [],
            SectionReport("fictional detail", (Row("fictional-row", state, "1"),)),
        )

    def _write_input(self, host: RecordingHost) -> str:
        writes = [stdin for _argv, stdin in host.calls if stdin and "INSERT INTO audit_log" in stdin]
        self.assertEqual(len(writes), 1)
        return writes[0]

    def _detail(self, sql: str) -> dict[str, object]:
        line = next(line for line in sql.splitlines() if line.startswith("\\set v_detail '"))
        value = line.removeprefix("\\set v_detail '").removesuffix("'")
        return cast(dict[str, object], json.loads(value.replace("''", "'").replace("\\\\", "\\")))

    def test_pre_run_refusals_print_nothing_and_do_not_write(self) -> None:
        cases = (
            ("root", RecordingHost(root=False), "root is required"),
            (
                "registry",
                RecordingHost(registry_text="version: 1\ntriggers: []\n"),
                "trigger registry could not be loaded",
            ),
            ("probe", RecordingHost(returncodes=(9,)), "audit writer is unavailable"),
            (
                "probe-unavailable",
                RecordingHost(run_error=FileNotFoundError("fictional docker")),
                "audit writer is unavailable",
            ),
        )
        for name, host, problem in cases:
            with self.subTest(name=name):
                order: list[str] = []
                section = FakeSection("fictional-office", "office", order, SectionReport("ok", ()))
                code, stdout, stderr = self._cli(host, (section,))
                self.assertEqual(code, 1)
                self.assertEqual(stdout, "")
                self.assertIn(problem, stderr)
                self.assertIn("Fix:", stderr)
                self.assertEqual(order, [])
                self.assertFalse(host.write_attempted)
                self.assertFalse(any(stdin and "INSERT INTO audit_log" in stdin for _, stdin in host.calls))
                if name in ("root", "registry"):
                    self.assertEqual(host.calls, [])
                else:
                    self.assertEqual(len(host.calls), 1)
                    self.assertEqual(host.calls[0][1], "SELECT 1;\n")

    def test_success_writes_one_audit_row_and_prints_recorded_count(self) -> None:
        host = RecordingHost()
        section = FakeSection(
            triggers_section.TRIGGERS_SECTION.name,
            "product",
            [],
            SectionReport("fictional figures", (Row("fictional-trigger", "fired", "figure 2 above 1"),)),
        )
        code, stdout, stderr = self._cli(host, (section,))
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(len(host.calls), 2)
        expected_argv = tuple(stack.exec_argv(
            RENDERED, "postgres", "psql", "-U", "gideon_audit", "-d", "gideon",
            "-v", "ON_ERROR_STOP=1", "--single-transaction", "-f", "-",
        ))
        self.assertEqual(host.calls[0], (expected_argv, "SELECT 1;\n"))
        self.assertEqual(host.calls[1][0], expected_argv)
        sql = self._write_input(host)
        self.assertIn("\\set v_kind '" + tally.TALLY_KIND + "'", sql)
        self.assertIn("INSERT INTO audit_log", sql)
        detail = self._detail(sql)
        self.assertEqual(set(detail), set(tally.DETAIL_KEYS))
        self.assertEqual(detail["fired"], 1)
        self.assertIsNone(detail["waiting"])
        self.assertEqual(detail["sections"], 1)
        self.assertEqual(detail["skipped"], 0)
        self.assertEqual(detail["refused"], 0)
        self.assertIsNone(detail["git_dirty"])
        self.assertEqual(detail["triggers"], [
            {"id": "fictional-trigger", "state": "fired", "detail": "figure 2 above 1"}
        ])
        self.assertEqual(stdout.splitlines()[-2:], [
            "proposals: 1 fired, 1 sections, 0 skipped",
            proposals.RECORDED_LINE.format(fired=1),
        ])

    def test_open_upstream_notice_counts_only_on_the_build_box(self) -> None:
        line = json.dumps(watch_state_row("fictional-open"))
        for build_box, fired in ((True, 1), (False, 0)):
            with self.subTest(build_box=build_box):
                host = RecordingHost(
                    build_box=build_box,
                    returncodes=(0, 0, 0),
                    run_stdout_by_sql={upstream.STATEMENT: line},
                )
                code, stdout, stderr = self._cli(host, (upstream.UPSTREAM_SECTION,))

                self.assertEqual((code, stderr), (0, ""))
                self.assertEqual(stdout.splitlines()[-2:], [
                    f"proposals: {fired} fired, 1 sections, 0 skipped",
                    proposals.RECORDED_LINE.format(fired=fired),
                ])
                self.assertEqual(self._detail(self._write_input(host))["fired"], fired)

    def test_refused_section_still_writes_count_and_exits_one(self) -> None:
        host = RecordingHost()
        section = FakeSection(
            "fictional-office", "office", [], Problem("fictional failure", "Fix the reader.")
        )
        code, stdout, stderr = self._cli(host, (section,))
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        self.assertIn("fictional-office: refuse", stdout)
        self.assertEqual(self._detail(self._write_input(host))["refused"], 1)
        self.assertEqual(stdout.splitlines()[-1], proposals.RECORDED_LINE.format(fired=0))

    def test_registered_sections_record_counts_and_keep_shape_rows_out_of_the_audit(self) -> None:
        fixed_now = float(test_improvement_review_section.NOW)
        kept_sql = keptfeedback.statement(fixed_now, retention.RETENTION_DAYS["1y"])
        shape_sql = shape.statement({"fictional-message"})
        shape_line = shape_reply_line("fictional-message", "fictional-chat")
        kept_line = f"down|fictional-chat|fictional-message|{LEGAL_PIPE_ID}|{int(fixed_now) - 10}|"
        for review_rc, shape_rc in ((0, 0), (7, 0), (0, 7), (7, 7)):
            with self.subTest(review_rc=review_rc, shape_rc=shape_rc):
                expected_refused = int(review_rc != 0) + int(shape_rc != 0)
                host = RecordingHost(
                    build_box=False,
                    returncodes=(0, 0, 0, review_rc, 0, shape_rc, 0, 0, 0),
                    run_stdout_by_sql={
                        kept_sql: kept_line, shape_sql: shape_line, "FROM public.turn_log": "",
                        review.REVIEW_STATEMENT: "\n".join(test_improvement_review_section.ACCEPTANCE_LINES),
                    },
                )
                host.files["/etc/gideon/site.yaml"] = KEPT_SITE_TEXT
                with patch.object(proposals.time, "time", return_value=fixed_now):
                    code, stdout, stderr = self._cli(host, proposals.SECTIONS)

                self.assertEqual((code, stderr), (int(expected_refused > 0), ""))
                if review_rc:
                    self.assertIn("section review (office): refused", stdout)
                    self.assertIn(f"review: refuse — metrics reader failed with exit code {review_rc} Fix:", stdout)
                    self.assertEqual(stdout.count("review: refuse —"), 1)
                else:
                    self.assertIn("waiting: counted — 3 turns, oldest 9 days", stdout)
                    self.assertIn(
                        f"reviewed: counted — accepted 2, edited 0, rejected 0 in the last {FEEDBACK_WINDOW_DAYS} days",
                        stdout,
                    )
                if shape_rc:
                    self.assertIn(f"shape: refuse — metrics reader failed with exit code {shape_rc} Fix:", stdout)
                else:
                    self.assertIn("route/lookup: counted — up 0, down 1, down share 100%", stdout)
                self.assertEqual(stdout.splitlines()[-2:], [
                    "proposals: 0 fired, 8 sections, 2 skipped",
                    proposals.RECORDED_LINE.format(fired=0),
                ])
                audit_sql = self._write_input(host)
                sql_calls = [sql for _, sql in host.calls]
                join_sql = sql_calls.pop(2)
                assert join_sql is not None
                self.assertIn("FROM public.turn_log", join_sql)
                self.assertEqual(sql_calls, [
                    "SELECT 1;\n", kept_sql, review.REVIEW_STATEMENT, guardrail.statement(fixed_now), shape_sql,
                    upstream.STATEMENT, demand.statement(fixed_now), audit_sql,
                ])
                self.assertEqual(self._detail(audit_sql), {
                    "fired": 0, "waiting": None if review_rc else 3,
                    "sections": 8, "skipped": 2, "refused": expected_refused,
                    "git_dirty": None, "triggers": [],
                })

    def test_one_run_clock_keeps_boundary_ratings_equal_in_the_trigger_shape_and_tally(self) -> None:
        fixed_now = 4_000_000_000.0
        edge = int(window_cutoff(fixed_now))
        turns = (
            _turn("floor", "down", edge, "report-edge"),
            _turn("floor", "up", int(fixed_now) + 1, "report-future"),
            _turn("floor", "down", edge - 1, "report-previous"),
        )
        records = tuple(record for record, _ in turns)
        kept_sql = keptfeedback.statement(fixed_now, retention.RETENTION_DAYS["1y"])
        kept_lines = "\n".join(
            f"{record.rating}|{record.chat_id}|{record.message_id}|{record.model_id}|{record.created_at}|"
            for record in records
        )
        trigger_sql = shape.statement({record.message_id for record in records})
        section_sql = shape.statement({record.message_id for record in records[:2]})
        host = RecordingHost(returncodes=(0,) * 14, run_stdout_by_sql={
            kept_sql: kept_lines,
            trigger_sql: "\n".join(line for _, line in turns),
            section_sql: "\n".join(line for _, line in turns[:2]),
        })
        host.files["/etc/gideon/site.yaml"] = KEPT_SITE_TEXT
        host.files[_key(ROOT / challenger.CHALLENGER_PATH)] = "version: 1\nchallenger: null\n"
        config = site.load_site_text(KEPT_SITE_TEXT).config
        assert config is not None
        question = "Which fictional star points to the crystal lighthouse?"
        host.files[_key(candidatesfile.CANDIDATES_PATH)] = candidatesfile.format_block(
            "CSA-8", candidatesfile.office_date(config.office.timezone, fixed_now), question, "fictional-star",
        )

        with patch.object(proposals.time, "time", return_value=fixed_now) as clock:
            code, stdout, stderr = self._cli(host, proposals.SECTIONS)

        self.assertEqual((code, stderr), (0, ""))
        clock.assert_called_once_with()
        self.assertIn("abstention/floor: counted — up 1, down 1, down share 50%", stdout)
        registry = triggers.load_trigger_registry(REGISTRY_PATH).registry
        assert registry is not None
        trigger = registry.by_id["abstention-floor"]
        assert trigger.condition is not None
        rated, down_pct = trigger.condition.clauses
        row_detail = (
            f"{rated.figure} 2 {rated.op} {rated.value} on {rated.runs} runs (2 of {rated.runs} measured); "
            f"{down_pct.figure} 50 {down_pct.op} {down_pct.value} on {down_pct.runs} runs (2 of {down_pct.runs} measured); "
            f"reopens {trigger.reopens} ({trigger.register})"
        )
        self.assertIn(f"  {trigger.id}: not fired — {row_detail}\n", stdout)
        self.assertEqual([sql for _, sql in host.calls if sql in (kept_sql, trigger_sql, section_sql)], [
            kept_sql, trigger_sql, section_sql,
        ])
        detail = self._detail(self._write_input(host))
        rows = detail["triggers"]
        assert isinstance(rows, list)
        self.assertEqual(len(rows), len(registry.watching))
        self.assertEqual(rows[-1], {"id": trigger.id, "state": "not fired", "detail": row_detail})
        self.assertEqual(detail["refused"], 0)
        encoded = json.dumps(detail)
        for rating in records:
            self.assertNotIn(rating.message_id, encoded)
            self.assertNotIn(rating.chat_id, encoded)
        self.assertNotIn(trigger.says, encoded)
        self.assertNotIn(question, encoded)

    def test_unfired_section_succeeds_and_failed_write_refuses(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                for write_code, expected_code in ((0, 0), (9, 1)):
                    with self.subTest(write_code=write_code):
                        host = RecordingHost(returncodes=(0, write_code))
                        code, stdout, stderr = self._cli(host, (self._section(),))
                        self.assertEqual(code, expected_code)
                        self.assertEqual(self._detail(self._write_input(host))["fired"], 0)
                        self.assertIn("proposals: 0 fired, 1 sections, 0 skipped", stdout)
                        if write_code == 0:
                            self.assertEqual(stderr, "")
                            self.assertEqual(stdout.splitlines()[-1], proposals.RECORDED_LINE.format(fired=0))
                        else:
                            self.assertNotIn("recorded", stdout)
                            self.assertIn("the tally row was not written: audit writer failed: exit 9", stderr)
                            row, = stderr.splitlines()
                            assert_logs_fix(self, row.partition(" Fix: ")[2], ("postgres",), PRODUCTION_STACK)


class FakeSection:
    """A report section whose returned value and invocation order are visible."""

    def __init__(
        self,
        name: str,
        scope: Scope,
        order: list[str],
        result: SectionReport | Problem,
    ) -> None:
        self.name = name
        self.scope = scope
        self.order = order
        self.result = result

    def render(self, _context: Context) -> SectionReport | Problem:
        self.order.append(self.name)
        return self.result


class QuerySection:
    """One office section that captures the query seam's returned value."""

    name = "query-reader"
    scope: Scope = "office"

    def __init__(self) -> None:
        self.result: tuple[str, ...] | Problem | None = None

    def render(self, context: Context) -> SectionReport | Problem:
        result = context.query(QUERY)
        self.result = result
        if isinstance(result, Problem):
            return result
        return SectionReport("query complete", ())


if __name__ == "__main__":
    unittest.main()
