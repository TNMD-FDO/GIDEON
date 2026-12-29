"""The install command's contracts: phase order, refusals, rows, and the URL."""

import argparse
import ast
import contextlib
import io
import os
import unittest
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import test_drill
import test_worker_verify
from test_apply import (
    SITE,
    ApplyHost,
    apply,
    apply_to_current_streams,
    base_files,
    healthy_commands,
)
from test_style import FakeTerminal, drawn_output, terminal_output

from gideon.host import audit, backuplock, backupset, install, nogpu, report, worker
from gideon.host.render.api import API_SERVICE_NAME
from gideon.host.report import StageResult
from gideon.host.site import load_site
from gideon.host.sysio import PathLike

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config/site.example.yaml"
RENDERED = "/etc/gideon/rendered"
NESTED = ["preflight", "apply", "reconcile", "worker-verify", "engine-verify", "backup", "drill"]
PHASES = [*NESTED, "audit", "url"]
SET_LABEL = "20260903T010000Z"
NOW = datetime(2026, 9, 3, 1, 0, tzinfo=UTC)
_site = load_site(EXAMPLE).config
assert _site is not None
HOSTNAME = _site.hostname


def manifest_json(label: str) -> str:
    entry = backupset.Entry("config.yaml", "f", 7, 0, 0, 0o644, 100.0, "a" * 64)
    return backupset.Manifest(
        1,
        label,
        backupset.Kind.NIGHTLY,
        NOW - timedelta(minutes=5),
        NOW,
        "1000.0.0",
        "/work/GIDEON",
        "commit",
        "gideon.test",
        None,
        "backup-label",
        "full",
        NOW,
        {"gideon": {"public.users": 2}, "openwebui": {}},
        {"etc-gideon": (entry,)},
        "c" * 64,
        ("age1" + "a" * 58,),
        backupset.LinkVerdict(1, 1),
        "d" * 64,
    ).to_json()


class FakeHost:
    """Root by default, the example site file, and an optional staging listing."""

    def __init__(
        self,
        *,
        euid: int = 0,
        site: bool = True,
        sets: Mapping[str, str] | None = None,
        lock_holder: str | None = None,
        lock_error: OSError | None = None,
    ) -> None:
        self.euid = euid
        self.files: dict[str, str] = {}
        if site:
            self.files[str(EXAMPLE)] = EXAMPLE.read_text()
        self.sets = dict(sets or {})
        self.lock_holder = lock_holder
        self.lock_error = lock_error
        self.locks: dict[str, str] = {}
        self.lock_records: list[str] = []
        self.lock_log: list[tuple[str, str]] = []
        for label, text in self.sets.items():
            self.files[os.path.join(backupset.set_dir(label), backupset.MANIFEST_NAME)] = text

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        try:
            return self.files[os.fspath(path)]
        except KeyError as exc:
            raise FileNotFoundError(os.fspath(path)) from exc

    def read_bytes(self, path: PathLike) -> bytes:
        return self.read_text(path).encode("utf-8")

    def lstat(self, path: PathLike) -> os.stat_result:
        key = os.fspath(path)
        if key in {"/data", "/etc/gideon"}:
            return os.stat_result((0o40755, 1, 0, 1, 0, 0, 0, 0, 0, 0))
        if key in self.files:
            return os.stat_result((0o100644, 1, 0, 1, 0, 0, 0, 0, 0, 0))
        raise FileNotFoundError(key)

    def stat(self, path: PathLike) -> os.stat_result:
        raise FileNotFoundError(os.fspath(path))

    def listdir(self, path: PathLike) -> list[str]:
        if os.fspath(path) in {"/data", "/etc/gideon"}:
            return [Path(key).name for key in self.files if Path(key).parent == Path(path)]
        if os.fspath(path) == backupset.SETS_DIR and self.sets:
            return list(self.sets)
        raise FileNotFoundError(os.fspath(path))

    def geteuid(self) -> int:
        return self.euid

    def mkdir(
        self,
        path: PathLike,
        *,
        mode: int = 0o755,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        del path, mode, parents, exist_ok

    def take_lock(self, path: PathLike, record: str) -> str | None:
        key = os.fspath(path)
        self.lock_log.append(("take", key))
        self.lock_records.append(record)
        if self.lock_error is not None:
            raise self.lock_error
        if self.lock_holder is not None:
            return self.lock_holder
        if key in self.locks:
            return self.locks[key]
        self.locks[key] = record
        return None

    def release_lock(self, path: PathLike) -> None:
        key = os.fspath(path)
        self.lock_log.append(("release", key))
        self.locks.pop(key, None)


class FakeAudit:
    """Records rows; the write at index ``fail_from`` and after report a problem."""

    def __init__(self, *, fail_from: int | None = None) -> None:
        self.fail_from = fail_from
        self.rows: list[audit.AuditRow] = []
        self.writes = 0

    def write_rows(
        self, io: FakeHost, rendered_dir: PathLike, rows: tuple[audit.AuditRow, ...]
    ) -> str | None:
        del io, rendered_dir
        self.writes += 1
        if self.fail_from is not None and self.writes > self.fail_from:
            return "audit writer failed: exit 1"
        self.rows.extend(rows)
        return None


class FakeRunners:
    """Every nested command succeeds except ``failing``, which exits ``code``."""

    def __init__(
        self,
        *,
        failing: str | None = None,
        code: int = 3,
        engine_rows: tuple[StageResult, ...] = (),
    ) -> None:
        self.failing = failing
        self.code = code
        self.engine_rows = engine_rows
        self.calls: list[tuple[str, argparse.Namespace]] = []

    def mapping(self) -> dict[str, install.Runner]:
        return {name: self._runner(name) for name in NESTED}

    def _runner(self, name: str) -> install.Runner:
        def run(child: argparse.Namespace) -> int:
            self.calls.append((name, child))
            if name == "engine-verify":
                observe = getattr(child, "observe", None)
                if observe is not None:
                    for row in self.engine_rows:
                        observe(row)
            return self.code if name == self.failing else 0

        return run


def row_names(text: str) -> list[str]:
    return [
        line.split(":", 1)[0]
        for line in text.splitlines()
        if line.split(":", 1)[0] in PHASES and " — " in line
    ]


class InstallTests(unittest.TestCase):
    def test_nested_apply_prints_its_announce_and_clear_rows(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        output = io.StringIO()
        runners = FakeRunners().mapping()

        def nested_apply(_args: argparse.Namespace) -> int:
            code, out, err = apply(host, now=NOW)
            self.assertEqual(err, "")
            print(out, end="")
            return code

        runners["apply"] = nested_apply
        with contextlib.redirect_stdout(output):
            code = install.run_install(
                argparse.Namespace(), host=cast(install.InstallHost, host), site_path=SITE,
                rendered_dir=RENDERED, runners=runners, audit=FakeAudit(),
            )

        out = output.getvalue()
        self.assertEqual(code, 0, out)
        self.assertLess(out.index("render: ok"), out.index("announce: ok — lock held, announcement not shown yet"))
        self.assertLess(out.index("announce: ok"), out.index("network: ok"))
        self.assertLess(out.index("clear: ok — cleared "), out.index("apply: ok — apply completed"))
        self.assertEqual(host.frontend.banners, [])

    def test_fixes_follow_the_run_form(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        observed = (StageResult("smoke", False, "smoke failed", "fixture fix"),)
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                prefix = "gideon" if installed else "sudo python3 -m gideon"
                cases = (
                    (
                        FakeHost(),
                        FakeRunners(failing="preflight"),
                        FakeAudit(),
                        f"Fix: Run {prefix} preflight, correct its refusal, then re-run install.",
                    ),
                    (
                        FakeHost(),
                        FakeRunners(failing="worker-verify"),
                        FakeAudit(),
                        f"Fix: Do not go live. Run {prefix} logs gideon-worker, "
                        f"then run {prefix} worker verify by hand. When it passes, re-run install.",
                    ),
                    (
                        FakeHost(),
                        FakeRunners(failing="engine-verify", engine_rows=observed),
                        FakeAudit(),
                        f"Fix: Do not go live. Run {prefix} engine verify, correct its refusal, then re-run install.",
                    ),
                    (
                        FakeHost(),
                        FakeRunners(),
                        FakeAudit(fail_from=0),
                        f"Fix: Run {prefix} apply, then retry install.",
                    ),
                )
                for host, runners, backend, fix in cases:
                    with self.subTest(fix=fix):
                        code, out, _, _, _ = self.run_install(host, runners, backend)
                        self.assertEqual(code, 1)
                        self.assertIn(fix, out)
                        if installed:
                            self.assertNotIn("python3 -m gideon", out)
                code, out, err, _, _ = self.run_install(FakeHost(euid=1000))
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                root_prefix = "gideon" if installed else "python3 -m gideon"
                self.assertEqual(
                    err,
                    f"gideon install: root is required. Fix: Run {root_prefix} install as root, for example with sudo.\n",
                )
                if installed:
                    self.assertNotIn("python3 -m gideon", err)

    def test_default_preflight_runner_keeps_the_refusing_reading(self) -> None:
        host = FakeHost()
        child = argparse.Namespace(command_path="preflight")
        with patch.object(install.preflight, "run_preflight", return_value=0) as run:
            code = install._default_runners(
                cast(install.InstallHost, host), site_path=EXAMPLE, rendered_dir=RENDERED
            )["preflight"](child)
        self.assertEqual(code, 0)
        run.assert_called_once_with(child, host=host, site_path=EXAMPLE)

    def run_install(
        self,
        host: Any,
        runners: FakeRunners | None = None,
        audit_backend: FakeAudit | None = None,
    ) -> tuple[int, str, str, FakeRunners, FakeAudit]:
        nested = runners or FakeRunners()
        backend = audit_backend or FakeAudit()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = install.run_install(
                argparse.Namespace(command_path="install"),
                host=host,
                site_path=EXAMPLE,
                rendered_dir=RENDERED,
                runners=nested.mapping(),
                audit=backend,
            )
        return code, out.getvalue(), err.getvalue(), nested, backend

    def test_phases_run_in_order_and_the_url_is_the_last_line(self) -> None:
        host = FakeHost(sets={SET_LABEL: manifest_json(SET_LABEL)})
        code, out, err, runners, backend = self.run_install(host)

        self.assertEqual(code, 0, out + err)
        self.assertEqual(row_names(out), PHASES)
        self.assertEqual([name for name, _ in runners.calls], NESTED)
        children = dict(runners.calls)
        self.assertEqual(children["reconcile"].command_path, "users reconcile")
        self.assertTrue(children["reconcile"].now)
        self.assertEqual(children["backup"].command_path, "backup run")
        self.assertFalse(children["backup"].full)
        self.assertIsNone(children["backup"].label)
        self.assertIn("engine-verify: ok — engine verify completed", out)
        self.assertIn("worker-verify: ok — worker verify completed", out)
        self.assertIn("Summary: 9 phase(s); 9 ok.", out)
        self.assertEqual(out.splitlines()[-1], f"https://{HOSTNAME}/")

        self.assertEqual([row.kind for row in backend.rows], ["install", "install"])
        intent, applied = backend.rows
        self.assertEqual(intent.detail["phase"], "intent")
        self.assertEqual(intent.detail["hostname"], HOSTNAME)
        self.assertEqual(applied.detail["phase"], "applied")
        self.assertEqual(applied.detail["set_label"], SET_LABEL)
        durations = applied.detail["durations"]
        assert isinstance(durations, Mapping)
        self.assertEqual(list(durations), NESTED)
        self.assertEqual(intent.run_id, applied.run_id)
        for row in backend.rows:
            self.assertIsNone(row.actor_user_id)
            self.assertEqual(row.kb_ids, ())

    def test_drill_phase_judges_the_local_result_beside_a_failed_protected_pass(self) -> None:
        for local_failure in (False, True):
            with self.subTest(local_failure=local_failure):
                host = test_drill.FakeHost(
                    has_index_generations=False, protected_path=test_drill.PROTECTED_PATH,
                    fail_counts=local_failure,
                )
                runners = FakeRunners().mapping()
                runners["drill"] = install._default_runners(
                    host, site_path=test_drill.SITE_PATH, rendered_dir=RENDERED,
                )["drill"]
                backend = FakeAudit()
                output = io.StringIO()
                with (
                    contextlib.redirect_stdout(output),
                    patch.object(install.drill.owui, "Client", return_value=test_drill.FakeClient(True)),
                ):
                    code = install.run_install(
                        argparse.Namespace(command_path="install"), host=host,
                        site_path=test_drill.SITE_PATH, rendered_dir=RENDERED, runners=runners, audit=backend,
                    )
                rows = output.getvalue()
                self.assertIn("protected: refuse — no-copy", rows)
                self.assertNotIn("observe", vars(next(phase.child for phase in install._PHASES if phase.name == "drill")))
                if local_failure:
                    self.assertEqual(code, 1, rows)
                    self.assertIn("drill: refuse — backup drill refused (exit 1)", rows)
                    self.assertEqual(backend.rows[-1].detail["failed_phase"], "drill")
                    self.assertNotIn("url: ok", rows)
                else:
                    self.assertEqual(code, 0, rows)
                    self.assertIn("drill: ok — backup drill completed; the protected pass failed (no-copy) and does not stop install", rows)
                    self.assertEqual(backend.rows[-1].detail["phase"], "applied")
                    self.assertIn("url: ok", rows)

    def test_gpu_install_passes_the_real_drill_with_no_live_generation(self) -> None:
        host = test_drill.FakeHost(has_index_generations=False)
        runners = FakeRunners().mapping()
        runners["drill"] = install._default_runners(
            host, site_path=test_drill.SITE_PATH, rendered_dir=RENDERED,
        )["drill"]
        output = io.StringIO()
        with (
            contextlib.redirect_stdout(output),
            patch.object(install.drill.owui, "Client", return_value=test_drill.FakeClient(True)),
        ):
            code = install.run_install(
                argparse.Namespace(command_path="install"), host=host,
                site_path=test_drill.SITE_PATH, rendered_dir=RENDERED, runners=runners, audit=FakeAudit(),
            )

        self.assertEqual(code, 0, output.getvalue())
        self.assertIn("drill: ok — backup drill completed", output.getvalue())
        self.assertIn("served-turn: ok — the restored record holds no live generation and there is no turn to serve", output.getvalue())
        self.assertEqual([(action, path) for action, path, _ in host.lock_events], [
            ("take", backuplock.DRILL_LOCK.path),
            ("release", backuplock.DRILL_LOCK.path),
        ])
        self.assertNotIn(API_SERVICE_NAME, host.running)
        self.assertEqual(host.turn_ids, [])

    def test_in_process_holders_take_and_release_in_turn(self) -> None:
        host = FakeHost()
        output = io.StringIO()
        instant = NOW

        def apply_standin(
            _args: object, *, host: FakeHost, **_kwargs: object
        ) -> int:
            locking_host = cast(install.InstallHost, host)
            claim = backuplock.claim(
                locking_host, command="gideon apply", now=instant
            )
            self.assertIsNone(claim.refusal)
            backuplock.release_claim(locking_host, claim)
            return 0

        def engine_standin(
            _args: object, *, host: FakeHost, **_kwargs: object
        ) -> int:
            locking_host = cast(install.InstallHost, host)
            claim = backuplock.claim(
                locking_host, command="gideon engine verify", now=instant
            )
            self.assertIsNone(claim.refusal)
            backuplock.release_claim(locking_host, claim)
            return 0

        def reconcile_standin(
            _args: object, *, host: FakeHost, **_kwargs: object
        ) -> int:
            self.assertNotIn(backuplock.ENGINE_LOCK.path, host.locks)
            return 0

        def success(*_args: object, **_kwargs: object) -> int:
            return 0

        backend = FakeAudit()
        with (
            patch.object(install.apply, "run_apply", apply_standin),
            patch.object(worker, "run_worker_verify", success),
            patch.object(install.engine, "run_engine_verify", engine_standin),
            patch.object(install.preflight, "run_preflight", success),
            patch.object(install.users, "run_reconcile", reconcile_standin),
            patch.object(install.backup, "run_backup_run", success),
            patch.object(install.drill, "run_backup_drill_outcome", return_value=install.drill.DrillOutcome(True, "unset")),
            contextlib.redirect_stdout(output),
        ):
            code = install.run_install(
                argparse.Namespace(command_path="install"),
                host=cast(install.InstallHost, host),
                site_path=EXAMPLE,
                rendered_dir=RENDERED,
                audit=backend,
            )

        self.assertEqual(code, 0, output.getvalue())
        self.assertEqual(
            host.lock_log,
            [
                ("take", backuplock.ENGINE_LOCK.path),
                ("release", backuplock.ENGINE_LOCK.path),
                ("take", backuplock.ENGINE_LOCK.path),
                ("release", backuplock.ENGINE_LOCK.path),
            ],
        )
        records = [backuplock.parse(value) for value in host.lock_records]
        self.assertEqual(
            [record.command for record in records if record is not None],
            ["gideon apply", "gideon engine verify"],
        )

    def test_refused_apply_standin_stops_install_without_releasing_foreign_lock(self) -> None:
        holder = backuplock.Record(
            "eval run fixture", os.getpid() + 1, NOW
        )
        host = FakeHost(lock_holder=holder.to_json())
        output = io.StringIO()

        def refused_apply(
            _args: object, *, host: FakeHost, **_kwargs: object
        ) -> int:
            locking_host = cast(install.InstallHost, host)
            claim = backuplock.claim(
                locking_host, command="gideon apply", now=NOW
            )
            self.assertIsNotNone(claim.refusal)
            return 1

        backend = FakeAudit()
        with (
            patch.object(install.preflight, "run_preflight", lambda *_args, **_kwargs: 0),
            patch.object(install.apply, "run_apply", refused_apply),
            contextlib.redirect_stdout(output),
        ):
            code = install.run_install(
                argparse.Namespace(command_path="install"),
                host=cast(install.InstallHost, host),
                site_path=EXAMPLE,
                rendered_dir=RENDERED,
                audit=backend,
            )

        self.assertEqual(code, 1)
        self.assertIn("apply: refuse — apply refused (exit 1)", output.getvalue())
        self.assertEqual(
            host.lock_log, [("take", backuplock.ENGINE_LOCK.path)]
        )
        self.assertEqual(backend.rows, [])

    def test_no_staging_listing_leaves_the_set_label_empty(self) -> None:
        code, _, _, _, backend = self.run_install(FakeHost())
        self.assertEqual(code, 0)
        self.assertIsNone(backend.rows[-1].detail["set_label"])

    def test_no_gpu_marker_does_not_change_nested_runner_namespaces(self) -> None:
        host = FakeHost()
        host.files[os.fspath(nogpu.NO_GPU_PATH)] = "declared\n"

        code, _, _, runners, _ = self.run_install(host)

        self.assertEqual(code, 0)
        children = dict(runners.calls)
        self.assertEqual(children["reconcile"].command_path, "users reconcile")
        self.assertTrue(children["reconcile"].now)
        self.assertEqual(children["worker-verify"].command_path, "worker verify")
        self.assertEqual(children["backup"].command_path, "backup run")
        self.assertFalse(children["backup"].full)
        self.assertIsNone(children["backup"].label)
        for child in children.values():
            self.assertNotIn("no_gpu", vars(child))

    def test_worker_refusal_stops_both_host_kinds_before_engine_and_backup(self) -> None:
        for no_gpu in (False, True):
            with self.subTest(no_gpu=no_gpu):
                host = FakeHost()
                if no_gpu:
                    host.files[os.fspath(nogpu.NO_GPU_PATH)] = "declared\n"
                code, out, _, runners, backend = self.run_install(
                    host, FakeRunners(failing="worker-verify", code=7)
                )
                self.assertEqual(code, 1)
                self.assertEqual([name for name, _ in runners.calls], NESTED[:4])
                self.assertEqual(row_names(out), [*NESTED[:4], "audit"])
                self.assertIn("worker-verify: refuse — worker verify refused (exit 7)", out)
                self.assertEqual([row.detail["phase"] for row in backend.rows], ["intent", "failed"])
                self.assertEqual(backend.rows[-1].detail["failed_phase"], "worker-verify")
                durations = backend.rows[-1].detail["durations"]
                assert isinstance(durations, Mapping)
                self.assertEqual(list(durations), NESTED[:4])

    def test_worker_job_still_todo_at_the_bound_stops_install(self) -> None:
        host = FakeHost()
        queue = test_worker_verify.FakeHost(job_rows=(f"{test_worker_verify.JOB_ID}|todo|0\n",))
        rendered = test_worker_verify.RENDERED
        compose = f"{rendered}/compose.yaml"
        host.files[compose] = queue.read_text(compose)
        defaults = install._default_runners(
            cast(install.InstallHost, host), site_path=EXAMPLE, rendered_dir=rendered
        )
        nested = FakeRunners()
        runners = nested.mapping()
        runners["worker-verify"] = defaults["worker-verify"]
        backend = FakeAudit()
        output = io.StringIO()
        ticks = iter((0.0, 0.0, worker.POLL_TIMEOUT_SECONDS))
        verify = partial(worker.run_worker_verify, clock=lambda: next(ticks), sleep=lambda _: None)
        with (
            patch.object(host, "run", queue.run, create=True),
            patch.object(worker, "run_worker_verify", wraps=verify) as run,
            contextlib.redirect_stdout(output),
        ):
            code = install.run_install(
                argparse.Namespace(command_path="install"), host=cast(install.InstallHost, host),
                site_path=EXAMPLE, rendered_dir=rendered, runners=runners, audit=backend,
            )
        run.assert_called_once_with(
            argparse.Namespace(command_path="worker verify"), host=host, rendered_dir=rendered
        )
        self.assertEqual(code, 1, output.getvalue())
        self.assertEqual(queue.reads, 2)
        self.assertIn("run: refuse — worker job did not finish before the bound", output.getvalue())
        self.assertEqual(row_names(output.getvalue()), [*NESTED[:4], "audit"])
        self.assertEqual([name for name, _ in nested.calls], NESTED[:3])
        self.assertEqual(backend.rows[-1].detail["failed_phase"], "worker-verify")

    def test_gate_row_uses_the_no_gpu_skip_observation(self) -> None:
        skipped = StageResult("engine", True, "skipped — fixture host", "")
        code, out, _, runners, _ = self.run_install(
            FakeHost(), FakeRunners(engine_rows=(skipped,))
        )

        self.assertEqual(code, 0, out)
        self.assertIn(
            f"engine-verify: ok — {install.ENGINE_VERIFY_SKIPPED_DETAIL}", out
        )
        self.assertEqual([name for name, _ in runners.calls], NESTED)

    def test_gate_row_counts_observed_checks_without_skipped_rows(self) -> None:
        rows = (
            StageResult("preconditions", True, "ready", ""),
            StageResult("needle", True, "checked", ""),
            StageResult("smoke", True, "checked", ""),
            StageResult("rerank-2", True, "skipped — fixture profile pins no reranker", ""),
            StageResult("audit", True, "recorded", ""),
        )
        code, out, _, _, _ = self.run_install(FakeHost(), FakeRunners(engine_rows=rows))

        self.assertEqual(code, 0, out)
        self.assertIn("engine-verify: ok — engine verify completed (2 checks ok)", out)

    def test_gate_refusal_stops_before_backup_and_records_the_phase(self) -> None:
        rows = (
            StageResult("preconditions", True, "ready", ""),
            StageResult("smoke", False, "smoke failed", "fixture fix"),
            StageResult("audit", True, "recorded", ""),
        )
        code, out, _, runners, backend = self.run_install(
            FakeHost(), FakeRunners(failing="engine-verify", code=7, engine_rows=rows)
        )

        self.assertEqual(code, 1)
        self.assertIn(
            "engine-verify: refuse — engine verify refused (exit 7): smoke Fix: "
            "Do not go live. Run sudo python3 -m gideon engine verify, correct its refusal, "
            "then re-run install.",
            out,
        )
        self.assertEqual([name for name, _ in runners.calls], NESTED[:5])
        self.assertEqual(backend.rows[-1].detail["failed_phase"], "engine-verify")

    def test_gate_without_observed_rows_uses_the_generic_forms(self) -> None:
        code, out, _, _, _ = self.run_install(FakeHost(), FakeRunners(code=5, failing="engine-verify"))

        self.assertEqual(code, 1)
        self.assertIn("engine-verify: refuse — engine verify refused (exit 5)", out)
        self.assertNotIn(install.ENGINE_VERIFY_SKIPPED_DETAIL, out)

    def test_stops_at_the_first_failed_phase_and_names_the_command(self) -> None:
        for failing, command in (("reconcile", "users reconcile --now"), ("drill", "backup drill")):
            with self.subTest(failing=failing):
                code, out, _, runners, backend = self.run_install(
                    FakeHost(), FakeRunners(failing=failing)
                )
                self.assertEqual(code, 1)
                expected = PHASES[: PHASES.index(failing) + 1] + ["audit"]
                self.assertEqual(row_names(out), expected)
                self.assertIn(
                    f"{failing}: refuse — {command} refused (exit 3) Fix: Run sudo python3 -m "
                    f"gideon {command}, correct its refusal, then re-run install.",
                    out,
                )
                self.assertEqual(runners.calls[-1][0], failing)
                self.assertNotIn("https://", out.splitlines()[-1])
                self.assertEqual([row.detail["phase"] for row in backend.rows], ["intent", "failed"])
                self.assertEqual(backend.rows[-1].detail["failed_phase"], failing)

    def test_a_failure_before_the_stores_exist_leaves_no_row(self) -> None:
        for failing in ("preflight", "apply"):
            with self.subTest(failing=failing):
                code, out, _, runners, backend = self.run_install(
                    FakeHost(), FakeRunners(failing=failing)
                )
                self.assertEqual(code, 1)
                self.assertEqual(row_names(out), PHASES[: PHASES.index(failing) + 1])
                self.assertEqual([name for name, _ in runners.calls][-1], failing)
                self.assertEqual(backend.rows, [])
                self.assertEqual(backend.writes, 0)

    def test_a_failed_audit_write_fails_the_run(self) -> None:
        for fail_from, expected_rows, last_runner in (
            (0, ["preflight", "apply", "audit"], "apply"),
            (1, NESTED + ["audit"], "drill"),
        ):
            with self.subTest(fail_from=fail_from):
                code, out, _, runners, _ = self.run_install(
                    FakeHost(), audit_backend=FakeAudit(fail_from=fail_from)
                )
                self.assertEqual(code, 1)
                self.assertEqual(row_names(out), expected_rows)
                self.assertIn("audit: refuse — ", out)
                self.assertIn("Fix: Run sudo python3 -m gideon apply, then retry install.", out)
                self.assertEqual(runners.calls[-1][0], last_runner)
                self.assertNotIn("https://", out.splitlines()[-1])

    def test_root_and_site_refusals_run_nothing(self) -> None:
        cases = (
            (FakeHost(euid=1000), "gideon install: root is required. Fix: Run python3 -m gideon install as root, for example with sudo."),
            (FakeHost(site=False), "Fix: Correct /etc/gideon/site.yaml, then retry install."),
        )
        for host, expected in cases:
            with self.subTest(expected=expected):
                code, out, err, runners, backend = self.run_install(host)
                self.assertEqual(code, 1)
                self.assertIn(expected, err)
                self.assertEqual(out, "")
                self.assertEqual(runners.calls, [])
                self.assertEqual(backend.rows, [])


class StyledInstall(unittest.TestCase):
    def test_nested_apply_has_the_same_rows_as_an_unarmed_terminal(self) -> None:
        def install_with_apply() -> int:
            host = ApplyHost(healthy_commands(), base_files())
            io_host = cast(install.InstallHost, host)
            defaults = install._default_runners(io_host, site_path=SITE, rendered_dir=RENDERED)
            runners = FakeRunners().mapping()
            runners["apply"] = defaults["apply"]
            with patch.object(install.apply, "run_apply", side_effect=lambda *_args, **_kwargs: (
                apply_to_current_streams(host, now=NOW)
            )):
                return install.run_install(
                    argparse.Namespace(), host=io_host, site_path=SITE, rendered_dir=RENDERED,
                    runners=runners, audit=FakeAudit(),
                )

        plain, errors = io.StringIO(), io.StringIO()
        stdout, stderr = FakeTerminal(), FakeTerminal(102)
        with contextlib.redirect_stdout(plain), contextlib.redirect_stderr(errors):
            self.assertEqual(install_with_apply(), 0)
        with terminal_output(stdout, stderr):
            self.assertEqual(install_with_apply(), 0)

        text = plain.getvalue()
        self.assertIn("preconditions: ok", text)
        self.assertIn("clear: ok", text)
        self.assertIn("apply: ok", text)
        self.assertEqual(stdout.getvalue(), drawn_output(text, 100))
        self.assertEqual((errors.getvalue(), stderr.getvalue()), ("", ""))


class ModuleShape(unittest.TestCase):
    def test_install_has_no_function_level_import(self) -> None:
        # The old process must load nothing after an upgrade's checkout moves the
        # tree under it; the same rule binds install, which upgrade's shape follows.
        tree = ast.parse((ROOT / "gideon/host/install.py").read_text())
        nested = [
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.Import, ast.ImportFrom)) and node not in tree.body
        ]
        self.assertEqual(nested, [])
