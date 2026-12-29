"""The matters check and repair through the ordered command and both command forms."""

import argparse
import contextlib
import io
import json
import subprocess
import unittest
from collections.abc import Mapping
from dataclasses import asdict
from unittest.mock import patch

from derivedstores_fake import matters_generation, matters_record_result
from forms_harness import command_form
from test_index_bindingcheck import DOC, KB, PAYLOAD, CensusHost
from test_index_matters import RENDERED, ROOT, SITE_PATH

from gideon.host import backuplock, report, stack, worker
from gideon.host.index import bindingcheck, build, levelcommand, matters
from gideon.host.render.compose import STORE_SERVICES
from gideon.host.render.systemd import MATTERS_LOCK_WAIT_SECONDS
from gideon.host.sysio import Command, PathLike

REPAIR_LOCKS = (backuplock.BACKUP_LOCK, backuplock.ENGINE_LOCK, backuplock.MATTERS_LOCK)


class LevelHost(CensusHost):
    def __init__(self) -> None:
        super().__init__()
        self.blocked = ""
        self.uid = 0
        self.waited = 0.0
        self.matters_busy = False
        self.health_exit = 0
        self.down = ""
        self.recorded = True
        self.finish_unbind = False
        profile = build.selected_profile(self, ROOT, SITE_PATH, levelcommand.COMMAND_PATH)
        assert not isinstance(profile, report.Problem) and profile.embedding_space is not None
        self.space = profile.embedding_space.id
        self.generation = matters_generation(self.space, "live")

    def geteuid(self) -> int:
        return self.uid

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        assert path == backuplock.LOCK_DIR

    def take_lock(self, path: PathLike, record: str) -> str | None:
        self.stores.events.append(f"take {path}")
        if path == backuplock.MATTERS_LOCK.path and self.matters_busy:
            return ""
        return "" if path == self.blocked else None

    def sleep(self, seconds: float) -> None:
        self.waited += seconds
        if self.blocked == backuplock.MATTERS_LOCK.path:
            return
        assert self.matters_busy
        self.stores.events.append("wait")
        self.matters_busy = False

    def release_lock(self, path: PathLike) -> None:
        self.stores.events.append(f"release {path}")

    def run(
        self, argv: Command, *, check: bool = False, input: str | None = None,
        cwd: PathLike | None = None, env: Mapping[str, str] | None = None,
        timeout: float | None = None, passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        if list(argv) == stack.compose_argv(RENDERED, "ps", "--all", "--format", "json"):
            self.stores.events.append("ps")
            return subprocess.CompletedProcess(list(argv), self.health_exit, json.dumps([
                {"Service": name, "State": "running", "Health": "unhealthy" if name == self.down else "healthy"}
                for name in STORE_SERVICES
            ]), "")
        if list(argv) == worker.psql_argv(RENDERED):
            assert input is not None and "SELECT" in input
            if "row_to_json(held)" in input:
                self.stores.events.append("hold")
                self.generation = matters_generation(self.space)
                return subprocess.CompletedProcess(list(argv), 0, json.dumps(asdict(self.generation)), "")
            if "public.index_generations" in input and (
                "LOCK TABLE" in input or worker.bind("v_name", self.generation.gen_id) not in input
            ):
                rows = {self.generation.gen_id: self.generation}
                reply = matters_record_result(argv, input, RENDERED, rows=rows, events=self.stores.events)
                assert reply is not None
                self.generation = rows[self.generation.gen_id]
                if self.kill_after == self.stores.events[-1]:
                    self.kill_after = None
                    raise KeyboardInterrupt
                return reply
            if self.stores.events[0] == "ps":
                assert not any(word in input.upper().split() for word in ("INSERT", "UPDATE", "DELETE", "LOCK"))
            if "public.index_generations" in input:
                assert worker.bind("v_name", self.generation.gen_id) in input
                self.stores.events.append("generation")
                stdout = json.dumps(asdict(self.generation)) if self.recorded else ""
                return subprocess.CompletedProcess(list(argv), 0, stdout, "")
        reply = super().run(argv, input=input)
        if self.finish_unbind and self.stores.events[-1] == "jobs":
            self.stores.points.clear()
        return reply


class LevelCommand(unittest.TestCase):
    def setUp(self) -> None:
        self.host = LevelHost()

    def invoke(self, expected: int, *, repair: bool = False) -> str:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = levelcommand.run_index_level(
                argparse.Namespace(repair=repair), host=self.host, rendered_dir=RENDERED, checkout=ROOT, site_path=SITE_PATH,
                sleep=self.host.sleep,
            )
        self.assertEqual(code, expected, (out.getvalue(), err.getvalue()))
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn(DOC, out.getvalue())
        if not repair:
            self.assertEqual(self.host.stores.writes, [])
            self.assertFalse(any(event.startswith("take ") for event in self.host.stores.events))
        return out.getvalue()

    def test_repair_waits_before_reads_and_releases_all_locks_after_the_ask(self) -> None:
        self.host.matters_busy = True
        self.host.rows_by_read["bindings"] = [[KB, DOC, "indexed", 1]]
        rows = self.invoke(0, repair=True).splitlines()
        self.assertEqual([line.split(" — ")[0] for line in rows], ["preconditions: ok", "hold: ok", "level: ok"])
        self.assertIn("building", rows[1])
        self.assertIn("made live", rows[2])
        events = self.host.stores.events
        self.assertEqual(events[:6], [
            *(f"take {lock.path}" for lock in REPAIR_LOCKS), "wait", f"take {backuplock.MATTERS_LOCK.path}", "ps",
        ])
        self.assertEqual(events[-4:], ["ask", *(f"release {lock.path}" for lock in reversed(REPAIR_LOCKS))])
        steps = ["hold", "bindings", "reopen", "record make live", "ask"]
        self.assertEqual([step for step in events if step in steps], steps)
        self.assertEqual(self.host.generation.state, "live")

    def test_repair_refuses_at_the_wait_bound_and_releases_engine_and_backup_before_reads(self) -> None:
        self.host.blocked = backuplock.MATTERS_LOCK.path
        output = self.invoke(1, repair=True)
        self.assertIn("preconditions: refuse", output)
        self.assertIn(report.command("index level --repair"), output)
        self.assertEqual(self.host.waited, MATTERS_LOCK_WAIT_SECONDS)
        self.assertEqual(self.host.stores.events[-2:], [f"release {lock.path}" for lock in reversed(REPAIR_LOCKS[:-1])])
        self.assertNotIn("ps", self.host.stores.events)

    def test_busy_lock_stops_before_reads_and_releases_only_our_locks(self) -> None:
        backup, engine = backuplock.BACKUP_LOCK.path, backuplock.ENGINE_LOCK.path
        for path in (backup, engine):
            self.host = LevelHost()
            self.host.blocked = path
            self.host.files.clear()
            output = self.invoke(1, repair=True)
            self.assertIn("preconditions: refuse", output)
            self.assertIn(report.command("index level --repair"), output)
            expected = [f"take {backup}"]
            if path == engine:
                expected.extend([f"take {engine}", f"release {backup}"])
            self.assertEqual(self.host.stores.events, expected)

    def test_absent_generation_names_apply_without_creating_it(self) -> None:
        self.host.recorded = False
        rows = self.invoke(0, repair=True).splitlines()
        self.assertIn(report.command("apply"), rows[1])
        self.assertIn("level: ok", rows[2])
        self.assertEqual(self.host.stores.events[len(REPAIR_LOCKS):-len(REPAIR_LOCKS)], ["ps", "generation"])

    def test_failed_check_leaves_building_and_retry_converges(self) -> None:
        for installed in (True, False):
            with command_form(installed):
                self.host = LevelHost()
                self.host.fail = "scroll"
                output = self.invoke(1, repair=True)
                self.assertIn("level: refuse", output)
                self.assertIn(report.command("index level --repair"), output)
                self.assertEqual(self.host.generation.state, "building")
                self.assertNotIn("ask", self.host.stores.events)
                self.assertNotIn("--repair --repair", output)
                self.host.fail = ""
                self.invoke(0, repair=True)
                self.assertEqual(self.host.stores.events.count("hold"), 1)
                self.assertEqual(self.host.generation.state, "live")

    def test_interrupt_after_promotion_restores_hold_before_unlocking(self) -> None:
        self.host.kill_after = "record make live"
        output = self.invoke(1, repair=True)
        self.assertIn("interrupted", output)
        self.assertIn("left building", output)
        self.assertIn(report.command("index level --repair"), output)
        self.assertEqual(self.host.generation.state, "building")
        self.assertEqual(self.host.stores.events[-4:], [
            "hold", *(f"release {lock.path}" for lock in reversed(REPAIR_LOCKS)),
        ])
        self.invoke(0, repair=True)

    def test_building_beside_another_live_generation_refuses_unchecked(self) -> None:
        self.host.generation = matters_generation(self.host.space)
        name = self.host.generation.gen_id
        filling = matters.EnsureResult(name, "filling")
        switched = matters.EnsureResult(name, "switched")
        for installed in (True, False):
            with command_form(installed), patch.object(matters, "ensure_generation", side_effect=[filling, switched]):
                output = self.invoke(1, repair=True)
                self.assertIn("level: refuse", output)
                self.assertIn("filling", output)
                self.assertIn(report.command(f"index promote {name}"), output)
                self.assertIn("switched", self.invoke(0, repair=True))

    def test_interrupted_census_refuses_at_read_with_the_retry(self) -> None:
        for installed in (True, False):
            with command_form(installed), patch.object(
                bindingcheck, "confirmed_read", side_effect=KeyboardInterrupt,
            ):
                output = self.invoke(1)
                self.assertIn("read: refuse", output)
                self.assertIn(f"{report.command('index level')} again", output)

    def test_live_agreement_checks_once_without_lock_or_write(self) -> None:
        self.host.rows_by_read["bindings"] = [[KB, DOC, "indexed", 1]]
        self.host.stores.points = self.host.stores.documents = [PAYLOAD]
        rows = self.invoke(0).splitlines()
        self.assertEqual([line.split(" — ")[0] for line in rows], [
            "preconditions: ok", "read: ok", "verdict: ok",
        ])
        self.assertIn(self.host.generation.gen_id, rows[1])
        self.assertIn("live", rows[1])
        self.assertIn("1 whole", rows[2])
        self.assertNotIn(KB, str(rows))
        self.assertEqual(self.host.stores.events[:2], ["ps", "generation"])
        self.assertEqual(self.host.stores.events.count("jobs"), 1)

    def test_no_record_passes_without_a_scan_and_building_is_scanned(self) -> None:
        for installed in (True, False):
            with command_form(installed):
                self.host = LevelHost()
                self.host.recorded = False
                rows = self.invoke(0).splitlines()
                self.assertEqual(len(rows), 3)
                self.assertIn(report.command("apply"), rows[1])
                self.assertIn("verdict: ok", rows[2])
                self.assertEqual(self.host.stores.events, ["ps", "generation"])

                self.host = LevelHost()
                self.host.generation = matters_generation(self.host.space)
                rows = self.invoke(0).splitlines()
                self.assertIn("building", rows[1])
                self.assertIn(report.command("apply"), rows[1])
                self.assertEqual(self.host.stores.events[-1], "jobs")

    def test_confirmed_difference_names_only_the_tenant_and_repair(self) -> None:
        for installed in (True, False):
            with self.subTest(installed=installed), command_form(installed):
                self.host = LevelHost()
                self.host.stores.points = [PAYLOAD]
                rows = self.invoke(1).splitlines()
                self.assertEqual(self.host.stores.events.count("jobs"), 2)
                self.assertTrue(rows[2].startswith("verdict: refuse"))
                self.assertIn("1 unbound", rows[2])
                self.assertIn(report.command("index level --repair"), rows[2])
                self.assertEqual([line for line in rows if KB in line], [rows[3]])
                self.assertIn(f"matter {KB}:", rows[3])
                self.assertIn("1 unbound", rows[3])

    def test_unbind_finished_between_scans_passes(self) -> None:
        self.host.stores.points = [PAYLOAD]
        self.host.finish_unbind = True
        output = self.invoke(0)
        self.assertIn("verdict: ok", output)
        self.assertIn("1 settled between reads", output)
        self.assertNotIn(KB, output)
        self.assertNotIn("--repair", output)
        self.assertEqual(self.host.stores.events.count("jobs"), 2)

    def test_non_root_refuses_before_preconditions(self) -> None:
        self.host.uid = 1000
        for installed in (True, False):
            out, err = io.StringIO(), io.StringIO()
            with command_form(installed), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                for repair in (False, True):
                    code = levelcommand.run_index_level(argparse.Namespace(repair=repair), host=self.host)
                    self.assertIn(report.root_fix("index level --repair" if repair else "index level"), err.getvalue())
                    self.assertEqual(code, 2)
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(self.host.stores.events, [])

    def test_profile_and_secrets_precede_service_checks(self) -> None:
        for path in self.host.files:
            with self.subTest(path=path):
                self.host = LevelHost()
                del self.host.files[path]
                output = self.invoke(1)
                self.assertIn("preconditions: refuse", output)
                self.assertIn(report.command("index level"), output)
                self.assertEqual(self.host.stores.events, [])

    def test_store_health_and_read_failures_stop_at_their_rows_with_retry(self) -> None:
        for installed in (True, False):
            for step in ("ps", "health", "scroll", "bindings"):
                with self.subTest(step=step, installed=installed), command_form(installed):
                    self.host = LevelHost()
                    if step == "ps":
                        self.host.health_exit = 127
                    elif step == "health":
                        self.host.down = STORE_SERVICES[-1]
                    else:
                        self.host.fail = step
                    rows = self.invoke(1).splitlines()
                    before = step in ("ps", "health")
                    self.assertEqual(len(rows), 1 if before else 2)
                    self.assertIn("preconditions: refuse" if before else "read: refuse", rows[-1])
                    self.assertIn(report.command("index level"), rows[-1])
                    if before:
                        self.assertEqual(self.host.stores.events, ["ps"])
                    else:
                        self.assertTrue(self.host.stores.events[-1].endswith(step))
