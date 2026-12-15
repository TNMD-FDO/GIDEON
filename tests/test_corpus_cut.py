"""Corpus cut stages over a fictitious source and recorded host operations."""

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from forms_harness import assert_logs_fix, command_form, host_without_units

from gideon.cli import main
from gideon.host import backuplock, fetch, nogpu, report, stack, worker
from gideon.host.corpus import cut, resolve, snapshots
from gideon.host.corpus.lockfile import (
    Lockfile,
    load_lockfile,
    render_errors,
    render_lockfile,
)
from gideon.host.corpus.sources import (
    CAPTURES_DIR,
    IndexRequest,
    SourceDefinition,
    SourceEntry,
    SourceResolution,
)
from gideon.host.egress import load_egress_allowlist
from gideon.host.render import worker as worker_identity
from gideon.host.render.stackroots import PRODUCTION_STACK
from gideon.host.sysio import Command, PathLike, RealHost

ROOT = Path(__file__).resolve().parent.parent
RENDERED = "/rendered"
SNAPSHOT_DATE = "2099-01-02"
CUT_AT = datetime(2099, 1, 3, 4, 5, 6, tzinfo=UTC)
FILE_PATH = "objects/example.txt"
FILE_BYTES = b"example"
INDEX_BYTES = b"<listing>fictitious example</listing>\n"
COMMIT_SENTENCE = "Commit the new lockfile and companion files."


class FakeHost(RealHost):
    """A temporary filesystem with recorded Compose, worker, and hash commands."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[list[str]] = []
        self.sql_calls: list[str] = []
        self.writes: list[str] = []
        self.hash_code = 0
        self.euid = 0
        self.health = "healthy"
        self.snapshots = Path("/unused")
        self.index_bytes = INDEX_BYTES
        self.fetch_bytes = FILE_BYTES
        self.job_destinations: dict[int, str] = {}
        self.job_polls: dict[int, int] = {}
        self.next_job = 100
        self.kept_wait_polls = 0
        self.resolve_wait_polls = 0
        self.failed_destination: str | None = None
        self.record_row: dict[str, object] | None = None
        self.base_rows: dict[str, dict[str, object]] = {}
        self.record_writes = 0
        self.record_code = 0
        self.record_stderr = f"ERROR: CORPUS_LOCKFILE_CONFLICT:corpus-{CUT_AT.date().isoformat()}\n"
        self.interrupt_at: str | None = None
        self.lock_holder: str | None = None
        self.lock_releases = 0
        self.checkout = Path("/unused")
        self.owner_override: tuple[int, int] | None = None
        self.ownership: dict[str, tuple[int, int]] = {}
        self.chown_calls: list[tuple[str, int, int]] = []
        self.markers: set[Path] = set()

    def exists(self, path: PathLike) -> bool:
        if Path(path) in (nogpu.BUILD_BOX_PATH, nogpu.NO_GPU_PATH):
            return Path(path) in self.markers
        return super().exists(path)

    def mkdir(
        self, path: PathLike, *, mode: int = 0o755,
        parents: bool = False, exist_ok: bool = False,
    ) -> None:
        if str(path) != backuplock.LOCK_DIR:
            super().mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

    def take_lock(self, path: PathLike, record: str) -> str | None:
        if str(path) != backuplock.CORPUS_LOCK.path:
            raise AssertionError(f"unexpected lock: {path}")
        if self.lock_holder is not None:
            return self.lock_holder
        self.lock_holder = record
        return None

    def release_lock(self, path: PathLike) -> None:
        if str(path) != backuplock.CORPUS_LOCK.path:
            raise AssertionError(f"unexpected lock: {path}")
        self.lock_holder = None
        self.lock_releases += 1

    def stat(self, path: PathLike) -> os.stat_result:
        info = list(super().stat(path))
        owner = self.ownership.get(str(path))
        if owner is None and str(path) == str(self.checkout):
            owner = self.owner_override
        if owner is not None:
            info[4], info[5] = owner
        return os.stat_result(info)

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        self.ownership[str(path)] = (uid, gid)
        self.chown_calls.append((str(path), uid, gid))

    def _bound(self, sql: str, name: str) -> str:
        match = re.search(rf"\\set {name} '([^']*)'", sql)
        assert match is not None, sql
        return match.group(1)

    def _write_fetch(self, job: int, destination: str, url: str, form: str) -> None:
        target = self.snapshots / destination
        target.parent.mkdir(parents=True, exist_ok=True)
        if destination == self.failed_destination:
            failure = {
                "schema": 1, "job": job, "reason": "refused-host",
                "host": "blocked.example.test", "status": 403,
                "error": None, "at": CUT_AT.isoformat(),
            }
            (self.snapshots / f"{destination}{worker_identity.FAILURE_SUFFIX}").write_text(
                json.dumps(failure)
            )
            return
        content = self.index_bytes if form == worker_identity.FRESH_FORM else self.fetch_bytes
        target.write_bytes(content)
        parsed = urlsplit(url)
        record = {
            "schema": 1, "state": "whole", "form": form,
            "host": parsed.hostname, "path": parsed.path,
            "etag": None, "last_modified": None,
            "total": len(content), "durable": len(content), "size": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
            "fetched_at": CUT_AT.isoformat(), "job": job,
            "seconds": 0.1, "resumes": 0,
        }
        (self.snapshots / f"{destination}{worker_identity.RECORD_SUFFIX}").write_text(
            json.dumps(record)
        )

    def geteuid(self) -> int:
        return self.euid

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        if str(path) == f"{RENDERED}/compose.yaml":
            return f"services:\n  {worker_identity.WORKER_SERVICE_NAME}: {{}}\n"
        return super().read_text(path, encoding=encoding)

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
        command = list(argv)
        self.calls.append(command)
        if command == stack.compose_argv(RENDERED, "ps", "--all", "--format", "json"):
            return subprocess.CompletedProcess(command, 0, json.dumps({
                "Service": worker_identity.WORKER_SERVICE_NAME,
                "State": "running",
                "Health": self.health,
            }), "")
        if command == worker.psql_argv(RENDERED):
            assert input is not None
            self.sql_calls.append(input)
            if "procrastinate_defer_jobs_v1" in input:
                args = json.loads(self._bound(input, "v_args"))
                job = self.next_job
                self.next_job += 1
                destination = args["destination"]
                self.job_destinations[job] = destination
                self.job_polls[job] = 0
                self._write_fetch(job, destination, args["url"], args["form"])
                return subprocess.CompletedProcess(command, 0, f"{job}\n", "")
            if "FROM procrastinate_jobs" in input:
                job = int(self._bound(input, "v_job_id"))
                destination = self.job_destinations[job]
                if self.interrupt_at == "fetch" and not destination.startswith("resolve/"):
                    raise KeyboardInterrupt
                polls = self.job_polls[job]
                self.job_polls[job] += 1
                wait = (self.resolve_wait_polls if destination.startswith("resolve/")
                        else self.kept_wait_polls)
                status = "doing" if polls < wait else (
                    "failed" if destination == self.failed_destination else "succeeded"
                )
                return subprocess.CompletedProcess(command, 0, f"{job}|{status}|1\n", "")
            if "DO $cut$" in input:
                self.record_writes += 1
                if self.record_code:
                    return subprocess.CompletedProcess(
                        command, self.record_code, "", self.record_stderr,
                    )
                payload = json.loads(self._bound(input, "v_payload"))
                fixed = {
                    key: payload[key] for key in (
                        "label", "schema", "pipeline", "cut_at", "reason", "base",
                    )
                }
                fixed["cut_at"] = datetime.fromisoformat(payload["cut_at"].replace("Z", "+00:00")).isoformat()
                fixed["sources"] = [
                    {"source": pin["source"], "snapshot_date": pin["snapshot_date"]}
                    for pin in payload["sources"]
                ]
                if self.record_row is not None and self.record_row["label"] == payload["label"] and any(
                    self.record_row[key] != value for key, value in fixed.items()
                ):
                    return subprocess.CompletedProcess(
                        command, 3, "",
                        f"ERROR: CORPUS_LOCKFILE_CONFLICT:{payload['label']}\n",
                    )
                self.record_row = {**fixed,
                    "installed_at": None, "state": "cut",
                }
                return subprocess.CompletedProcess(command, 0, "", "")
            if "jsonb_build_object" in input:
                requested = self._bound(input, "v_label")
                row = (self.record_row if self.record_row and self.record_row["label"] == requested
                       else self.base_rows.get(requested))
                output = (
                    json.dumps(row) + "\n" if row else ""
                )
                return subprocess.CompletedProcess(command, 0, output, "")
            raise AssertionError(f"unexpected psql statement: {input}")
        if command[0] == "sha256sum":
            if self.interrupt_at == "verify":
                raise KeyboardInterrupt
            if self.hash_code:
                return subprocess.CompletedProcess(command, self.hash_code, "", "hash tool failed")
            path = Path(command[1])
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            return subprocess.CompletedProcess(command, 0, f"{digest}  {path}\n", "")
        raise AssertionError(f"unexpected command: {command}")

    def write_text(
        self, path: PathLike, text: str, *, encoding: str = "utf-8", mode: int = 0o644
    ) -> None:
        if self.interrupt_at == "lockfile" and str(path).endswith(".yaml"):
            raise KeyboardInterrupt
        self.writes.append(str(path))
        super().write_text(path, text, encoding=encoding, mode=mode)

    def write_bytes(self, path: PathLike, data: bytes, *, mode: int = 0o644) -> None:
        self.writes.append(str(path))
        super().write_bytes(path, data, mode=mode)


class Cut(unittest.TestCase):
    """A cut hashes local bytes independently of its fetch record and old pin."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.checkout = root / "checkout"
        self.snapshots = root / "snapshots"
        (self.checkout / "config").mkdir(parents=True)
        shutil.copy2(ROOT / "courts.yaml", self.checkout / "courts.yaml")
        shutil.copy2(ROOT / "config/egress.yaml", self.checkout / "config/egress.yaml")
        allowlist = load_egress_allowlist(self.checkout / "config/egress.yaml")
        assert allowlist.allowlist is not None
        group = allowlist.allowlist.group("corpus")
        assert group is not None
        host_name = group.hosts[0].host
        self.source = SourceDefinition(
            "example", f"https://{host_name}/archive/", True, ("ca6",),
            lambda: (IndexRequest("listing.xml", f"https://{host_name}/listing"),),
            lambda documents: SourceResolution(
                SNAPSHOT_DATE, (SourceEntry(FILE_PATH, f"https://{host_name}/archive/{FILE_PATH}"),)
            ),
        )
        self.host = FakeHost()
        self.host.snapshots = self.snapshots
        self.host.checkout = self.checkout
        self.destination = fetch.snapshot_destination("example", SNAPSHOT_DATE, FILE_PATH)
        self.file = self.snapshots / self.destination
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(FILE_BYTES)
        self.write_record(FILE_BYTES)

    def write_record(self, content: bytes) -> None:
        record = {
            "schema": 1, "state": "whole", "form": worker_identity.KEPT_FORM,
            "host": urlsplit(self.source.base_url).hostname,
            "path": "/archive/" + FILE_PATH,
            "etag": None, "last_modified": None,
            "total": len(content), "durable": len(content), "size": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
            "fetched_at": CUT_AT.isoformat(), "job": 1, "seconds": 0.1, "resumes": 0,
        }
        record_path = self.snapshots / f"{self.destination}{worker_identity.RECORD_SUFFIX}"
        record_path.write_text(json.dumps(record))

    def run_cut(self, *, base: str | None = None, add_courts: str | None = None,
                courts: str | None = None, line: str | None = None,
                now: list[float] | None = None,
                cut_at: datetime = CUT_AT,
                sources: tuple[SourceDefinition, ...] | None = None,
                installed: bool | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        elapsed = now if now is not None else [0.0]

        def advance(seconds: float) -> None:
            elapsed[0] += seconds

        runner = partial(
            cut.run_corpus_cut, host=self.host, rendered_dir=RENDERED, checkout=self.checkout,
            snapshots_root=self.snapshots, clock=lambda: cut_at,
            sleep=advance, monotonic=lambda: elapsed[0],
            sources=sources if sources is not None else (self.source,),
        )
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if installed is None:
                code = runner(argparse.Namespace(base=base, add_courts=add_courts, courts=courts, line=line))
            else:
                argv = ["corpus", "cut"]
                for name, value in (("--base", base), ("--add-courts", add_courts), ("--courts", courts), ("--line", line)):
                    if value is not None:
                        argv.extend((name, value))
                environment = {report.GIDEON_INSTALLED_COMMAND: "1"} if installed else {}
                with (
                    mock.patch.dict(os.environ, environment, clear=True),
                    mock.patch.object(cut, "run_corpus_cut", wraps=runner),
                ):
                    code = main(argv, host=host_without_units())
        return code, out.getvalue(), err.getvalue()

    def prepare_base(self) -> Lockfile:
        code, out, err = self.run_cut()
        self.assertEqual(code, 0, out + err)
        label = f"corpus-{CUT_AT.date().isoformat()}"
        loaded = load_lockfile(self.checkout / "corpus/lockfiles" / f"{label}.yaml",
                               known_sources={self.source.name: self.source})
        self.assertTrue(loaded.ok, render_errors(loaded.errors))
        assert loaded.lockfile is not None and self.host.record_row is not None
        self.host.base_rows[label] = dict(self.host.record_row)
        self.assertEqual(self.host.record_row["cut_at"], CUT_AT.isoformat())
        self.host.calls.clear()
        self.host.sql_calls.clear()
        self.host.writes.clear()
        self.host.chown_calls.clear()
        return loaded.lockfile

    def assert_no_acquisition(self) -> None:
        self.assertTrue(all(call == worker.psql_argv(RENDERED) for call in self.host.calls))
        self.assertTrue(all("procrastinate" not in sql and "resolve/" not in sql
                            and "fetch" not in sql for sql in self.host.sql_calls))

    def captured_source(self, *, joined: str = "2099-01-03") -> SourceDefinition:
        def no_index_documents() -> tuple[IndexRequest, ...]:
            self.fail("A captured source must never fetch an index.")

        def no_index_reader(_documents: Mapping[str, bytes]) -> SourceResolution:
            self.fail("A captured source must never read an upstream index.")

        return SourceDefinition(
            "saved-example", "https://capture.example.invalid/table", False, (),
            no_index_documents, no_index_reader, captured_file="saved.html", joined=joined,
        )

    def write_capture(self, source: SourceDefinition, date: str, data: bytes) -> Path:
        directory = self.checkout / CAPTURES_DIR
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{source.name}-{date}.html"
        path.write_bytes(data)
        return path

    def load_cut(self, sources: tuple[SourceDefinition, ...], *, at: datetime = CUT_AT) -> Lockfile:
        path = self.checkout / "corpus/lockfiles" / f"corpus-{at.astimezone(UTC).date().isoformat()}.yaml"
        loaded = load_lockfile(path, known_sources={source.name: source for source in sources})
        self.assertTrue(loaded.ok, render_errors(loaded.errors))
        assert loaded.lockfile is not None
        return loaded.lockfile

    def assert_capture_refusal(self, out: str, *, stage: str = "resolve") -> None:
        refusal = next(line for line in out.splitlines() if line.startswith(f"{stage}: refuse"))
        self.assertTrue(refusal.endswith("docs/runbooks/release-files.md §10."), refusal)
        self.assertTrue(all(destination.startswith("resolve/")
                            for destination in self.host.job_destinations.values()))
        self.assertEqual(self.host.writes, [])
        self.assertEqual(self.host.record_writes, 0)
        self.assertIsNone(self.host.lock_holder)

    def test_captured_cut_seeds_and_pins_the_saved_page_without_an_egress_host(self) -> None:
        base = self.prepare_base()
        source = self.captured_source(joined="2099-01-04")
        next_cut = CUT_AT + timedelta(days=1)
        capture_date = next_cut.date().isoformat()
        data = b"<!doctype html><title>Fictitious capture for a corpus cut</title>\n"
        saved = self.write_capture(source, capture_date, data)
        self.write_capture(source, "2099-01-02", b"older fictitious saved page")
        self.write_capture(source, "2099-02-30", b"invalid fictitious capture name")
        self.host.ownership[str(self.snapshots)] = (12345, 23456)
        sources = (self.source, source)
        code, out, err = self.run_cut(cut_at=next_cut, sources=sources)
        self.assertEqual(code, 0, out + err)
        self.assertIn(f"resolve: ok — {source.name}: {capture_date}, 1 files", out)
        self.assertIn(f"fetch: ok — {source.name}: 1 files, {len(data)} bytes; no fetches deferred", out)
        current = self.load_cut(sources, at=next_cut)
        pin = current.sources[source.name]
        self.assertEqual(current.reason, "instrument")
        self.assertEqual(current.sources[self.source.name].snapshot_date,
                         base.sources[self.source.name].snapshot_date)
        self.assertEqual((pin.base_url, pin.mirror_url, pin.files, pin.courts),
                         (source.base_url, None, 1, None))
        self.assertTrue(pin.captured)
        self.assertEqual((pin.snapshot_date, pin.entries[0].path),
                         (capture_date, source.captured_file))
        self.assertEqual((pin.index[0].name, pin.index[0].url, pin.index[0].sha256, pin.index[0].size),
                         (pin.entries[0].path, source.base_url, hashlib.sha256(data).hexdigest(), len(data)))
        companion = self.checkout / "corpus/lockfiles" / current.label
        self.assertEqual((companion / f"{source.name}.saved.html").read_bytes(), saved.read_bytes())
        sidecar = (companion / f"{source.name}.sha256").read_text()
        self.assertEqual(sidecar, f"saved.html  {hashlib.sha256(data).hexdigest()}  {len(data)}\n")
        target = self.snapshots / fetch.snapshot_destination(source.name, capture_date, "saved.html")
        record_path = target.with_name(target.name + worker_identity.RECORD_SUFFIX)
        self.assertEqual(target.read_bytes(), data)
        seeded = json.loads(record_path.read_text())
        self.assertEqual((seeded["form"], seeded["job"]), (worker_identity.SEEDED_FORM, None))
        self.assertEqual((seeded["host"], seeded["path"]),
                         (urlsplit(source.base_url).hostname, urlsplit(source.base_url).path))
        for path in (target.parent, target, record_path):
            self.assertIn((str(path), 12345, 23456), self.host.chown_calls)
        self.assertTrue(all(destination.startswith("resolve/")
                            for destination in self.host.job_destinations.values()))
        self.assertIn(["sha256sum", str(target)], self.host.calls)
        self.host.writes.clear()
        self.host.chown_calls.clear()
        code, out, err = self.run_cut(cut_at=next_cut, sources=sources)
        self.assertEqual(code, 0, out + err)
        self.assertIn(f"unchanged; {current.label} already pins this state", out)
        self.assertEqual(self.host.writes, [])
        self.assertEqual(self.host.chown_calls, [])

    def test_source_joining_after_the_label_date_is_not_carried(self) -> None:
        source = self.captured_source(joined="2099-01-04")
        sources = (self.source, source)
        code, out, err = self.run_cut(sources=sources)
        self.assertEqual(code, 0, out + err)
        self.assertNotIn(source.name, out)
        self.assertEqual(tuple(self.load_cut(sources).sources), (self.source.name,))

    def test_absent_capture_refuses_at_resolve_before_fetch(self) -> None:
        source = self.captured_source()
        for listing in ("missing", "empty", "foreign", "malformed"):
            with self.subTest(listing=listing):
                directory = self.checkout / CAPTURES_DIR
                if directory.exists():
                    shutil.rmtree(directory)
                if listing != "missing":
                    directory.mkdir(parents=True)
                if listing == "foreign":
                    (directory / "foreign-2099-01-03.html").write_bytes(b"fictitious foreign file")
                if listing == "malformed":
                    self.write_capture(source, "2099-02-30", b"fictitious malformed name")
                code, out, err = self.run_cut(sources=(self.source, source))
                self.assertEqual(code, 1, out + err)
                self.assertIn(f"{source.name}: no capture under", out)
                self.assert_capture_refusal(out)

    def test_future_capture_refuses_against_utc_today(self) -> None:
        source = self.captured_source()
        self.write_capture(source, "2099-01-04", b"fictitious future capture")
        code, out, err = self.run_cut(sources=(self.source, source))
        self.assertEqual(code, 1, out + err)
        self.assertIn("after today's UTC date 2099-01-03", out)
        self.assert_capture_refusal(out)
        # The local date is already the fourth, but UTC is still the third.
        local_clock = datetime.fromisoformat("2099-01-04T01:00:00+02:00")
        code, out, err = self.run_cut(cut_at=local_clock, sources=(self.source, source))
        self.assertEqual(code, 1, out + err)
        self.assertIn("after today's UTC date 2099-01-03", out)
        self.assert_capture_refusal(out)

    def test_older_or_changed_pinned_capture_refuses_at_resolve(self) -> None:
        source = self.captured_source()
        capture = self.write_capture(source, "2099-01-03", b"fictitious original pinned page")
        sources = (self.source, source)
        self.assertEqual(self.run_cut(sources=sources)[0], 0)
        before = self.load_cut(sources)
        self.host.record_writes = 0
        self.host.writes.clear()
        capture.unlink()
        older = self.write_capture(source, "2099-01-02", b"older fictitious page")
        code, out, err = self.run_cut(sources=sources)
        self.assertEqual(code, 1, out + err)
        self.assertIn("before the newest lockfile's pin 2099-01-03", out)
        self.assert_capture_refusal(out)
        older.unlink()
        capture.write_bytes(b"changed fictitious page under the pinned date")
        code, out, err = self.run_cut(sources=sources)
        self.assertEqual(code, 1, out + err)
        self.assertIn("differs from the bytes already pinned under its date", out)
        self.assert_capture_refusal(out)
        self.assertEqual(self.load_cut(sources), before)

    def test_stale_capture_refuses_after_all_sources_resolve_before_any_fetch(self) -> None:
        source = self.captured_source()
        self.write_capture(source, "2099-01-01", b"fictitious stale table")
        sources = (source, self.source)
        code, out, err = self.run_cut(sources=sources)
        self.assertEqual(code, 1, out + err)
        self.assertIn("capture 2099-01-01 is older than fetched snapshot 2099-01-02", out)
        self.assertIn(f"resolve: ok — {source.name}: 2099-01-01", out)
        self.assertIn(f"resolve: ok — {self.source.name}: {SNAPSHOT_DATE}", out)
        self.assertNotIn("fetch:", out)
        self.assert_capture_refusal(out)

    def test_existing_different_snapshot_refuses_at_fetch_with_a_new_date_fix(self) -> None:
        source = self.captured_source()
        self.write_capture(source, "2099-01-03", b"fictitious new captured page")
        destination = fetch.snapshot_destination(source.name, "2099-01-03", "saved.html")
        target = self.snapshots / destination
        target.parent.mkdir()
        old = b"different fictitious snapshot bytes"
        target.write_bytes(old)
        fetch.write_seed_record(self.host, self.snapshots, destination, url=source.base_url,
                               size=len(old), sha256=hashlib.sha256(old).hexdigest(),
                               fetched_at=CUT_AT.isoformat())
        record_path = target.with_name(target.name + worker_identity.RECORD_SUFFIX)
        before = record_path.read_bytes()
        self.host.writes.clear()
        code, out, err = self.run_cut(sources=(self.source, source))
        self.assertEqual(code, 1, out + err)
        self.assertIn("different bytes", out)
        self.assertIn("under a new date", out)
        self.assertNotIn("Remove", out)
        self.assert_capture_refusal(out, stage="fetch")
        self.assertEqual(target.read_bytes(), old)
        self.assertEqual(record_path.read_bytes(), before)

    def test_captured_url_must_still_be_https(self) -> None:
        source = replace(self.captured_source(), base_url="http://capture.example.invalid/table")
        code, out, err = self.run_cut(sources=(self.source, source))
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("invalid HTTPS base URL", err)
        self.assertTrue(err.strip().endswith("docs/runbooks/release-files.md §10."))
        self.assertEqual(self.host.writes, [])

    def test_kept_capture_candidate_reads_the_committed_companion(self) -> None:
        source = self.captured_source()
        data = b"fictitious originally pinned page"
        self.write_capture(source, "2099-01-03", data)
        sources = (self.source, source)
        self.assertEqual(self.run_cut(sources=sources)[0], 0)
        newest = self.load_cut(sources)
        resolved = {
            self.source.name: resolve.ResolvedSource(
                SourceResolution(SNAPSHOT_DATE, (SourceEntry(FILE_PATH, self.source.base_url + FILE_PATH),)),
                {"listing.xml": INDEX_BYTES},
            ),
            source.name: resolve.ResolvedSource(
                SourceResolution("2099-01-03", (SourceEntry("saved.html", source.base_url),)),
                {"saved.html": b"fictitious bytes from a later read"},
            ),
        }
        built = cut._full_candidate(
            self.host, self.checkout, sources, resolved,
            {name: pin.entries for name, pin in newest.sources.items()},
            newest, CUT_AT + timedelta(days=1), None, "corpus cut",
            carry=newest, line=newest.line,
        )
        assert isinstance(built, cut.LockfileCandidate)
        self.assertEqual(built.index_bytes[source.name], {"saved.html": data})
        self.assertEqual(built.lockfile.sources[source.name].index, newest.sources[source.name].index)
        self.assertIsNone(built.lockfile.sources[source.name].mirror_url)
        self.assertTrue(built.lockfile.sources[source.name].captured)

    def test_derived_cut_copies_captured_pin_and_companions_without_acquisition(self) -> None:
        source = self.captured_source()
        self.write_capture(source, "2099-01-03", b"fictitious saved page for a derived base")
        sources = (self.source, source)
        self.assertEqual(self.run_cut(sources=sources)[0], 0)
        base = self.load_cut(sources)
        self.host.calls.clear()
        self.host.sql_calls.clear()
        self.host.writes.clear()
        self.host.health = "unhealthy"
        shutil.rmtree(self.checkout / CAPTURES_DIR)
        next_cut = CUT_AT + timedelta(days=1)
        code, out, err = self.run_cut(base=base.label, add_courts="scotus",
                                      cut_at=next_cut, sources=sources)
        self.assertEqual(code, 0, out + err)
        self.assert_no_acquisition()
        derived = self.load_cut(sources, at=next_cut)
        self.assertEqual(derived.sources[source.name], base.sources[source.name])
        self.assertTrue(derived.sources[source.name].captured)
        self.assertEqual(derived.base, base.label)
        directory = self.checkout / "corpus/lockfiles"
        for filename in (f"{source.name}.sha256", f"{source.name}.saved.html"):
            self.assertEqual((directory / derived.label / filename).read_bytes(),
                             (directory / base.label / filename).read_bytes())

    def test_derived_base_without_joined_source_refuses_before_any_write(self) -> None:
        base = self.prepare_base()
        source = self.captured_source(joined="2099-01-04")
        for next_cut in (CUT_AT + timedelta(days=1), CUT_AT + timedelta(days=2)):
            with self.subTest(next_cut=next_cut):
                code, out, err = self.run_cut(base=base.label, add_courts="scotus",
                                              cut_at=next_cut, sources=(self.source, source))
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertIn(f"base {base.label} lacks source {source.name}", err)
                self.assertIn(f"joined on {source.joined}", err)
                self.assertIn(f"Run {report.command('corpus cut')} first", err)
                self.assertTrue(err.strip().endswith("docs/runbooks/release-files.md §11."))
                self.assertEqual(self.host.writes, [])
                self.assertEqual(self.host.record_writes, 1)
                self.assert_no_acquisition()

    def test_derived_cut_before_future_source_joins_uses_base_sources_alone(self) -> None:
        base = self.prepare_base()
        source = self.captured_source(joined="2099-01-05")
        next_cut = CUT_AT + timedelta(days=1)
        sources = (self.source, source)
        code, out, err = self.run_cut(base=base.label, add_courts="scotus",
                                      cut_at=next_cut, sources=sources)
        self.assertEqual(code, 0, out + err)
        self.assert_no_acquisition()
        derived = self.load_cut(sources, at=next_cut)
        self.assertEqual(tuple(derived.sources), tuple(base.sources))
        self.assertNotIn(source.name, derived.sources)

    def test_writes_loadable_lockfile_and_reports_stages(self) -> None:
        code, out, err = self.run_cut()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(err, "")
        self.assertIn("preconditions: ok", out)
        self.assertIn("resolve: ok", out)
        self.assertIn("fetch: ok", out)
        self.assertIn("no fetches deferred", out)
        self.assertIn("verify: ok", out)
        self.assertIn("lockfile: ok", out)
        self.assertIn(f"record: ok — corpus-{CUT_AT.date().isoformat()}: cut", out)
        self.assertEqual(out.splitlines()[-2:], [
            f"record: ok — corpus-{CUT_AT.date().isoformat()}: cut",
            COMMIT_SENTENCE,
        ])
        self.assertEqual(self.host.record_writes, 1)
        path = self.checkout / "corpus/lockfiles" / f"corpus-{CUT_AT.date().isoformat()}.yaml"
        loaded = load_lockfile(path, known_sources={self.source.name: self.source})
        self.assertTrue(loaded.ok, render_errors(loaded.errors))
        self.assertEqual((path.with_suffix("") / "example.listing.xml").read_bytes(), INDEX_BYTES)
        self.assertEqual(len(self.host.writes), 3)

    def test_second_run_writes_nothing(self) -> None:
        self.assertEqual(self.run_cut()[0], 0)
        first_writes = list(self.host.writes)
        self.host.record_row = None
        code, out, err = self.run_cut()
        self.assertEqual(code, 0, out + err)
        self.assertIn("unchanged", out)
        self.assertEqual(self.host.writes, first_writes)
        self.assertEqual(self.host.record_writes, 2)
        self.assertIsNotNone(self.host.record_row)

    def test_archive_next_step_follows_a_written_lockfile_on_the_build_box_in_both_forms(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        directory = self.checkout / "corpus/lockfiles"
        for installed in (False, True):
            for build_box in (False, True):
                for courts in (None, "scotus"):
                    with self.subTest(installed=installed, build_box=build_box, courts=courts):
                        if directory.exists():
                            shutil.rmtree(directory)
                        self.host = FakeHost()
                        self.host.snapshots, self.host.checkout = self.snapshots, self.checkout
                        if build_box:
                            self.host.markers.add(nogpu.BUILD_BOX_PATH)
                        code, out, err = self.run_cut(installed=installed, courts=courts, line="scotus" if courts is not None else None)
                        self.assertEqual(code, 0, out + err)
                        self.assertEqual(err, "")
                        self.assertIn("lockfile: ok — wrote ", out)
                        written = directory / f"corpus-{CUT_AT.date().isoformat()}.yaml"
                        self.assertTrue(written.is_file())
                        prefix = "gideon" if installed else "sudo python3 -m gideon"
                        lines = out.splitlines()
                        record_index = next(index for index, line in enumerate(lines) if line.startswith("record: ok"))
                        expected = [COMMIT_SENTENCE]
                        if courts is not None:
                            expected.append(
                                "A release ships line 'scotus' once a hardware profile's corpus_line names 'scotus'."
                            )
                        if build_box:
                            expected.extend([
                                "An archive push sends the new lockfile and its snapshot to the source archive.",
                                report.next_step("archive push"),
                            ])
                            self.assertEqual(report.next_step_command(lines[-1]), f"{prefix} archive push")
                        self.assertEqual(lines[record_index + 1:], expected)
                        previous_writes = list(self.host.writes)
                        code, out, err = self.run_cut(installed=installed, courts=courts, line="scotus" if courts is not None else None)
                        self.assertEqual(code, 0, out + err)
                        self.assertIn("unchanged", out)
                        self.assertEqual(self.host.writes, previous_writes)
                        self.assertTrue(out.splitlines()[-1].startswith("record: ok — "), out)

    def test_reason_priority_for_all_four_changes(self) -> None:
        self.assertEqual(self.run_cut()[0], 0)
        path = self.checkout / "corpus/lockfiles" / f"corpus-{CUT_AT.date().isoformat()}.yaml"
        loaded = load_lockfile(path, known_sources={self.source.name: self.source})
        assert loaded.lockfile is not None
        old = loaded.lockfile
        pin = old.sources["example"]
        self.assertEqual(cut._cut_reason(old.sources, None), "tranche")
        self.assertEqual(cut._cut_reason({
            "example": replace(pin, courts=("ca6", "scotus")),
        }, old), "tranche")
        later = replace(pin, snapshot_date="2099-04-05")
        self.assertEqual(cut._cut_reason(
            {"caselaw": later}, replace(old, sources={"caselaw": pin})
        ), "quarterly")
        self.assertEqual(cut._cut_reason(old.sources,
                                         replace(old, pipeline="9.9.9")), "pipeline")
        self.assertEqual(cut._cut_reason({"example": later}, old), "instrument")

    def test_kept_snapshot_keeps_its_committed_index_bytes(self) -> None:
        self.assertEqual(self.run_cut()[0], 0)
        self.host.index_bytes = b"<listing>a moved listing</listing>\n"
        next_cut = CUT_AT + timedelta(days=1)
        with mock.patch.object(cut, "PIPELINE_VERSION", "9.9.9"):
            code, out, err = self.run_cut(cut_at=next_cut)
        self.assertEqual(code, 0, out + err)
        path = self.checkout / "corpus/lockfiles" / f"corpus-{next_cut.date().isoformat()}.yaml"
        loaded = load_lockfile(path, known_sources={self.source.name: self.source})
        self.assertTrue(loaded.ok, render_errors(loaded.errors))
        assert loaded.lockfile is not None
        self.assertEqual(loaded.lockfile.reason, "pipeline")
        self.assertEqual(loaded.lockfile.pipeline, "9.9.9")
        self.assertEqual((path.with_suffix("") / "example.listing.xml").read_bytes(), INDEX_BYTES)

    def test_refetch_fix_names_the_record_beside_the_file(self) -> None:
        self.file.write_bytes(b"EXAMPLE")
        code, out, _err = self.run_cut()
        self.assertEqual(code, 1)
        self.assertIn(f"Remove {self.file} and {self.file}{worker_identity.RECORD_SUFFIX}", out)

    def test_present_file_without_record_refuses_at_fetch(self) -> None:
        (self.snapshots / f"{self.destination}{worker_identity.RECORD_SUFFIX}").unlink()
        code, out, _err = self.run_cut()
        self.assertEqual(code, 1)
        self.assertIn("fetch: refuse", out)
        self.assertIn(str(self.file), out)
        self.assertIn(f"Remove {self.file} and {self.file}{worker_identity.RECORD_SUFFIX}", out)
        self.assertEqual(len(self.host.job_destinations), 1)

    def test_changed_snapshot_writes_new_label_with_instrument_reason(self) -> None:
        self.assertEqual(self.run_cut()[0], 0)
        next_snapshot = "2099-02-02"
        self.source = replace(self.source, read_index=lambda _documents: SourceResolution(
            next_snapshot, (SourceEntry(FILE_PATH, f"{self.source.base_url}{FILE_PATH}"),)
        ))
        self.destination = fetch.snapshot_destination("example", next_snapshot, FILE_PATH)
        self.file = self.snapshots / self.destination
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(FILE_BYTES)
        self.write_record(FILE_BYTES)
        next_cut = CUT_AT + timedelta(days=1)
        code, out, err = self.run_cut(cut_at=next_cut)
        self.assertEqual(code, 0, out + err)
        path = self.checkout / "corpus/lockfiles" / f"corpus-{next_cut.date().isoformat()}.yaml"
        loaded = load_lockfile(path, known_sources={self.source.name: self.source})
        assert loaded.lockfile is not None
        self.assertEqual(loaded.lockfile.reason, "instrument")
        self.assertEqual(loaded.lockfile.sources["example"].snapshot_date, next_snapshot)

    def test_directory_label_is_used_once_before_any_write(self) -> None:
        self.assertEqual(self.run_cut()[0], 0)
        self.host.record_row = None
        before = list(self.host.writes)
        with mock.patch.object(cut, "PIPELINE_VERSION", "9.9.9"):
            code, out, _err = self.run_cut()
        self.assertEqual(code, 1)
        self.assertIn("label corpus-", out)
        self.assertIn("already has a lockfile", out)
        self.assertIn("later UTC date", out)
        self.assertNotIn("delete", out.lower())
        self.assertEqual(self.host.writes, before)

    def test_recorded_label_alone_is_used_once_before_any_write(self) -> None:
        self.assertEqual(self.run_cut()[0], 0)
        before = list(self.host.writes)
        shutil.rmtree(self.checkout / "corpus/lockfiles")
        code, out, _err = self.run_cut()
        self.assertEqual(code, 1)
        self.assertIn("label corpus-", out)
        self.assertIn("already recorded", out)
        self.assertIn("later UTC date", out)
        self.assertNotIn("delete", out.lower())
        self.assertEqual(self.host.writes, before)

    def test_recorded_label_with_different_rows_refuses(self) -> None:
        self.assertEqual(self.run_cut()[0], 0)
        assert self.host.record_row is not None
        self.host.record_row["reason"] = "quarterly"
        before = list(self.host.writes)
        code, out, _err = self.run_cut()
        self.assertEqual(code, 1)
        self.assertIn("record: refuse", out)
        self.assertIn("lockfile label corpus-", out)
        self.assertNotIn("delete", out.lower())
        self.assertEqual(self.host.writes, before)

    def test_unfinished_label_directory_is_replaced(self) -> None:
        companion = self.checkout / "corpus/lockfiles" / f"corpus-{CUT_AT.date().isoformat()}"
        companion.mkdir(parents=True)
        (companion / "stale.txt").write_text("incomplete")
        code, out, err = self.run_cut()
        self.assertEqual(code, 0, out + err)
        self.assertFalse((companion / "stale.txt").exists())
        self.assertEqual((companion / "example.listing.xml").read_bytes(), INDEX_BYTES)

    def test_lock_is_refused_when_held_and_released_after_a_run(self) -> None:
        holder = backuplock.Record(
            "gideon corpus cut", os.getpid() + 1, CUT_AT,
        )
        self.host.lock_holder = holder.to_json()
        code, out, err = self.run_cut()
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("gideon corpus cut", err)
        self.assertIn("corpus lock", err)
        self.assertEqual(self.host.lock_releases, 0)
        self.host.lock_holder = None
        self.assertEqual(self.run_cut()[0], 0)
        self.assertIsNone(self.host.lock_holder)
        self.assertEqual(self.host.lock_releases, 1)

    def test_interrupts_name_the_stage_and_release_the_lock(self) -> None:
        cases = (
            ("fetch", "downloads continue in the worker", "rejoin"),
            ("verify", "nothing was recorded", "start again"),
        )
        for stage, detail, fix in cases:
            with self.subTest(stage=stage):
                self.host.interrupt_at = stage
                if stage == "fetch":
                    self.file.unlink()
                    (self.snapshots / f"{self.destination}{worker_identity.RECORD_SUFFIX}").unlink()
                code, out, _err = self.run_cut()
                self.assertEqual(code, 1)
                self.assertEqual(out.count(f"{stage}: refuse"), 1)
                self.assertIn(detail, out)
                self.assertIn(fix, out)
                self.assertIsNone(self.host.lock_holder)
                self.assertEqual(self.host.lock_releases, 1)
                self.host.interrupt_at = None
                if stage == "fetch":
                    self.file.write_bytes(FILE_BYTES)
                    self.write_record(FILE_BYTES)
                self.host.lock_releases = 0

    def test_written_files_take_lockfiles_directory_owner(self) -> None:
        self.host.owner_override = (12345, 23456)
        code, out, err = self.run_cut()
        self.assertEqual(code, 0, out + err)
        label = f"corpus-{CUT_AT.date().isoformat()}"
        base = self.checkout / "corpus/lockfiles"
        expected = (
            self.checkout / "corpus", base, base / label,
            base / label / "example.listing.xml",
            base / label / "example.sha256", base / f"{label}.yaml",
        )
        self.assertEqual(
            self.host.chown_calls,
            [(str(path), 12345, 23456) for path in expected],
        )

    def test_new_lockfiles_directory_takes_existing_corpus_owner(self) -> None:
        corpus = self.checkout / "corpus"
        corpus.mkdir()
        self.host.ownership[str(corpus)] = (34567, 45678)
        code, out, err = self.run_cut()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.host.chown_calls[0],
                         (str(corpus / "lockfiles"), 34567, 45678))
        self.assertTrue(all((uid, gid) == (34567, 45678)
                            for _path, uid, gid in self.host.chown_calls))

    def test_fetch_defers_only_missing_file_and_waits_for_it(self) -> None:
        missing_path = "objects/missing.txt"
        self.source = replace(self.source, read_index=lambda _documents: SourceResolution(
            SNAPSHOT_DATE, (
                SourceEntry(FILE_PATH, f"{self.source.base_url}{FILE_PATH}"),
                SourceEntry(missing_path, f"{self.source.base_url}{missing_path}"),
            ),
        ))
        self.host.kept_wait_polls = 2
        code, out, err = self.run_cut()
        self.assertEqual(code, 0, out + err)
        destinations = tuple(self.host.job_destinations.values())
        self.assertEqual(destinations, (
            fetch.resolve_destination("example/listing.xml"),
            fetch.snapshot_destination("example", SNAPSHOT_DATE, missing_path),
        ))
        self.assertIn(f"{missing_path}: {len(FILE_BYTES)} bytes", out)
        self.assertIn("1 fetch deferred", out)
        self.assertEqual((self.snapshots / destinations[1]).read_bytes(), FILE_BYTES)

    def run_cut_capturing_resolve(
        self, **kwargs: object
    ) -> tuple[int, str, list[resolve.ResolvedSource | resolve.ResolveFailure]]:
        results: list[resolve.ResolvedSource | resolve.ResolveFailure] = []
        original = resolve.resolve_source

        def capture(*args: object, **inner: object) -> resolve.ResolvedSource | resolve.ResolveFailure:
            result = original(*args, **inner)  # type: ignore[arg-type]
            results.append(result)
            return result

        with mock.patch.object(resolve, "resolve_source", side_effect=capture):
            code, out, _err = self.run_cut(**kwargs)  # type: ignore[arg-type]
        return code, out, results

    def test_failed_resolve_names_index_and_cleans_its_directory(self) -> None:
        self.host.failed_destination = fetch.resolve_destination("example/listing.xml")
        code, out, results = self.run_cut_capturing_resolve()
        self.assertEqual(code, 1)
        assert isinstance(results[0], resolve.ResolveFailure)
        self.assertEqual(results[0].reason, "refused-host")
        self.assertIn("resolve: refuse", out)
        self.assertIn("listing.xml", out)
        self.assertIn("blocked.example.test", out)
        self.assertIn("corpus group", out)
        self.assertFalse((self.snapshots / "resolve/example").exists())
        self.assertEqual(self.host.record_writes, 0)

    def test_resolve_wait_has_a_bound(self) -> None:
        self.host.resolve_wait_polls = resolve.RESOLVE_TIMEOUT_SECONDS + 2
        now = [0.0]
        code, out, results = self.run_cut_capturing_resolve(now=now)
        self.assertEqual(code, 1)
        assert isinstance(results[0], resolve.ResolveFailure)
        self.assertEqual(results[0].reason, "timeout")
        self.assertIn("did not finish before the bound", out)
        self.assertGreaterEqual(now[0], resolve.RESOLVE_TIMEOUT_SECONDS)
        self.assertFalse((self.snapshots / "resolve/example").exists())

    def test_reader_refusal_names_the_calling_command(self) -> None:
        source = replace(
            self.source,
            read_index=lambda _documents: report.Problem(
                "fictitious listing is unreadable",
                "Check the listing, then retry.",
            ),
        )
        result = resolve.ResolvedSource.from_index(
            source, {}, command_path="corpus watch"
        )
        assert isinstance(result, resolve.ResolveFailure)
        self.assertEqual(result.reason, "unreadable-index")
        self.assertEqual(
            result.problem.fix,
            f"Check the listing. Then run {report.command('corpus watch')} again.",
        )

    def test_refused_host_fetch_names_file_and_allowlist_group(self) -> None:
        self.file.unlink()
        (self.snapshots / f"{self.destination}{worker_identity.RECORD_SUFFIX}").unlink()
        self.host.failed_destination = self.destination
        code, out, _err = self.run_cut()
        self.assertEqual(code, 1)
        self.assertIn("fetch: refuse", out)
        self.assertIn(FILE_PATH, out)
        self.assertIn("blocked.example.test", out)
        self.assertIn("corpus group", out)
        self.assertIn("config/egress.yaml", out)
        self.assertEqual(self.host.record_writes, 0)

    def test_fetch_heartbeat_has_counts_and_bytes_alone(self) -> None:
        self.file.unlink()
        (self.snapshots / f"{self.destination}{worker_identity.RECORD_SUFFIX}").unlink()
        self.host.kept_wait_polls = snapshots.HEARTBEAT_SECONDS + 1
        code, out, err = self.run_cut()
        self.assertEqual(code, 0, out + err)
        self.assertIn("fetch: ok — 0/1 files, 0 bytes", out)
        self.assertIn(f"{FILE_PATH}: {len(FILE_BYTES)} bytes", out)

    def test_record_refusal_names_label_and_command(self) -> None:
        self.host.record_code = 3
        code, out, _err = self.run_cut()
        self.assertEqual(code, 1)
        self.assertIn("record: refuse", out)
        self.assertIn(f"corpus-{CUT_AT.date().isoformat()}", out)
        self.assertIn("corpus cut", out)
        self.assertEqual(self.host.record_writes, 1)

    def test_record_write_failure_names_postgres_in_both_forms(self) -> None:
        self.host.record_code = 3
        self.host.record_stderr = "fictitious database write failure\n"
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                before = self.host.record_writes
                code, out, err = self.run_cut()
                self.assertEqual((code, err), (1, ""))
                row = next(line for line in out.splitlines() if line.startswith("record: refuse"))
                detail, _, fix = row.partition(" Fix: Run ")
                self.assertEqual(detail, "record: refuse — corpus record write failed (exit 3)")
                read, separator, tail = fix.partition(", ")
                self.assertEqual(separator + tail, f", then run {report.command('corpus cut')} again.")
                assert_logs_fix(self, read, ("postgres",), PRODUCTION_STACK)
                self.assertEqual(self.host.record_writes, before + 1)

    def test_file_disagreeing_with_fetch_record_refuses(self) -> None:
        self.file.write_bytes(b"changed")
        code, out, _err = self.run_cut()
        self.assertEqual(code, 1)
        self.assertIn(str(self.file), out)
        self.assertIn("fetch record", out)
        self.assertIn("Remove", out)
        self.assertFalse((self.checkout / "corpus/lockfiles").exists())

    def test_short_file_disagreeing_with_fetch_record_names_removal(self) -> None:
        self.file.write_bytes(b"short")
        code, out, _err = self.run_cut()
        self.assertEqual(code, 1)
        self.assertIn(str(self.file), out)
        self.assertIn("fetch file does not match its record", out)
        self.assertIn(f"Remove {self.file}", out)

    def test_file_disagreeing_with_existing_sidecar_refuses(self) -> None:
        self.assertEqual(self.run_cut()[0], 0)
        changed = b"changed"
        self.file.write_bytes(changed)
        self.write_record(changed)
        code, out, _err = self.run_cut()
        self.assertEqual(code, 1)
        self.assertIn(str(self.file), out)
        self.assertIn("pinned sidecar", out)
        self.assertIn("Remove", out)

    def test_derived_flags_refuse_before_host_work(self) -> None:
        self.host.euid = 1000
        for values, missing in (
            ({"base": "corpus-2099-01-01"}, "--add-courts"),
            ({"add_courts": "ca6"}, "--base"),
        ):
            with self.subTest(values=values):
                code, out, err = self.run_cut(
                    base=values.get("base"), add_courts=values.get("add_courts"),
                )
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertIn(f"without {missing}", err)
                self.assertIn("corpus cut --base <label> --add-courts <ids>", err)
        self.assertEqual(self.host.calls, [])
        self.assertEqual(self.host.lock_releases, 0)

    def test_line_flag_refusals_before_host_work(self) -> None:
        self.host.euid = 1000
        cases = (
            ({"line": "scotus", "base": "corpus-2099-01-01"}, "--line cannot be used"),
            ({"line": "scotus", "add_courts": "ca6"}, "--line cannot be used"),
            ({"line": "scotus", "base": "corpus-2099-01-01", "add_courts": "ca6"}, "--line cannot be used"),
            ({"courts": "scotus"}, "--courts requires --line"),
        )
        for values, detail in cases:
            with self.subTest(values=values):
                code, out, err = self.run_cut(line=values.get("line"), courts=values.get("courts"),
                                             base=values.get("base"), add_courts=values.get("add_courts"))
                self.assertEqual((code, out), (1, ""))
                self.assertIn(detail, err)
                self.assertIn("--line <name>", err)
                self.assertIn("Fix:", err)
        for line in ("", "default", "Upper", "two--words", "bad_name", "-bad", "bad-"):
            with self.subTest(line=line):
                code, out, err = self.run_cut(line=line)
                self.assertEqual((code, out), (1, ""))
                self.assertIn("lowercase words and digits joined by single hyphens", err)
        self.assertFalse(self.host.calls)
        self.assertFalse(self.host.writes)
        self.assertIsNone(self.host.lock_holder)

    def test_named_first_cut_requires_courts_and_bare_first_cut_keeps_first_courts(self) -> None:
        code, out, err = self.run_cut(line="scotus")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("first cut needs --courts", err)
        self.assertIn(report.command("corpus cut --line scotus --courts <ids>"), err)
        self.assertFalse(self.host.writes)
        self.assertIsNone(self.host.lock_holder)
        code, out, err = self.run_cut()
        self.assertEqual((code, err), (0, ""), out)
        loaded = self.load_cut((self.source,))
        self.assertIsNone(loaded.line)
        self.assertEqual(loaded.courts, self.source.first_courts)
        self.assertEqual(loaded.reason, "tranche")

    def test_named_first_cut_carries_default_companions_and_treatment_pin(self) -> None:
        treatment = replace(self.captured_source(), name=worker_identity.OVERRULED_SOURCE)
        self.write_capture(treatment, CUT_AT.date().isoformat(), b"fictitious treatment capture")
        sources = (self.source, treatment)
        code, out, err = self.run_cut(sources=sources)
        self.assertEqual((code, err), (0, ""), out)
        base = self.load_cut(sources)
        pin = base.sources[self.source.name]
        base = replace(base, sources={**base.sources, self.source.name: replace(pin, mirror_url=self.source.base_url)})
        directory = self.checkout / "corpus/lockfiles"
        (directory / f"{base.label}.yaml").write_text(render_lockfile(base))
        self.host.index_bytes = b"fictitious later listing must not replace the pinned companion"
        next_cut = CUT_AT + timedelta(days=1)
        code, out, err = self.run_cut(line="scotus", courts="scotus", cut_at=next_cut, sources=sources)
        self.assertEqual((code, err), (0, ""), out)
        selected = self.load_cut(sources, at=next_cut)
        self.assertEqual(selected.line, "scotus")
        self.assertEqual(selected.reason, "tranche")
        self.assertNotIn("unchanged", out)
        self.assertEqual(selected.sources[treatment.name], base.sources[treatment.name])
        self.assertEqual(selected.sources[self.source.name], replace(base.sources[self.source.name], courts=("scotus",)))
        for name, pin in base.sources.items():
            for suffix in ("sha256", *(item.name for item in pin.index)):
                self.assertEqual((directory / selected.label / f"{name}.{suffix}").read_bytes(),
                                 (directory / base.label / f"{name}.{suffix}").read_bytes())
        self.assertEqual(out.splitlines()[-2:], [
            COMMIT_SENTENCE,
            f"A release ships line {selected.line!r} once a hardware profile's corpus_line names {selected.line!r}.",
        ])
        self.assertNotIn("move them out", out)

    def test_unchanged_run_records_its_line_label_despite_newer_other_line(self) -> None:
        default = self.prepare_base()
        trial_at = CUT_AT + timedelta(days=1)
        code, out, err = self.run_cut(line="scotus", courts="scotus", cut_at=trial_at)
        self.assertEqual((code, err), (0, ""), out)
        trial = self.load_cut((self.source,), at=trial_at)
        directory = self.checkout / "corpus/lockfiles"
        other_at = trial_at + timedelta(days=1)
        other_label = f"corpus-{other_at.date().isoformat()}"
        shutil.copytree(directory / default.label, directory / other_label)
        (directory / f"{other_label}.yaml").write_text(render_lockfile(replace(default, label=other_label, line="other-line")))
        writes = list(self.host.writes)
        code, out, err = self.run_cut(line=trial.line, cut_at=other_at + timedelta(days=1))
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(f"unchanged; {trial.label} already pins this state", out)
        self.assertIn(f"record: ok — {trial.label}: cut", out)
        self.assertEqual(self.host.writes, writes)
        assert self.host.record_row is not None
        self.assertEqual(self.host.record_row["label"], trial.label)
        self.assertEqual(out.splitlines()[-1], f"record: ok — {trial.label}: cut")

    def test_derived_cut_inherits_the_bases_line(self) -> None:
        self.prepare_base()
        trial_at = CUT_AT + timedelta(days=1)
        self.assertEqual(self.run_cut(line="scotus", courts="scotus", cut_at=trial_at)[0], 0)
        trial = self.load_cut((self.source,), at=trial_at)
        assert self.host.record_row is not None
        self.host.base_rows[trial.label] = dict(self.host.record_row)
        derived_at = trial_at + timedelta(days=1)
        code, out, err = self.run_cut(base=trial.label, add_courts="ca6", cut_at=derived_at)
        self.assertEqual((code, err), (0, ""), out)
        derived = self.load_cut((self.source,), at=derived_at)
        self.assertEqual(derived.line, trial.line)
        self.assertEqual(derived.base, trial.label)
        self.assertEqual(derived.courts, tuple(sorted((*trial.courts, "ca6"))))

    def test_selection_replaces_carried_courts_and_keeps_snapshot_companions(self) -> None:
        base = self.prepare_base()
        next_cut = CUT_AT + timedelta(days=1)
        self.host.index_bytes = b"<listing>fictitious changed listing</listing>\n"
        releases = self.host.lock_releases
        code, out, err = self.run_cut(line="scotus", courts="tenn, scotus", cut_at=next_cut)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(err, "")
        selected = self.load_cut((self.source,), at=next_cut)
        self.assertEqual(selected.sources[self.source.name].courts, ("scotus", "tenn"))
        self.assertEqual(selected.reason, "tranche")
        self.assertIsNone(selected.base)
        directory = self.checkout / "corpus/lockfiles"
        self.assertNotIn("base:", (directory / f"{selected.label}.yaml").read_text())
        for name, pin in base.sources.items():
            self.assertEqual(selected.sources[name], replace(pin, courts=("scotus", "tenn")))
            for suffix in ("sha256", *(document.name for document in pin.index)):
                self.assertEqual((directory / selected.label / f"{name}.{suffix}").read_bytes(),
                                 (directory / base.label / f"{name}.{suffix}").read_bytes())
        self.assertIn(f"lockfile: ok — wrote {selected.label}, courts scotus,tenn", out)
        self.assertIn(f"fetch: ok — {self.source.name}: 1 files, {len(FILE_BYTES)} bytes; "
                      "no fetches deferred", out)
        self.assertTrue(all(destination.startswith("resolve/")
                            for destination in self.host.job_destinations.values()))
        self.assertEqual(out.splitlines()[-2:], [
            COMMIT_SENTENCE,
            f"A release ships line {selected.line!r} once a hardware profile's corpus_line names {selected.line!r}.",
        ])
        self.assertNotIn("move them out", out)
        self.assertEqual(self.host.lock_releases, releases + 1)
        self.assertIsNone(self.host.lock_holder)

    def test_selection_equal_to_carried_courts_is_unchanged(self) -> None:
        self.assertEqual(self.run_cut(line="scotus", courts="scotus")[0], 0)
        base = self.load_cut((self.source,))
        writes = list(self.host.writes)
        next_cut = CUT_AT + timedelta(days=1)
        code, out, err = self.run_cut(line=base.line, courts=",".join(base.courts), cut_at=next_cut)
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(f"unchanged; {base.label} already pins this state", out)
        self.assertEqual(self.host.writes, writes)
        self.assertEqual(self.load_cut((self.source,)), base)
        self.assertFalse((self.checkout / "corpus/lockfiles" / f"corpus-{next_cut.date().isoformat()}.yaml").exists())
        self.assertEqual(out.splitlines()[-1], f"record: ok — {base.label}: cut")
        self.assertIsNone(self.host.lock_holder)

    def test_selection_on_first_cut_replaces_first_courts(self) -> None:
        code, out, err = self.run_cut(line="scotus", courts="scotus")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(err, "")
        selected = self.load_cut((self.source,))
        self.assertEqual(selected.sources[self.source.name].courts, ("scotus",))
        self.assertNotEqual(selected.sources[self.source.name].courts, self.source.first_courts)
        self.assertEqual(selected.reason, "tranche")
        self.assertIsNone(selected.base)
        self.assertIn(f"lockfile: ok — wrote {selected.label}, courts scotus", out)

    def test_selection_refusals_leave_no_writes_or_held_lock(self) -> None:
        label = "corpus-2099-01-01"
        cases = (
            ("scotus", label, None, "--courts was given beside --base", True),
            ("scotus", None, "tenn", "--courts was given beside --add-courts", True),
            ("scotus", label, "tenn", "--courts was given beside --base and --add-courts", True),
            ("", None, None, "--courts has an empty court id", False),
            ("scotus, scotus", None, None, "court id scotus is repeated", False),
            ("scotu", None, None, "unknown court id scotu; nearest id is scotus", False),
        )
        for courts, base, added, detail, beside in cases:
            with self.subTest(courts=courts, base=base, added=added):
                self.host.euid = 1000 if beside else 0
                releases = self.host.lock_releases
                with mock.patch.object(self.host, "take_lock", wraps=self.host.take_lock) as take:
                    code, out, err = self.run_cut(line=None if beside else "scotus", courts=courts, base=base, add_courts=added)
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                problem, fix = err.split(" Fix: ", 1)
                self.assertIn(detail, problem)
                self.assertIn("--courts", fix)
                if beside:
                    self.assertEqual(fix.strip(),
                                     f"Run {report.command('corpus cut')} --line <name> --courts <ids>, or "
                                     f"{report.command('corpus cut')} --base <label> --add-courts <ids>.")
                    take.assert_not_called()
                    self.assertEqual(self.host.lock_releases, releases)
                    self.assertEqual(self.host.calls, [])
                else:
                    take.assert_called_once()
                    self.assertEqual(self.host.lock_releases, releases + 1)
                    self.assertIn(report.command("corpus cut --line scotus --courts <ids>"), fix)
                    if courts:
                        self.assertNotIn(report.command(f"corpus cut --line scotus --courts {courts}"), fix)
                if courts == "scotu":
                    self.assertIn("docs/runbooks/release-files.md §10", fix)
                self.assertEqual(self.host.writes, [])
                self.assertIsNone(self.host.lock_holder)
                self.assertEqual(self.host.job_destinations, {})
                self.assertEqual(self.host.sql_calls, [])
        self.assertEqual(self.host.record_writes, 0)

    def test_selection_capture_refusal_repeats_the_selection(self) -> None:
        source = self.captured_source()
        code, out, err = self.run_cut(line="scotus", courts="scotus", sources=(self.source, source))
        self.assertEqual(code, 1, out + err)
        self.assertEqual(err, "")
        self.assertIn(f"{source.name}: no capture under", out)
        self.assertIn(f"then run {report.command('corpus cut --line scotus --courts scotus')} again",
                      out.split(" Fix: ", 1)[1])
        self.assert_capture_refusal(out)

    def test_selection_interrupts_repeat_the_selection_and_release_the_lock(self) -> None:
        for stage, action in (("fetch", "rejoin them"), ("verify", "start again")):
            with self.subTest(stage=stage):
                self.host.interrupt_at = stage
                if stage == "fetch":
                    self.file.unlink()
                    (self.snapshots / f"{self.destination}{worker_identity.RECORD_SUFFIX}").unlink()
                releases = self.host.lock_releases
                code, out, err = self.run_cut(line="scotus", courts="scotus")
                self.assertEqual(code, 1, out + err)
                self.assertEqual(err, "")
                self.assertIn(f"{stage}: refuse — interrupted;", out)
                self.assertIn(f"Run {report.command('corpus cut --line scotus --courts scotus')} again to {action}.",
                              out.split(" Fix: ", 1)[1])
                self.assertEqual(self.host.lock_releases, releases + 1)
                self.assertIsNone(self.host.lock_holder)
                self.assertEqual(self.host.writes, [])
                self.assertEqual(self.host.record_writes, 0)

    def test_derived_write_failure_repeats_the_validated_flags(self) -> None:
        base = self.prepare_base()
        releases = self.host.lock_releases
        with mock.patch.object(self.host, "write_text", side_effect=PermissionError):
            code, out, err = self.run_cut(base=base.label, add_courts="tenn, scotus",
                                          cut_at=CUT_AT + timedelta(days=1))
        self.assertEqual(code, 1, out + err)
        self.assertEqual(err, "")
        self.assertIn("could not be written (PermissionError)", out)
        invocation = f"corpus cut --base {base.label} --add-courts tenn,scotus"
        self.assertIn(f"then run {report.command(invocation)} again.", out.split(" Fix: ", 1)[1])
        self.assertEqual(self.host.lock_releases, releases + 1)
        self.assertIsNone(self.host.lock_holder)
        self.assert_no_acquisition()

    def test_derived_preconditions_refuse_bad_base_and_court_ids(self) -> None:
        base = self.prepare_base()
        existing_court = (base.sources["example"].courts or ())[0]
        cases = (
            ("not-a-label", "scotus", "expected a lockfile label"),
            ("corpus-2099-01-01", "scotus", "no committed lockfile is labelled"),
            (base.label, "", "empty court id"),
            (base.label, "scotus, scotus", "scotus is repeated"),
            (base.label, "ca66", "unknown court id ca66"),
            (base.label, existing_court, f"{existing_court} is already in base"),
        )
        for label, added, detail in cases:
            with self.subTest(label=label, added=added):
                releases = self.host.lock_releases
                code, out, err = self.run_cut(base=label, add_courts=added,
                                              cut_at=CUT_AT + timedelta(days=1))
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertIn(detail, err)
                self.assertIn("corpus cut", err)
                if added == "ca66":
                    self.assertIn("nearest id is", err)
                    self.assertIn("docs/runbooks/release-files.md §11", err)
                self.assertEqual(self.host.writes, [])
                self.assertEqual(self.host.lock_releases, releases + 1)
                self.assertIsNone(self.host.lock_holder)
        self.assert_no_acquisition()

    def test_derived_base_must_be_recorded_and_agree(self) -> None:
        base = self.prepare_base()
        self.host.record_row = None
        self.host.base_rows.clear()
        code, out, err = self.run_cut(base=base.label, add_courts="scotus",
                                      cut_at=CUT_AT + timedelta(days=1))
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn(f"base {base.label} is not recorded", err)
        self.assertIn(f"corpus install {base.label}", err)
        self.assertEqual(self.host.writes, [])

        row = {"label": base.label, "schema": base.schema, "pipeline": base.pipeline,
               "cut_at": CUT_AT.isoformat(), "reason": "quarterly", "base": base.base,
               "sources": [{"source": name, "snapshot_date": pin.snapshot_date}
                           for name, pin in base.sources.items()],
               "installed_at": None, "state": "cut"}
        self.host.base_rows[base.label] = row
        code, out, err = self.run_cut(base=base.label, add_courts="scotus",
                                      cut_at=CUT_AT + timedelta(days=1))
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn(f"base {base.label}'s record disagrees", err)
        self.assertIn("release checkout", err)
        self.assertEqual(self.host.writes, [])
        self.assert_no_acquisition()

    def test_derived_cut_copies_pins_and_bytes_without_acquisition(self) -> None:
        base = self.prepare_base()
        self.host.health = "unhealthy"
        directory = self.checkout / "corpus/lockfiles"
        self.host.ownership[str(directory)] = (12345, 23456)
        next_cut = CUT_AT + timedelta(days=1)
        code, out, err = self.run_cut(base=base.label, add_courts="tenn,scotus", cut_at=next_cut)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(err, "")
        self.assertIn("root, release artifacts, and the base's record are ready", out)
        self.assertIn(f"wrote corpus-{next_cut.date().isoformat()} from {base.label}", out)
        self.assertIn("courts + tenn,scotus", out)
        self.assertIn("record: ok", out)
        self.assertIn(f"base {base.label}", out)
        self.assertEqual(out.splitlines()[-1], COMMIT_SENTENCE)
        self.assertNotIn("resolve:", out)
        self.assertNotIn("fetch:", out)
        self.assertNotIn("verify:", out)
        self.assert_no_acquisition()
        label = f"corpus-{next_cut.date().isoformat()}"
        path = directory / f"{label}.yaml"
        loaded = load_lockfile(path, known_sources={self.source.name: self.source})
        self.assertTrue(loaded.ok, render_errors(loaded.errors))
        assert loaded.lockfile is not None
        derived = loaded.lockfile
        self.assertEqual(derived.base, base.label)
        self.assertEqual(derived.reason, "tranche")
        self.assertEqual(derived.pipeline, worker_identity.PIPELINE_VERSION)
        self.assertEqual(derived.sources["example"].courts,
                         tuple(sorted(set(base.sources["example"].courts or ()) | {"tenn", "scotus"})))
        self.assertEqual(derived.sources["example"].sidecar_sha256,
                         base.sources["example"].sidecar_sha256)
        for name in ("example.sha256", "example.listing.xml"):
            self.assertEqual((directory / label / name).read_bytes(),
                             (directory / base.label / name).read_bytes())
        self.assertEqual(self.host.record_row["base"] if self.host.record_row else None,
                         base.label)
        self.assertEqual(self.host.record_writes, 2)
        self.assertEqual(
            self.host.chown_calls,
            [(str(item), 12345, 23456) for item in (
                directory / label, directory / label / "example.listing.xml",
                directory / label / "example.sha256", path,
            )],
        )

    def test_derived_same_day_label_refuses_and_later_run_is_unchanged(self) -> None:
        base = self.prepare_base()
        code, out, err = self.run_cut(base=base.label, add_courts="scotus")
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        self.assertIn("already has a lockfile", out)
        self.assertIn("later UTC date", out)
        self.assertEqual(self.host.writes, [])
        next_cut = CUT_AT + timedelta(days=1)
        self.assertEqual(self.run_cut(base=base.label, add_courts="scotus",
                                      cut_at=next_cut)[0], 0)
        self.host.calls.clear()
        self.host.sql_calls.clear()
        self.host.writes.clear()
        code, out, err = self.run_cut(base=base.label, add_courts="scotus", cut_at=next_cut)
        self.assertEqual(code, 0, out + err)
        self.assertIn("unchanged", out)
        self.assertIn("record: ok", out)
        self.assertEqual(self.host.writes, [])
        self.assert_no_acquisition()

    def test_derived_unchanged_newer_full_lockfile_records_without_base(self) -> None:
        base = self.prepare_base()
        next_cut = CUT_AT + timedelta(days=2)
        label = f"corpus-{next_cut.date().isoformat()}"
        pin = base.sources["example"]
        newer = replace(
            base, label=label, cut_at=next_cut.strftime("%Y-%m-%dT%H:%M:%SZ"),
            sources={"example": replace(pin, courts=tuple(sorted(set(pin.courts or ()) | {"scotus"})))},
        )
        directory = self.checkout / "corpus/lockfiles"
        shutil.copytree(directory / base.label, directory / label)
        (directory / f"{label}.yaml").write_text(render_lockfile(newer))
        code, out, err = self.run_cut(base=base.label, add_courts="scotus",
                                      cut_at=next_cut + timedelta(days=1))
        self.assertEqual(code, 0, out + err)
        self.assertIn(f"unchanged; {label} already pins this state", out)
        self.assertIn(f"record: ok — {label}: cut", out)
        self.assertEqual(self.host.writes, [])
        self.assertEqual(self.host.record_row["base"] if self.host.record_row else "bad", None)
        self.assertTrue(all("CORPUS_BASE_MISSING" not in sql for sql in self.host.sql_calls))
        self.assert_no_acquisition()

    def test_derived_interrupt_in_lockfile_releases_lock(self) -> None:
        base = self.prepare_base()
        self.host.interrupt_at = "lockfile"
        releases = self.host.lock_releases
        code, out, err = self.run_cut(base=base.label, add_courts="scotus",
                                      cut_at=CUT_AT + timedelta(days=1))
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        self.assertIn("lockfile: refuse — interrupted; nothing was recorded", out)
        self.assertIn("corpus cut", out)
        self.assertEqual(self.host.lock_releases, releases + 1)
        self.assertIsNone(self.host.lock_holder)
        self.assertEqual(self.host.record_writes, 1)
        self.assert_no_acquisition()

    def test_hash_tool_failure_refuses_without_writing(self) -> None:
        self.host.hash_code = 127
        code, out, _err = self.run_cut()
        self.assertEqual(code, 1)
        self.assertIn("sha256sum failed (exit 127)", out)
        self.assertEqual(self.host.writes, [])

    def test_preconditions_refuse_without_writing(self) -> None:
        self.host.euid = 1000
        code, out, err = self.run_cut()
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(
            err,
            "preconditions: refuse — root privileges are required "
            "Fix: Run python3 -m gideon corpus cut as root, for example with sudo.\n",
        )
        self.assertEqual(self.host.calls, [])

        self.host.euid = 0
        self.host.health = "unhealthy"
        code, out, err = self.run_cut()
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("worker is not running and healthy", err)
        self.assertEqual(self.host.writes, [])
        self.assertIsNone(self.host.lock_holder)
        self.assertEqual(self.host.lock_releases, 1)

    def test_missing_artifact_and_unlisted_source_refuse(self) -> None:
        egress = self.checkout / "config/egress.yaml"
        egress.unlink()
        code, out, err = self.run_cut()
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("egress allowlist is missing", err)
        shutil.copy2(ROOT / "config/egress.yaml", egress)

        self.source = replace(self.source, base_url="https://example.invalid/archive/")
        code, out, err = self.run_cut()
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("outside the corpus allowlist", err)
        self.assertEqual(self.host.writes, [])


class Cli(unittest.TestCase):
    """The public parser dispatches court flags and explains their values."""

    def test_selection_beside_base_reaches_corpus_cut(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["corpus", "cut", "--courts", "scotus", "--base", "corpus-2099-01-01"])
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("--courts was given beside --base", err.getvalue())

    def test_help_describes_selection_values(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as exit_result:
            main(["corpus", "cut", "--help"])
        self.assertEqual(exit_result.exception.code, 0)
        help_text = " ".join(re.sub(r"-\n\s+", "-", out.getvalue()).split())
        self.assertIn("--courts <ids>", help_text)
        self.assertIn("--line <name>", help_text)
        self.assertIn("comma-separated court ids for the line's case-law courts; requires --line", help_text)
        self.assertIn("the default line when absent", help_text)

    def test_derived_flags_reach_corpus_cut(self) -> None:
        for flag, value, missing in (
            ("--base", "corpus-2099-01-01", "--add-courts"),
            ("--add-courts", "ca6", "--base"),
        ):
            with self.subTest(flag=flag):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = main(["corpus", "cut", flag, value])
                self.assertEqual(code, 1)
                self.assertEqual(out.getvalue(), "")
                self.assertIn(f"without {missing}", err.getvalue())

    def test_help_describes_derived_values(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as exit_result:
            main(["corpus", "cut", "--help"])
        self.assertEqual(exit_result.exception.code, 0)
        self.assertIn("copy the pins of this committed lockfile label", out.getvalue())
        self.assertIn("comma-separated court ids to add to the base's courts", out.getvalue())
