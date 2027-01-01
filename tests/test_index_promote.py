"""Promotion refusals, commit ordering, and recovery over a stateful fake host."""

import argparse
import ast
import contextlib
import copy
import io
import json
import os
import subprocess
import unittest
from collections.abc import Callable, Mapping
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from unittest.mock import patch
from uuid import UUID

import test_owui
from derivedstores_fake import LayoutStores, empty_store_secrets, matters_generation
from forms_harness import assert_logs_fix, command_form
from test_corpus_install import HOLDINGS, NOW, ROOT, SITE_PATH
from test_derivedstores import os_reply, q_reply
from test_engine_verify import models_text
from test_index_bindingcheck import DOC, KB, OTHER, PAYLOAD, CensusHost
from test_index_inventory import FakeHost as InventoryHost
from test_index_inventory import run_report
from test_index_matters import ROOT as MATTERS_ROOT
from test_index_matters import SITE_PATH as MATTERS_SITE
from test_index_record import LABEL, NAME, RENDERED, SPACE, row_for
from test_index_report import report_for
from test_index_treatment import treatment_for

from gideon.host import (
    backuplock,
    backupset,
    derivedstores,
    models,
    report,
    secrets,
    stack,
    worker,
)
from gideon.host.corpus import coverage
from gideon.host.index import (
    bindingcheck,
    build,
    buildreport,
    generations,
    guards,
    inventory,
    lexical,
    matters,
    promote,
    record,
    sample,
)
from gideon.host.render.ci import CI_ROOT, CI_SECRETS_DIR, CI_STACK, PRODUCTION_STACK
from gideon.host.render.opensearch import (
    OPENSEARCH_PASSWORD_SECRET_NAME,
    OPENSEARCH_SERVICE_NAME,
)
from gideon.host.render.qdrant import QDRANT_SECRET_NAME, QDRANT_SERVICE_NAME
from gideon.host.render.worker import (
    CLUSTER_BUDGET_SECONDS,
    DENSE_LOCK_PREFIX,
    DUPES_LOCK_PREFIX,
    FILL_TASK,
)
from gideon.host.report import StageResult
from gideon.host.sysio import Command, PathLike, RealHost

CHECKOUT = Path("/fictitious-promote-checkout")
OLD = generations.generation_name("caselaw", "corpus-2099-01-01", SPACE)
STAGES = ("preconditions", "candidate", "aliases", "memory", "gates", "flip", "lexical", "dense", "coverage", "next")
MANIFEST = str(Path(RENDERED) / "open-webui/manifest.yaml")


@runtime_checkable
class _NoProductHost(Protocol):
    """A byte-reading host no fake implements."""

    def fictitious_read_bytes(self) -> bytes: ...


def built_row(name: str) -> record.GenerationRow:
    row = row_for()
    return replace(
        row, gen_id=name, state="built", dense_built_at=row.lexical_built_at,
        built_at=row.lexical_built_at, clustered_at=row.lexical_built_at,
        counts={**row.counts, "lexical_bytes": row.bytes, "dense_bytes": 2048},
        bytes=row.bytes + 2048,
    )


class FakeHost(RealHost):
    """Record, queue, store, credential, and lock state without external I/O."""

    def __init__(self, *, sibling: bool = False) -> None:
        super().__init__()
        self.directory = CI_ROOT if sibling else RENDERED
        self.name = sample.sample_name(NAME) if sibling else NAME
        self.old = sample.sample_name(OLD) if sibling else OLD
        candidate = built_row(self.name)
        self.rows = {
            self.name: candidate,
            self.old: replace(built_row(self.old), state="live", promoted_at=NOW.isoformat()),
        }
        self.build_report: buildreport.BuildReport | None = replace(
            report_for(), gen_id=self.name,
            gates={"cluster": buildreport.ClusterGate(3, CLUSTER_BUDGET_SECONDS, False, True)},
            treatment=treatment_for(),
        )
        self.targets: dict[str, tuple[str, ...]] = {"lexical": (self.old,), "dense": (self.old,)}
        self.jobs: dict[str, tuple[int, str]] = {}
        self.points: dict[str, int | None] = {self.name: 11, self.old: 7}
        self.room = {"reserved_chunks": 0, "release_count": 0, "holds": []}
        self.site_text = (ROOT / "config/site.example.yaml").read_text() + "\nhardware_profile: 1x1v-1d\n"
        self.model_text = models_text()
        self.manifest_text = "models: []\n"
        self.stores: LayoutStores | None = None
        self.sibling_job: tuple[int, str] | None = None
        self.euid = 0
        self.files = dict(empty_store_secrets())
        self.files[str(Path(self.directory) / "compose.yaml")] = "fictitious compose"
        for secret_name in (QDRANT_SECRET_NAME, OPENSEARCH_PASSWORD_SECRET_NAME):
            self.files[str(Path(CI_SECRETS_DIR) / secret_name)] = f"fictitious-ci-{secret_name}\n"
        self.reads: list[str] = []
        self.locks: dict[str, str] = {}
        self.reseed_entries: list[str] = []
        self.reseed_locks: list[set[str]] = []
        self.lock_paths: list[str] = []
        self.releases: list[str] = []
        self.lock_error = False
        self.calls: list[tuple[list[str], str | None]] = []
        self.events: list[str] = []
        self.requests: list[tuple[str, str, str, Any]] = []
        self.failures: dict[str, int] = {}
        self.interrupts: set[str] = set()

    def geteuid(self) -> int:
        return self.euid

    def exists(self, path: PathLike) -> bool:
        return os.fspath(path) in self.files

    def listdir(self, path: PathLike) -> list[str]:
        assert Path(path) == derivedstores.OPENSEARCH_RESEED_ASIDE.parent
        self.reseed_locks.append(set(self.locks))
        return list(self.reseed_entries)

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        key = os.fspath(path)
        if key == SITE_PATH:
            return self.site_text
        if key == str(CHECKOUT / "models.lock"):
            return self.model_text
        self.reads.append(key)
        if key == MANIFEST:
            return self.manifest_text
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        assert os.fspath(path) == backuplock.LOCK_DIR
        if self.lock_error:
            raise OSError("fictitious lock directory inaccessible")

    def take_lock(self, path: PathLike, text: str) -> str | None:
        key = os.fspath(path)
        self.lock_paths.append(key)
        if key in self.locks:
            return self.locks[key]
        self.locks[key] = text
        return None

    def release_lock(self, path: PathLike) -> None:
        key = os.fspath(path)
        self.releases.append(key)
        del self.locks[key]

    @staticmethod
    def bound(sql: str, name: str) -> str:
        prefix = f"\\set {name} '"
        return next(line[len(prefix):-1] for line in sql.splitlines() if line.startswith(prefix))

    def event(self, name: str) -> int:
        self.events.append(name)
        if name in self.interrupts:
            raise KeyboardInterrupt
        return self.failures.get(name, 0)

    def run(
        self, argv: Command, *, check: bool = False, input: str | None = None,
        cwd: PathLike | None = None, env: Mapping[str, str] | None = None,
        timeout: float | None = None, passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        assert env is None and input is not None
        command = list(argv)
        self.calls.append((command, input))
        if command == worker.psql_argv(self.directory):
            return self.psql(command, input)
        if self.stores is not None:
            reply = self.stores.result(command, input, self.directory, files=self.files)
            assert reply is not None
            return reply
        if command == stack.exec_argv(self.directory, OPENSEARCH_SERVICE_NAME, "curl", "-s", "-S", "-K", "-"):
            config = dict(line.split(" = ", 1) for line in input.splitlines())
            method = json.loads(config["request"])
            path = json.loads(config["url"]).split("9200", 1)[1]
            body = json.loads(json.loads(config["data"])) if "data" in config else None
            return self.store(command, "lexical", method, path, body)
        prefix = stack.exec_argv(self.directory, QDRANT_SERVICE_NAME)
        if command[:len(prefix)] == prefix:
            assert command[len(prefix):len(prefix) + 2] == ["bash", "-c"]
            head, _, payload = input.partition("\r\n\r\n")
            method, path, _ = head.split("\r\n", 1)[0].split()
            return self.store(command, "dense", method, path, json.loads(payload) if payload else None)
        raise AssertionError(f"unexpected child: {command}")

    def psql(self, argv: list[str], sql: str) -> subprocess.CompletedProcess[str]:
        data: object
        if "binding_switch_asks" in sql:
            event = "switch ask"
            data = 0
        elif "WHERE queue_name = :'v_queue'" in sql:
            event = "sibling-job"
            job = self.sibling_job
            data = job[0] if job is not None and job[1] in {"todo", "doing"} else ""
        elif "FROM procrastinate_jobs" in sql:
            lock = self.bound(sql, "v_lock")
            event = f"job:{lock}"
            job = self.jobs.get(lock)
            data = job[0] if job is not None and job[1] in {"todo", "doing"} else ""
        elif "FROM public.search_room" in sql:
            event = "room"
            data = self.room
        elif "WITH holdings AS (" in sql:
            event = "holdings"
            data = HOLDINGS
        elif "ORDER BY collection, created_at, gen_id" in sql:
            code = self.event("resident-record")
            return subprocess.CompletedProcess(argv, code, "\n".join(json.dumps(asdict(row)) for row in self.rows.values()), "")
        elif "row_to_json(generation)" in sql:
            event = "candidate"
            row = self.rows.get(self.bound(sql, "v_name"))
            data = asdict(row) if row is not None else None
        elif "FROM public.build_reports" in sql:
            event = "report"
            data = self.build_report.to_json() if self.build_report is not None else None
        elif "json_agg(promoted" in sql:
            event = "promoted"
            data = [asdict(record.PromotedRow(row.gen_id, row.collection, row.bytes))
                    for row in self.rows.values() if row.state == "live"]
        elif "DO $promotion$" in sql:
            code = self.event("flip")
            if code:
                return subprocess.CompletedProcess(argv, code, "", "fictitious database diagnostic")
            payload = json.loads(self.bound(sql, "v_payload"))
            candidate = self.rows.get(payload["name"])
            if candidate is None or candidate.state != "built":
                return subprocess.CompletedProcess(argv, 3, "", f"ERROR: {record._NOT_BUILT}")
            retired = tuple(sorted(row.gen_id for row in self.rows.values()
                                   if row.collection == payload["collection"] and row.state == "live"))
            for name in retired:
                self.rows[name] = replace(self.rows[name], state="retired", retired_at=NOW.isoformat())
            self.rows[candidate.gen_id] = replace(candidate, state="live", promoted_at=NOW.isoformat())
            return subprocess.CompletedProcess(argv, 0, json.dumps({"retired": retired, "promoted_at": NOW.isoformat()}), "")
        else:
            raise AssertionError("unexpected database statement")
        code = self.event(event)
        stdout = str(data) if event.startswith("job:") or event == "sibling-job" else "" if data is None else json.dumps(data)
        return subprocess.CompletedProcess(argv, code, stdout, "fictitious database diagnostic" if code else "")

    def store(self, argv: list[str], store: str, method: str, path: str, body: Any) -> subprocess.CompletedProcess[str]:
        data: object
        self.requests.append((store, method, path, body))
        if store == "dense" and (path == "/collections" or path.endswith("/points/count")):
            code = self.event("dense-list" if method == "GET" else f"dense-count:{path.split('/')[2]}")
            if code:
                return subprocess.CompletedProcess(argv, code, "", "fictitious store diagnostic")
            if path == "/collections":
                assert method == "GET" and body is None
                data = {"result": {"collections": [{"name": name} for name in self.points]}}
                return subprocess.CompletedProcess(argv, 0, q_reply(data), "")
            assert method == "POST" and body == {"exact": True}
            count = self.points[path.split('/')[2]]
            data = {"result": {"count": count}} if count is not None else {"status": {"error": "fictitious absent collection"}}
            return subprocess.CompletedProcess(argv, 0, q_reply(data, 200 if count is not None else 404), "")
        code = self.event(f"{store}-{'read' if method == 'GET' else 'write'}")
        if code:
            return subprocess.CompletedProcess(argv, code, "", "fictitious store diagnostic")
        if method == "GET":
            if store == "lexical":
                assert path == "/_alias/caselaw"
                data = {name: {"aliases": {"caselaw": {}}} for name in self.targets[store]}
                return subprocess.CompletedProcess(argv, 0, os_reply(data, 200 if data else 404), "")
            assert path == "/aliases"
            data = {"result": {"aliases": [
                {"alias_name": "caselaw", "collection_name": name} for name in self.targets[store]
            ]}}
            return subprocess.CompletedProcess(argv, 0, q_reply(data), "")
        assert method == "POST"
        if store == "lexical":
            assert path == "/_aliases"
            targets = list(self.targets[store])
            for action in body["actions"]:
                if "remove" in action:
                    assert action["remove"]["alias"] == "caselaw"
                    targets.remove(action["remove"]["index"])
                else:
                    assert action["add"]["alias"] == "caselaw"
                    targets.append(action["add"]["index"])
            self.targets[store] = tuple(targets)
            return subprocess.CompletedProcess(argv, 0, os_reply({"acknowledged": True}), "")
        assert path == "/collections/aliases"
        for action in body["actions"]:
            if "delete_alias" in action:
                assert action["delete_alias"]["alias_name"] == "caselaw"
                self.targets[store] = ()
            else:
                assert action["create_alias"]["alias_name"] == "caselaw"
                self.targets[store] = (action["create_alias"]["collection_name"],)
        return subprocess.CompletedProcess(argv, 0, q_reply({"result": True}), "")


class SwitchHost(CensusHost):
    """Keep the promotion marks and the document's queue beside the matters stores."""

    def __init__(self) -> None:
        super().__init__()
        profile = build.selected_profile(self, MATTERS_ROOT, MATTERS_SITE, promote.COMMAND_PATH)
        assert not isinstance(profile, report.Problem) and profile.embedding_space is not None
        self.space = profile.embedding_space.id
        self.dimensions = profile.embedding_space.dimensions
        self.ceiling = profile.chunk_guards.serving_ceiling_chunks
        self.name = matters.generation_name(self.space)
        self.rows[self.name] = matters_generation(self.space, "built")
        self.marks: set[tuple[str, str]] = set()
        self.switch_requests: list[str] = []
        self.jobs: list[tuple[str, str]] = []
        self.pending = (KB, DOC)
        self.rows_by_read["bindings"] = [[KB, DOC, "pending", 1]]
        self.locks: list[str] = []
        self.claims: list[str] = []
        self.history: list[tuple[str, tuple[str, ...]]] = []
        self.held: set[str] = set()
        self.block_flip = ""
        self.unreadable_lock: str | None = None
        self.fail_late_page = False
        self.manual = True
        self.files[backuplock.LOCK_TABLE] = ""
        self.promoted_at = "2099-03-01T08:30:00.000001+00:00"

    def geteuid(self) -> int:
        return 0

    def stat(self, path: PathLike) -> os.stat_result:
        if os.fspath(path) not in self.held:
            raise FileNotFoundError(path)
        return os.stat_result((0, 31, os.makedev(1, 2), 1, 0, 0, 0, 0, 0, 0))

    def occupy(self, lock: backuplock.Lock) -> None:
        text = backuplock.Record("fixture build", os.getpid() + 1, NOW).to_json()
        self.held.add(lock.path)
        self.files[lock.path] = text
        info = self.stat(lock.path)
        identity = f"{os.major(info.st_dev):x}:{os.minor(info.st_dev):x}:{info.st_ino}"
        self.files[backuplock.LOCK_TABLE] = f"1: FLOCK ADVISORY WRITE {os.getpid() + 1} {identity} 0 EOF\n"

    def listdir(self, path: PathLike) -> list[str]:
        if self.block_flip == "reseed" and backuplock.CORPUS_LOCK.path in self.locks:
            return [derivedstores.OPENSEARCH_RESEED_ASIDE.name]
        return []

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        assert path == backuplock.LOCK_DIR

    def take_lock(self, path: PathLike, text: str) -> str | None:
        self.claims.append(os.fspath(path))
        if path == self.unreadable_lock or (path == backuplock.CORPUS_LOCK.path and self.block_flip == "unreadable"):
            raise PermissionError(path)
        if os.fspath(path) in self.held:
            return self.files[os.fspath(path)]
        self.locks.append(os.fspath(path))
        return None

    def release_lock(self, path: PathLike) -> None:
        self.locks.remove(os.fspath(path))

    def run(
        self, argv: Command, *, check: bool = False, input: str | None = None,
        cwd: PathLike | None = None, env: Mapping[str, str] | None = None,
        timeout: float | None = None, passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        assert input is not None
        if self.manual:
            assert self.locks == [backuplock.CORPUS_LOCK.path, backuplock.BACKUP_LOCK.path, backuplock.MATTERS_LOCK.path]
        self.history.append((input, tuple(self.locks)))
        if list(argv) == worker.psql_argv(RENDERED):
            if "SELECT to_json(EXISTS" in input and "binding_switch_asks" in input:
                live = self.rows[self.name]
                key = self.name, live.promoted_at
                recorded = live.state == "live" and key in self.marks
                self.stores.events.append("ask read")
                return subprocess.CompletedProcess(list(argv), 0, json.dumps(recorded), "")
            if "binding_switch_asks" in input:
                self.switch_requests.append(input)
                live = self.rows[self.name]
                assert live.state == "live" and live.promoted_at is not None
                assert worker.bind("v_name", self.name) in input
                assert "ON CONFLICT (gen_id, promoted_at) DO NOTHING" in input
                key = self.name, live.promoted_at
                if key in self.marks:
                    return subprocess.CompletedProcess(list(argv), 0, "null", "")
                self.marks.add(key)
                self.jobs.append(self.pending)
                self.stores.events.append("switch ask")
                return subprocess.CompletedProcess(list(argv), 0, "1", "")
            if (
                "row_to_json(generation) FROM public.index_generations" in input
                and "WHERE gen_id =" in input and "LOCK TABLE" not in input
            ):
                assert worker.bind("v_name", self.name) in input
                self.stores.events.append("candidate")
                return subprocess.CompletedProcess(list(argv), 0, json.dumps(asdict(self.rows[self.name])), "")
        try:
            reply = super().run(argv, input=input)
            if self.block_flip == "held" and self.stores.events[-1] == "record fill":
                self.occupy(backuplock.CORPUS_LOCK)
            if self.fail_late_page and "/points/scroll " in input and '"offset"' in input:
                reply.returncode = 3
            return reply
        finally:
            if "promotion_outcome" in input and self.rows[self.name].state == "live":
                self.rows[self.name] = replace(self.rows[self.name], promoted_at=self.promoted_at)


class SwitchCase(unittest.TestCase):
    """Run the release's promotion against the same record over successive checks."""

    def setUp(self) -> None:
        previous = secrets.current_directory()
        self.addCleanup(secrets.select_directory, previous)
        self.host = SwitchHost()
        self.addCleanup(self.assertEqual, self.host.locks, [])

    def invoke(self, expected: int, *, unattended: bool = False) -> str:
        self.host.manual = not unattended
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = promote.run_index_promote(
                argparse.Namespace(gen=self.host.name, stack=None, unattended=unattended), host=self.host, rendered_dir=RENDERED,
                checkout=MATTERS_ROOT, site_path=MATTERS_SITE, run_gates=self.fail, client_factory=self.fail,
            )
        self.assertEqual((code, err.getvalue()), (expected, ""), out.getvalue())
        self.assertNotIn("gates:", out.getvalue())
        self.assertNotIn("coverage:", out.getvalue())
        self.assertFalse(self.host.locks)
        return out.getvalue()


class Unattended(SwitchCase):
    """Each firing reads the persisted result of the preceding switch attempt."""

    def setUp(self) -> None:
        super().setUp()
        self.name = self.host.name
        self.host.rows_by_read["bindings"].append([KB, OTHER, "indexed", 1])
        point = {**PAYLOAD, "doc_id": OTHER}
        self.host.stores.points = [point]
        self.host.stores.documents = [point]
        self.host.stores.indices[self.name] = matters.INDEX_BODY
        body = matters.collection_body(self.host.dimensions)
        self.host.stores.collections[self.name] = {
            "config": {"params": {"vectors": body.pop("vectors")}, **body},
            "payload_schema": {
                field: {"data_type": schema} if isinstance(schema, str) else {"data_type": schema["type"], "params": schema}
                for field, schema in matters.PAYLOAD_INDEXES.items()
            },
        }

    def fire(self, expected: int = 0) -> str:
        self.host.history.clear()
        self.host.claims.clear()
        self.host.stores.events.clear()
        self.host.stores.writes.clear()
        output = self.invoke(expected, unattended=True)
        self.assertNotIn(backuplock.BACKUP_LOCK.path, self.host.claims)
        self.assertTrue(all(backuplock.BACKUP_LOCK.path not in locks for _, locks in self.host.history))
        return output

    def assert_wait(self, phrase: str) -> None:
        output = self.fire()
        self.assertEqual(len(output.splitlines()), 1, output)
        self.assertIn(phrase, output)
        self.assertFalse(any(event.endswith(("/scroll", "/_search")) for event in self.host.stores.events))
        self.assertFalse(self.host.jobs)

    def assert_candidate(self) -> None:
        self.assertIn(self.host.rows[self.name].state, ("building", "built"))
        self.assertFalse(any(self.host.stores.aliases.values()))
        self.assertFalse(self.host.jobs)
        self.assertFalse(self.host.marks)

    def assert_read_only(self) -> None:
        for sql, _ in self.host.history:
            self.assertNotRegex(sql, r"(?i)\b(INSERT|UPDATE|DELETE|binding_ask|binding_fill|binding_reopen)\b")
        self.assertFalse(self.host.stores.writes)
        self.assertFalse(self.host.fills)

    def test_filled_switch_holds_matters_throughout_and_adds_corpus_from_the_guard_through_the_ask(self) -> None:
        self.assertIn("switched", self.fire())
        self.assertEqual(self.host.rows[self.name].state, "live")
        self.assertEqual(self.host.rows[self.name].counts["fill_begun"], 0)
        for store in (OPENSEARCH_SERVICE_NAME, QDRANT_SERVICE_NAME):
            self.assertEqual(self.host.stores.aliases[store]["matters"], (self.name,))
        self.assertEqual(self.host.marks, {(self.name, self.host.promoted_at)})
        self.assertEqual(self.host.jobs, [self.host.pending])
        self.assertEqual(self.host.claims, [backuplock.MATTERS_LOCK.path, backuplock.CORPUS_LOCK.path])
        calls = self.host.history
        self.assertIn("FROM public.index_generations", calls[0][0])
        self.assertEqual(calls[0][1], ())
        self.assertIn("WHERE gen_id =", calls[1][0])
        figures = next(i for i, (request, _) in enumerate(calls) if "fill_checked_at" in request)
        self.assertIn("FROM public.index_generations", calls[figures + 1][0])
        self.assertIn("binding_switch_asks", calls[-1][0])
        for request, locks in calls[1:figures + 1]:
            self.assertEqual(locks, (backuplock.MATTERS_LOCK.path,), request)
        for request, locks in calls[figures + 1:]:
            self.assertEqual(locks, (backuplock.MATTERS_LOCK.path, backuplock.CORPUS_LOCK.path), request)

    def test_running_matters_check_makes_the_timer_wait_once_before_the_candidate_read(self) -> None:
        self.host.occupy(backuplock.MATTERS_LOCK)
        self.assert_wait("matters lock held by fixture build")
        self.assertEqual(self.host.claims, [backuplock.MATTERS_LOCK.path])
        self.assertEqual(self.host.stores.events, ["record read"])
        self.assert_read_only()
        self.assert_candidate()

    def test_matters_holder_with_an_unwritten_record_is_a_wait_before_the_candidate(self) -> None:
        self.host.occupy(backuplock.MATTERS_LOCK)
        self.host.files[backuplock.MATTERS_LOCK.path] = "fictitious unreadable record"
        out = self.fire(0)
        self.assertEqual(len(out.splitlines()), 1, out)
        self.assertIn("matters lock held by another gideon command", out)
        self.assertEqual(self.host.claims, [backuplock.MATTERS_LOCK.path])
        self.assertEqual(self.host.stores.events, ["record read"])

    def test_inaccessible_matters_lock_refuses_the_timer_before_the_candidate_read(self) -> None:
        self.host.unreadable_lock = backuplock.MATTERS_LOCK.path
        out = self.fire(1)
        self.assertEqual(len(out.splitlines()), 1, out)
        self.assertIn("preconditions: refuse", out)
        self.assertIn("Repair access to the matters lock", out)
        self.assertEqual(self.host.claims, [backuplock.MATTERS_LOCK.path])
        self.assertEqual(self.host.stores.events, ["record read"])
        self.assert_read_only()
        self.assert_candidate()

    def test_live_aliases_and_the_current_ask_are_a_single_read_only_row(self) -> None:
        self.host.rows[self.name] = matters_generation(self.host.space, "live")
        live = self.host.rows[self.name]
        assert live.promoted_at is not None
        self.host.marks.add((self.name, live.promoted_at))
        for store in (OPENSEARCH_SERVICE_NAME, QDRANT_SERVICE_NAME):
            self.host.stores.aliases[store] = {"matters": (self.name,)}
        self.assert_wait("nothing owed")
        self.assertEqual(self.host.claims, [])
        self.assert_read_only()
        self.assertFalse(self.host.jobs)
        self.assertEqual(self.host.stores.events, [
            "record read", f"{OPENSEARCH_SERVICE_NAME} GET /_alias/matters",
            f"{QDRANT_SERVICE_NAME} GET /aliases", "ask read",
        ])

    def test_live_alias_drift_and_an_older_ask_converge_under_the_corpus_claim(self) -> None:
        self.host.rows[self.name] = replace(matters_generation(self.host.space, "live"), promoted_at=self.host.promoted_at)
        self.host.marks.add((self.name, "2099-01-01T00:00:00+00:00"))
        for store in (OPENSEARCH_SERVICE_NAME, QDRANT_SERVICE_NAME):
            self.host.stores.aliases[store] = {"matters": (self.name,)}
        self.assertIn("live", self.fire())
        self.assertEqual(self.host.claims, [backuplock.MATTERS_LOCK.path, backuplock.CORPUS_LOCK.path])
        self.assertIn((self.name, self.host.promoted_at), self.host.marks)
        self.assertEqual(self.host.jobs, [self.host.pending])
        self.assertFalse(self.host.stores.writes)
        self.host.jobs.clear()
        self.host.stores.aliases[QDRANT_SERVICE_NAME].clear()
        self.fire()
        self.assertEqual(self.host.claims, [backuplock.MATTERS_LOCK.path, backuplock.CORPUS_LOCK.path])
        self.assertEqual(self.host.stores.aliases[QDRANT_SERVICE_NAME]["matters"], (self.name,))
        self.assertFalse(self.host.jobs)
        for sql, locks in self.host.history:
            if "POST /collections/aliases" in sql or "INSERT INTO public.binding_switch_asks" in sql:
                self.assertEqual(locks, (backuplock.MATTERS_LOCK.path, backuplock.CORPUS_LOCK.path))

    def test_restore_and_first_install_wait_for_apply_and_a_person_can_finish_them(self) -> None:
        marker = backupset.UNCHECKED_MATTERS_MARKER
        self.host.rows_by_read["bindings"] = []
        self.host.stores.points.clear()
        self.host.stores.documents.clear()
        for state, marked in (("live", True), ("building", True), ("building", False)):
            with self.subTest(state=state, marked=marked):
                row = matters_generation(self.host.space, state)
                self.host.rows[self.name] = row
                self.host.stores.aliases.clear()
                self.host.files.pop(str(marker), None)
                if marked:
                    self.host.files[str(marker)] = "restore\n"
                files = self.host.files.copy()
                self.assert_wait("apply")
                self.assertEqual(self.host.files, files)
                self.assertEqual(self.host.exists(marker), marked)
                self.assertEqual(self.host.rows[self.name], row)
                self.assertTrue(set(self.host.stores.events) <= {"record read", "candidate"}, self.host.stores.events)
                self.assert_read_only()
                self.assertIn("made live", self.invoke(0))
                self.assertFalse(self.host.exists(marker))
                self.assertEqual(self.host.rows[self.name].state, "live")
                self.assertIn("record make live", self.host.stores.events)
                self.assertIn("ask", self.host.stores.events)
                for store in (OPENSEARCH_SERVICE_NAME, QDRANT_SERVICE_NAME):
                    self.assertEqual(self.host.stores.aliases[store]["matters"], (self.name,))

    def test_outstanding_bindings_and_an_earlier_corpus_holder_wait_before_scrolling(self) -> None:
        self.host.rows_by_read["outstanding"] = [2]
        self.assert_wait("2 binding jobs outstanding")
        self.assert_read_only()
        self.assert_candidate()
        self.host.rows_by_read["outstanding"] = [0]
        self.host.occupy(backuplock.CORPUS_LOCK)
        self.assert_wait("corpus lock held by fixture build")
        self.assertEqual(self.host.claims, [backuplock.MATTERS_LOCK.path])
        self.assert_read_only()
        self.assert_candidate()

    def test_restore_from_before_the_release_row_waits_for_apply(self) -> None:
        marker = backupset.UNCHECKED_MATTERS_MARKER
        del self.host.rows[self.name]
        self.host.files[str(marker)] = "restore\n"
        self.assert_wait("apply")
        self.assertTrue(self.host.exists(marker))
        self.assertNotIn(self.name, self.host.rows)
        self.assert_read_only()

    def test_outstanding_bindings_wait_without_reading_an_unreachable_store(self) -> None:
        self.host.rows_by_read["outstanding"] = [2]
        self.host.fail_event = f"{QDRANT_SERVICE_NAME} GET /collections/{self.name}"
        self.assert_wait("2 binding jobs outstanding")
        stores = (OPENSEARCH_SERVICE_NAME, QDRANT_SERVICE_NAME)
        self.assertFalse(any(event.startswith(stores) for event in self.host.stores.events), self.host.stores.events)
        self.assertNotIn("fill_begun", self.host.rows[self.name].counts)
        self.assert_read_only()

    def test_outstanding_query_failure_refuses_before_counting_or_scanning(self) -> None:
        self.host.fail = "outstanding"
        out = self.fire(1)
        self.assertIn("binding read failed", out)
        self.assertIn("Fix:", out)
        self.assertEqual(self.host.claims, [backuplock.MATTERS_LOCK.path])
        self.assertIn("outstanding", self.host.stores.events)
        self.assertFalse(any(event.endswith("/scroll") for event in self.host.stores.events))
        self.assert_read_only()
        self.assert_candidate()

    def test_short_wait_clears_the_count_after_a_guard_read_error(self) -> None:
        self.host.fail_event = "room read"
        self.fire(1)
        self.assertEqual(self.host.rows[self.name].counts["fill_begun"], 1)
        self.host.fail_event = None
        self.host.rows_by_read["bindings"] = [[KB, DOC, "indexed", 1]]
        self.host.stores.points.clear()
        self.host.stores.documents.clear()
        self.assertIn("1 fills asked", self.fire())
        self.assertEqual(self.host.rows[self.name].counts["fill_begun"], 0)
        self.assert_candidate()

    def test_corpus_holder_at_the_switch_waits_and_a_lost_lock_or_reseed_refuses(self) -> None:
        for fault, code, phrase in (
            ("held", 0, "corpus lock held by fixture build"), ("unreadable", 1, "corpus lock"),
            ("reseed", 1, "unfinished OpenSearch reseed"),
        ):
            with self.subTest(fault=fault):
                previous = self.host.rows[self.name].counts.get("fill_begun", 0)
                self.host.block_flip = fault
                out = self.fire(code)
                self.assertIn(phrase, out)
                if code:
                    self.assertIn("Fix:", out)
                else:
                    self.assertEqual(len(out.splitlines()), 1)
                self.assertEqual(self.host.claims, [backuplock.MATTERS_LOCK.path, backuplock.CORPUS_LOCK.path])
                self.assertEqual(self.host.rows[self.name].counts["fill_begun"], previous + 1 if code else 0)
                self.assertIn("record fill", self.host.stores.events)
                self.assertNotIn("room read", self.host.stores.events)
                self.assert_candidate()
                self.host.held.clear()
                self.host.files[backuplock.LOCK_TABLE] = ""

    def assert_recorded(self, reason: str, check: str) -> None:
        row = self.host.rows[self.name]
        output = self.fire(1)
        self.assertEqual(len(output.splitlines()), 1, output)
        self.assertIn(f"fill: {reason}", output)
        self.assertIn(report.command(check), output)
        self.assertIn(report.command(f"index promote {self.name}"), output)
        self.assertNotIn("--unattended", output)
        if "fill_checked_at" in row.counts:
            self.assertIn("checked 1970-01-01T00:00:42+00:00", output)
        else:
            self.assertIn("no completed check", output)
        self.assertTrue(set(self.host.stores.events) <= {"record read", "candidate"}, self.host.stores.events)
        self.assertIn("candidate", self.host.stores.events)
        self.assert_read_only()
        self.assert_candidate()
        self.assertEqual(self.host.rows[self.name], row)

    def test_failed_fill_stays_unasked_until_a_person_records_a_new_ask(self) -> None:
        self.host.rows_by_read["bindings"] = [[KB, DOC, "indexed", 1]]
        self.host.rows_by_read["jobs"] = [[KB, DOC, FILL_TASK, "failed"]]
        self.host.stores.points.clear()
        self.host.stores.documents.clear()
        out = self.fire(1)
        self.assertIn("fill failed", out)
        self.assertIn("1 fills failed", out)
        self.assertIn("logs gideon-worker", out)
        self.assertFalse(self.host.fills)
        self.assertFalse(any("binding_fill(" in sql for sql in self.host.statements))
        self.assertEqual(self.host.rows[self.name].counts["fill_failed"], 1)
        self.assert_recorded("fill failed", "logs gideon-worker")
        self.assertIn("1 fills asked", self.invoke(1))
        self.assertEqual(self.host.fills, [[PAYLOAD]])
        counts = self.host.rows[self.name].counts
        self.assertEqual((counts["fill_failed"], counts["fill_asked"]), (0, 1))
        self.host.rows_by_read["jobs"] = []
        self.host.stores.points = [PAYLOAD]
        self.host.stores.documents = [PAYLOAD]
        self.assertIn("switched", self.fire())
        self.assertEqual(len(self.host.fills), 1)

    def test_serving_guard_refuses_the_whole_candidate_until_a_person_checks_room(self) -> None:
        self.host.reserved = self.host.ceiling + 1
        out = self.fire(1)
        self.assertIn("room refused", out)
        self.assertIn("serving ceiling", out)
        self.assertIn("record fill", self.host.stores.events)
        self.assertEqual(self.host.rows[self.name].counts["fill_room_refused"], 1)
        self.host.reserved = 0
        self.assert_recorded("room refused", f"index report {self.name}")

    def test_build_admission_refusal_is_recorded_before_the_scroll(self) -> None:
        self.host.rows[self.name] = matters_generation(self.host.space)
        old = matters_generation("fixture-preceding-space")
        self.host.rows[old.gen_id] = old
        self.host.reserved = self.host.ceiling + 1
        out = self.fire(1)
        self.assertIn("room refused", out)
        self.assertIn("projection", out)
        self.assertFalse(any(event.endswith("/scroll") for event in self.host.stores.events))
        self.assert_recorded("room refused", f"index report {self.name}")

    def test_absent_collection_refuses_until_a_person_creates_it(self) -> None:
        del self.host.stores.collections[self.name]
        out = self.fire(1)
        self.assertIn("qdrant collection absent", out)
        self.assertIn(report.command("apply"), out)
        self.assertFalse(self.host.stores.writes)
        self.assert_candidate()
        self.assertIn("switched", self.invoke(0))
        self.assertIn(self.name, self.host.stores.collections)

    def test_late_scroll_error_twice_stops_the_next_scroll(self) -> None:
        self.host.stores.points = [PAYLOAD] * (bindingcheck.PAGE_SIZE + 1)
        self.host.fail_late_page = True
        for count in range(1, inventory.FILL_BEGUN_LIMIT + 1):
            out = self.fire(1)
            self.assertIn("qdrant", out)
            self.assertIn("Fix:", out)
            pages = [request for request, _ in self.host.history if "/points/scroll " in request]
            self.assertEqual(len(pages), 2)
            self.assertNotIn('"offset"', pages[0])
            self.assertIn('"offset"', pages[1])
            self.assertEqual(self.host.rows[self.name].counts["fill_begun"], count)
            self.assertNotIn("record fill", self.host.stores.events)
            self.assert_candidate()
        self.assert_recorded("check unfinished", "logs matters-switch")

    def test_unreadable_store_refuses_before_a_fill_or_a_flip(self) -> None:
        self.host.fail_event = f"{QDRANT_SERVICE_NAME} GET /collections/{self.name}"
        out = self.fire(1)
        self.assertIn("qdrant", out)
        self.assertIn("Fix:", out)
        self.assertFalse(self.host.stores.writes)
        self.assertFalse(self.host.fills)
        self.assert_candidate()

    def test_interruption_before_any_figures_twice_stops_the_third_fire(self) -> None:
        for count in range(1, inventory.FILL_BEGUN_LIMIT + 1):
            self.host.kill_after = "begin pass"
            self.assertIn("interrupted", self.fire(1))
            self.assertEqual(self.host.rows[self.name].counts, {"fill_begun": count})
            self.assertFalse(self.host.figures)
            self.assert_candidate()
        self.assert_recorded("check unfinished", "logs matters-switch")

    def test_guard_read_failure_after_each_figures_write_survives_until_the_next_fire(self) -> None:
        self.host.fail_event = "room read"
        for count in range(1, inventory.FILL_BEGUN_LIMIT + 1):
            out = self.fire(1)
            self.assertIn("room", out)
            self.assertIn("Fix:", out)
            self.assertEqual(self.host.stores.events[-3:], ["record fill", "record read", "room read"])
            self.assertEqual(self.host.rows[self.name].counts["fill_begun"], count)
            self.assert_candidate()
        self.assert_recorded("check unfinished", "logs matters-switch")

    def test_two_stopped_passes_override_the_earlier_busy_result(self) -> None:
        row = self.host.rows[self.name]
        self.host.rows[self.name] = replace(row, counts={"fill_build_busy": 1, "fill_checked_at": 42})
        for _ in range(inventory.FILL_BEGUN_LIMIT):
            self.host.kill_after = "begin pass"
            self.assertIn("interrupted", self.fire(1))
        row = self.host.rows[self.name]
        self.assertEqual(row.counts["fill_build_busy"], 1)
        reader = InventoryHost()
        reader.generation_rows = (row,)
        code, out, err = run_report(reader, row.gen_id)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("fill: " + inventory.fill_reason(row), out)
        self.assertNotIn("fill: busy", out)
        self.assertIn(f"{inventory.FILL_BEGUN_LIMIT} passes begun", out)
        self.assert_recorded("check unfinished", "logs matters-switch")

    def test_manual_wait_clears_a_pass_left_open_by_the_timer(self) -> None:
        self.host.kill_after = "begin pass"
        self.assertIn("interrupted", self.fire(1))
        self.assertEqual(self.host.rows[self.name].counts["fill_begun"], 1)
        self.host.rows_by_read["bindings"] = [[KB, DOC, "indexed", 1]]
        self.host.stores.points.clear()
        self.host.stores.documents.clear()
        self.assertIn("1 fills asked", self.invoke(1))
        self.assertEqual(self.host.rows[self.name].counts["fill_begun"], 0)
        self.assert_candidate()

    def test_manual_switch_of_a_candidate_with_no_pass_open_never_writes_the_counter(self) -> None:
        self.assertIn("switched", self.invoke(0))
        self.assertFalse(any("fill_begun" in sql for sql, _ in self.host.history))
        self.assertNotIn("fill_begun", self.host.rows[self.name].counts)

    def test_short_fill_waits_without_switching(self) -> None:
        self.host.rows_by_read["bindings"] = [[KB, DOC, "indexed", 1]]
        self.host.stores.points.clear()
        self.host.stores.documents.clear()
        out = self.fire()
        self.assertIn("1 fills asked", out)
        self.assertEqual(len(out.splitlines()), 1)
        self.assertEqual(self.host.fills, [[PAYLOAD]])
        self.assertEqual(self.host.claims, [backuplock.MATTERS_LOCK.path])
        self.assert_candidate()


class MattersPromotion(SwitchCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.object(guards, "read_resident", return_value=guards.Residents((), 0, {})))

    def test_alias_failure_after_the_flip_leaves_a_pending_pair_for_the_live_retry(self) -> None:
        self.host.fail_event = f"{OPENSEARCH_SERVICE_NAME} POST /_aliases"
        failed = self.invoke(1)
        self.assertIn("switch: refuse", failed)
        self.assertIn(report.command(f"index promote {self.host.name}"), failed)
        self.assertEqual(self.host.rows[self.host.name].state, "live")
        self.assertFalse(self.host.jobs)
        self.assertFalse(self.host.marks)
        self.host.fail_event = None
        self.assertIn("live", self.invoke(0))
        self.assertEqual(self.host.jobs, [self.host.pending])
        for store in (OPENSEARCH_SERVICE_NAME, QDRANT_SERVICE_NAME):
            self.assertEqual(self.host.stores.aliases[store]["matters"], (self.host.name,))
        self.assertEqual(self.host.stores.events.count("record switch"), 1)

    def test_live_retry_asks_for_regroup_only_after_the_failed_alias_is_repaired(self) -> None:
        self.host.fail_event = f"{QDRANT_SERVICE_NAME} POST /collections/aliases"
        self.invoke(1)
        self.assertEqual(self.host.rows[self.host.name].state, "live")
        self.assertEqual(self.host.switch_requests, [])
        self.host.fail_event = None
        self.invoke(0)
        (sql,) = self.host.switch_requests
        self.assertIn(worker.bind("v_name", self.host.name), sql)
        self.assertIn("public.matter_regroup_ask(t.kb_id)", sql)

    def test_production_retry_carries_the_restore_mark_and_accepts_a_single_row_made_live(self) -> None:
        """A restore's mark makes the retry check the points, and a repaired single row is a success."""
        made_live = matters.EnsureResult(self.host.name, "made-live")
        with patch.object(matters, "ensure_generation", return_value=made_live) as ensure:
            out = self.invoke(0)
        self.assertEqual(ensure.call_args.kwargs["unchecked_marker"], backupset.UNCHECKED_MATTERS_MARKER)
        self.assertTrue(ensure.call_args.kwargs["finish_switch"])
        self.assertIn("switch: ok", out)
        self.assertIn(report.next_step("backup run --full"), out)

    def test_completed_switch_reasks_nothing_but_another_promotion_in_the_second_does(self) -> None:
        first = self.invoke(0)
        self.assertIn("switched", first)
        self.assertIn(report.next_step("backup run --full"), first)
        self.assertEqual(self.host.jobs, [self.host.pending])
        self.host.jobs.clear()
        self.assertIn("live", self.invoke(0))
        self.assertFalse(self.host.jobs)
        first_time = self.host.promoted_at
        self.host.promoted_at = "2099-03-01T08:30:00.000002+00:00"
        self.host.rows[self.host.name] = matters_generation(self.host.space)
        held = matters_generation("fixture-held-space")
        self.host.rows[held.gen_id] = held
        self.host.kill_after = "record switch"
        self.assertIn("interrupted", self.invoke(1))
        self.assertEqual(self.host.rows[self.host.name].state, "live")
        self.assertFalse(self.host.jobs)
        self.assertEqual(self.host.marks, {(self.host.name, first_time)})
        self.invoke(0)
        self.assertEqual(self.host.jobs, [self.host.pending])
        self.assertEqual(self.host.marks, {(self.host.name, first_time), (self.host.name, self.host.promoted_at)})

    def test_incomplete_pass_refuses_at_switch_and_records_asked_jobs(self) -> None:
        self.host.rows_by_read["bindings"] = [[KB, DOC, "indexed", 2]]
        output = self.invoke(1)
        self.assertIn("switch: refuse", output)
        self.assertIn("filling", output)
        self.assertIn("1 fills asked", output)
        self.assertIn(report.command(f"index promote {self.host.name}"), output)
        self.assertEqual(self.host.rows[self.host.name].counts["fill_asked"], 1)
        self.assertNotIn("record switch", self.host.stores.events)
        self.assertFalse(self.host.marks)
        out = self.invoke(1)
        self.assertIn("candidate: ok", out)
        self.assertIn("fill: jobs", out)
        self.assertIn("0 of 1 indexed bindings whole", out)


class Promote(unittest.TestCase):
    def setUp(self) -> None:
        self.previous_secrets = secrets.current_directory()
        secrets.select_directory(Path("/fictitious-promote-secrets"))
        self.host = FakeHost()
        self.gate_code = 0
        self.gate_interrupt = False
        self.gates: list[argparse.Namespace] = []
        self.run_ids: list[str] = []
        self.gate_directories: list[Path] = []
        self.snapshots: list[tuple[dict[str, record.GenerationRow], dict[str, tuple[str, ...]]]] = []
        self.after_gates: Callable[[], None] | None = None

    def tearDown(self) -> None:
        secrets.select_directory(self.previous_secrets)

    def run_gates(
        self, args: argparse.Namespace, *, host: FakeHost, checkout_root: PathLike,
        run_id_factory: Callable[[], str],
    ) -> int:
        self.assertIs(host, self.host)
        self.assertEqual(checkout_root, CHECKOUT)
        self.gates.append(args)
        self.run_ids.append(run_id_factory())
        self.assertEqual(run_id_factory(), self.run_ids[-1])
        self.gate_directories.append(secrets.current_directory())
        self.snapshots.append((copy.deepcopy(host.rows), copy.deepcopy(host.targets)))
        self.host.events.append("gates")
        if self.gate_interrupt:
            raise KeyboardInterrupt
        report.print_stage(StageResult("suite-part", self.gate_code == 0, "fictitious gate verdict", ""))
        if self.after_gates is not None:
            self.after_gates()
        return self.gate_code

    def run_promote(
        self, name: str | None = None, *, stack_name: str | None = None, unattended: bool = False,
    ) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        before_locks = dict(self.host.locks)
        attempts = len(self.host.lock_paths)
        releases = len(self.host.releases)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = promote.run_index_promote(
                argparse.Namespace(gen=self.host.name if name is None else name, stack=stack_name, unattended=unattended),
                run_gates=self.run_gates,
                host=self.host, rendered_dir=RENDERED, checkout=CHECKOUT, site_path=SITE_PATH, clock=lambda: NOW,
                sleep=self.fail, client_factory=self.fail,
            )
        # Every return, successful or refused, must leave only pre-existing holders.
        self.assertEqual(self.host.locks, before_locks)
        expected = [path for path in self.host.lock_paths[attempts:] if path not in before_locks]
        # Locks release in reverse order of acquisition.
        self.assertEqual(self.host.releases[releases:], expected[::-1])
        return code, out.getvalue(), err.getvalue()

    def refuse(self, stage: str, phrase: str, *, name: str | None = None) -> str:
        code, out, err = self.run_promote(name)
        self.assertEqual((code, err), (1, ""), out)
        line = next(line for line in out.splitlines() if line.startswith(f"{stage}: refuse"))
        problem, fix = line.split(" Fix: ", 1)
        self.assertIn(phrase, problem)
        self.assertIn(report.command(f"index promote {self.host.name if name is None else name}"), fix)
        return out

    def assert_untouched(self, before: tuple[dict[str, record.GenerationRow], dict[str, tuple[str, ...]]]) -> None:
        self.assertEqual((self.host.rows, self.host.targets), before)
        self.assertNotIn("flip", self.host.events)
        self.assertFalse(any(method == "POST" and not path.endswith("/points/count")
                             for _, method, path, _ in self.host.requests))
        self.assertEqual(self.gates, [])

    def memory_ceiling(self) -> int:
        loaded = models.load_models_lock_text(self.host.model_text)
        assert loaded.lock is not None
        profile = loaded.lock.profile(loaded.lock.reference)
        assert profile is not None
        return profile.chunk_guards.serving_ceiling_chunks

    def release_space(self) -> models.EmbeddingSpace:
        profile = build.selected_profile(self.host, CHECKOUT, SITE_PATH, promote.COMMAND_PATH)
        assert not isinstance(profile, report.Problem) and profile.embedding_space is not None
        return profile.embedding_space

    def release_row(self, state: str = "live") -> record.GenerationRow:
        return matters_generation(self.release_space().id, state)

    def test_other_layout_names_retirement_on_the_selected_stack(self) -> None:
        name = matters.generation_name("fixture-earlier-space")
        for selected in (PRODUCTION_STACK, CI_STACK):
            with self.subTest(stack=selected):
                self.host = FakeHost(sibling=selected == CI_STACK)
                code, out, err = self.run_promote(name, stack_name=selected)
                self.assertEqual((code, err), (1, ""), out)
                suffix = " --stack ci" if selected == CI_STACK else ""
                self.assertIn(report.command(f"index retire {name}{suffix}"), out)
                self.assertNotIn("candidate", self.host.events)

    def test_absent_failed_and_retired_release_need_setup_on_their_own_stack(self) -> None:
        for selected in (PRODUCTION_STACK, CI_STACK):
            for state in (None, "failed", "retired"):
                with self.subTest(stack=selected, state=state):
                    self.host = FakeHost(sibling=selected == CI_STACK)
                    name = self.release_row().gen_id
                    if state:
                        self.host.rows[name] = self.release_row(state)
                    code, out, err = self.run_promote(name, stack_name=selected)
                    self.assertEqual((code, err), (1, ""), out)
                    self.assertIn("candidate: refuse", out)
                    self.assertIn(state or "not recorded", out)
                    self.assertIn("tools.cistack up" if selected == CI_STACK else report.command("apply"), out)
                    self.assertFalse(self.host.requests)

    def test_matters_requires_root_and_a_finished_production_reseed(self) -> None:
        name = self.release_row().gen_id
        self.host.euid = 1
        code, _, err = self.run_promote(name, stack_name=CI_STACK)
        self.assertEqual(code, 2)
        self.assertIn(f"index promote {name} --stack ci", err)
        self.assertFalse(self.host.lock_paths)
        self.host.euid = 0
        self.host.reseed_entries.append(derivedstores.OPENSEARCH_RESEED_ASIDE.name)
        code, out, _ = self.run_promote(name)
        self.assertEqual(code, 1)
        self.assertIn("reseed", out)
        self.assertEqual(self.host.reseed_locks, [{backuplock.CORPUS_LOCK.path}])
        self.assertFalse(self.host.calls)

    def test_production_matters_refuses_while_a_restore_holds_the_backup_lock(self) -> None:
        """A check between a restore's hold and its recovery would read the stores before them."""
        name = self.release_row().gen_id
        self.host.locks[backuplock.BACKUP_LOCK.path] = "fictitious restore holder"
        code, out, err = self.run_promote(name)
        self.assertEqual((code, err), (1, ""), out)
        self.assertIn("preconditions: refuse", out)
        self.assertEqual(self.host.lock_paths, [backuplock.CORPUS_LOCK.path, backuplock.BACKUP_LOCK.path])
        self.assertFalse(self.host.calls)

    def test_manual_matters_refuses_a_named_holder_and_releases_backup_then_corpus(self) -> None:
        name = self.release_row().gen_id
        holder = backuplock.Record("fixture apply", os.getpid() + 1, NOW)
        self.host.locks[backuplock.MATTERS_LOCK.path] = holder.to_json()
        code, out, err = self.run_promote(name)
        self.assertEqual((code, err), (1, ""), out)
        self.assertIn("preconditions: refuse", out)
        self.assertIn(f"matters lock is held by {holder.command}", out)
        self.assertIn(f"Wait for {holder.command} to finish", out)
        self.assertIn(report.command(f"index promote {name}"), out)
        self.assertEqual(self.host.lock_paths, [
            backuplock.CORPUS_LOCK.path, backuplock.BACKUP_LOCK.path, backuplock.MATTERS_LOCK.path,
        ])
        self.assertEqual(self.host.releases, [backuplock.BACKUP_LOCK.path, backuplock.CORPUS_LOCK.path])
        self.assertFalse(self.host.calls)

    def test_unattended_sibling_waits_for_the_engine_or_an_index_job(self) -> None:
        for busy in (True, False):
            with self.subTest(busy=busy):
                self.host = FakeHost(sibling=True)
                name = self.release_row().gen_id
                if busy:
                    self.host.sibling_job = (81, "doing")
                else:
                    self.host.locks[backuplock.ENGINE_LOCK.path] = backuplock.Record("fixture up", os.getpid() + 1, NOW).to_json()
                code, out, err = self.run_promote(name, stack_name=CI_STACK, unattended=True)
                self.assertEqual((code, err), (0, ""), out)
                self.assertEqual(len(out.splitlines()), 1, out)
                self.assertIn("job 81" if busy else "engine lock held by fixture up", out)
                self.assertEqual(self.host.lock_paths, [backuplock.ENGINE_LOCK.path])
                self.assertNotIn("candidate", self.host.events)
                self.assertFalse(self.host.requests)

    def test_sibling_matters_job_and_engine_lock_refuse_before_candidate(self) -> None:
        for busy in (True, False):
            with self.subTest(busy=busy):
                self.host = FakeHost(sibling=True)
                name = self.release_row().gen_id
                if busy:
                    self.host.sibling_job = (81, "doing")
                else:
                    self.host.lock_error = True
                code, out, err = self.run_promote(name, stack_name=CI_STACK)
                self.assertEqual((code, err), (1, ""), out)
                self.assertIn("job 81" if busy else "engine lock", out)
                self.assertIn(report.command(f"index promote {name} --stack ci"), out)
                self.assertNotIn("candidate", self.host.events)

    def test_sibling_refusals_for_profile_record_and_secret_keep_the_sibling_retry(self) -> None:
        for failure in ("profile", "candidate", "secret"):
            with self.subTest(failure=failure):
                self.host = FakeHost(sibling=True)
                row = self.release_row()
                self.host.rows[row.gen_id] = row
                if failure == "profile":
                    self.host.model_text = "fictitious: invalid"
                elif failure == "candidate":
                    self.host.failures["candidate"] = 3
                else:
                    del self.host.files[str(Path(CI_SECRETS_DIR) / QDRANT_SECRET_NAME)]
                code, out, err = self.run_promote(row.gen_id, stack_name=CI_STACK)
                self.assertEqual((code, err), (1, ""), out)
                self.assertIn(report.command(f"index promote {row.gen_id} --stack ci"), out)
                self.assertNotIn("backup-restore", out)
                for words in report.command_runs(out):
                    self.assertIn("--stack", words)
                    self.assertIn(CI_STACK, words)
                self.assertFalse(self.host.requests)

    def test_sibling_matters_uses_its_stores_secrets_and_switch_ask(self) -> None:
        self.host = FakeHost(sibling=True)
        row = self.release_row()
        name = row.gen_id
        self.host.rows[name] = row
        self.host.stores = LayoutStores()
        code, out, err = self.run_promote(name, stack_name=CI_STACK)
        self.assertEqual((code, err), (1, ""), out)
        self.assertIn("tools.cistack down --wipe", out)
        self.assertIn("tools.cistack up", out)
        self.assertIn(report.command("index build caselaw --sample"), out)
        self.assertIn(report.command("index promote <generation> --stack ci"), out)
        self.assertEqual(self.host.lock_paths, [backuplock.ENGINE_LOCK.path])
        self.assertFalse(self.host.reseed_locks)
        for secret in (OPENSEARCH_PASSWORD_SECRET_NAME, QDRANT_SECRET_NAME):
            self.assertIn(str(Path(CI_SECRETS_DIR) / secret), self.host.reads)
        self.host.stores.indices[name] = matters.INDEX_BODY
        body = matters.collection_body(self.release_space().dimensions)
        self.host.stores.collections[name] = {
            "config": {"params": {"vectors": body.pop("vectors")}, **body},
            "payload_schema": {
                field: {"data_type": schema} if isinstance(schema, str) else {"data_type": schema["type"], "params": schema}
                for field, schema in matters.PAYLOAD_INDEXES.items()
            },
        }
        code, out, err = self.run_promote(name, stack_name=CI_STACK)
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("outside every backup set", out)
        self.assertIn("switch ask", self.host.events)
        self.assertNotIn("coverage:", out)
        self.assertNotIn(MANIFEST, self.host.reads)
        self.assertFalse(self.gates)

    def test_stack_mismatch_refuses_before_locks_and_prints_the_matching_corpus_form(self) -> None:
        sibling = sample.sample_name(NAME)
        fix = report.command(f"index promote {sibling} --stack ci")
        for name, requested in ((sibling, PRODUCTION_STACK), (NAME, CI_STACK)):
            with self.subTest(name=name):
                code, out, err = self.run_promote(name, stack_name=requested)
                self.assertEqual((code, err), (1, ""))
                self.assertIn("preconditions: refuse", out)
                self.assertIn(fix, out)
                self.assertNotIn(report.command(f"index promote {NAME} "), out)
        self.assertEqual(self.host.lock_paths, [])
        self.assertFalse(self.host.calls)

    def test_explicit_corpus_stack_runs_the_same_gates_on_its_own_record(self) -> None:
        for selected in (PRODUCTION_STACK, CI_STACK):
            with self.subTest(stack=selected):
                self.host = FakeHost(sibling=selected == CI_STACK)
                code, out, err = self.run_promote(stack_name=selected)
                self.assertEqual((code, err), (0, ""), out)
                self.assertEqual(self.gates[-1].stack, selected)
                self.assertEqual(self.host.rows[self.host.name].state, "live")

    def test_memory_row_counts_every_collection_between_aliases_and_gates(self) -> None:
        """Promotion uses exact store counts and finishes every other job read first."""

        self.host.points = {self.host.name: 11, self.host.old: 7, "fictitious-outside": 5, "gone": None}
        code, out, err = self.run_promote()
        self.assertEqual((code, err), (0, ""), out)
        line = next(line for line in out.splitlines() if line.startswith("memory:"))
        expected = f"counted {OLD} (live) 7 points, {NAME} (built) 11 points, fictitious-outside (unrecorded) 5 points = 23"
        self.assertEqual(line, f"memory: ok — {NAME}: {expected}; 23 ≤ serving ceiling {self.memory_ceiling()}")
        self.assertLess(out.index("aliases: ok"), out.index("memory: ok"))
        self.assertLess(out.index("memory: ok"), out.index("suite-part:"))
        self.assertLess(out.index("memory: ok"), out.index("gates: ok"))
        self.assertLess(self.host.events.index("resident-record"), self.host.events.index("dense-list"))
        for prefix in lexical.JOB_SUBJECTS:
            self.assertLess(self.host.events.index(f"job:{prefix}{OLD}"), self.host.events.index("dense-list"))
        counts = [(path, body) for store, method, path, body in self.host.requests
                  if store == "dense" and method == "POST" and path.endswith("/points/count")]
        self.assertEqual(counts, [(f"/collections/{name}/points/count", {"exact": True}) for name in sorted(self.host.points)])

    def test_memory_refusal_counts_candidate_and_names_other_residents_before_the_profile_fix(self) -> None:
        """A refusal must neither call gates nor change records or aliases."""

        for sibling in (False, True):
            with self.subTest(sibling=sibling):
                self.host = FakeHost(sibling=sibling)
                retired_name = generations.generation_name("caselaw", "corpus-2098-01-01", SPACE)
                built_name = generations.generation_name("caselaw", "corpus-2098-01-02", SPACE)
                if sibling:
                    retired_name, built_name = sample.sample_name(retired_name), sample.sample_name(built_name)
                self.host.rows[retired_name] = replace(built_row(retired_name), state="retired", retired_at=NOW.isoformat())
                self.host.rows[built_name] = built_row(built_name)
                self.host.points = {self.host.name: self.memory_ceiling() - 10, self.host.old: 7,
                                    retired_name: 2, built_name: 1, "fictitious-outside": 1}
                before = copy.deepcopy((self.host.rows, self.host.targets))
                out = self.refuse("memory", "resident chunks exceed the serving ceiling")
                line = next(line for line in out.splitlines() if line.startswith("memory:"))
                problem, fix = line.split(" Fix: ", 1)
                self.assertIn(f"{self.host.name} (built) {self.host.points[self.host.name]} points", problem)
                self.assertIn(f"= {self.memory_ceiling() + 1}; {self.memory_ceiling() + 1} ≤ serving ceiling {self.memory_ceiling()}", problem)
                opening, rest = fix.split("The live generation", 1)
                self.assertTrue(opening.startswith("Other resident collections: "))
                self.assertIn(f"retired: {retired_name}", opening)
                gc_command = report.command("index gc --stack ci" if sibling else "index gc")
                self.assertIn(
                    f"built: {built_name} (promotable, or retired with "
                    f"{report.command('index retire <generation>')} and dropped by {gc_command})", opening,
                )
                self.assertIn("fictitious-outside (outside the record)", opening)
                self.assertNotIn(self.host.name, opening)
                self.assertNotIn(self.host.old, opening)
                self.assertIn(gc_command, opening)
                self.assertIn(f"{self.host.old} retires at this flip and stays resident for seven days until {gc_command} drops it", rest)
                self.assertIn("Select a larger hardware_profile in /etc/gideon/site.yaml", rest)
                self.assertIn("the guards derive from the profile's RAM, as docs/runbooks/release-files.md §4 says", rest)
                self.assertNotIn("gates:", out)
                self.assertNotIn("flip:", out)
                self.assert_untouched(before)

    def assert_room_refusal(self, row: record.GenerationRow, kind: str, chunks: int) -> str:
        """The exact points fit until the record's larger commitment is counted."""

        ceiling = self.memory_ceiling()
        live_points, points = 7, 3
        candidate_points = ceiling - live_points - chunks + 1
        self.host.rows[row.gen_id] = row
        self.host.points = {NAME: candidate_points, OLD: live_points, row.gen_id: points}
        self.assertLess(candidate_points + live_points + points, ceiling)
        before = copy.deepcopy((self.host.rows, self.host.targets))
        out = self.refuse("memory", "resident chunks exceed the serving ceiling")
        line = next(line for line in out.splitlines() if line.startswith("memory:"))
        problem = line.split(" Fix: ", 1)[0]
        self.assertIn(f"{NAME} (built) {candidate_points} points", problem)
        self.assertIn(f"{OLD} (live) {live_points} points", problem)
        self.assertIn(f"{row.gen_id} ({row.state}) {chunks} (points {points}, {kind} {chunks})", problem)
        self.assertIn(f"= {ceiling + 1}; {ceiling + 1} ≤ serving ceiling {ceiling}", problem)
        self.assertNotIn("gates:", out)
        self.assertNotIn("flip:", out)
        self.assert_untouched(before)
        return out

    def test_memory_refuses_when_live_matters_reserves_more_than_its_points(self) -> None:
        matter = matters_generation("fictitious-matter-space", "live")
        reserved = 19
        self.host.room["reserved_chunks"] = reserved
        out = self.assert_room_refusal(matter, "reserved", reserved)
        self.assertEqual(self.host.events.count("holdings"), 1)
        self.assertIn("Matters by KB id: fictitious-kb (chunks 29, documents 3)", out)
        self.assertIn("unbound documents 2, chunks 17", out)
        self.assertLess(out.index("Other resident collections:"), out.index("Matters by KB id:"))
        self.assertLess(out.index("Matters by KB id:"), out.index("Select a larger"))
        self.assertIn(
            "The nightly retention sweep releases a file's last holding and the room for an unbound file "
            "once nothing holds the document.", out,
        )

    def test_memory_refuses_when_another_generation_holds_more_than_its_points(self) -> None:
        label = "corpus-2098-01-02"
        name = generations.generation_name("caselaw", label, SPACE)
        holder = replace(
            built_row(name), state="building", built_at=None, dense_built_at=None,
            corpus_lockfile=label, lockfiles=(label,),
        )
        held = 31
        self.host.room["holds"] = [{"gen_id": name, "held_chunks": held, "read_points": 5}]
        out = self.assert_room_refusal(holder, "held", held)
        self.assertIn(report.command(f"index build caselaw --lockfile {label}"), out)
        self.assertIn(report.command(f"index retire {name}"), out)
        self.assertNotIn("holdings", self.host.events)

    def test_memory_skips_the_holdings_read_for_live_matters_that_count_zero(self) -> None:
        matter = matters_generation("fictitious-matter-space", "live")
        self.host.rows[matter.gen_id] = matter
        self.host.points[matter.gen_id] = 0
        self.host.points[NAME] = self.memory_ceiling()
        before = copy.deepcopy((self.host.rows, self.host.targets))
        out = self.refuse("memory", "resident chunks exceed the serving ceiling")
        self.assertIn(f"{matter.gen_id} (live) 0 (points 0, reserved 0)", out)
        self.assertNotIn("holdings", self.host.events)
        self.assert_untouched(before)

    def test_holdings_failure_keeps_the_memory_refusal_and_leaves_the_aliases_and_record_alone(self) -> None:
        matter = matters_generation("fictitious-matter-space", "live")
        self.host.failures["holdings"] = 3
        self.host.room["reserved_chunks"] = 29
        out = self.assert_room_refusal(matter, "reserved", 29)
        self.assertEqual(self.host.events.count("holdings"), 1)
        self.assertEqual(out.count("The matters could not be listed."), 1)
        self.assertIn("The live generation", out)
        self.assertIn("Select a larger hardware_profile", out)
        self.assertNotIn("Matters by KB id:", out)
        self.assertNotIn("fictitious database diagnostic", out)

    def test_memory_lists_matters_when_points_alone_exceed_the_ceiling(self) -> None:
        matter = matters_generation("fictitious-matter-space", "live")
        self.host.rows[matter.gen_id] = matter
        self.host.points[matter.gen_id] = self.memory_ceiling()
        before = copy.deepcopy((self.host.rows, self.host.targets))
        out = self.refuse("memory", "resident chunks exceed the serving ceiling")
        self.assertIn(f"(points {self.memory_ceiling()}, reserved 0)", out)
        self.assertIn("Matters by KB id: fictitious-kb", out)
        self.assertEqual(self.host.events.count("holdings"), 1)
        self.assert_untouched(before)

    def test_memory_refusal_names_only_the_candidates_collection_as_retiring(self) -> None:
        """A live generation of another collection stays live through the flip."""

        self.host = FakeHost()
        del self.host.rows[self.host.old]
        upload = f"matters__m1__{SPACE}"
        self.host.rows[upload] = replace(
            built_row(upload), collection="matters", corpus_lockfile=None, lockfiles=(), pipeline=None,
            state="live", promoted_at=NOW.isoformat(),
        )
        self.host.points = {self.host.name: self.memory_ceiling() - 10, upload: 11}
        out = self.refuse("memory", "resident chunks exceed the serving ceiling")
        line = next(line for line in out.splitlines() if line.startswith("memory:"))
        fix = line.split(" Fix: ", 1)[1]
        self.assertNotIn("The live generation", fix)
        self.assertIn(upload, fix)

    def test_other_generations_queued_or_running_jobs_refuse_memory_before_listing(self) -> None:
        """Promotion checks every subject regardless of recorded state or store presence."""

        for state in ("building", "built", "live", "retired", "failed"):
            for prefix, subject in lexical.JOB_SUBJECTS.items():
                for status in ("todo", "doing"):
                    with self.subTest(state=state, prefix=prefix, status=status):
                        self.host = FakeHost()
                        old = self.host.rows[OLD]
                        self.host.rows[OLD] = replace(
                            old, state=state, failure_reason="store" if state == "failed" else None,
                            promoted_at=NOW.isoformat() if state in {"live", "retired"} else None,
                            retired_at=NOW.isoformat() if state == "retired" else None,
                        )
                        self.host.points.pop(OLD)
                        self.host.jobs[prefix + OLD] = (731, status)
                        before = copy.deepcopy((self.host.rows, self.host.targets))
                        out = self.refuse("memory", f"{OLD}: {subject} job 731 is queued or running")
                        self.assertIn(report.command(f"index build caselaw --lockfile {old.corpus_lockfile}"), out)
                        self.assertNotIn("dense-list", self.host.events)
                        self.assertNotIn("gates:", out)
                        self.assert_untouched(before)

    def test_sample_live_refill_refuses_memory_and_names_its_sample_rejoin(self) -> None:
        for status in ("todo", "doing"):
            with self.subTest(status=status):
                self.host = FakeHost(sibling=True)
                self.host.jobs[DENSE_LOCK_PREFIX + self.host.old] = (731, status)
                before = copy.deepcopy((self.host.rows, self.host.targets))
                out = self.refuse("memory", f"{self.host.old}: dense job 731 is queued or running")
                row = self.host.rows[self.host.old]
                self.assertIn(report.command(f"index build caselaw --sample --lockfile {row.corpus_lockfile}"), out)
                self.assertNotIn("dense-list", self.host.events)
                self.assertEqual(secrets.current_directory(), Path(CI_SECRETS_DIR))
                self.assert_untouched(before)

    def test_memory_profile_refusal_stops_before_resident_read_gates_or_flip(self) -> None:
        for artifact in ("site", "lock"):
            with self.subTest(artifact=artifact):
                self.host = FakeHost()
                if artifact == "site":
                    self.host.site_text = "fictitious: [invalid yaml"
                else:
                    self.host.model_text = "fictitious: [invalid yaml"
                before = copy.deepcopy((self.host.rows, self.host.targets))
                out = self.refuse("memory", "YAML")
                self.assertIn("aliases: ok", out)
                self.assertNotIn("resident-record", self.host.events)
                self.assertNotIn("dense-list", self.host.events)
                self.assert_untouched(before)

    def test_memory_read_failures_stop_before_gates_and_flip(self) -> None:
        for event in ("resident-record", f"job:{DENSE_LOCK_PREFIX}{OLD}", "dense-list", f"dense-count:{NAME}"):
            with self.subTest(event=event):
                self.host = FakeHost()
                self.host.failures[event] = 3
                before = copy.deepcopy((self.host.rows, self.host.targets))
                self.refuse("memory", "exit 3")
                self.assert_untouched(before)

    def test_converge_skips_profile_and_resident_reads_even_above_the_ceiling(self) -> None:
        del self.host.rows[OLD]
        self.host.rows[NAME] = replace(self.host.rows[NAME], state="live", promoted_at=NOW.isoformat())
        self.host.points = {NAME: self.memory_ceiling() + 1}
        self.host.site_text = "invalid: [yaml"
        self.host.model_text = "invalid: [yaml"
        self.host.failures.update({"resident-record": 3, "dense-list": 3})
        code, out, err = self.run_promote()
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("memory: ok — already live; skipped memory check", out)
        self.assertNotIn("resident-record", self.host.events)
        self.assertNotIn("dense-list", self.host.events)
        self.assertEqual(self.gates, [])

    def test_root_and_generation_grammar_refuse_without_any_io(self) -> None:
        self.host.euid = 1000
        code, out, err = self.run_promote()
        self.assertEqual((code, out), (2, ""))
        self.assertEqual(
            err,
            "gideon index promote: root privileges are required. "
            f"Fix: Run python3 -m gideon index promote {NAME} as root, for example with sudo.\n",
        )
        self.host.euid = 0
        long_name = f"caselaw__{LABEL}__" + "x" * 255
        for name in ("invalid", "caselaw__bad__space", NAME + "__unknown", long_name):
            with self.subTest(name=name):
                out = self.refuse("preconditions", "generation name is invalid", name=name)
                self.assertIn(report.command("index report"), out)
        self.assertEqual((self.host.calls, self.host.lock_paths, self.gates), ([], [], []))

    def test_absent_building_failed_and_retired_candidates_have_their_fixes(self) -> None:
        for sibling in (False, True):
            for state in (None, "building", "failed", "retired"):
                with self.subTest(sibling=sibling, state=state):
                    self.host = FakeHost(sibling=sibling)
                    row = self.host.rows[self.host.name]
                    if state is None:
                        del self.host.rows[self.host.name]
                    else:
                        self.host.rows[self.host.name] = replace(
                            row, state=state, failure_reason="store" if state == "failed" else None,
                            promoted_at=NOW.isoformat() if state == "retired" else None,
                            retired_at=NOW.isoformat() if state == "retired" else None,
                        )
                    before = copy.deepcopy((self.host.rows, self.host.targets))
                    out = self.refuse("candidate", "not recorded" if state is None else f"generation is {state}")
                    if state is None:
                        self.assertIn(report.command("index report"), out)
                    elif state == "retired":
                        self.assertIn(report.command("corpus cut"), out)
                        self.assertIn(report.command("corpus install <label>"), out)
                    else:
                        build = "index build caselaw" + (" --sample" if sibling else "") + f" --lockfile {row.corpus_lockfile}"
                        self.assertIn(report.command(build), out)
                    self.assert_untouched(before)

    def test_built_candidate_requires_footprint_newest_passing_report_and_treatment(self) -> None:
        for missing in ("footprint", "report", "failed_stage", "cluster", "cluster-failed", "treatment"):
            with self.subTest(missing=missing):
                self.host = FakeHost()
                row = self.host.rows[NAME]
                completed = self.host.build_report
                assert completed is not None
                if missing == "footprint":
                    self.host.rows[NAME] = replace(row, counts={key: count for key, count in row.counts.items() if key != "dense_bytes"})
                elif missing == "report":
                    self.host.build_report = None
                elif missing == "failed_stage":
                    self.host.build_report = replace(completed, failed_stage="dense")
                elif missing == "cluster":
                    self.host.build_report = replace(completed, gates={})
                elif missing == "cluster-failed":
                    self.host.build_report = replace(completed, gates={"cluster": buildreport.ClusterGate(
                        CLUSTER_BUDGET_SECONDS + 1, CLUSTER_BUDGET_SECONDS, False, False,
                    )})
                else:
                    self.host.build_report = replace(completed, treatment=None)
                before = copy.deepcopy((self.host.rows, self.host.targets))
                out = self.refuse("candidate", {
                    "footprint": "dense footprint is not recorded", "report": "no build report",
                    "failed_stage": "failed at dense", "cluster": "no cluster gate",
                    "cluster-failed": "cluster gate failed", "treatment": "no treatment",
                }[missing])
                self.assertIn(report.command(f"index build {row.collection} --lockfile {row.corpus_lockfile}"), out)
                if missing.startswith("cluster"):
                    self.assertIn(f"budget {CLUSTER_BUDGET_SECONDS} s", out)
                self.assert_untouched(before)

    def test_multiple_live_rows_refuse_on_both_stacks(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                for sibling in (False, True):
                    with self.subTest(sibling=sibling):
                        self.host = FakeHost(sibling=sibling)
                        extra = self.host.old.replace("2099-01-01", "2098-01-01")
                        self.host.rows[extra] = replace(self.host.rows[self.host.old], gen_id=extra)
                        before = copy.deepcopy((self.host.rows, self.host.targets))
                        collection = self.host.rows[self.host.name].collection
                        detail = f"collection {collection} has multiple live generations"
                        out = self.refuse("candidate", detail)
                        row = next(line for line in out.splitlines() if line.startswith("candidate: refuse"))
                        problem, separator, fix = row.partition(" Fix: Run ")
                        self.assertEqual(problem + separator, f"candidate: refuse — {detail} Fix: Run ")
                        read, separator, tail = fix.partition(", ")
                        command = report.command(f"index promote {self.host.name}")
                        self.assertEqual(separator + tail, f", then run {command} again.")
                        assert_logs_fix(self, read, ("postgres",), CI_STACK if sibling else PRODUCTION_STACK)
                        self.assert_untouched(before)

    def test_interrupted_rebuild_under_each_lock_refuses_before_candidate_on_production(self) -> None:
        for prefix, subject in (("index-", "lexical"), (DENSE_LOCK_PREFIX, "dense"), (DUPES_LOCK_PREFIX, "clustering")):
            for status in ("todo", "doing"):
                with self.subTest(prefix=prefix, status=status):
                    self.host = FakeHost()
                    self.host.jobs[prefix + NAME] = (73, status)
                    before = copy.deepcopy((self.host.rows, self.host.targets))
                    out = self.refuse("preconditions", f"{subject} job 73 is queued or running")
                    self.assertIn(report.command("index build caselaw"), out)
                    self.assertEqual(self.host.rows[NAME].state, "built")
                    self.assertIsNotNone(self.host.build_report)
                    self.assertNotIn("candidate", self.host.events)
                    self.assertNotIn("candidate:", out)
                    self.assert_untouched(before)

    def test_sibling_live_job_refuses_before_candidate(self) -> None:
        for status in ("todo", "doing"):
            with self.subTest(status=status):
                self.host = FakeHost(sibling=True)
                self.host.sibling_job = (81, status)
                before = copy.deepcopy((self.host.rows, self.host.targets))
                out = self.refuse("preconditions", "sample build is running on the sibling (job 81)")
                self.assertIn(report.command("index build caselaw --sample"), out)
                self.assertEqual(self.host.events, ["sibling-job"])
                self.assert_untouched(before)

    def test_lock_holders_and_unavailable_lock_refuse_without_releasing_anothers_lock(self) -> None:
        for sibling in (False, True):
            for holder in ("foreign", "unreadable", "nested", "inaccessible"):
                with self.subTest(sibling=sibling, holder=holder):
                    self.host = FakeHost(sibling=sibling)
                    lock = backuplock.ENGINE_LOCK if sibling else backuplock.CORPUS_LOCK
                    if holder == "inaccessible":
                        self.host.lock_error = True
                    else:
                        self.host.locks[lock.path] = "unreadable" if holder == "unreadable" else backuplock.Record(
                            "fictitious lock holder", os.getpid() if holder == "nested" else os.getpid() + 1000, NOW,
                        ).to_json()
                    if sibling and holder == "nested":
                        code, out, err = self.run_promote()
                        self.assertEqual((code, err), (0, ""), out)
                        self.assertIn("engine lock held by this process", out)
                        self.gates.clear()
                        continue
                    before = copy.deepcopy((self.host.rows, self.host.targets))
                    phrase = "could not be taken" if holder == "inaccessible" else "already running in this process" if holder == "nested" else "record unreadable" if holder == "unreadable" else "fictitious lock holder"
                    self.refuse("preconditions", phrase)
                    self.assertEqual(self.host.releases, [])
                    self.assert_untouched(before)

    def test_record_and_alias_read_failures_stop_before_gates(self) -> None:
        for event, stage in (
            ("candidate", "candidate"), ("report", "candidate"), ("promoted", "candidate"),
            ("lexical-read", "aliases"), ("dense-read", "aliases"),
            (f"job:index-{NAME}", "preconditions"), ("sibling-job", "preconditions"),
        ):
            with self.subTest(event=event):
                self.host = FakeHost(sibling=event == "sibling-job")
                self.host.failures[event] = 3
                before = copy.deepcopy((self.host.rows, self.host.targets))
                self.refuse(stage, "exit 3")
                self.assert_untouched(before)

    def test_failing_suite_prints_its_row_and_changes_nothing(self) -> None:
        self.gate_code = 9
        before = copy.deepcopy((self.host.rows, self.host.targets))
        out = self.refuse("gates", "failed (exit 9)")
        self.assertIn("suite-part: refuse — fictitious gate verdict", out)
        self.assertLess(out.index("suite-part:"), out.index("gates: refuse"))
        self.assertEqual((self.host.rows, self.host.targets), before)
        self.assertNotIn("flip", self.host.events)
        self.assertFalse(any(method == "POST" and not path.endswith("/points/count")
                             for _, method, path, _ in self.host.requests))
        self.assertIn(self.run_ids[0], out)
        self.assertNotIn(report.NEXT_LABEL, out)

    def test_passing_suite_flips_record_before_both_aliases_and_names_backup(self) -> None:
        before = copy.deepcopy((self.host.rows, self.host.targets))
        minted = UUID(int=731)
        with patch.object(promote, "uuid4", return_value=minted) as mint:
            code, out, err = self.run_promote()
        self.assertEqual((code, err), (0, ""), out)
        mint.assert_called_once_with()
        self.assertEqual(self.run_ids, [str(minted)])
        self.assertIn(f"gates: ok — build-gates run {minted} passed", out)
        self.assertEqual(self.snapshots, [before])
        lines = out.splitlines()
        rows = [line.split(":", 1)[0] for line in lines[:-1]]
        self.assertEqual(rows, [*STAGES[:4], "suite-part", *STAGES[4:]])
        self.assertEqual(self.host.rows[NAME].state, "live")
        self.assertEqual(self.host.rows[NAME].promoted_at, NOW.isoformat())
        self.assertEqual(self.host.rows[OLD].state, "retired")
        self.assertEqual(self.host.rows[OLD].retired_at, NOW.isoformat())
        self.assertEqual(self.host.targets, {"lexical": (NAME,), "dense": (NAME,)})
        self.assertEqual([event for event in self.host.events if event in {"gates", "flip", "lexical-write", "dense-write"}],
                         ["gates", "flip", "lexical-write", "dense-write"])
        candidate = next(line for line in out.splitlines() if line.startswith("candidate:"))
        self.assertIn(f"retiring {OLD}", candidate)
        self.assertIn(f"bytes {before[0][NAME].bytes}", candidate)
        self.assertIn(f"ready {before[0][NAME].counts['ready']}", candidate)
        assert self.host.build_report is not None
        self.assertIn(self.host.build_report.written_at, candidate)
        self.assertIn(f"flip: ok — {NAME}: promoted at {NOW.isoformat()}; retired {OLD}", out)
        self.assertIn("kept seven days, dropped by index gc", out)
        self.assertEqual(lines[-3:], [
            "coverage: ok — this host has no Legal record; nothing was written",
            f"next: ok — {NAME}: serving generation promoted; a full backup run snapshots both stores with the promoted generation",
            report.next_step("backup run --full"),
        ])
        self.assertEqual(self.host.lock_paths, [backuplock.CORPUS_LOCK.path])
        self.assertEqual(self.gates[0].stack, PRODUCTION_STACK)
        self.assertEqual(vars(self.gates[0]), {
            "slice": "build-gates", "stack": PRODUCTION_STACK, "generation": NAME, "kind": "manual",
            "set": None, "ranked": None, "decision": False, "against": None, "force": False, "challenger": False,
        })

    def test_sibling_route_uses_its_record_secrets_lock_and_namespace_without_next_line(self) -> None:
        self.host = FakeHost(sibling=True)
        marker = derivedstores.OPENSEARCH_RESEED_ASIDE
        self.host.reseed_entries.append(marker.name)
        code, out, err = self.run_promote()
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(self.host.reseed_locks, [])
        self.assertEqual(self.host.reseed_entries, [marker.name])
        self.assertEqual(self.host.lock_paths, [backuplock.ENGINE_LOCK.path])
        self.assertEqual(self.host.releases, [backuplock.ENGINE_LOCK.path])
        self.assertEqual(self.gates[0].stack, CI_STACK)
        self.assertEqual(self.gates[0].generation, self.host.name)
        self.assertEqual(self.gate_directories, [Path(CI_SECRETS_DIR)])
        self.assertIn("memory: ok", out)
        self.assertTrue(any(path == f"/collections/{self.host.name}/points/count"
                            for _, _, path, _ in self.host.requests))
        self.assertTrue(self.host.reads)
        self.assertTrue(all(Path(path).parent == Path(CI_SECRETS_DIR) for path in self.host.reads))
        self.assertTrue(all(str(CI_ROOT) in " ".join(argv) for argv, _ in self.host.calls))
        self.assertIn(f"retiring {self.host.old}", out)
        self.assertEqual(self.host.rows[self.host.old].state, "retired")
        self.assertEqual(out.splitlines()[-1], "next: ok — the sibling's stores are outside every backup set")
        self.assertNotIn("coverage:", out)
        self.assertNotIn(report.NEXT_LABEL, out)

    def test_unfinished_reseed_refuses_promotion_under_the_corpus_lock_before_any_flip(self) -> None:
        marker = derivedstores.OPENSEARCH_RESEED_ASIDE
        self.host.reseed_entries.append(marker.name)
        before = copy.deepcopy((self.host.rows, self.host.targets))

        out = self.refuse("preconditions", f"an unfinished OpenSearch reseed left {marker}")

        retry = report.command(f"index promote {self.host.name}")
        self.assertIn(f"Run {report.command('index reseed --rollback')}, then run {retry} again.", out)
        self.assertEqual(self.host.reseed_locks, [{backuplock.CORPUS_LOCK.path}])
        self.assertEqual(self.host.reseed_entries, [marker.name])
        self.assertEqual(self.host.calls, [])
        self.assert_untouched(before)

    def test_first_promotion_with_no_live_row_and_absent_aliases(self) -> None:
        del self.host.rows[OLD]
        self.host.targets = {"lexical": (), "dense": ()}
        code, out, err = self.run_promote()
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("retiring none live", out)
        self.assertIn("retired none", out)
        self.assertEqual(self.host.targets, {"lexical": (NAME,), "dense": (NAME,)})

    def test_failure_after_lexical_then_rerun_converges_dense_without_gates(self) -> None:
        self.host.failures["dense-write"] = 7
        self.refuse("dense", "exit 7")
        self.assertEqual(self.host.rows[NAME].state, "live")
        self.assertEqual(self.host.rows[OLD].state, "retired")
        self.assertEqual(self.host.targets, {"lexical": (NAME,), "dense": (OLD,)})
        self.assertEqual(len(self.gates), 1)
        self.host.failures.clear()
        first_events = len(self.host.events)
        code, out, err = self.run_promote()
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(len(self.gates), 1)
        self.assertEqual(self.host.targets, {"lexical": (NAME,), "dense": (NAME,)})
        self.assertNotIn("flip", self.host.events[first_events:])
        self.assertNotIn("lexical-write", self.host.events[first_events:])
        self.assertIn("dense-write", self.host.events[first_events:])
        self.assertIn("gates: ok — already live; skipped build-gates", out)
        self.assertIn("memory: ok — already live; skipped memory check", out)
        self.assertIn("flip: ok — already live; skipped record promotion", out)
        self.assertIn("lexical: ok — unchanged", out)
        self.assertLess(out.index("dense: ok"), out.index("coverage: ok"))
        self.assertLess(out.index("coverage: ok"), out.index("next: ok"))

    def test_live_candidate_converges_unchanged_without_reading_report_or_gates(self) -> None:
        del self.host.rows[OLD]
        self.host.rows[NAME] = replace(self.host.rows[NAME], state="live", promoted_at=NOW.isoformat())
        self.host.targets = {"lexical": (NAME,), "dense": (NAME,)}
        self.host.build_report = None
        code, out, err = self.run_promote()
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(self.gates, [])
        self.assertNotIn("report", self.host.events)
        self.assertNotIn("flip", self.host.events)
        self.assertEqual([method for _, method, _, _ in self.host.requests], ["GET", "GET"])
        self.assertIn(f"already live since {NOW.isoformat()}; the aliases converged", out)
        self.assertNotIn("retiring", out)
        for store in ("lexical", "dense"):
            self.assertIn(f"{store}: ok — unchanged", out)
        self.assertLess(out.index("dense: ok"), out.index("coverage: ok"))
        self.assertLess(out.index("coverage: ok"), out.index("next: ok"))

    def test_coverage_refusal_keeps_the_flip_aliases_and_backup_directions(self) -> None:
        self.host.manifest_text = json.dumps(test_owui.manifest())
        with patch.object(coverage, "read_coverage", return_value=coverage.CoverageOutcome("fictitious-line")):
            code, out, err = self.run_promote()
        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual(self.host.rows[NAME].state, "live")
        self.assertEqual(self.host.rows[OLD].state, "retired")
        self.assertEqual(self.host.targets, {"lexical": (NAME,), "dense": (NAME,)})
        self.assertEqual(self.host.lock_paths, [backuplock.CORPUS_LOCK.path, backuplock.MODEL_RECORDS_LOCK.path])
        failure, following, command = out.splitlines()[-3:]
        self.assertIn("coverage: refuse", failure)
        self.assertIn("gideon_admin_api_key", failure)
        self.assertIn(report.command("apply"), failure)
        self.assertNotIn("index promote", failure)
        self.assertTrue(following.startswith("next: ok"), out)
        self.assertEqual(command, report.next_step("backup run --full"))

    def test_host_without_byte_reads_refuses_coverage_and_still_names_backup(self) -> None:
        # A class-level patch would meet the protocol check's per-class cache, so swap the protocol.
        with patch.object(promote, "ReadBytesHost", _NoProductHost):
            code, out, err = self.run_promote()
        self.assertEqual((code, err), (1, ""), out)
        self.assertIn("coverage: refuse", out)
        self.assertIn(report.command("apply"), out)
        self.assertIn("next: ok", out)
        self.assertTrue(out.endswith(report.next_step("backup run --full") + "\n"))

    def test_coverage_interrupt_releases_both_locks_and_names_both_recovery_commands(self) -> None:
        self.host.manifest_text = json.dumps(test_owui.manifest())
        with patch.object(coverage, "read_coverage", side_effect=KeyboardInterrupt):
            code, out, err = self.run_promote()
        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual(self.host.rows[NAME].state, "live")
        self.assertEqual(self.host.targets, {"lexical": (NAME,), "dense": (NAME,)})
        self.assertEqual(self.host.releases, [backuplock.MODEL_RECORDS_LOCK.path, backuplock.CORPUS_LOCK.path])
        self.assertIn(f"coverage: refuse — interrupted; {NAME} is live and both aliases point to it", out)
        self.assertIn("Legal's description may not be written", out)
        self.assertIn(report.command("apply"), out)
        self.assertIn(report.command(f"index promote {NAME}"), out)
        lines = out.splitlines()
        self.assertTrue(lines[-2].startswith("next: ok"), out)
        self.assertEqual(lines[-1], report.next_step("backup run --full"))

    def test_flip_failure_changes_no_alias_and_reports_concurrent_candidate_change(self) -> None:
        self.host.failures["flip"] = 3
        before = copy.deepcopy((self.host.rows, self.host.targets))
        self.refuse("flip", "promotion failed (exit 3)")
        self.assertEqual((self.host.rows, self.host.targets), before)
        self.assertFalse(any(method == "POST" and not path.endswith("/points/count")
                             for _, method, path, _ in self.host.requests))
        self.host.failures.clear()

        def change_candidate() -> None:
            self.host.rows[NAME] = replace(self.host.rows[NAME], state="failed", failure_reason="store")

        self.after_gates = change_candidate
        out = self.refuse("flip", "nothing was promoted or retired")
        self.assertEqual(self.host.rows[OLD].state, "live")
        self.assertIn(report.command(f"index report {NAME}"), out)
        self.assertEqual(self.host.targets, before[1])

    def test_each_alias_write_refusal_leaves_live_record_for_recovery(self) -> None:
        self.host.failures["lexical-write"] = 7
        self.refuse("lexical", "exit 7")
        self.assertEqual(self.host.rows[NAME].state, "live")
        self.assertNotIn("dense-write", self.host.events)
        self.assertEqual(self.host.targets, {"lexical": (OLD,), "dense": (OLD,)})

    def test_interrupts_release_the_lock_at_each_stage_on_both_stacks(self) -> None:
        for sibling in (False, True):
            for event in ("candidate", "report", "lexical-read", "gates", "flip", "lexical-write", "dense-write"):
                with self.subTest(sibling=sibling, event=event):
                    self.host = FakeHost(sibling=sibling)
                    self.gates.clear()
                    self.gate_interrupt = event == "gates"
                    if event != "gates":
                        self.host.interrupts.add(event)
                    code, out, err = self.run_promote()
                    self.assertEqual((code, err), (1, ""), out)
                    self.assertIn("interrupted", out)
                    self.assertIn(report.command(f"index promote {self.host.name}"), out)
                    expected = "live" if event in {"lexical-write", "dense-write"} else "built"
                    self.assertEqual(self.host.rows[self.host.name].state, expected)

    def test_credentials_and_sql_values_travel_only_on_stdin(self) -> None:
        for sibling in (False, True):
            with self.subTest(sibling=sibling):
                self.host = FakeHost(sibling=sibling)
                code, out, err = self.run_promote()
                self.assertEqual((code, err), (0, ""), out)
                values = [value.strip() for path, value in self.host.files.items() if "compose.yaml" not in path]
                for argv, _ in self.host.calls:
                    for value in (*values, self.host.name, "DO $promotion$"):
                        self.assertNotIn(value, " ".join(argv))
                for value in values:
                    self.assertNotIn(value, out + err)
                for store, secret_name in (("lexical", OPENSEARCH_PASSWORD_SECRET_NAME), ("dense", QDRANT_SECRET_NAME)):
                    credential = self.host.files[str(secrets.secret_path(secret_name))].strip()
                    service = OPENSEARCH_SERVICE_NAME if store == "lexical" else QDRANT_SERVICE_NAME
                    requests = [request for argv, request in self.host.calls if service in argv]
                    self.assertTrue(requests)
                    for request in requests:
                        assert request is not None
                        self.assertIn(credential, request)

    def test_module_has_no_evaluation_import_at_any_depth(self) -> None:
        tree = ast.parse(Path(promote.__file__).read_text())
        imports: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                imports.extend((base, *(f"{base}.{alias.name}" for alias in node.names)))
        self.assertFalse(any(name == "gideon.evaluation" or name.startswith("gideon.evaluation.") for name in imports), imports)
