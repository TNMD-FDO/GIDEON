"""Legal's post-promotion coverage write and its serialization with apply."""

import copy
import os
import shutil
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import Any
from unittest.mock import Mock, patch

import test_owui
import yaml  # type: ignore[import-untyped]
from test_corpus_coverage import FIXTURES, coverage_fixtures, generation_row
from test_corpus_install import NOW, RENDERED, SITE_PATH, FakeHost
from test_engine_verify import models_text
from test_render import EXAMPLE, inputs

from gideon.host import (
    announcesync,
    apply,
    backuplock,
    keepingrecord,
    owui,
    report,
    secrets,
    site,
    stack,
    stores,
    tls,
)
from gideon.host.corpus import coverage
from gideon.host.index import coveragestage
from gideon.host.render.owui import LEGAL_PIPE_ID
from gideon.host.sysio import PathLike


class CoverageStage(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.checkout = Path(temporary.name) / "checkout"
        shutil.copytree(FIXTURES, self.checkout)
        (self.checkout / "models.lock").write_text(models_text())
        (self.small, self.large), self.court_map = coverage_fixtures()
        self.live = generation_row(self.small)
        self.host = FakeHost()
        self.host.generations[self.live.gen_id] = self.live
        self.promote = f"index promote {self.live.gen_id}"

    def _run(
        self, factory: Callable[..., owui.Client] | None = None, *, sleep: Callable[[float], None] = lambda _: None,
    ) -> report.StageResult:
        result = coveragestage.coverage_stage(
            self.host, RENDERED, self.checkout, SITE_PATH, self.live.gen_id, lambda: NOW, sleep, factory,
        )
        self.assertEqual(result.name, "coverage")
        return result

    def _assert_refusal(self, result: report.StageResult, *, retry: bool = False) -> None:
        self.assertFalse(result.ok, result)
        self.assertIn(f"{self.live.gen_id} is live", result.detail)
        self.assertIn(report.command("apply"), result.fix)
        if retry:
            self.assertIn(report.command(self.promote), result.fix)
            self.assertLess(result.fix.index(report.command("apply")), result.fix.index(report.command(self.promote)))
        else:
            self.assertNotIn("index promote", result.fix)
        self.assertIsNone(self.host.model_records_holder)

    def _coverage_frontend(self) -> tuple[test_owui.Frontend, Callable[..., owui.Client], dict[str, object]]:
        frontend = test_owui.Frontend()
        factory = test_owui.factory_for(frontend)
        manifest = dict(test_owui.manifest())
        secret_files = {
            str(secrets.secret_path(Path(path).name)): text for path, text in test_owui.secrets().items()
        }
        bootstrap_host = test_owui.FakeHost(secret_files)
        result = owui.bootstrap(bootstrap_host, factory, manifest, rendered_dir=RENDERED)
        self.assertTrue(result.ok, result.problem)
        self.host.secret_files.update(bootstrap_host.files)
        self.host.manifest_text = yaml.safe_dump(manifest)
        frontend.calls.clear()
        return frontend, factory, manifest


    def _hold_model_records(self) -> backuplock.Record:
        holder = backuplock.Record("fictitious apply", os.getpid() + 1, NOW)
        self.host.model_records_holder = holder.to_json()
        return holder

    def _release_model_records_after(self, action: Callable[[], None]) -> Callable[[float], None]:
        self._hold_model_records()

        def sleep(seconds: float) -> None:
            self.assertEqual(seconds, backuplock.MODEL_RECORDS_POLL_SECONDS)
            action()
            self.host.release_lock(backuplock.MODEL_RECORDS_LOCK.path)

        return sleep

    def test_first_and_repeat_push_use_the_newest_live_label_and_list_removals(self) -> None:
        frontend, factory, manifest = self._coverage_frontend()
        self.host.generations[self.live.gen_id] = replace(self.live, lockfiles=(self.small.label, self.large.label))
        sentence = coverage.build_coverage(self.large, self.court_map)
        desired = manifest["models"]
        assert isinstance(desired, list)
        fixed = next(model["meta"]["description"] for model in desired if model["id"] == LEGAL_PIPE_ID)
        for run in (1, 2):
            with self.subTest(run=run):
                stray = "fictitious-retired-model"
                frontend.models.append({"id": stray})
                result = self._run(factory)
                self.assertTrue(result.ok, result)
                self.assertEqual(result.detail, (
                    f"Legal coverage is from {self.large.label}: {len(self.large.courts)} courts, "
                    f"snapshot date {self.large.sources['caselaw'].snapshot_date}; removed models: {stray}"
                ))
                legal = next(model for model in frontend.models if model["id"] == LEGAL_PIPE_ID)
                self.assertEqual(legal["meta"]["description"], f"{fixed} {sentence}")
                self.assertIsNone(self.host.model_records_holder)
                self.assertEqual(self.host.model_records_releases, run)

    def test_no_legal_record_skips_the_lock_site_record_and_frontend(self) -> None:
        with (
            patch.object(site, "load_site", side_effect=AssertionError),
            patch.object(coverage, "read_coverage", side_effect=AssertionError),
            patch.object(owui, "ingress_client_factory", side_effect=AssertionError),
        ):
            result = self._run()
        self.assertEqual(result, report.StageResult("coverage", True, "this host has no Legal record; nothing was written", ""))
        self.assertEqual(self.host.lock_paths, [])
        self.assertEqual(self.host.secret_reads, [])

    def test_expired_wait_names_the_holder_and_leaves_its_lock_alone(self) -> None:
        frontend, factory, _ = self._coverage_frontend()
        holder = self._hold_model_records()
        sleeps: list[float] = []
        with patch.object(coverage, "read_coverage", side_effect=AssertionError):
            result = self._run(factory, sleep=sleeps.append)
        self.assertFalse(result.ok)
        self.assertIn(f"{self.live.gen_id} is live", result.detail)
        self.assertIn("description was not written", result.detail)
        self.assertIn(holder.command, result.detail)
        self.assertIn(f"pid {holder.pid}", result.detail)
        self.assertTrue(result.fix.startswith(f"Wait for it to finish — ps -p {holder.pid} "), result.fix)
        self.assertLess(result.fix.index(report.command("apply")), result.fix.index(report.command(self.promote)))
        self.assertEqual(sum(sleeps), backuplock.MODEL_RECORDS_WAIT_SECONDS)
        self.assertEqual(self.host.model_records_holder, holder.to_json())
        self.assertEqual(self.host.model_records_releases, 0)
        self.assertEqual(frontend.calls, [])

    def test_nested_call_leaves_the_callers_lock_held(self) -> None:
        _, factory, _ = self._coverage_frontend()
        holder = backuplock.Record("fictitious outer writer", os.getpid(), NOW).to_json()
        self.host.model_records_holder = holder
        result = self._run(factory)
        self.assertTrue(result.ok, result)
        self.assertEqual(self.host.model_records_holder, holder)
        self.assertEqual(self.host.model_records_releases, 0)

    def test_unreadable_manifest_after_wait_releases_the_acquired_lock(self) -> None:
        frontend, factory, _ = self._coverage_frontend()
        sleep = self._release_model_records_after(lambda: setattr(self.host, "manifest_text", None))
        result = self._run(factory, sleep=sleep)
        self._assert_refusal(result)
        self.assertIn("manifest is unreadable", result.detail)
        self.assertEqual(frontend.calls, [])
        self.assertEqual(self.host.model_records_releases, 2)

    def test_manifest_losing_legal_during_wait_stops_before_site_or_record_read(self) -> None:
        frontend, factory, _ = self._coverage_frontend()
        sleep = self._release_model_records_after(lambda: setattr(self.host, "manifest_text", "models: []\n"))
        with (
            patch.object(site, "load_site", side_effect=AssertionError),
            patch.object(coverage, "read_coverage", side_effect=AssertionError),
        ):
            result = self._run(factory, sleep=sleep)
        self.assertTrue(result.ok, result)
        self.assertIn("no Legal record", result.detail)
        self.assertEqual(frontend.calls, [])
        self.assertEqual(self.host.secret_reads, [])
        self.assertIsNone(self.host.model_records_holder)
        self.assertEqual(self.host.model_records_releases, 2)

    def test_reloaded_manifest_and_switched_site_profile_supply_fixed_text(self) -> None:
        frontend, factory, manifest = self._coverage_frontend()
        models_path = self.checkout / "models.lock"
        config = yaml.safe_load(models_path.read_text())
        alternate, line = "1x2v-1d", "fictitious-lighter-line"
        config["profiles"][alternate] = {**config["profiles"][config["reference"]], "corpus_line": line}
        office = yaml.safe_load(self.host.site_text or "")
        office.update(hostname="alternate.example", hardware_profile=alternate)
        desired = manifest["models"]
        assert isinstance(desired, list)
        fixed = "Fictitious reloaded Legal description."
        next(model for model in desired if model["id"] == LEGAL_PIPE_ID)["meta"]["description"] = fixed

        def switch() -> None:
            self.host.site_text = yaml.safe_dump(office)
            self.host.manifest_text = yaml.safe_dump(manifest)
            models_path.write_text(yaml.safe_dump(config))

        with (
            patch.object(coverage, "read_coverage", wraps=coverage.read_coverage) as read,
            patch.object(owui, "ingress_client_factory", return_value=factory) as ingress,
        ):
            result = self._run(sleep=self._release_model_records_after(switch))
        self.assertTrue(result.ok, result)
        self.assertIn(f"no live case-law generation names a lockfile on line {line!r} in this checkout", result.detail)
        read.assert_called_once_with(self.host, RENDERED, self.checkout, line, command_path="apply")
        ingress.assert_called_once_with(office["hostname"], ca_path=tls.CA_PATH)
        legal = next(model for model in frontend.models if model["id"] == LEGAL_PIPE_ID)
        self.assertEqual(legal["meta"]["description"], fixed)
        self.assertIsNone(self.host.model_records_holder)

    def test_site_or_profile_failure_keeps_the_loader_repair_before_apply(self) -> None:
        frontend, factory, _ = self._coverage_frontend()
        config = yaml.safe_load(self.host.site_text or "")
        config["hardware_profile"] = "9x9v-9d"
        for text, detail, repair in (
            (None, "site file is missing", "Create /etc/gideon/site.yaml"),
            (yaml.safe_dump(config), "is not in models.lock", "Set hardware_profile"),
        ):
            with self.subTest(detail=detail), patch.object(coverage, "read_coverage", side_effect=AssertionError):
                self.host.site_text = text
                result = self._run(factory)
                self._assert_refusal(result)
                self.assertIn(detail, result.detail)
                self.assertLess(result.fix.index(repair), result.fix.index(report.command("apply")))
        self.assertEqual(frontend.calls, [])

    def test_generation_read_refusal_keeps_the_readers_apply_fix(self) -> None:
        _, factory, _ = self._coverage_frontend()
        other = generation_row(self.large)
        self.host.generations[other.gen_id] = other
        result = self._run(factory)
        self._assert_refusal(result)
        self.assertIn("multiple live generations", result.detail)
        self.assertIn("logs postgres", result.fix)
        self.assertEqual(result.fix.count(report.command("apply")), 1)

    def test_write_states_report_recovery_and_confirmed_removals(self) -> None:
        _, factory, _ = self._coverage_frontend()
        logs = stack.logs_fix(RENDERED, "open-webui")
        for state, detail, removed in (
            (owui.ModelWriteState.NOT_WRITTEN, "Legal's description was not written", ()),
            (owui.ModelWriteState.UNCONFIRMED, "could not confirm whether the coverage line was written", ()),
            (owui.ModelWriteState.WRITTEN, "The coverage line was written and the live listing was not refreshed",
             ("fictitious-retired-model",)),
        ):
            failure = owui.CoverageSync(True, state, removed, "Fictitious frontend failure.", logs)
            with self.subTest(state=state), patch.object(owui, "sync_legal_coverage", return_value=failure):
                result = self._run(factory)
                self._assert_refusal(result, retry=True)
                self.assertIn(detail, result.detail)
                self.assertIn(f"Run {logs}.", result.fix)
                if removed:
                    self.assertIn(f"removed models: {', '.join(removed)}", result.detail)
        self.assertEqual(self.host.model_records_releases, 3)

    def test_missing_admin_key_or_group_needs_apply_alone_before_any_write(self) -> None:
        for missing in ("key", "group"):
            with self.subTest(missing=missing):
                frontend, factory, _ = self._coverage_frontend()
                if missing == "key":
                    self.host.secret_files.clear()
                else:
                    frontend.groups.clear()
                result = self._run(factory)
                self._assert_refusal(result)
                self.assertIn("gideon_admin_api_key" if missing == "key" else "unknown group", result.detail)
                self.assertIn("description was not written", result.detail)
                self.assertTrue(all(method == "GET" for method, _ in frontend.calls))

    def test_interrupt_during_sync_releases_the_lock(self) -> None:
        _, factory, _ = self._coverage_frontend()
        with patch.object(owui, "sync_legal_coverage", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self._run(factory)
        self.assertIsNone(self.host.model_records_holder)
        self.assertEqual(self.host.model_records_releases, 1)

    def test_apply_and_promote_serialize_the_coverage_reads_and_writes_in_both_orders(self) -> None:
        for promote_first in (False, True):
            with self.subTest(promote_first=promote_first):
                self.host = FakeHost()
                self._assert_coverage_writers(promote_first)

    def _assert_coverage_writers(self, promote_first: bool) -> None:
        (small, large), court_map = coverage_fixtures()
        checkout = self.checkout
        self.host.generations[self.live.gen_id] = self.live
        frontend, factory, manifest = self._coverage_frontend()
        replacement = copy.deepcopy(manifest)
        models_in_manifest = replacement["models"]
        assert isinstance(models_in_manifest, list)
        for model in models_in_manifest:
            model["meta"]["description"] = f"Fictitious second description for {model['id']}."
        replacement_text = yaml.safe_dump(replacement)

        apply_inputs = inputs(EXAMPLE, checkout=str(checkout))
        context = Mock(spec=apply._ApplyContext, inputs=apply_inputs)
        apply_command = report.command_name("apply")
        promote_command = report.command_name(f"index promote {self.live.gen_id}")
        writers: dict[str, Callable[[Callable[[float], None]], report.StageResult]] = {
            apply_command: lambda sleep: apply._apply_manifest_stage(
                self.host, RENDERED, context, sleep, factory, site_path=SITE_PATH, now=NOW,
            ),
            promote_command: lambda sleep: coveragestage.coverage_stage(
                self.host, RENDERED, checkout, SITE_PATH, self.live.gen_id, lambda: NOW, sleep, factory,
            ),
        }
        first, second = (promote_command, apply_command) if promote_first else (apply_command, promote_command)
        model_lock = backuplock.MODEL_RECORDS_LOCK.path
        first_at_post, waiter_blocked, allow_post, first_released = Event(), Event(), Event(), Event()
        trace: list[tuple[str, str]] = []
        posted_models: list[list[dict[str, Any]]] = []
        take, release = self.host.take_lock, self.host.release_lock
        handle, read = frontend.handle, coverage.read_coverage

        def lock_holder() -> backuplock.Record:
            holder = backuplock.parse(self.host.model_records_holder or "")
            assert holder is not None
            return holder

        def take_as_distinct_process(path: PathLike, record: str) -> str | None:
            occupant = take(path, record)
            if str(path) == model_lock and occupant is not None:
                holder = lock_holder()
                return replace(holder, pid=holder.pid + 1).to_json()
            return occupant

        def release_after_write(path: PathLike) -> None:
            if str(path) != model_lock:
                release(path)
                return
            writer = lock_holder().command
            trace.append(("release", writer))
            release(path)
            if writer == first:
                first_released.set()

        def read_under_lock(*args: Any, **kwargs: Any) -> coverage.CoverageOutcome | report.Problem:
            writer = lock_holder().command
            # Apply alone also holds the matters lock over its generation read.
            self.assertEqual(self.host.matters_holder is not None, writer == apply_command)
            trace.append(("read", writer))
            return read(*args, **kwargs)

        def record_model_push(method: str, path: str, body: object | None, key: str | None) -> owui.Response:
            if (method, path) == ("POST", "/api/v1/models/sync"):
                writer = lock_holder().command
                trace.append(("push", writer))
                assert isinstance(body, dict)
                posted_models.append(copy.deepcopy(body["models"]))
                if writer == first:
                    first_at_post.set()
                    self.assertTrue(allow_post.wait(10), "first writer timed out waiting to post")
            return handle(method, path, body, key)

        def wait_for_first(seconds: float) -> None:
            self.assertEqual(seconds, backuplock.MODEL_RECORDS_POLL_SECONDS)
            trace.append(("wait", second))
            waiter_blocked.set()
            self.assertTrue(first_released.wait(10), "second writer timed out waiting for release")

        banner_result = announcesync.SyncResult(
            (), backuplock.Holding(False, None), owui.BannerSync(), keepingrecord.Recording("unchanged"),
        )
        with (
            patch.object(self.host, "take_lock", side_effect=take_as_distinct_process),
            patch.object(self.host, "release_lock", side_effect=release_after_write),
            patch.object(coverage, "read_coverage", side_effect=read_under_lock),
            patch.object(frontend, "handle", side_effect=record_model_push),
            patch.object(announcesync, "sync", return_value=banner_result) as synced,
            # The frontend reader's and owner change's converges run before the manifest; tests/test_stores.py holds them.
            patch.object(stores, "converge_owui_reader", return_value="frontend reader grants are current"),
            patch.object(stores, "converge_owui_owner_change", return_value="frontend owner change is current"),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first_run = pool.submit(writers[first], lambda _seconds: None)
            try:
                self.assertTrue(first_at_post.wait(10), "first writer did not reach the model push")
                if promote_first:
                    self.host.manifest_text = replacement_text
                second_run = pool.submit(writers[second], wait_for_first)
                self.assertTrue(waiter_blocked.wait(10), "second writer did not wait for the lock")
                self.assertEqual(trace, [("read", first), ("push", first), ("wait", second)])
                self.host.generations[self.live.gen_id] = replace(self.live, lockfiles=(small.label, large.label))
                self.host.manifest_text = replacement_text
            finally:
                allow_post.set()
            first_result = first_run.result(timeout=10)
            second_result = second_run.result(timeout=10)

        synced.assert_called_once()
        self.assertEqual(synced.call_args.kwargs["site_path"], SITE_PATH)
        self.assertTrue(first_result.ok, first_result)
        self.assertTrue(second_result.ok, second_result)
        self.assertIn(small.label, first_result.detail)
        self.assertIn(large.label, second_result.detail)
        self.assertEqual(trace, [
            ("read", first), ("push", first), ("wait", second), ("release", first),
            ("read", second), ("push", second), ("release", second),
        ])
        self.assertEqual(frontend.models, posted_models[1])
        for posted, source in zip(posted_models, (small, large), strict=True):
            legal = next(model for model in posted if model["id"] == LEGAL_PIPE_ID)
            self.assertTrue(legal["meta"]["description"].endswith(coverage.build_coverage(source, court_map)))
        stored = next(model for model in frontend.models if model["id"] == LEGAL_PIPE_ID)
        fixed = next(model for model in models_in_manifest if model["id"] == LEGAL_PIPE_ID)["meta"]["description"]
        self.assertEqual(stored["meta"]["description"], f"{fixed} {coverage.build_coverage(large, court_map)}")
        self.assertIsNone(self.host.model_records_holder)
        self.assertIsNone(self.host.matters_holder)
