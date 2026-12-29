"""Corpus install generation decisions and recovery over a fictitious host."""

import ast
import contextlib
import copy
import os
import shutil
import subprocess
import unittest
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import Mock, patch

import test_corpus_install
import test_owui
import yaml  # type: ignore[import-untyped]
from test_corpus_coverage import FIXTURES, coverage_fixtures, record_row
from test_corpus_install import (
    NO_LEGAL_ROW,
    NOW,
    PROMOTION_SENTENCE,
    RENDERED,
    SITE_PATH,
    FakeHost,
)
from test_render import EXAMPLE, inputs

from gideon.host import (
    announcesync,
    apply,
    backuplock,
    keepingrecord,
    models,
    owui,
    report,
    secrets,
    site,
    stack,
    stores,
    tls,
)
from gideon.host.corpus import coverage, install
from gideon.host.corpus.lockfile import (
    DEFAULT_LINE_WORD,
    Lockfile,
    load_lockfile,
    render_lockfile,
)
from gideon.host.corpus.sources import SourceDefinition
from gideon.host.index import generations
from gideon.host.index.record import GenerationRow
from gideon.host.render import worker
from gideon.host.render.owui import LEGAL_PIPE_ID
from gideon.host.sysio import Command, PathLike


def _interrupt() -> None:
    raise KeyboardInterrupt


@contextlib.contextmanager
def _on_sql(
    host: FakeHost, fragment: str, action: Callable[[], None], *,
    after: bool = False, occurrence: int = 1,
) -> Iterator[None]:
    """Inject a fault at one recorded database statement's boundary."""

    run = host.run
    matches = 0

    def injected(argv: Command, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal matches
        matched = fragment in (kwargs.get("input") or "")
        if matched:
            matches += 1
        selected = matched and matches == occurrence
        if selected and not after:
            action()
        result = run(argv, **kwargs)
        if selected and after:
            action()
        return result

    with patch.object(host, "run", side_effect=injected):
        yield


class InstallBuild(unittest.TestCase):
    """Collection verdicts, the installed move, and the work directory's removal."""

    def setUp(self) -> None:
        self.fixture = self._new_fixture()
        self.host: FakeHost = self.fixture.host

    def _new_fixture(self) -> test_corpus_install.Install:
        fixture = test_corpus_install.Install()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        return fixture

    def _lockfile(self, fixture: test_corpus_install.Install, label: str) -> Lockfile:
        loaded = load_lockfile(
            fixture.checkout / "corpus/lockfiles" / f"{label}.yaml",
            known_sources={fixture.source.name: fixture.source},
        )
        self.assertTrue(loaded.ok)
        assert loaded.lockfile is not None
        return loaded.lockfile

    def _seed_generation(
        self, fixture: test_corpus_install.Install, state: str, *, label: str | None = None,
        finished_report: bool = True,
    ) -> GenerationRow:
        lockfile = self._lockfile(fixture, label or fixture.labels[0])
        loaded = models.load_models_lock(fixture.checkout / "models.lock")
        self.assertTrue(loaded.ok, models.render_errors(loaded.errors))
        assert loaded.lock is not None
        profile = models.select_profile(loaded.lock, loaded.lock.reference)
        assert isinstance(profile, models.HardwareProfile) and profile.embedding_space is not None
        collection = generations.COLLECTIONS[0].name
        space = profile.embedding_space.id
        finished = NOW.isoformat() if state in {"built", "live", "retired"} else None
        row = GenerationRow(
            generations.generation_name(collection, lockfile.label, space),
            collection, lockfile.label, (lockfile.label,), lockfile.pipeline, space,
            generations.inputs_hash(lockfile, collection, space, sources=(fixture.source,)),
            state, "store" if state == "failed" else None,
            {**fixture.host.counts, **fixture.host.dense_counts}, 4096,
            finished, finished, finished,
            finished if state in {"live", "retired"} else None,
            finished if state == "retired" else None, NOW.isoformat(), clustered_at=finished,
        )
        fixture.host.generations[row.gen_id] = row
        if state == "built" and finished_report:
            fixture.host.seed_finished_report(row, lockfile.courts)
        return row

    def _assert_released(self, host: FakeHost) -> None:
        self.assertIsNone(host.lock_holder)
        self.assertEqual(host.lock_releases, 1)

    def _assert_refusal(self, result: tuple[int, str, str], stage: str, detail: str) -> str:
        code, out, err = result
        self.assertEqual((code, err), (1, ""), out)
        self.assertIn(f"{stage}: refuse", out)
        self.assertIn(detail, out)
        self.assertIn(report.command("corpus install"), out)
        self.assertNotIn("retain:", out)
        self.assertNotIn(PROMOTION_SENTENCE, out.splitlines())
        self.assertNotIn(report.NEXT_LABEL, out)
        return out

    def _assert_finished_install(
        self, row: GenerationRow, result: tuple[int, str, str],
        deferred_before: list[dict[str, Any]],
    ) -> str:
        code, out, err = result
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(
            f"collections: ok — {row.collection}: unchanged; generation {row.gen_id} built, "
            f"its treatment and report to finish, inputs hash {row.inputs_hash}", out,
        )
        self.assertIn("collections: ok — 0 of 1 need a build, 1 to finish", out)
        self.assertIn(f"generation: ok — {row.gen_id}: built, found", out)
        self.assertIn(f"treatment: ok — {row.gen_id}:", out)
        self.assertIn(f"report: ok — {row.gen_id}:", out)
        self.assertLess(out.index("treatment: ok"), out.index("report: ok"))
        self.assertLess(out.index("report: ok"), out.index("installed: ok"))
        for stage in ("cluster", "build", "counts", "dense", "built"):
            self.assertFalse(any(line.startswith(f"{stage}:") for line in out.splitlines()), out)
        self.assertEqual(self.host.deferred, deferred_before)
        self.assertEqual(self.host.generations[row.gen_id], row)
        self.assertIsNone(self.host.reports[-1]["failed_stage"])
        self.assertEqual(self.host.reports[-1]["treatment"], self.host.treatment_results[-1].to_json())
        self.assertFalse(self.host.reports[-1]["wall_clock"]["whole_build"])
        self.assertEqual(self.host.record_rows[self.fixture.labels[0]]["state"], "installed")
        self.assertFalse((self.fixture.work / self.fixture.labels[0]).exists())
        self.assertIsNone(self.host.lock_holder)
        return out

    def test_built_generation_without_a_report_finishes_without_build_jobs(self) -> None:
        row = self._seed_generation(self.fixture, "built", finished_report=False)
        self.assertEqual(self.host.reports, [])
        self._assert_finished_install(row, self.fixture.run_install(), [])
        self.assertEqual(self.host.jobs, {})
        self.assertEqual(len(self.host.reports), 1)
        self._assert_released(self.host)

    def test_built_generation_with_a_newest_failed_treatment_report_is_finished(self) -> None:
        row = self._seed_generation(self.fixture, "built")
        failed = self.host.seed_finished_report(row, self.fixture._lockfile().courts)
        failed.update(failed_stage="treatment", treatment=None)
        previous = copy.deepcopy(self.host.reports)
        self._assert_finished_install(row, self.fixture.run_install(), [])
        self.assertEqual(len(self.host.reports), 3)
        self.assertEqual(self.host.reports[:-1], previous)
        self.assertEqual(failed["failed_stage"], "treatment")
        self._assert_released(self.host)

    def test_built_generation_reported_before_the_treatment_stage_is_finished(self) -> None:
        row = self._seed_generation(self.fixture, "built")
        self.host.reports[-1].update(treatment=None)
        previous = copy.deepcopy(self.host.reports)
        self._assert_finished_install(row, self.fixture.run_install(), [])
        self.assertEqual(self.host.reports[:-1], previous)
        self.assertIsNone(previous[-1]["failed_stage"])
        self._assert_released(self.host)

    def test_built_generation_with_a_newest_finished_report_stays_unchanged(self) -> None:
        row = self._seed_generation(self.fixture, "built")
        self.host.reports[-1].update(failed_stage="treatment", treatment=None)
        completed = self.host.seed_finished_report(row, self.fixture._lockfile().courts)
        code, out, err = self.fixture.run_install()
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(
            f"collections: ok — {row.collection}: unchanged; generation {row.gen_id} built, "
            f"inputs hash {row.inputs_hash}", out,
        )
        self.assertIn("collections: ok — 0 of 1 need a build", out)
        self.assertNotIn("to finish", out)
        stages = [line.split(":", 1)[0] for line in out.splitlines()]
        self.assertNotIn("treatment", stages)
        self.assertNotIn("report", stages)
        self.assertEqual(self.host.treatment_payloads, [])
        self.assertEqual(self.host.deferred, [])
        self.assertEqual(self.host.generations[row.gen_id], row)
        self.assertEqual(len(self.host.reports), 2)
        self.assertEqual(self.host.reports[-1], completed)
        self.assertEqual(self.host.record_rows[self.fixture.labels[0]]["state"], "installed")
        self._assert_released(self.host)

    def test_live_generation_without_a_report_is_never_finished(self) -> None:
        row = self._seed_generation(self.fixture, "live")
        self.assertEqual(self.host.reports, [])
        code, out, err = self.fixture.run_install()
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(f"unchanged; generation {row.gen_id} live, inputs hash {row.inputs_hash}", out)
        self.assertNotIn("to finish", out)
        stages = [line.split(":", 1)[0] for line in out.splitlines()]
        self.assertNotIn("treatment", stages)
        self.assertNotIn("report", stages)
        self.assertEqual(self.host.treatment_payloads, [])
        self.assertEqual(self.host.deferred, [])
        self.assertEqual(self.host.reports, [])
        self.assertEqual(self.host.generations[row.gen_id], row)
        self.assertEqual(self.host.record_rows[self.fixture.labels[0]]["state"], "installed")
        self._assert_released(self.host)

    def test_newly_recorded_counts_recover_a_built_generations_report(self) -> None:
        self.fixture._hold_record("installing")
        row = self._seed_generation(self.fixture, "built")
        completed = self.host.reports[-1]
        for accounted in completed["gates"]["accounted"].values():
            accounted.update(staged=None, **{"pass": None})
        previous = copy.deepcopy(self.host.reports)
        self.assertEqual(self.host.stage_counts_rows, {})
        code, out, err = self.fixture.run_install()
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("counts recorded", out)
        self.assertIn(f"generation {row.gen_id} built, its report to re-gather", out)
        self.assertIn("report: ok", out)
        self.assertEqual(self.host.reports[:-1], previous)
        for court, accounted in self.host.reports[-1]["gates"]["accounted"].items():
            self.assertEqual(accounted["staged"], self.host.stage_counts_rows[(self.fixture.labels[0], self.fixture.source.name, court)]["opinions"])
        self.assertEqual(self.host.deferred, [])
        self.assertEqual(self.host.jobs, {})
        self._assert_released(self.host)

    def test_installed_label_recovers_null_or_missing_staged_counts_without_build_jobs(self) -> None:
        for missing in ("null", "entry"):
            with self.subTest(missing=missing):
                fixture = self._new_fixture()
                host: FakeHost = fixture.host
                code, out, err = fixture.run_install()
                self.assertEqual((code, err), (0, ""), out)
                label = fixture.labels[0]
                row = next(iter(host.generations.values()))
                completed = host.reports[-1]
                court = next(iter(completed["gates"]["accounted"]))
                if missing == "null":
                    completed["gates"]["accounted"][court].update(staged=None, **{"pass": None})
                else:
                    del completed["gates"]["accounted"][court]
                previous = copy.deepcopy(host.reports)
                deferred = copy.deepcopy((host.stage_deferred, host.caselaw_deferred,
                                          host.agreement_deferred, host.deferred))
                statements = len(host.statements)
                self.assertFalse((fixture.work / label).exists())
                code, out, err = fixture.run_install()
                self.assertEqual((code, err), (0, ""), out)
                self.assertIn(
                    f"collections: ok — {row.collection}: unchanged; generation {row.gen_id} built, "
                    f"its report to re-gather, inputs hash {row.inputs_hash}", out,
                )
                self.assertIn("collections: ok — 0 of 1 need a build, 1 to finish", out)
                for stage in ("stage", "ingest", "overruled", "agreement"):
                    self.assertIn(f"{stage}: ok — {label} is installed; nothing to do", out)
                self.assertIn(f"treatment: ok — {row.gen_id}:", out)
                self.assertIn(f"report: ok — {row.gen_id}:", out)
                for stage in ("smoke", "cluster", "build", "counts", "dense", "built"):
                    self.assertFalse(any(line.startswith(f"{stage}:") for line in out.splitlines()), out)
                self.assertEqual((host.stage_deferred, host.caselaw_deferred,
                                  host.agreement_deferred, host.deferred), deferred)
                self.assertEqual(host.generations[row.gen_id], row)
                self.assertEqual(host.reports[:-1], previous)
                self.assertEqual(len(host.reports), len(previous) + 1)
                for court, accounted in host.reports[-1]["gates"]["accounted"].items():
                    self.assertEqual(accounted["staged"], host.stage_counts_rows[(label, fixture.source.name, court)]["opinions"])
                reads = [sql for sql in host.statements[statements:] if "FROM public.stage_counts" in sql]
                self.assertEqual(len(reads), 2)
                self.assertFalse(any("DO $stage_counts$" in sql for sql in host.statements[statements:]))
                reports = len(host.reports)
                code, out, err = fixture.run_install()
                self.assertEqual((code, err), (0, ""), out)
                self.assertNotIn("to re-gather", out)
                self.assertEqual(len(host.reports), reports)
                self.assertIsNone(host.lock_holder)

    def test_installed_label_without_recorded_counts_keeps_null_report(self) -> None:
        self.fixture._hold_record("installed")
        self._seed_generation(self.fixture, "built")
        completed = self.host.reports[-1]
        for accounted in completed["gates"]["accounted"].values():
            accounted.update(staged=None, **{"pass": None})
        previous = copy.deepcopy(self.host.reports)
        self.assertEqual(self.host.stage_counts_rows, {})
        code, out, err = self.fixture.run_install()
        self.assertEqual((code, err), (0, ""), out)
        self.assertNotIn("to re-gather", out)
        self.assertNotIn("report:", out)
        self.assertEqual(self.host.reports, previous)
        self.assertEqual(self.host.stage_counts_rows, {})
        self.assertEqual(self.host.stage_deferred, [])
        self.assertEqual(self.host.deferred, [])
        self._assert_released(self.host)

    def test_collections_counts_read_failure_refuses_with_database_fix(self) -> None:
        self.host.fail_phase = "stage-counts-read"
        out = self._assert_refusal(self.fixture.run_install(), "collections", "stage counts read failed (exit 3)")
        self.assertIn(stack.logs_fix(test_corpus_install.RENDERED, "postgres"), out)
        self.assertEqual(self.host.generations, {})
        self.assertEqual(self.host.deferred, [])
        self.assertEqual(self.host.record_rows[self.fixture.labels[0]]["state"], "installing")
        self._assert_released(self.host)

    def test_treatment_failure_while_finishing_keeps_the_label_installing(self) -> None:
        row = self._seed_generation(self.fixture, "built", finished_report=False)
        self.host.fail_phase = "treatment"
        out = self._assert_refusal(self.fixture.run_install(), "treatment", "exit 3")
        self.assertIn("0 of 1 need a build, 1 to finish", out)
        self.assertIn(f"report: ok — {row.gen_id}:", out)
        self.assertLess(out.index("treatment: refuse"), out.index("report: ok"))
        self.assertNotIn("installed:", out)
        self.assertEqual(self.host.deferred, [])
        self.assertEqual(self.host.generations[row.gen_id], row)
        self.assertEqual(len(self.host.reports), 1)
        self.assertEqual(self.host.reports[0]["failed_stage"], "treatment")
        self.assertIsNone(self.host.reports[0]["treatment"])
        self.assertEqual(self.host.record_rows[self.fixture.labels[0]]["state"], "installing")
        self.assertIsNone(self.host.record_rows[self.fixture.labels[0]]["installed_at"])
        self._assert_released(self.host)

    def _assert_first_install_failure_is_finished_on_retry(self, stage: str) -> None:
        if stage == "treatment":
            self.host.fail_phase = stage
        else:
            self.host.report_write_code = 3
        out = self._assert_refusal(self.fixture.run_install(), stage, "exit 3")
        row = next(iter(self.host.generations.values()))
        self.assertEqual(row.state, "built")
        self.assertIn("built: ok", out)
        self.assertNotIn("installed:", out)
        self.assertEqual(self.host.record_rows[self.fixture.labels[0]]["state"], "installing")
        self.assertIsNone(self.host.record_rows[self.fixture.labels[0]]["installed_at"])
        self.assertTrue((self.fixture.work / self.fixture.labels[0]).exists())
        if stage == "treatment":
            self.assertEqual(len(self.host.reports), 1)
            self.assertEqual(self.host.reports[0]["failed_stage"], stage)
            self.assertIsNone(self.host.reports[0]["treatment"])
        else:
            self.assertEqual(self.host.reports, [])
        self._assert_released(self.host)
        deferred_before = list(self.host.deferred)
        self.assertEqual(set(self.host.task_by_job.values()), {
            worker.DUPES_TASK, worker.LEXICAL_TASK, worker.DENSE_TASK,
        })
        treatment_attempts = len(self.host.treatment_payloads)
        reports = list(self.host.reports)
        self.host.fail_phase = None
        self.host.report_write_code = 0
        self._assert_finished_install(row, self.fixture.run_install(), deferred_before)
        self.assertEqual(len(self.host.treatment_payloads), treatment_attempts + 1)
        self.assertEqual(self.host.reports[:-1], reports)
        self.assertEqual(self.host.lock_releases, 2)

    def test_install_retries_a_failed_treatment_without_rebuilding(self) -> None:
        self._assert_first_install_failure_is_finished_on_retry("treatment")

    def test_install_retries_a_failed_report_write_without_rebuilding(self) -> None:
        self._assert_first_install_failure_is_finished_on_retry("report")

    def test_unchanged_built_and_live_collections_defer_no_build_jobs(self) -> None:
        for state in ("built", "live"):
            with self.subTest(state=state):
                fixture = self._new_fixture()
                host: FakeHost = fixture.host
                row = self._seed_generation(fixture, state)
                code, out, err = fixture.run_install()
                self.assertEqual((code, err), (0, ""), out)
                self.assertIn(
                    f"collections: ok — {row.collection}: unchanged; generation "
                    f"{row.gen_id} {state}, inputs hash {row.inputs_hash}", out,
                )
                self.assertIn("collections: ok — 0 of 1 need a build", out)
                self.assertIn(f"generation: ok — {row.gen_id}: {state}, found", out)
                self.assertEqual(host.deferred, [])
                self.assertEqual(host.jobs, {})
                self.assertNotIn("build:", out)
                self.assertNotIn("dense:", out)
                self.assertEqual(host.generations[row.gen_id], row)
                self.assertEqual(host.record_rows[fixture.labels[0]]["state"], "installed")
                self._assert_released(host)

    def test_changed_pipeline_names_and_builds_a_new_generation(self) -> None:
        first, second = self.fixture.labels
        old = self._seed_generation(self.fixture, "built")
        self.fixture._hold_record("installed")
        self.fixture._derive_second_label()
        lockfile = self._lockfile(self.fixture, second)
        pipeline = "1000.0.0"
        changed = replace(lockfile, pipeline=pipeline, reason="pipeline")
        (self.fixture.checkout / "corpus/lockfiles" / f"{second}.yaml").write_text(render_lockfile(changed))
        expected_name = generations.generation_name(old.collection, second, old.embedding_space)
        assert old.pipeline is not None
        with patch.dict(worker.PIPELINE_CHUNK_SIZES, {pipeline: worker.PIPELINE_CHUNK_SIZES[old.pipeline]}):
            expected_hash = generations.inputs_hash(changed, old.collection, old.embedding_space,
                                                    sources=(self.fixture.source,))
            code, out, err = self.fixture.run_install(second)
        self.assertEqual((code, err), (0, ""), out)
        self.assertNotEqual(expected_hash, old.inputs_hash)
        self.assertIn(
            f"needs build; generation {expected_name}, inputs hash {expected_hash}", out,
        )
        self.assertEqual(set(self.host.generations), {old.gen_id, expected_name})
        self.assertEqual(self.host.generations[old.gen_id], old)
        new = self.host.generations[expected_name]
        self.assertEqual((new.pipeline, new.inputs_hash, new.state), (pipeline, expected_hash, "built"))
        self.assertEqual([job["name"] for job in self.host.deferred], [expected_name, expected_name, expected_name])
        stages = [line.split(":", 1)[0] for line in out.splitlines()]
        self.assertLess(stages.index("cluster"), stages.index("build"))
        self.assertLess(stages.index("built"), stages.index("treatment"))
        self.assertLess(stages.index("treatment"), stages.index("report"))
        self.assertLess(stages.index("report"), stages.index("installed"))
        self.assertIn(f"cluster: ok — {expected_name}:", out)
        self.assertIn(f"treatment: ok — {expected_name}:", out)
        self.assertIn(f"report: ok — {expected_name}:", out)
        self.assertTrue(all(job["pipeline"] == pipeline for job in self.host.deferred))
        self.assertEqual(self.host.record_rows[first]["state"], "superseded")
        self.assertEqual(self.host.record_rows[second]["state"], "installed")

    def test_treatment_uses_the_selected_lockfiles_capture_or_none(self) -> None:
        for has_capture in (False, True):
            with self.subTest(has_capture=has_capture):
                fixture = self._new_fixture()
                sources: tuple[SourceDefinition, ...] = (fixture.source,)
                if has_capture:
                    captured, _, _ = fixture._add_captured_source()
                    sources += (captured,)
                label = fixture.labels[-1]
                loaded = load_lockfile(
                    fixture.checkout / "corpus/lockfiles" / f"{label}.yaml",
                    known_sources={source.name: source for source in sources},
                )
                self.assertTrue(loaded.ok)
                assert loaded.lockfile is not None
                pin = loaded.lockfile.sources.get(worker.OVERRULED_SOURCE)
                expected = (worker.OVERRULED_SOURCE, pin.snapshot_date) if pin else (None, None)
                snapshot = f"{expected[0]}-{expected[1]}" if pin else None
                code, out, err = fixture.run_install(label, sources=sources)
                self.assertEqual((code, err), (0, ""), out)
                self.assertEqual(len(fixture.host.treatment_payloads), 1)
                payload = fixture.host.treatment_payloads[0]
                self.assertEqual((payload["treatment_source"], payload["treatment_snapshot_date"]), expected)
                self.assertEqual(len(fixture.host.treatment_results), 1)
                materialized = fixture.host.treatment_results[0]
                self.assertEqual(materialized.treatment_snapshot, snapshot)
                self.assertEqual(fixture.host.reports[0]["treatment"], materialized.to_json())
                self.assertIn(f"treatment: ok — {payload['gen_id']}:", out)
                self.assertLess(out.index("built: ok"), out.index("treatment: ok"))
                self.assertLess(out.index("treatment: ok"), out.index("report: ok"))

    def test_building_and_failed_generations_resume_as_needs_build(self) -> None:
        for state in ("building", "failed"):
            with self.subTest(state=state):
                fixture = self._new_fixture()
                row = self._seed_generation(fixture, state)
                code, out, err = fixture.run_install()
                self.assertEqual((code, err), (0, ""), out)
                reason = f": {row.failure_reason}" if row.failure_reason is not None else ""
                self.assertIn(
                    f"needs build; generation {row.gen_id} {state}{reason}, inputs hash {row.inputs_hash}", out,
                )
                self.assertIn("collections: ok — 1 of 1 need a build", out)
                self.assertIn(f"generation: ok — {row.gen_id}: {state}, found", out)
                self.assertEqual([job["name"] for job in fixture.host.deferred], [row.gen_id, row.gen_id, row.gen_id])
                self.assertEqual(fixture.host.generations[row.gen_id].state, "built")
                self.assertIsNone(fixture.host.generations[row.gen_id].failure_reason)
                self._assert_released(fixture.host)

    def test_retired_generation_refuses_with_a_new_cut_and_builds_nothing(self) -> None:
        row = self._seed_generation(self.fixture, "retired")
        out = self._assert_refusal(self.fixture.run_install(), "collections", "generation is retired")
        self.assertIn(report.command("corpus cut"), out)
        self.assertNotIn("index gc", out)
        self.assertEqual(self.host.deferred, [])
        self.assertEqual(self.host.generations[row.gen_id], row)
        self.assertNotIn("generation:", out)
        self.assertNotIn("clean:", out)
        self.assertEqual(self.host.record_rows[self.fixture.labels[0]]["state"], "installing")
        self._assert_released(self.host)

    def test_found_generation_appends_the_label_and_keeps_its_original_name(self) -> None:
        first, second = self.fixture.labels
        row = self._seed_generation(self.fixture, "built")
        self.fixture._hold_record("installed")
        self.fixture._derive_second_label()
        code, out, err = self.fixture.run_install(second)
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(f"generation: ok — {row.gen_id}: built, found", out)
        self.assertEqual(self.host.generations[row.gen_id].lockfiles, (first, second))
        self.assertEqual(self.host.generations[row.gen_id].corpus_lockfile, first)
        self.assertEqual(set(self.host.generations), {row.gen_id})
        self.assertEqual(self.host.deferred, [])
        self.assertEqual(out.splitlines()[-3:], [
            NO_LEGAL_ROW, PROMOTION_SENTENCE, report.next_step(f"index promote {row.gen_id}"),
        ])

    def test_installed_move_supersedes_earlier_labels_and_keeps_the_previous_timestamp(self) -> None:
        previous, abandoned = self.fixture.labels
        label = self.fixture._add_third_lockfile()
        self.fixture._hold_record("installed", previous)
        previous_at = (NOW - timedelta(days=1)).isoformat()
        self.host.record_rows[previous]["installed_at"] = previous_at
        self.fixture._hold_record("installing", abandoned)
        code, out, err = self.fixture.run_install(label)
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(
            f"installed: ok — {label}: installed at {NOW.isoformat()}; "
            f"superseded {previous}, {abandoned}", out,
        )
        self.assertEqual(self.host.record_rows[label]["state"], "installed")
        self.assertEqual(self.host.record_rows[label]["installed_at"], NOW.isoformat())
        self.assertEqual(self.host.record_rows[previous]["state"], "superseded")
        self.assertEqual(self.host.record_rows[previous]["installed_at"], previous_at)
        self.assertEqual(self.host.record_rows[abandoned]["state"], "superseded")
        self.assertIsNone(self.host.record_rows[abandoned]["installed_at"])

    def test_installed_move_leaves_a_later_installing_label_for_its_own_install(self) -> None:
        label, later = self.fixture.labels
        self.fixture._hold_record("installing", later)
        code, out, err = self.fixture.run_install()
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(f"installed: ok — {label}: installed at {NOW.isoformat()}; none superseded", out)
        self.assertEqual(self.host.record_rows[label]["state"], "installed")
        self.assertEqual(self.host.record_rows[later]["state"], "installing")

    def test_cut_and_missing_labels_are_refused_inside_the_installed_move(self) -> None:
        for state, detail in (("cut", "is not installing"), ("missing", "is not recorded")):
            with self.subTest(state=state):
                fixture = self._new_fixture()
                label, previous = fixture.labels
                fixture._hold_record("installed", previous)
                previous_row = dict(fixture.host.record_rows[previous])

                def change_label(
                    fixture: test_corpus_install.Install = fixture, label: str = label, state: str = state,
                ) -> None:
                    if state == "missing":
                        fixture.host.record_rows.pop(label)
                    else:
                        fixture.host.record_rows[label]["state"] = state

                with _on_sql(fixture.host, "DO $installed$", change_label):
                    out = self._assert_refusal(fixture.run_install(), "installed", f"lockfile label {label} {detail}")
                self.assertIn("built: ok", out)
                self.assertNotIn("clean:", out)
                self.assertEqual(fixture.host.record_rows[previous], previous_row)
                self.assertTrue((fixture.work / label).exists())
                if state == "missing":
                    self.assertNotIn(label, fixture.host.record_rows)
                else:
                    self.assertEqual(fixture.host.record_rows[label]["state"], state)
                    self.assertIsNone(fixture.host.record_rows[label]["installed_at"])
                self._assert_released(fixture.host)

    def test_unfinished_generation_refuses_the_move_and_leaves_the_label_installing(self) -> None:
        self.host.dense_finish_stamp = None
        self.host.dense_counts["dense_limit"] = 1
        out = self._assert_refusal(self.fixture.run_install(), "installed", "is building")
        self.assertIn("build: ok", out)
        self.assertIn("dense: ok", out)
        self.assertIn("built: ok", out)
        self.assertEqual(len(self.host.deferred), 3)
        self.assertEqual(self.host.record_rows[self.fixture.labels[0]]["state"], "installing")
        self.assertIsNone(self.host.record_rows[self.fixture.labels[0]]["installed_at"])
        self.assertNotIn("clean:", out)
        self.assertTrue((self.fixture.work / self.fixture.labels[0]).exists())
        self._assert_released(self.host)

    def test_clean_removes_the_present_label_directory_before_retaining(self) -> None:
        directory = self.fixture.work / self.fixture.labels[0]
        code, out, err = self.fixture.run_install()
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(f"clean: ok — removed {directory}", out)
        self.assertIn(directory, self.host.removed_dirs)
        self.assertFalse(directory.exists())
        self.assertLess(out.index("installed: ok"), out.index("clean: ok"))
        self.assertLess(out.index("clean: ok"), out.index("retain: ok"))

    def test_clean_with_an_absent_directory_removes_nothing(self) -> None:
        self.fixture._hold_record("installed")
        self._seed_generation(self.fixture, "built")
        directory = self.fixture.work / self.fixture.labels[0]
        code, out, err = self.fixture.run_install()
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(f"clean: ok — {directory} is absent; nothing removed", out)
        self.assertEqual(self.host.removed_dirs, [])
        self.assertFalse(directory.exists())

    def test_interrupted_cleanup_is_completed_by_the_next_install(self) -> None:
        label = self.fixture.labels[0]
        directory = self.fixture.work / label
        removed: list[Path] = []
        rmtree = self.host.rmtree

        def partial_removal(path: PathLike) -> None:
            if Path(path) == directory:
                child = next(item for item in directory.rglob("*") if item.is_file())
                child.unlink()
                removed.append(child)
                raise KeyboardInterrupt
            rmtree(path)

        with patch.object(self.host, "rmtree", side_effect=partial_removal):
            out = self._assert_refusal(self.fixture.run_install(), "clean", "removed whole by the next run")
        self.assertIn("installed: ok", out)
        self.assertEqual(self.host.record_rows[label]["state"], "installed")
        self.assertTrue(directory.exists())
        self.assertEqual(len(removed), 1)
        self.assertFalse(removed[0].exists())
        code, rerun, err = self.fixture.run_install()
        self.assertEqual((code, err), (0, ""), rerun)
        self.assertIn(f"clean: ok — removed {directory}", rerun)
        self.assertFalse(directory.exists())
        self.assertIn(directory, self.host.removed_dirs)
        self.assertEqual(self.host.lock_releases, 2)

    def test_cleanup_access_failures_refuse_after_installation(self) -> None:
        for operation in ("listdir", "rmtree"):
            with self.subTest(operation=operation):
                fixture = self._new_fixture()
                label = fixture.labels[0]
                directory = fixture.work / label
                fault: Callable[[PathLike], object]
                if operation == "listdir":
                    listdir = fixture.host.listdir

                    def unreadable(
                        path: PathLike, root: Path = fixture.work,
                        listdir: Callable[[PathLike], list[str]] = listdir,
                    ) -> list[str]:
                        if Path(path) == root:
                            raise OSError("fictitious work access failure")
                        return listdir(path)

                    fault = unreadable
                else:
                    rmtree = fixture.host.rmtree

                    def inaccessible(
                        path: PathLike, directory: Path = directory,
                        rmtree: Callable[[PathLike], None] = rmtree,
                    ) -> None:
                        if Path(path) == directory:
                            raise OSError("fictitious removal failure")
                        rmtree(path)

                    fault = inaccessible
                with patch.object(fixture.host, operation, side_effect=fault):
                    out = self._assert_refusal(fixture.run_install(), "clean", "OSError")
                self.assertIn("Restore access to", out)
                self.assertEqual(fixture.host.record_rows[label]["state"], "installed")
                self.assertEqual(fixture.host.record_rows[label]["installed_at"], NOW.isoformat())
                self.assertTrue(directory.exists())
                self.assertNotIn(directory, fixture.host.removed_dirs)
                self._assert_released(fixture.host)

    def test_interrupt_after_installed_transaction_recovers_without_worker_jobs(self) -> None:
        source, _, _ = self.fixture._add_captured_source()
        sources = (self.fixture.source, source)
        label = self.fixture.labels[0]
        directory = self.fixture.work / label
        with _on_sql(self.host, "DO $installed$", _interrupt, after=True):
            out = self._assert_refusal(self.fixture.run_install(sources=sources), "installed", "one transaction")
        self.assertNotIn("clean:", out)
        self.assertEqual(self.host.record_rows[label]["state"], "installed")
        installed_at = self.host.record_rows[label]["installed_at"]
        self.assertEqual(installed_at, NOW.isoformat())
        self.assertTrue(directory.exists())
        deferred = [list(jobs) for jobs in (
            self.host.stage_deferred, self.host.caselaw_deferred, self.host.overruled_deferred,
            self.host.agreement_deferred, self.host.deferred,
        )]
        self.assertTrue(all(deferred))
        code, rerun, err = self.fixture.run_install(sources=sources, clock=lambda: NOW + timedelta(days=1))
        self.assertEqual((code, err), (0, ""), rerun)
        for stage in ("stage", "ingest", "overruled", "agreement"):
            self.assertIn(f"{stage}: ok — {label} is installed; nothing to do", rerun)
        self.assertEqual([self.host.stage_deferred, self.host.caselaw_deferred,
                          self.host.overruled_deferred, self.host.agreement_deferred, self.host.deferred], deferred)
        self.assertIn(f"installed: ok — {label}: installed (kept); none superseded", rerun)
        self.assertIn(f"clean: ok — removed {directory}", rerun)
        self.assertEqual(self.host.record_rows[label]["installed_at"], installed_at)
        self.assertFalse(directory.exists())
        self.assertEqual(self.host.lock_releases, 2)

    def test_installed_skip_rows_still_run_cleanup(self) -> None:
        label = self.fixture.labels[0]
        self.fixture._hold_record("installed")
        self._seed_generation(self.fixture, "built")
        directory = self.fixture.work / label
        directory.mkdir()
        (directory / "fictitious-leftover.txt").write_text("Fictitious interrupted work.\n")
        code, out, err = self.fixture.run_install(clock=lambda: NOW + timedelta(days=1))
        self.assertEqual((code, err), (0, ""), out)
        for stage in ("stage", "ingest", "overruled", "agreement"):
            self.assertIn(f"{stage}: ok — {label} is installed; nothing to do", out)
        self.assertEqual(self.host.stage_deferred, [])
        self.assertEqual(self.host.caselaw_deferred, [])
        self.assertEqual(self.host.overruled_deferred, [])
        self.assertEqual(self.host.agreement_deferred, [])
        self.assertEqual(self.host.deferred, [])
        self.assertIn(f"clean: ok — removed {directory}", out)
        self.assertFalse(directory.exists())
        self.assertEqual(self.host.record_rows[label]["installed_at"], NOW.isoformat())

    def test_promotion_steps_follow_coverage_only_for_built_generations(self) -> None:
        for state in ("built", "live"):
            with self.subTest(state=state):
                fixture = self._new_fixture()
                row = self._seed_generation(fixture, state)
                code, out, err = fixture.run_install()
                self.assertEqual((code, err), (0, ""), out)
                expected = [NO_LEGAL_ROW]
                if state == "built":
                    expected.extend([PROMOTION_SENTENCE, report.next_step(f"index promote {row.gen_id}")])
                lines = out.splitlines()
                self.assertLess(out.index("retain: ok"), out.index(NO_LEGAL_ROW))
                self.assertEqual(lines[lines.index(NO_LEGAL_ROW):], expected)

    def test_promotion_steps_follow_generation_row_order_with_one_explanation(self) -> None:
        older, newer = (self._seed_generation(self.fixture, "built", label=label) for label in self.fixture.labels)
        with patch.object(install, "_collections", return_value=(newer.gen_id, older.gen_id)):
            code, out, err = self.fixture.run_install()

        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(out.splitlines()[-4:], [
            NO_LEGAL_ROW, PROMOTION_SENTENCE,
            report.next_step(f"index promote {newer.gen_id}"),
            report.next_step(f"index promote {older.gen_id}"),
        ])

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

    def _coverage_outcome(self, label: str) -> coverage.CoverageOutcome:
        source = self._lockfile(self.fixture, label)
        pin = source.sources[self.fixture.source.name]
        _, court_map = coverage_fixtures()
        sentence = coverage.build_coverage(replace(source, sources={"caselaw": pin}), court_map)
        return coverage.CoverageOutcome(source.line or DEFAULT_LINE_WORD, sentence, label, len(source.courts), pin.snapshot_date)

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

    def test_first_and_repeat_install_write_the_newer_installed_labels_coverage(self) -> None:
        older, newer = self.fixture.labels
        self.fixture._hold_record("installed", newer)
        row = self._seed_generation(self.fixture, "built")
        frontend, factory, manifest = self._coverage_frontend()
        source = self._coverage_outcome(newer)
        sync = owui.sync_legal_coverage
        order: list[str] = []

        def read(*_args: Any, **_kwargs: Any) -> coverage.CoverageOutcome:
            self.assertIsNotNone(self.host.model_records_holder)
            self.assertEqual(self.host.record_rows[older]["state"], "installed")
            order.append("read")
            return source

        def push(*args: Any, **kwargs: Any) -> owui.CoverageSync:
            self.assertIsNotNone(self.host.model_records_holder)
            order.append("push")
            return sync(*args, **kwargs)

        for repeat in (False, True):
            with self.subTest(repeat=repeat):
                stray = "fictitious-retired-model"
                frontend.models.append({"id": stray})
                with (
                    patch.object(coverage, "read_coverage", side_effect=read),
                    patch.object(owui, "sync_legal_coverage", side_effect=push),
                ):
                    code, out, err = self.fixture.run_install(client_factory=factory)

                self.assertEqual((code, err), (0, ""), out)
                self.assertEqual(out.splitlines()[-4:], [
                    f"retain: ok — 2 kept ({older}, {newer}), 0 removed, 0 unpinned",
                    f"coverage: ok — Legal coverage is from {newer}: {source.court_count} courts, "
                    f"snapshot date {source.snapshot_date}; removed models: {stray}",
                    PROMOTION_SENTENCE,
                    report.next_step(f"index promote {row.gen_id}"),
                ])
                models = manifest["models"]
                assert isinstance(models, list)
                fixed = next(model["meta"]["description"] for model in models if model["id"] == LEGAL_PIPE_ID)
                legal = next(model for model in frontend.models if model["id"] == LEGAL_PIPE_ID)
                self.assertEqual(legal["meta"]["description"], f"{fixed} {source.sentence}")
                self.assertIsNone(self.host.model_records_holder)
                self.assertIsNone(self.host.lock_holder)
        self.assertEqual(order, ["read", "push", "read", "push"])
        self.assertEqual(self.host.model_records_releases, 2)

    def test_expired_coverage_wait_names_the_holder_and_keeps_promotion_directions(self) -> None:
        self.fixture._hold_record("installed")
        generation = self._seed_generation(self.fixture, "built")
        _, factory, _ = self._coverage_frontend()
        holder = self._hold_model_records()
        sleeps: list[float] = []
        with patch.object(coverage, "read_coverage", side_effect=AssertionError) as read:
            code, out, err = self.fixture.run_install(sleep=sleeps.append, client_factory=factory)

        self.assertEqual((code, err), (1, ""), out)
        row = next(line for line in out.splitlines() if line.startswith("coverage: refuse"))
        self.assertIn("description was not written", row)
        self.assertIn(holder.command, row)
        self.assertIn(f"pid {holder.pid}", row)
        self.assertIn(report.command("apply"), row)
        self.assertEqual(sum(sleeps), backuplock.MODEL_RECORDS_WAIT_SECONDS)
        self.assertEqual(self.host.model_records_holder, holder.to_json())
        self.assertEqual(self.host.model_records_releases, 0)
        self.assertLess(out.index("retain: ok"), out.index(row))
        self.assertEqual(out.splitlines()[-3:], [
            row, PROMOTION_SENTENCE, report.next_step(f"index promote {generation.gen_id}"),
        ])
        read.assert_not_called()
        self._assert_released(self.host)

    def test_manifest_that_loses_legal_while_waiting_stops_before_the_site_or_record_read(self) -> None:
        self.fixture._hold_record("installed")
        self._seed_generation(self.fixture, "built")
        frontend, factory, _ = self._coverage_frontend()
        sleep = self._release_model_records_after(lambda: setattr(self.host, "manifest_text", "models: []\n"))
        load = site.load_site

        def load_before_lock(*args: Any, **kwargs: Any) -> site.SiteLoadResult:
            holder = backuplock.parse(self.host.model_records_holder or "")
            self.assertFalse(holder is not None and holder.pid == os.getpid())
            return load(*args, **kwargs)

        with (
            patch.object(site, "load_site", side_effect=load_before_lock),
            patch.object(coverage, "read_coverage", side_effect=AssertionError),
        ):
            code, out, err = self.fixture.run_install(sleep=sleep, client_factory=factory)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(NO_LEGAL_ROW, out)
        self.assertEqual(frontend.calls, [])
        self.assertNotIn(str(secrets.secret_path("gideon_admin_api_key")), self.host.secret_reads)
        self.assertIsNone(self.host.model_records_holder)
        self.assertEqual(self.host.model_records_releases, 2)

    def test_coverage_uses_the_reloaded_manifest_and_the_switched_sites_profile(self) -> None:
        self.fixture._hold_record("installed")
        self._seed_generation(self.fixture, "built")
        frontend, factory, manifest = self._coverage_frontend()
        models_path = self.fixture.checkout / "models.lock"
        model_config = yaml.safe_load(models_path.read_text())
        reference = model_config["reference"]
        alternate, line = "1x2v-1d", "fictitious-lighter-line"
        model_config["profiles"][alternate] = {**model_config["profiles"][reference], "corpus_line": line}
        models_path.write_text(yaml.safe_dump(model_config))
        site_config = yaml.safe_load(self.host.site_text or "")
        site_config.update(hostname="alternate.example", hardware_profile=alternate)
        models_in_manifest = manifest["models"]
        assert isinstance(models_in_manifest, list)
        fixed = "Fictitious reloaded Legal description."
        next(model for model in models_in_manifest if model["id"] == LEGAL_PIPE_ID)["meta"]["description"] = fixed

        def switch_site_and_manifest() -> None:
            self.host.site_text = yaml.safe_dump(site_config)
            self.host.manifest_text = yaml.safe_dump(manifest)

        load = site.load_site
        reads_under_lock: list[Path] = []

        def track_site_read(path: Path, **kwargs: Any) -> site.SiteLoadResult:
            holder = backuplock.parse(self.host.model_records_holder or "")
            if holder is not None and holder.pid == os.getpid():
                reads_under_lock.append(path)
            return load(path, **kwargs)

        with (
            patch.object(site, "load_site", side_effect=track_site_read),
            patch.object(coverage, "read_coverage", return_value=coverage.CoverageOutcome(line)) as read,
            patch.object(owui, "ingress_client_factory", return_value=factory) as ingress,
        ):
            code, out, err = self.fixture.run_install(sleep=self._release_model_records_after(switch_site_and_manifest))

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(f"Legal's description is its fixed text because no installed lockfile is on line {line!r}", out)
        self.assertEqual(reads_under_lock, [Path(SITE_PATH)])
        self.assertEqual(read.call_args.args, (self.host, RENDERED, self.fixture.checkout, line))
        ingress.assert_called_once_with(site_config["hostname"], ca_path=tls.CA_PATH)
        legal = next(model for model in frontend.models if model["id"] == LEGAL_PIPE_ID)
        self.assertEqual(legal["meta"]["description"], fixed)
        self.assertIsNone(self.host.model_records_holder)

    def test_coverage_site_or_profile_failure_preserves_the_loader_fix(self) -> None:
        self.fixture._hold_record("installed")
        self._seed_generation(self.fixture, "built")
        _, factory, _ = self._coverage_frontend()
        original = self.host.site_text
        for path, detail, fix in (
            (None, "site file is missing", "Create /etc/gideon/site.yaml"),
            ("9x9v-9d", "is not in models.lock", "Set hardware_profile"),
        ):
            def change_site(profile: str | None = path) -> None:
                if profile is None:
                    self.host.site_text = None
                else:
                    document = yaml.safe_load(original or "")
                    document["hardware_profile"] = profile
                    self.host.site_text = yaml.safe_dump(document)

            with (
                self.subTest(profile=path),
                patch.object(coverage, "read_coverage", side_effect=AssertionError),
            ):
                code, out, err = self.fixture.run_install(
                    sleep=self._release_model_records_after(change_site), client_factory=factory,
                )
                self.host.site_text = original
                self.assertEqual((code, err), (1, ""), out)
                self.assertIn("description was not written", out)
                self.assertIn(detail, out)
                self.assertIn(fix, out)
                self.assertIn(report.command("apply"), out)
                self.assertIsNone(self.host.model_records_holder)

    def test_coverage_failure_rows_leave_install_cleanup_done_and_promotions_printed(self) -> None:
        row = self._seed_generation(self.fixture, "built")
        label = self.fixture.labels[0]
        _, factory, _ = self._coverage_frontend()
        source = self._coverage_outcome(label)
        for state, detail, removed in (
            (owui.ModelWriteState.NOT_WRITTEN, f"{label} is installed and Legal's description was not written", ()),
            (owui.ModelWriteState.UNCONFIRMED, f"{label} is installed and the stage could not confirm whether the coverage line was written", ()),
            (owui.ModelWriteState.WRITTEN, "The coverage line was written and the live listing was not refreshed", ("fictitious-retired-model",)),
        ):
            cleanup = self.fixture.work / label
            cleanup.mkdir(exist_ok=True)
            logs = stack.logs_fix(RENDERED, "open-webui")
            pushed = owui.CoverageSync(True, state, removed, "Fictitious frontend refusal.", logs)
            with (
                self.subTest(state=state),
                patch.object(coverage, "read_coverage", return_value=source),
                patch.object(owui, "sync_legal_coverage", return_value=pushed),
            ):
                code, out, err = self.fixture.run_install(client_factory=factory)
                self.assertEqual((code, err), (1, ""), out)
                self.assertIn(f"coverage: refuse — {detail}", out)
                if removed:
                    self.assertIn(f"removed models: {', '.join(removed)}", out)
                self.assertIn(f"Fix: Run {logs}. Run {report.command('apply')}", out)
                self.assertIn(report.command(f"corpus install {label}"), out)
                self.assertIn("after re-reading every pinned file", out)
                self.assertFalse(cleanup.exists())
                self.assertEqual(self.host.record_rows[label]["state"], "installed")
                self.assertLess(out.index("retain: ok"), out.index("coverage: refuse"))
                self.assertEqual(out.splitlines()[-2:], [
                    PROMOTION_SENTENCE, report.next_step(f"index promote {row.gen_id}"),
                ])
                self.assertIsNone(self.host.model_records_holder)
                self.assertIsNone(self.host.lock_holder)
        self.assertEqual(self.host.model_records_releases, 3)

    def test_interrupt_during_coverage_prints_recovery_and_releases_both_locks(self) -> None:
        label = self.fixture.labels[0]
        generation = self._seed_generation(self.fixture, "built")
        _, factory, _ = self._coverage_frontend()

        def interrupt(*_args: Any, **_kwargs: Any) -> None:
            self.assertIsNotNone(self.host.model_records_holder)
            self.assertIsNotNone(self.host.lock_holder)
            raise KeyboardInterrupt

        with (
            patch.object(coverage, "read_coverage", return_value=self._coverage_outcome(label)),
            patch.object(owui, "sync_legal_coverage", side_effect=interrupt),
        ):
            code, out, err = self.fixture.run_install(client_factory=factory)

        self.assertEqual((code, err), (1, ""), out)
        self.assertIn(f"coverage: refuse — interrupted; {label} is installed", out)
        self.assertIn(report.command("apply"), out)
        self.assertIn(report.command(f"corpus install {label}"), out)
        lines = out.splitlines()
        self.assertTrue(lines[-3].startswith("coverage: refuse — "), out)
        self.assertEqual(lines[-2:], [PROMOTION_SENTENCE, report.next_step(f"index promote {generation.gen_id}")])
        self.assertIsNone(self.host.model_records_holder)
        self.assertEqual(self.host.model_records_releases, 1)
        self._assert_released(self.host)

    def test_apply_and_install_serialize_the_coverage_reads_and_writes_in_both_orders(self) -> None:
        for install_first in (False, True):
            with self.subTest(install_first=install_first):
                self.fixture = self._new_fixture()
                self.host = self.fixture.host
                self._assert_coverage_writers(install_first)

    def _assert_coverage_writers(self, install_first: bool) -> None:
        (small, large), court_map = coverage_fixtures()
        checkout = self.fixture.checkout
        lockfile_dir = checkout / "corpus/lockfiles"
        shutil.rmtree(lockfile_dir)
        shutil.copytree(FIXTURES / "corpus/lockfiles", lockfile_dir)
        shutil.copy2(FIXTURES / "courts.yaml", checkout / "courts.yaml")
        self.host.record_rows[small.label] = record_row(small)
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
        install_command = report.command_name(f"corpus install {small.label}")
        writers: dict[str, Callable[[Callable[[float], None]], report.StageResult]] = {
            apply_command: lambda sleep: apply._apply_manifest_stage(
                self.host, RENDERED, context, sleep, factory, site_path=SITE_PATH, now=NOW,
            ),
            install_command: lambda sleep: install._coverage_stage(
                self.host, RENDERED, checkout, SITE_PATH, small.label, lambda: NOW, sleep, factory,
            ),
        }
        first, second = (install_command, apply_command) if install_first else (apply_command, install_command)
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
            writer = lock_holder().command
            trace.append(("release", writer))
            release(path)
            if writer == first:
                first_released.set()

        def read_under_lock(*args: Any, **kwargs: Any) -> coverage.CoverageOutcome | report.Problem:
            trace.append(("read", lock_holder().command))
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
            # The frontend reader's converge runs before the manifest; tests/test_stores.py holds it.
            patch.object(stores, "converge_owui_reader", return_value="frontend reader grants are current"),
            patch.object(stores, "converge_owui_owner_change", return_value="frontend owner change is current"),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first_run = pool.submit(writers[first], lambda _seconds: None)
            try:
                self.assertTrue(first_at_post.wait(10), "first writer did not reach the model push")
                if install_first:
                    self.host.manifest_text = replacement_text
                second_run = pool.submit(writers[second], wait_for_first)
                self.assertTrue(waiter_blocked.wait(10), "second writer did not wait for the lock")
                self.assertEqual(trace, [("read", first), ("push", first), ("wait", second)])
                self.host.record_rows[large.label] = record_row(large)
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

    def test_each_new_interrupt_reports_recovery_and_releases_the_lock(self) -> None:
        details = {
            "collections": "the verdicts stand", "generation": "the row stands",
            "cluster": "the clustering continues in the worker",
            "build": "the build continues in the worker", "counts": "the row stands",
            "dense": "the embed continues in the worker", "built": "the row stands",
            "treatment": "the generation's states are replaced whole by the next run",
            "report": "the report row may stand",
            "installed": "one transaction", "clean": "removed whole by the next run",
        }
        for stage, detail in details.items():
            with self.subTest(stage=stage):
                fixture = self._new_fixture()
                host: FakeHost = fixture.host
                label = fixture.labels[0]
                fault: contextlib.AbstractContextManager[object]
                if stage == "generation":
                    fault = _on_sql(host, "DO $generation$", _interrupt, after=True)
                elif stage == "built":
                    # The name reads cover cluster, lexical counts, dense completion, then built.
                    fault = _on_sql(host, "WHERE gen_id = :'v_name'", _interrupt, occurrence=4)
                elif stage == "installed":
                    fault = _on_sql(host, "DO $installed$", _interrupt)
                elif stage == "clean":
                    listdir = host.listdir

                    def interrupted_listing(
                        path: PathLike, root: Path = fixture.work,
                        listdir: Callable[[PathLike], list[str]] = listdir,
                    ) -> list[str]:
                        if Path(path) == root:
                            raise KeyboardInterrupt
                        return listdir(path)

                    fault = patch.object(host, "listdir", side_effect=interrupted_listing)
                else:
                    host.interrupt_phase = stage
                    fault = contextlib.nullcontext()
                with fault:
                    out = self._assert_refusal(fixture.run_install(), stage, detail)
                self.assertIn("interrupted;", out)
                self.assertEqual(host.record_rows[label]["state"], "installed" if stage == "clean" else "installing")
                if stage in {"cluster", "build", "dense"}:
                    self.assertIn("again to rejoin it", out)
                    self.assertTrue(host.deferred)
                if stage == "generation":
                    self.assertEqual(len(host.generations), 1)
                    self.assertEqual(host.deferred, [])
                if stage in {"built", "treatment", "report"}:
                    self.assertEqual(next(iter(host.generations.values())).state, "built")
                self.assertTrue((fixture.work / label).exists())
                self._assert_released(host)

    def test_install_imports_and_calls_no_promote_module_or_command(self) -> None:
        tree = ast.parse(Path(install.__file__).read_text())
        modules: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                modules.append(node.module or "")
                modules.extend(alias.name for alias in node.names)
        self.assertFalse(any(name.split(".")[-1] == "promote" for name in modules))
        code, out, err = self.fixture.run_install()
        self.assertEqual((code, err), (0, ""), out)
        name, = self.host.generations
        self.assertEqual(out.splitlines()[-3:], [NO_LEGAL_ROW, PROMOTION_SENTENCE, report.next_step(f"index promote {name}")])
        self.assertFalse(any("index promote" in " ".join(argv) for argv in self.host.calls))
